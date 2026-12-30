"""HTTP + WebSocket API for the MAI-OS console.

Every /api route needs a bearer token (see maios.api.auth). Decisions are checked
twice: here (role may act at all) and in the command gate (role may decide that
risk level). The console's built files are served at / when they exist.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from maios import __version__
from maios.api.auth import User, at_least, load_users
from maios.audit.replay import WorldView, replay
from maios.audit.store import PostgresEventStore
from maios.command.gate import DecisionError
from maios.runtime import Runtime, SimRuntime

log = logging.getLogger("maios.api")
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCENARIO = ROOT / "scenarios" / "auv2_failure.yaml"
CONSOLE_DIST = Path(os.environ.get("MAIOS_CONSOLE_DIST", ROOT / "console" / "dist"))


class DecisionBody(BaseModel):
    decision: Literal["APPROVE", "REJECT"]
    seen_state_ref: int | None = Field(
        default=None, description="Event seq the operator's screen was showing"
    )


class OrderBody(BaseModel):
    type: Literal["HOLD", "RETURN_HOME", "RESUME"]
    depth_m: float | None = Field(
        default=None,
        ge=0,
        le=1000,
        allow_inf_nan=False,
        description="RETURN_HOME of an AUV or ROV: travel depth",
    )


class ControlBody(BaseModel):
    speed: float | None = Field(default=None, ge=0, le=200)
    paused: bool | None = None


def replay_view(w: WorldView) -> dict[str, Any]:
    return {
        "t": w.t,
        "seq": w.last_seq,
        "assets": [
            {
                "asset_id": aid,
                "freshness": str(w.freshness.get(aid, "")) or None,
                "est": {
                    "e": round(s.position_enu_m[0], 1),
                    "n": round(s.position_enu_m[1], 1),
                    "u": round(s.position_enu_m[2], 1),
                    "r95": round(s.radius95_m, 1),
                },
                "est_t": s.t,
            }
            for aid, s in sorted(w.estimates.items())
        ],
        "tasks": [
            {"task_id": k, "assignee": v.assignee, "status": v.status}
            for k, v in sorted(w.tasks.items())
        ],
        "proposals": [
            {"proposal_id": k, "reason": v.reason, "risk_level": v.risk_level, "status": v.status}
            for k, v in w.proposals.items()
        ],
        "lost": w.lost,
    }


def get_runtime(request: Request) -> Runtime:
    rt: Runtime = request.app.state.rt
    return rt


def current_user(request: Request, authorization: Annotated[str | None, Header()] = None) -> User:
    token = (authorization or "").removeprefix("Bearer ").strip()
    user: User | None = request.app.state.users.get(token)
    if user is None:
        raise HTTPException(status_code=401, detail="missing or unknown token")
    return user


def require_operator(user: Annotated[User, Depends(current_user)]) -> User:
    if not at_least(user, "operator"):
        raise HTTPException(status_code=403, detail=f"{user.role} may not do this")
    return user


Rt = Annotated[Runtime, Depends(get_runtime)]
Authed = Annotated[User, Depends(current_user)]
Operator = Annotated[User, Depends(require_operator)]


async def default_runtime() -> Runtime:
    """Runtime from the environment: MAIOS_SCENARIO, and MAIOS_DATABASE_URL for Postgres.

    Each server start is one simulated run, so with Postgres it gets a schema of its own
    (a restarted clock cannot be appended to an earlier run's log).
    """
    live_config = os.environ.get("MAIOS_LIVE_CONFIG")  # vehicles over MAVLink instead of the sim
    path = os.environ.get("MAIOS_SCENARIO", str(DEFAULT_SCENARIO))
    dsn = os.environ.get("MAIOS_DATABASE_URL")
    store = None
    if dsn:
        store = await PostgresEventStore.connect(dsn, time.strftime("run_%Y%m%d_%H%M%S"))
    if live_config:
        from maios.live import LiveRuntime, load_live_config

        return LiveRuntime(load_live_config(live_config), store=store)
    return SimRuntime(path, store=store)


def create_app(
    runtime_factory: Callable[[], Runtime | Awaitable[Runtime]] | None = None,
    autostart: bool = True,
    users_spec: str | None = None,
) -> FastAPI:
    users = load_users(users_spec)
    factory = runtime_factory or default_runtime

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        made = factory()
        rt = await made if inspect.isawaitable(made) else made
        app.state.rt = rt
        await rt.flush_initial()
        if autostart:
            # start paused so the operator sees the plan before anything happens;
            # MAIOS_AUTOPLAY=1 runs from the first second (headless demos)
            if rt.mode == "sim":
                rt.paused = os.environ.get("MAIOS_AUTOPLAY") != "1"
            rt.start()
        try:
            yield
        finally:
            await rt.aclose()
            close = getattr(rt.store, "close", None)
            if close is not None:
                await close()

    app = FastAPI(title="MAI-OS", version=__version__, lifespan=lifespan)
    app.state.users = users

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/me")
    def me(user: Authed) -> dict[str, str]:
        return {"user": user.name, "role": user.role}

    @app.get("/api/state")
    async def state(rt: Rt, user: Authed, truth: bool = False) -> dict[str, Any]:
        return rt.snapshot(truth=truth)

    @app.get("/api/seabed")
    async def seabed(rt: Rt, user: Authed) -> dict[str, Any]:
        return rt.seabed()

    @app.get("/api/events")
    async def events(
        rt: Rt,
        user: Authed,
        from_seq: Annotated[int, Query(ge=1)] = 1,
        limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    ) -> list[dict[str, Any]]:
        evs = await rt.store.read(from_seq, from_seq + limit - 1)
        return [e.model_dump(mode="json") for e in evs]

    @app.get("/api/replay")
    async def replay_at(
        rt: Rt, user: Authed, until_seq: Annotated[int, Query(ge=0)]
    ) -> dict[str, Any]:
        evs = await rt.store.read(1, until_seq)
        # a long log takes a while: not on the loop that keeps the run going
        return replay_view(await asyncio.to_thread(replay, evs))

    @app.post("/api/proposals/{proposal_id}/decision")
    async def decide(
        proposal_id: uuid.UUID, body: DecisionBody, rt: Rt, user: Operator
    ) -> dict[str, str]:
        try:
            await rt.decide(proposal_id, user.name, user.role, body.decision, body.seen_state_ref)
        except DecisionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"status": rt.core.gate.proposals[proposal_id].status}

    @app.post("/api/assets/{asset_id}/reassign")
    async def reassign(asset_id: str, rt: Rt, user: Operator) -> dict[str, str | None]:
        if asset_id not in rt.core.assets:
            raise HTTPException(status_code=404, detail="unknown asset")
        pid = await rt.reassign_orphans(asset_id)
        return {"proposal_id": pid, "why_not": None if pid else rt.core.why_no_takeover(asset_id)}

    @app.post("/api/assets/{asset_id}/order")
    async def order(asset_id: str, body: OrderBody, rt: Rt, user: Operator) -> dict[str, str]:
        """Stop a vehicle at once, or ask for its return (supervisor) or for a resume."""
        if asset_id not in rt.core.assets:
            raise HTTPException(status_code=404, detail="unknown asset")
        try:
            p = await rt.order(asset_id, body.type, user.name, body.depth_m)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"proposal_id": str(p.proposal_id), "status": p.status}

    @app.post("/api/plan/propose")
    async def propose_plan(rt: Rt, user: Operator) -> dict[str, str | None]:
        """Offer the survey plan again after it was rejected or timed out."""
        return {"proposal_id": await rt.repropose_plan()}

    @app.post("/api/sim/control")
    async def control(body: ControlBody, rt: Rt, user: Operator) -> dict[str, Any]:
        if rt.mode != "sim":
            raise HTTPException(status_code=409, detail="a live run has no simulation controls")
        await rt.control(body.speed, body.paused)
        return {"speed": rt.speed, "paused": rt.paused}

    @app.websocket("/ws")
    async def ws(socket: WebSocket, token: str = "", truth: bool = False) -> None:
        if token not in users:
            await socket.close(code=4401)
            return
        await socket.accept()
        rt: Runtime = app.state.rt
        changed = asyncio.Event()

        async def on_change() -> None:
            changed.set()

        async def push() -> None:
            await socket.send_json(rt.snapshot(truth=truth))
            while True:
                await changed.wait()
                changed.clear()
                await socket.send_json(rt.snapshot(truth=truth))
                await asyncio.sleep(0.2)  # at most ~5 updates per second

        async def until_closed() -> None:
            while (await socket.receive())["type"] != "websocket.disconnect":
                pass  # the console sends nothing; reading is how a closed socket shows

        rt.listeners.add(on_change)
        tasks = [asyncio.create_task(push()), asyncio.create_task(until_closed())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            rt.listeners.discard(on_change)
            for task in tasks:
                task.cancel()
            # not gather(): when this request is cancelled meanwhile, gather raises the children's
            # cancellation instead, and the server does not recognise that as its own
            await asyncio.wait(tasks)
            for task in tasks:
                r = None if task.cancelled() else task.exception()
                if r is not None and not isinstance(r, (WebSocketDisconnect, RuntimeError)):
                    log.error("websocket failed", exc_info=r)

    if CONSOLE_DIST.is_dir():
        app.mount("/", StaticFiles(directory=CONSOLE_DIST, html=True), name="console")

    return app


app = create_app()

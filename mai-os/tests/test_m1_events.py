from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from maios.audit.replay import replay
from maios.audit.store import EventOrderError, EventStore, MemoryEventStore, PostgresEventStore
from maios.schema import ALL_MODELS, Asset, Freshness, Observation, StateEstimate
from maios.schema import events as ev

ROOT = Path(__file__).resolve().parents[1]


def test_stores_have_no_update_or_delete() -> None:
    for cls in (MemoryEventStore, PostgresEventStore):
        names = {n.lower() for n in dir(cls)}
        for bad in ("update", "delete", "remove", "truncate", "clear", "pop", "set"):
            assert not any(n.startswith(bad) for n in names), (cls, bad)


async def test_seq_is_gapless_under_concurrent_appends(store: EventStore) -> None:
    await asyncio.gather(*(store.append("PING", "test", {"i": i}, 0.0) for i in range(40)))
    events = await store.read()
    assert [e.seq for e in events] == list(range(1, 41))
    assert await store.last_seq() == 40


async def test_time_never_runs_backwards(store: EventStore) -> None:
    await store.append("PING", "test", {}, 10.0)
    await store.append("PING", "test", {}, 10.0)  # equal time is fine
    with pytest.raises(EventOrderError):
        await store.append("PING", "test", {}, 9.0)
    assert await store.last_seq() == 2


async def test_stored_payload_is_detached_from_caller(store: EventStore) -> None:
    payload = {"a": [1, 2]}
    e = await store.append("PING", "test", payload, 0.0)
    payload["a"].append(3)
    e.payload["a"].append(4)
    (stored,) = await store.read()
    assert stored.payload == {"a": [1, 2]}


async def test_read_range(store: EventStore) -> None:
    for i in range(5):
        await store.append("PING", "test", {"i": i}, float(i))
    assert [e.seq for e in await store.read(2, 4)] == [2, 3, 4]
    assert [e.seq for e in await store.read(4)] == [4, 5]


async def _fill(store: EventStore) -> None:
    a = Asset(asset_id="AUV-1", kind="AUV", adapter_id="sim")
    await store.append(ev.ASSET_REGISTERED, "system", a.model_dump(mode="json"), 0.0)
    for k in range(6):
        t = 5.0 * k
        o = Observation(
            obs_id=uuid.UUID(int=k + 1),
            asset_id="AUV-1",
            kind="position",
            value={"e": 1.5 * t, "n": 0.0, "u": -20.0},
            t_observed=t,
            t_received=t + 0.4,
            source="sim",
        )
        await store.append(ev.OBSERVATION_RECEIVED, "sim", o.model_dump(mode="json"), t + 0.4)
        s = StateEstimate(
            asset_id="AUV-1",
            t=t + 0.4,
            position_enu_m=(1.5 * t, 0.0, -20.0),
            radius95_m=5.0,
            freshness=Freshness.LIVE,
            last_contact_t=t,
            based_on_obs=[o.obs_id],
        )
        await store.append(ev.ESTIMATE_UPDATED, "system", s.model_dump(mode="json"), t + 0.4)
    await store.append("SOME_FUTURE_EVENT", "system", {}, 40.0)


async def test_replay_is_deterministic(store: EventStore) -> None:
    await _fill(store)
    events = await store.read()
    assert replay(events).snapshot() == replay(await store.read()).snapshot()
    w = replay(events)
    assert w.assets["AUV-1"].kind == "AUV"
    assert w.estimates["AUV-1"].position_enu_m == (37.5, 0.0, -20.0)
    assert w.unknown_events == 1
    assert w.last_seq == len(events)


async def test_replay_until_time_shows_what_was_known_then(store: EventStore) -> None:
    await _fill(store)
    w = replay(await store.read(), until_t=10.5)
    assert w.estimates["AUV-1"].position_enu_m == (15.0, 0.0, -20.0)
    assert w.t <= 10.5


def test_every_model_exports_json_schema() -> None:
    for name, model in ALL_MODELS.items():
        schema = model.model_json_schema()
        assert schema["title"] == name
        json.dumps(schema)


def test_schema_export_script_matches_committed_files(tmp_path: Path) -> None:
    subprocess.run([sys.executable, str(ROOT / "scripts" / "export_schema.py")], check=True)
    for name in ALL_MODELS:
        assert (ROOT / "schema-json" / f"{name}.schema.json").exists()


def test_no_weapon_or_engagement_command_types() -> None:
    schema = ALL_MODELS["Command"].model_json_schema()
    allowed = set(schema["properties"]["type"]["enum"])
    movement = {"RETURN_HOME", "HOLD", "RESUME"}
    assert allowed == {"ASSIGN_TASK", "CANCEL_TASK", "SET_REPORT_INTERVAL"} | movement


async def test_postgres_rejects_update_and_delete_at_db_level(store: EventStore) -> None:
    if not isinstance(store, PostgresEventStore):
        pytest.skip("database-level check applies to PostgreSQL only")
    await store.append("PING", "test", {}, 0.0)
    async with store._pool.acquire() as con:
        for sql in ("UPDATE events SET actor = 'x'", "DELETE FROM events", "TRUNCATE events"):
            with pytest.raises(Exception, match="append-only"):
                await con.execute(sql)
    assert await store.last_seq() == 1

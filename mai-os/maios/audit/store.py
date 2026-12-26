"""Append-only event stores.

There is deliberately no update or delete operation. seq starts at 1 and has no
gaps; event time t never goes backwards.
"""

from __future__ import annotations

import asyncio
import json
import math
from typing import Any, Protocol

from maios.schema.models import Event


class EventOrderError(ValueError):
    """Raised when an event would make time run backwards or is not finite."""


class EventPayloadError(ValueError):
    """Raised when a payload is not strict JSON (NaN, Infinity, unknown objects)."""


def _freeze(payload: dict[str, Any]) -> dict[str, Any]:
    # JSON round trip: detaches the stored copy from the caller and proves it serialises.
    # Strict: NaN/Infinity and non-JSON objects are rejected the same way by every store.
    try:
        out: dict[str, Any] = json.loads(json.dumps(payload, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise EventPayloadError(str(exc)) from exc
    return out


def _check_time(t: float) -> None:
    if not math.isfinite(t):
        raise EventOrderError(f"event time must be finite, got {t!r}")


class EventStore(Protocol):
    async def append(self, type: str, actor: str, payload: dict[str, Any], t: float) -> Event: ...

    async def read(self, from_seq: int = 1, to_seq: int | None = None) -> list[Event]: ...

    async def last_seq(self) -> int: ...


class MemoryEventStore:
    def __init__(self) -> None:
        self._events: list[Event] = []
        self._lock = asyncio.Lock()

    async def append(self, type: str, actor: str, payload: dict[str, Any], t: float) -> Event:
        _check_time(t)
        body = _freeze(payload)
        async with self._lock:
            if self._events and t < self._events[-1].t:
                raise EventOrderError(f"t={t} is earlier than last event t={self._events[-1].t}")
            ev = Event(seq=len(self._events) + 1, t=t, type=type, actor=actor, payload=body)
            self._events.append(ev)
            return ev.model_copy(deep=True)

    async def read(self, from_seq: int = 1, to_seq: int | None = None) -> list[Event]:
        hi = len(self._events) if to_seq is None else min(to_seq, len(self._events))
        return [e.model_copy(deep=True) for e in self._events[max(from_seq, 1) - 1 : hi]]

    async def last_seq(self) -> int:
        return len(self._events)


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq        BIGINT PRIMARY KEY,
    t          DOUBLE PRECISION NOT NULL,
    type       TEXT NOT NULL,
    actor      TEXT NOT NULL,
    payload    JSONB NOT NULL,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE OR REPLACE FUNCTION events_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'events table is append-only';
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS events_no_update ON events;
CREATE TRIGGER events_no_update BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION events_append_only();
DROP TRIGGER IF EXISTS events_no_truncate ON events;
CREATE TRIGGER events_no_truncate BEFORE TRUNCATE ON events
    FOR EACH STATEMENT EXECUTE FUNCTION events_append_only();
"""

_APPEND_LOCK = 0x4D41494F  # advisory lock key ("MAIO")


class PostgresEventStore:
    """Event store on PostgreSQL. Gapless seq via a transaction advisory lock."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @classmethod
    async def connect(cls, dsn: str, schema: str = "public") -> PostgresEventStore:
        """Open a pool and create the events table in `schema` if it is missing."""
        import asyncpg

        if not schema.isidentifier():
            raise ValueError(f"invalid schema name: {schema!r}")
        con = await asyncpg.connect(dsn)
        try:
            await con.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        finally:
            await con.close()
        pool = await asyncpg.create_pool(
            dsn, min_size=1, max_size=5, server_settings={"search_path": schema}
        )
        async with pool.acquire() as c:
            await c.execute(_SCHEMA_SQL)
        return cls(pool)

    async def close(self) -> None:
        await self._pool.close()

    async def append(self, type: str, actor: str, payload: dict[str, Any], t: float) -> Event:
        _check_time(t)
        body = _freeze(payload)
        async with self._pool.acquire() as con, con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock($1)", _APPEND_LOCK)
            row = await con.fetchrow("SELECT seq, t FROM events ORDER BY seq DESC LIMIT 1")
            if row is not None and t < row["t"]:
                raise EventOrderError(f"t={t} is earlier than last event t={row['t']}")
            seq = 1 if row is None else int(row["seq"]) + 1
            await con.execute(
                "INSERT INTO events (seq, t, type, actor, payload) VALUES ($1, $2, $3, $4, $5)",
                seq,
                t,
                type,
                actor,
                json.dumps(body),
            )
        return Event(seq=seq, t=t, type=type, actor=actor, payload=body)

    async def read(self, from_seq: int = 1, to_seq: int | None = None) -> list[Event]:
        async with self._pool.acquire() as con:
            rows = await con.fetch(
                "SELECT seq, t, type, actor, payload FROM events "
                "WHERE seq >= $1 AND ($2::bigint IS NULL OR seq <= $2) ORDER BY seq",
                from_seq,
                to_seq,
            )
        return [
            Event(
                seq=int(r["seq"]),
                t=float(r["t"]),
                type=r["type"],
                actor=r["actor"],
                payload=json.loads(r["payload"]),
            )
            for r in rows
        ]

    async def last_seq(self) -> int:
        async with self._pool.acquire() as con:
            v = await con.fetchval("SELECT coalesce(max(seq), 0) FROM events")
        return int(v)

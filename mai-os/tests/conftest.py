from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest

from maios.audit.store import EventStore, MemoryEventStore, PostgresEventStore

PG_URL = os.environ.get("MAIOS_TEST_DATABASE_URL")


@pytest.fixture(params=["memory", "postgres"])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[EventStore]:
    if request.param == "memory":
        yield MemoryEventStore()
        return
    if not PG_URL:
        pytest.skip("MAIOS_TEST_DATABASE_URL not set (CI runs these against PostgreSQL)")
    import asyncpg

    schema = f"t_{uuid.uuid4().hex[:12]}"
    s = await PostgresEventStore.connect(PG_URL, schema=schema)
    try:
        yield s
    finally:
        await s.close()
        con = await asyncpg.connect(PG_URL)
        await con.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await con.close()

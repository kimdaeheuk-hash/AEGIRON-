import pytest
from fastapi.testclient import TestClient

from maios.api.app import create_app
from maios.clock import SimClock, WallClock


def test_health_returns_200() -> None:
    client = TestClient(create_app())
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_simclock_advances_and_never_runs_backwards() -> None:
    c = SimClock(10.0)
    assert c.now() == 10.0
    assert c.advance(2.5) == 12.5
    with pytest.raises(ValueError):
        c.advance(-1)
    with pytest.raises(ValueError):
        c.set(1.0)


def test_wallclock_is_monotonic_enough() -> None:
    c = WallClock()
    assert c.now() <= c.now()

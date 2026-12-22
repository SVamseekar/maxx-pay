"""With nobody there and nothing unfinished, the worker leaves the database alone."""

import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from maxx import hardening, idle, schema, storage
from maxx.config import settings
from maxx.main import app
from maxx.negotiate.routes import Runtime


@pytest.fixture
def quiet(monkeypatch):
    """Pretend the last request was `seconds` ago."""

    def ago(seconds):
        monkeypatch.setattr(idle, "_last_request", time.monotonic() - seconds)

    ago(600)
    return ago


def fake(closes=None, unfinished=False, tasks=None):
    return SimpleNamespace(
        tasks=tasks or {},
        has_unfinished_work=lambda: unfinished,
        store=SimpleNamespace(next_close=lambda now: closes),
    )


def test_the_worker_rests_only_when_nobody_is_there_and_nothing_is_left(quiet):
    def rests(runtime):
        rest = idle.Rest()
        assert not rest.resting(runtime)  # always one pass before resting
        rest.after_tick(runtime)
        return rest.resting(runtime)

    assert rests(fake())
    assert not rests(fake(tasks={"settle-b": object()}))
    assert not rests(fake(unfinished=True))
    quiet(idle.WORK_GRACE_SECONDS + 1)
    assert rests(fake(unfinished=True))  # stuck work does not keep the database awake for ever
    quiet(5)
    assert not rests(fake())


def test_a_request_or_an_open_room_ends_the_rest(quiet):
    rest, runtime = idle.Rest(), fake()
    rest.after_tick(runtime)
    assert rest.resting(runtime)
    with hardening.streams.slot("203.0.113.1", "b"):
        assert not rest.resting(runtime)
    client = TestClient(app)
    rest.after_tick(runtime)
    client.get("/health")
    assert rest.resting(runtime)  # a host's health check is not a visitor
    client.get("/no-such-page")
    assert not rest.resting(runtime)


def test_the_rest_ends_when_a_bloc_is_due(quiet):
    now = time.time()
    rest = idle.Rest()
    rest.after_tick(fake(closes=int(now) + 30))
    assert rest.until == int(now) + 30
    rest.after_tick(fake())
    assert rest.until == pytest.approx(now + settings.worker_rest_seconds, abs=2)


def test_what_counts_as_unfinished(monkeypatch):
    monkeypatch.setattr(settings, "paypal_mode", "simulator")
    store = storage.get_store()
    runtime = Runtime(store, mode="fixture", delay=0)
    runtime.seed()
    now = int(time.time())
    assert now < store.next_close(now) <= now + settings.bloc_open_seconds
    assert not runtime.has_unfinished_work()
    order = {
        "id": "o",
        "payment_id": "p",
        "bloc_id": "b",
        "generation": 1,
        "buyer_id": "u",
        "seller_code": "A",
        "seller_user_id": "simulated",
        "title": "Item",
        "amount": 10,
        "status": "SHIPPED",
        "simulated": True,
        "ship_by": now,
        "created_at": now,
        "updated_at": now,
    }
    with store.engine.begin() as db:
        db.execute(insert(schema.orders).values(**order))
    assert runtime.has_unfinished_work()
    with store.engine.begin() as db:
        db.execute(schema.orders.update().values(status="DELIVERED"))
    assert not runtime.has_unfinished_work()

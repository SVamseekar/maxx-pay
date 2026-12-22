"""Attempts survive a restart of the process, so waiting for one does not reset a limit."""

import pytest
from fastapi import HTTPException

from maxx.auth import ratelimit


def test_attempts_are_restored_with_their_age(monkeypatch):
    clock = {"mono": 1000.0, "wall": 5_000_000.0}
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock["mono"])
    monkeypatch.setattr(ratelimit.time, "time", lambda: clock["wall"])
    for _ in range(3):
        ratelimit.hit("login:a@example.com", 3, 900)
    ratelimit.hit("api:1.2.3.4", 600, 60)
    saved = ratelimit.export()
    assert list(saved) == ["login:a@example.com"]
    ratelimit.reset()
    clock.update(mono=7.0, wall=clock["wall"] + 300)  # a new process, five minutes later
    ratelimit.restore(saved)
    with pytest.raises(HTTPException) as refused:
        ratelimit.hit("login:a@example.com", 3, 900)
    assert int(refused.value.headers["Retry-After"]) == 600
    clock.update(mono=7.0 + 601)
    ratelimit.hit("login:a@example.com", 3, 900)


def test_a_flood_of_new_keys_does_not_push_out_the_ones_near_their_limit(monkeypatch):
    monkeypatch.setattr(ratelimit, "KEYS_PER_KIND", 300)
    for _ in range(5):
        ratelimit.record("login-fail:victim@example.com")
    for n in range(ratelimit.KEYS_PER_KIND + 50):
        ratelimit.record(f"login-fail:{n}@example.com")
        for _ in range(9):  # busier keys of another kind
            ratelimit.record(f"signup:10.0.0.{n}")
    saved = ratelimit.export()
    assert len(saved["login-fail:victim@example.com"]) == 5
    assert len(saved) == 2 * ratelimit.KEYS_PER_KIND

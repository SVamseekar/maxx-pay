"""In-process sliding-window limiter. The API runs as one worker (see docs/deployment.md)."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from threading import Lock

from fastapi import HTTPException

_hits: dict[str, deque[float]] = defaultdict(deque)
_lock = Lock()


def reset() -> None:
    with _lock:
        _hits.clear()


def hit(key: str, limit: int, window_seconds: int) -> None:
    """Record one attempt; raise 429 with Retry-After when the window is already full."""
    now = time.monotonic()
    with _lock:
        window = _hits[key]
        while window and now - window[0] > window_seconds:
            window.popleft()
        if len(window) >= limit:
            retry = max(1, int(window_seconds - (now - window[0])))
            raise HTTPException(
                429,
                "Too many attempts. Wait a moment and try again.",
                headers={"Retry-After": str(retry)},
            )
        window.append(now)
        if len(_hits) > 50000:  # bound memory under key-spraying
            for stale in [k for k, v in _hits.items() if not v][:10000]:
                _hits.pop(stale, None)


def check(key: str, limit: int, window_seconds: int) -> None:
    """Raise 429 if `key` already has `limit` recorded attempts, without recording a new one."""
    now = time.monotonic()
    with _lock:
        window = _hits.get(key)
        if not window:
            return
        while window and now - window[0] > window_seconds:
            window.popleft()
        if len(window) >= limit:
            retry = max(1, int(window_seconds - (now - window[0])))
            raise HTTPException(
                429,
                "Too many attempts. Wait a moment and try again.",
                headers={"Retry-After": str(retry)},
            )


def record(key: str) -> None:
    with _lock:
        _hits[key].append(time.monotonic())


def count(key: str, window_seconds: int) -> int:
    """Attempts recorded for `key` in the window, without recording one."""
    now = time.monotonic()
    with _lock:
        window = _hits.get(key)
        if not window:
            return 0
        while window and now - window[0] > window_seconds:
            window.popleft()
        return len(window)


# A Cloudflare Durable Object is evicted soon after its last visitor, which would hand anyone who
# waits a minute a fresh set of attempts. worker/entry.py stores these before it rests.
LONGEST_WINDOW = 3600
KEYS_PER_KIND = 10_000


def export() -> dict[str, list[float]]:
    """Attempts that can still count against someone, as wall-clock times."""
    now, wall = time.monotonic(), time.time()
    with _lock:
        ages = {key: [now - at for at in window] for key, window in _hits.items()}
    recent = {key: [wall - age for age in old if age < LONGEST_WINDOW] for key, old in ages.items()}
    # "api:" counts requests a minute; it has expired by the time anything rests.
    kept = [(k, v) for k, v in recent.items() if v and not k.startswith("api:")]
    # Someone trying many names can fill the limiter with keys. Each kind of limit ("login-fail:",
    # "signup:") keeps its own share, so one kind cannot push out another, and within a kind, where
    # the limit is the same, the keys closest to it stay.
    kept.sort(key=lambda entry: -len(entry[1]))
    share: dict[str, int] = defaultdict(int)
    chosen = {}
    for key, times in kept:
        kind = key.partition(":")[0]
        share[kind] += 1
        if share[kind] <= KEYS_PER_KIND:
            chosen[key] = times
    return chosen


def restore(attempts: dict[str, list[float]]) -> None:
    now, wall = time.monotonic(), time.time()
    with _lock:
        for key, times in attempts.items():
            old = [now - (wall - at) for at in times if wall - at < LONGEST_WINDOW]
            if old:
                _hits[key] = deque(sorted([*old, *_hits.get(key, ())]))

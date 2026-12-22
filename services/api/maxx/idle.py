"""Whether anyone is using Maxx, so the worker can leave the database alone when nobody is.

A serverless Postgres (Neon) bills for the time it is awake and sleeps after about five quiet
minutes. A worker that asks "anything to do?" every second keeps it awake around the clock. So with
no recent request, no open live stream and no unfinished work, the worker rests. It resumes on the
next request, when the next Bloc is due to close, or after `worker_rest_seconds` at the latest.
"""

import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from maxx.config import settings

# Unfinished work keeps the worker going after the last visitor, but not for ever: something stuck
# (a payment freeze, say) must not keep the database awake.
WORK_GRACE_SECONDS = 1800

_last_request = time.monotonic()


def touch() -> None:
    """A real request arrived. Health checks do not count: hosts send them all day."""
    global _last_request
    _last_request = time.monotonic()


def started_by_a_timer() -> None:
    """The process began without a visitor, so it may rest as soon as its work is done."""
    global _last_request
    _last_request = time.monotonic() - settings.worker_idle_seconds


def quiet_for() -> float:
    from maxx.hardening import streams

    return 0.0 if streams.by_bloc else time.monotonic() - _last_request


class Rest:
    """Decides, once a second and without touching the database, whether the worker may skip."""

    def __init__(self):
        self.until = 0.0

    def resting(self, runtime) -> bool:
        quiet = quiet_for()
        if runtime.tasks or quiet < settings.worker_idle_seconds:
            self.until = 0.0
            return False
        return time.time() < self.until

    def after_tick(self, runtime) -> None:
        """Called after each pass: with nothing left to do, rest until there may be."""
        quiet = quiet_for()
        if runtime.tasks or quiet < settings.worker_idle_seconds:
            return
        if quiet < WORK_GRACE_SECONDS and runtime.has_unfinished_work():
            return
        now = time.time()
        limit = now + settings.worker_rest_seconds
        closes = runtime.store.next_close(int(now))
        self.until = min(limit, closes) if closes else limit


async def work(runtime, rest: Rest) -> float:
    """One pass of the background worker. Returns the seconds to wait before the next one."""
    if rest.resting(runtime):
        return 1
    try:
        await runtime.tick()
        rest.after_tick(runtime)
    except SQLAlchemyError:
        # Never log connection exceptions, which may include credentials.
        logging.getLogger(__name__).warning("Job dispatcher database unavailable; retrying.")
        return 5
    return 1

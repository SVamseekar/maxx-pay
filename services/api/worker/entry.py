"""Maxx's API on Cloudflare: one Durable Object that serves requests, runs the background work and
holds the database. See docs/deployment.md, "Everything on Cloudflare".

The object is reached only through the web Worker's binding; nothing here has a public address.
"""

import asyncio
import json
import logging
import os
import time
from pathlib import Path

import anyio.to_thread

# Imported before the first request, so they are part of the snapshot taken at deploy time and a
# cold start does not load them again. Maxx itself cannot be: `cryptography` asks for random bytes
# when it loads, which Workers allow only inside a request, and its settings are not known yet.
import fastapi  # noqa: F401
import httpx2  # noqa: F401
import js
import PIL.Image  # noqa: F401
import pydantic_settings  # noqa: F401
import sqlalchemy.dialects.postgresql  # noqa: F401
import sqlalchemy.dialects.sqlite  # noqa: F401
from pyodide.ffi import jsnull, to_js
from workers import DurableObject, Response, WorkerEntrypoint, asgi, import_from_javascript

NAME = "maxx"  # the one object; the web Worker asks for the same name
BUSY_SECONDS, QUIET_SECONDS = 1, 3
STATE = "CREATE TABLE IF NOT EXISTS worker_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

log = logging.getLogger("maxx.worker")


# --- what Python on Workers does not have ---------------------------------------------------------


async def _inline(func, *args, **_options):
    return func(*args)


async def _to_thread(func, /, *args, **kwargs):
    return func(*args, **kwargs)


# There are no threads. Database calls take well under a millisecond here, so they run in place.
anyio.to_thread.run_sync = _inline
asyncio.to_thread = _to_thread


def _scrypt(password: bytes, salt: bytes, n: int, r: int, p: int, length: int) -> bytes:
    """node:crypto's scrypt: the same result as hashlib's, without 32 MB of Python's memory."""
    options = js.Object.new()
    options.N, options.r, options.p, options.maxmem = n, r, p, 64 * 1024 * 1024
    digest = import_from_javascript("node:crypto").scryptSync.bind(
        None, to_js(password), to_js(salt), length, options
    )
    # Python cannot take a Node Buffer, so the digest is made inside an array and read back as the
    # plain Uint8Array built from it.
    made = getattr(js.Array, "from")(js.Array.of(0), digest)
    return js.Reflect.construct(js.Uint8Array, made).to_bytes()


class _Socket:
    """maxx.auth.smtp.Wire over a Workers TCP socket."""

    TIMEOUT = 20

    def __init__(self, socket):
        self._hold(socket)

    def _hold(self, socket) -> None:
        self.socket = socket
        self.reader, self.writer = socket.readable.getReader(), socket.writable.getWriter()

    async def read(self) -> bytes:
        chunk = await asyncio.wait_for(self.reader.read(), self.TIMEOUT)
        return b"" if chunk.done else chunk.value.to_bytes()

    async def write(self, data: bytes) -> None:
        await asyncio.wait_for(self.writer.write(to_js(data)), self.TIMEOUT)

    async def start_tls(self) -> None:
        self.reader.releaseLock()
        self.writer.releaseLock()
        self._hold(self.socket.startTls())

    async def close(self) -> None:
        try:
            await asyncio.wait_for(self.socket.close(), self.TIMEOUT)
        except Exception:  # noqa: BLE001 - the message is already accepted or already refused
            log.debug("Closing the mail connection failed.")


async def _connect(host: str, port: int) -> _Socket:
    options = js.Object.new()
    options.secureTransport = "starttls"
    return _Socket(import_from_javascript("cloudflare:sockets").connect(f"{host}:{port}", options))


# --- the object -----------------------------------------------------------------------------------


def _runner(sql):
    def value(item):
        if item is None:
            return jsnull
        if isinstance(item, bool):
            return int(item)
        return to_js(bytes(item)) if isinstance(item, bytes | bytearray | memoryview) else item

    def plain(item):
        if item is None or item is jsnull:
            return None
        return item.to_bytes() if hasattr(item, "to_bytes") and not isinstance(item, int) else item

    def run(statement, params):
        cursor = sql.exec(statement, *map(value, params))
        rows = [tuple(map(plain, row)) for row in cursor.raw().toArray()]
        return list(cursor.columnNames) or None, rows

    return run


class Maxx:
    """The application, loaded once per process inside its first request."""

    def __init__(self, storage):
        settings = import_from_javascript("cloudflare:workers").env
        for name in js.Object.keys(settings):
            if isinstance(value := getattr(settings, name), str):
                os.environ[name] = value
        if "ENVIRONMENT" not in os.environ:  # never fall back to development defaults
            raise RuntimeError("The Worker's settings are missing.")
        os.environ["DATABASE_URL"] = "durable://"
        os.environ["MAXX_ROOT"] = str(Path(__file__).parent)
        from maxx import durable_sqlite

        self.run = _runner(storage.sql)
        durable_sqlite.use(self.run)
        from maxx.auth import mail, ratelimit, security, smtp

        security.scrypt = _scrypt
        mail.send_smtp = smtp.sender(_connect)
        from maxx import idle, main
        from maxx.negotiate.routes import get_runtime

        self.app, self.idle, self.limits = main.app, idle, ratelimit
        self.runtime, self.rest = get_runtime(), idle.Rest()
        self.run(STATE, ())
        for (stored,) in self.run("SELECT value FROM worker_state WHERE key = 'attempts'", ())[1]:
            ratelimit.restore(json.loads(stored))

    async def serve(self, scope, receive, send):
        # Cloudflare's adapter starts and stops an app around every request. Maxx's shutdown stops
        # running negotiations, so it is not told; alarms do what its startup would.
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)

    def save_attempts(self) -> None:
        stored = json.dumps(self.limits.export())
        self.run(
            "INSERT OR REPLACE INTO worker_state (key, value) VALUES ('attempts', ?)", [stored]
        )


class Api(DurableObject):
    def __init__(self, ctx, env):
        super().__init__(ctx, env)
        self.maxx = None
        self.due = 0.0  # when the next alarm is set for

    def load(self) -> Maxx:
        if self.maxx is None:
            self.maxx = Maxx(self.ctx.storage)
        return self.maxx

    async def wake_in(self, seconds: float) -> None:
        self.due = time.time() + seconds
        await self.ctx.storage.setAlarm(int(self.due * 1000))

    async def fetch(self, request):
        maxx = self.load()
        if not self.due or self.due > time.time() + QUIET_SECONDS:
            await self.wake_in(0.2)
        return await asgi.fetch(maxx.serve, request, self.env)

    async def alarm(self, _info=None):
        """One pass of the background worker. Each pass is an event of its own, so it has its own
        allowance of outgoing requests; with nothing to do the object sleeps and costs nothing."""
        self.due = 0.0
        alone = self.maxx is None
        maxx = self.load()
        if alone:
            maxx.idle.started_by_a_timer()
        wait = await maxx.idle.work(maxx.runtime, maxx.rest)
        if maxx.rest.until:
            maxx.save_attempts()
            await self.wake_in(max(1.0, maxx.rest.until - time.time()))
        elif not self.due:
            await self.wake_in(BUSY_SECONDS if maxx.runtime.tasks else max(wait, QUIET_SECONDS))


class Default(WorkerEntrypoint):
    async def fetch(self, _request):
        return Response("Not found", status=404)

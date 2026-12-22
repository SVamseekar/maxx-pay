"""Move Maxx's data from Postgres into the Cloudflare Durable Object, and prove nothing changed.

    SOURCE_DATABASE_URL=... TARGET_URL=https://... IMPORT_TOKEN=... uv run python -m maxx.transfer

The source is only read, in one snapshot. The object answers only while its Worker has an
IMPORT_TOKEN secret, and starts only if no account lives there yet. Afterwards both sides count and
hash every table. See docs/deployment.md, "Moving the data".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
from decimal import Decimal

from sqlalchemy import LargeBinary, Numeric, Table, create_engine, func, insert, inspect, select

from maxx import schema

CHUNK_BYTES = 400_000
# Public data the worker downloads again by itself.
SKIPPED = {"sanctions_lists"}


def tables() -> list[Table]:
    return [t for t in schema.metadata.sorted_tables if t.name not in SKIPPED]


def _pack(column, value):
    """A value as JSON, the same whichever database it was read from."""
    if value is None:
        return None
    if isinstance(column.type, Numeric):
        return f"{Decimal(value):.{column.type.scale}f}"
    if isinstance(column.type, LargeBinary):
        return base64.b64encode(bytes(value)).decode()
    return value


def _unpack(column, value):
    if value is not None and isinstance(column.type, Numeric):
        return Decimal(value)
    if value is not None and isinstance(column.type, LargeBinary):
        return base64.b64decode(value)
    return value


def _hash(row: list) -> int:
    # JavaScript numbers round the largest integers (nanosecond times), so both sides do.
    exact = [
        float(v) if isinstance(v, int) and not isinstance(v, bool) and abs(v) > 2**53 else v
        for v in row
    ]
    digest = hashlib.sha256(json.dumps(exact, ensure_ascii=False).encode()).digest()
    return int.from_bytes(digest[:8])


def _rows(db, table: Table, columns: list):
    key = list(table.primary_key.columns)
    result = db.execution_options(yield_per=1000).execute(select(*columns).order_by(*key))
    for row in result:
        yield [_pack(c, v) for c, v in zip(columns, row, strict=True)]


class Fingerprint:
    """How many rows, and a sum of their hashes that does not depend on their order."""

    def __init__(self):
        self.count = self.total = 0

    def add(self, row: list) -> None:
        self.count, self.total = self.count + 1, (self.total + _hash(row)) % 2**64

    def value(self) -> list:
        return [self.count, f"{self.total:016x}"]


def receive(engine, token: str, sent_token: str, message: dict) -> dict:
    """The object's side: one message, one answer."""
    if len(token) < 32 or not hmac.compare_digest(token.encode(), sent_token.encode()):
        raise PermissionError
    by_name = {t.name: t for t in tables()}
    if message["step"] == "begin":
        with engine.begin() as db:
            if db.execute(select(func.count()).select_from(schema.users)).scalar():
                raise ValueError("Accounts already live here; nothing was changed.")
            for table in reversed(tables()):  # the demo groups every new database starts with
                db.execute(table.delete())
        return {"ok": True}
    table = by_name[message["table"]]
    columns = [table.c[name] for name in message["columns"]]
    if message["step"] == "rows":
        values = [
            {c.name: _unpack(c, v) for c, v in zip(columns, row, strict=True)}
            for row in message["rows"]
        ]
        with engine.begin() as db:
            db.execute(insert(table), values)
        return {"ok": True}
    with engine.connect() as db:
        held = Fingerprint()
        for row in _rows(db, table, columns):
            held.add(row)
        return {"fingerprint": held.value()}


def send(source, post) -> dict[str, int]:
    """Read everything from `source` and hand it over with `post(message) -> answer`."""
    moved = {}
    with source.connect() as db:
        if source.dialect.name == "postgresql":
            db = db.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
        look = inspect(db)
        # Asked for all at once: a hosted database is a quarter of a second away.
        stored = {
            name: {column["name"] for column in found}
            for (_, name), found in look.get_multi_columns().items()
        }
        post({"step": "begin"})
        for table in tables():
            if table.name not in stored:
                continue
            columns = [c for c in table.columns if c.name in stored[table.name]]
            head = {"table": table.name, "columns": [c.name for c in columns]}
            batch, size, sent = [], 0, Fingerprint()
            for row in _rows(db, table, columns):
                sent.add(row)
                length = len(json.dumps(row))
                if batch and size + length > CHUNK_BYTES:
                    post({"step": "rows", **head, "rows": batch})
                    batch, size = [], 0
                batch.append(row)
                size += length
            if batch:
                post({"step": "rows", **head, "rows": batch})
            found = post({"step": "check", **head})["fingerprint"]
            if found != sent.value():
                raise ValueError(f"{table.name}: sent {sent.value()}, the object holds {found}.")
            moved[table.name] = sent.count
    return moved


def main() -> int:
    import httpx2 as httpx

    missing = [
        n for n in ("SOURCE_DATABASE_URL", "TARGET_URL", "IMPORT_TOKEN") if n not in os.environ
    ]
    if missing:
        print("Set " + ", ".join(missing) + ".", file=sys.stderr)
        return 2
    with httpx.Client(timeout=60, headers={"x-import-token": os.environ["IMPORT_TOKEN"]}) as http:

        def post(message: dict) -> dict:
            answer = http.post(os.environ["TARGET_URL"].rstrip("/") + "/import", json=message)
            if answer.status_code != 200:
                raise ValueError(f"The object answered {answer.status_code}: {answer.text[:200]}")
            return answer.json()

        try:
            moved = send(create_engine(os.environ["SOURCE_DATABASE_URL"]), post)
        except ValueError as exc:
            print(f"Stopped: {exc}", file=sys.stderr)
            return 1
    for name, count in moved.items():
        print(f"{count:>8}  {name}")
    print(f"Moved and matched {sum(moved.values())} rows in {len(moved)} tables.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

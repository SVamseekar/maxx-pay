"""Moving the data into the Durable Object: exact, guarded, never over accounts."""

import json
import sqlite3
import time

import pytest
from durable import sqlite_runner
from sqlalchemy import create_engine, func, select

from maxx import schema, transfer
from maxx.durable_sqlite import durable_engine

TOKEN = "t" * 40


@pytest.fixture
def sides(tmp_path):
    source = create_engine(f"sqlite:///{tmp_path}/source.db")
    schema.metadata.create_all(source)
    now = int(time.time())
    with source.begin() as db:
        for n in range(3):
            db.execute(
                schema.users.insert().values(
                    id=f"u{n}",
                    email=f"é{n}@example.com",
                    display_name="Ü 'quoted' ?",
                    created_at=now,
                    updated_at=now,
                )
            )
        db.execute(
            schema.payments.insert().values(
                id="p", kind="hold", order_id="O", max_amount="199.10", status="HELD",
                created_at=now, updated_at=now,
            )
        )  # fmt: skip
        db.execute(schema.calls.insert().values(id="c", created_at=time.time_ns(), metadata="{}"))
        db.execute(
            schema.events.insert(),
            [
                {"bloc_id": "b", "generation": now * 10**6, "event_id": n, "document": "x" * 5000}
                for n in range(200)
            ],
        )
    target = durable_engine(sqlite_runner(sqlite3.connect(":memory:", isolation_level=None)))
    schema.metadata.create_all(target)
    return source, target


def carrier(target, token=TOKEN, spoil=None):
    def post(message):
        message = json.loads(json.dumps(message))
        if spoil:
            spoil(message)
        return json.loads(json.dumps(transfer.receive(target, TOKEN, token, message)))

    return post


def test_every_row_arrives_unchanged(sides):
    source, target = sides
    moved = transfer.send(source, carrier(target))
    assert {k: v for k, v in moved.items() if v} == {
        "users": 3, "payments": 1, "model_calls": 1, "negotiation_events": 200,
    }  # fmt: skip
    with target.connect() as db:
        row = db.execute(select(schema.payments)).one()
        assert str(row.max_amount) == "199.10" and row.captured_amount is None


def test_a_changed_value_is_noticed(sides):
    def spoil(message):
        if message.get("table") == "payments" and message["step"] == "rows":
            message["rows"][0][message["columns"].index("max_amount")] = "199.11"

    with pytest.raises(ValueError, match="payments"):
        transfer.send(sides[0], carrier(sides[1], spoil=spoil))


def test_it_never_replaces_existing_accounts(sides):
    source, target = sides
    transfer.send(source, carrier(target))
    with pytest.raises(ValueError, match="already"):
        transfer.send(source, carrier(target))
    with target.connect() as db:
        assert db.execute(select(func.count()).select_from(schema.users)).scalar() == 3


@pytest.mark.parametrize("expected, sent", [(TOKEN, "wrong"), ("", ""), ("short", "short")])
def test_the_token_is_required(sides, expected, sent):
    with pytest.raises(PermissionError):
        transfer.receive(sides[1], expected, sent, {"step": "begin"})

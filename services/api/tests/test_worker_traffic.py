"""The worker's recurring queries fetch only what needs work, and miss nothing that does."""

import asyncio
import itertools
import time
import uuid

from sqlalchemy import insert, update

from maxx import schema, storage
from maxx.config import settings
from maxx.fulfilment import service as fulfilment
from maxx.fulfilment import store as orders
from maxx.money import service as money
from maxx.negotiate.routes import Runtime

POLL = 60


def _order(now, **changes):
    return {
        "id": str(uuid.uuid4()),
        "payment_id": str(uuid.uuid4()),
        "bloc_id": "b",
        "generation": 1,
        "buyer_id": "buyer",
        "seller_code": "A",
        "seller_user_id": "simulated",
        "title": "Item",
        "amount": 10,
        "status": "DELIVERED",
        "ship_by": now,
        "created_at": now,
        "updated_at": now,
        **changes,
    }


def _payout(order_id, **changes):
    return {
        "id": str(uuid.uuid4()),
        "bloc_id": "b",
        "seller_id": "A",
        "gross_amount": 10,
        "fee_amount": 1,
        "net_amount": 9,
        "sender_batch_id": str(uuid.uuid4()),
        "order_id": order_id,
        "created_at": 0,
        **changes,
    }


def _needs_work(order, payout, now):
    """The rule the sweep applied in Python when it still read every order."""
    tracking = (
        order["tracker_id"]
        and order["tracking_status"] != "delivered"
        and (order["tracking_checked_at"] or 0) < now - POLL
    )
    waiting = (
        payout
        and payout["failure_reason"] in fulfilment.RETRY_LATER
        and not payout["paypal_batch_id"]
        and not fulfilment._retry_due(payout)
    )
    pay = (
        payout is None
        or (payout["status"] == "PENDING" and not waiting)
        or fulfilment._retry_due(payout)
    )
    return order["status"] == "SHIPPED" or bool(tracking) or pay


def test_the_sweep_query_matches_the_rule_for_every_state():
    now = int(time.time())
    expected, seen = set(), 0
    trackers = [(None, "", None), ("SIM-1", "in_transit", now), ("SIM-1", "in_transit", None)]
    trackers += [("SIM-1", "in_transit", now - 500), ("SIM-1", "delivered", None)]
    payouts = [None] + [
        {"status": s, "failure_reason": r, "paypal_batch_id": b, "updated_at": u}
        for s, r, b, u in itertools.product(
            ["PENDING", "SENT", "FAILED", "OFFSET"],
            ["", "INSUFFICIENT_FUNDS", "RECEIVER_UNREGISTERED"],
            [None, "B1"],
            [now, now - fulfilment.RETRY_AFTER_SECONDS - 5],
        )
    ]
    with storage.get_store().engine.begin() as db:
        schema.metadata.create_all(db)
        for status, tracker, payout in itertools.product(
            ["SHIPPED", "DELIVERED"], trackers, payouts
        ):
            fields = dict(
                zip(("tracker_id", "tracking_status", "tracking_checked_at"), tracker, strict=True)
            )
            order = _order(now, status=status, **fields)
            db.execute(insert(schema.orders).values(**order))
            if payout:
                db.execute(insert(schema.payouts).values(**_payout(order["id"], **payout)))
            seen += 1
            if _needs_work(order, payout, now):
                expected.add(order["id"])
        for status in ("AWAITING_SHIPMENT", "CANCELLED", "REFUNDED"):
            db.execute(insert(schema.orders).values(**_order(now, status=status)))
    found = orders.orders_to_advance(
        now, POLL, fulfilment.RETRY_LATER, fulfilment.RETRY_AFTER_SECONDS
    )
    assert {o["id"] for o in found} == expected
    assert 0 < len(expected) < seen


def test_only_old_addresses_of_finished_orders_are_listed():
    now = int(time.time())
    old = {"address_blob": "sealed", "updated_at": 10}
    rows = {
        "closed": _order(now, **old, status="CANCELLED", closed_at=10),
        "delivered": _order(now, **old, delivered_at=10, closed_at=0),
        "updated": _order(now, **old, status="REFUNDED"),
        "recent": _order(now, **old, closed_at=now),
        "open": _order(now, **old, status="SHIPPED"),
        "purged": _order(now, updated_at=10),
    }
    with storage.get_store().engine.begin() as db:
        schema.metadata.create_all(db)
        for row in rows.values():
            db.execute(insert(schema.orders).values(**row))
    names = {row["id"]: name for name, row in rows.items()}
    assert {names[i] for i in orders.expired_addresses(100)} == {"closed", "delivered", "updated"}


def test_the_worker_does_not_load_a_bloc_while_it_settles(monkeypatch):
    monkeypatch.setattr(settings, "paypal_mode", "simulator")
    store = storage.get_store()
    runtime = Runtime(store, mode="fixture", delay=0)
    runtime.seed()
    bloc = store.get("demo-success")
    bloc.status = "SETTLED"
    store.save(bloc)
    now = int(time.time())
    with store.engine.begin() as db:
        db.execute(
            insert(schema.payments).values(
                id="p",
                kind="hold",
                bloc_id=bloc.id,
                generation=bloc.generation,
                order_id="o",
                max_amount=10,
                status="AUTHORIZED",
                created_at=now,
                updated_at=now,
            )
        )
    assert money.pending_bloc_ids(store) == [bloc.id]
    assert money._claim(bloc.id, bloc.generation)
    loads, settled = [], []
    real = store.get
    monkeypatch.setattr(store, "get", lambda id: loads.append(id) or real(id))

    async def settle(id):
        settled.append(id)

    monkeypatch.setattr(runtime, "settle", settle)
    runtime.housekeeping_at = time.time() + 999

    async def passes():
        for _ in range(3):
            await runtime.resume_settlements()
            await asyncio.sleep(0)

    asyncio.run(passes())
    assert loads == [] and settled == []
    with store.engine.begin() as db:  # the worker stopped: its claim goes stale and is resumed
        db.execute(update(schema.settlements).values(started_at=now - 400))
    asyncio.run(passes())
    assert settled == [bloc.id]  # once, not on every pass

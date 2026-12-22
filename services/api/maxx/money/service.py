"""Holds, settlement and payouts.

Money moves only from a cleared Bloc, and never above a member's maximum.

Order of events for a Bloc:
  join   -> order (intent AUTHORIZE) -> buyer approves -> authorize -> member added, hold in ledger
  leave  -> hold voided
  clear  -> winners captured at their final price (final_capture releases the rest), everyone else
            voided, then sellers paid out net of the platform fee
  fail   -> every hold voided
Every PayPal write has a deterministic request id and every step is recorded first, so a crash
anywhere resumes without capturing twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from maxx import audit, schema, storage
from maxx.config import settings
from maxx.money import ledger
from maxx.money.paypal import CENTS, PayPalError, get_paypal
from maxx.negotiate.blocs import add_member, leave_member
from maxx.negotiate.contracts import Bloc
from maxx.negotiate.store import Conflict

log = logging.getLogger(__name__)


def enabled() -> bool:
    return settings.paypal_mode in {"simulator", "sandbox"}


def fee_for(gross: Decimal) -> Decimal:
    return (gross * Decimal(settings.platform_fee_percent) / 100).quantize(CENTS)


def _fail(reason: str) -> ValueError:
    return ValueError(reason)


def _check_limits(user_id: str, amount: Decimal) -> None:
    """Cap how much a single account can have on hold at once (fraud and runaway-spend guard)."""
    open_holds = [
        p
        for p in ledger.for_user(user_id)
        if p["kind"] == "hold" and p["status"] in {"CREATED", "APPROVED", "AUTHORIZED"}
    ]
    if len(open_holds) >= settings.hold_open_max_per_user:
        raise _fail("You have many open holds. Wait for some Blocs to finish first.")
    total = sum((Decimal(p["max_amount"]) for p in open_holds), Decimal(0)) + amount
    if total > Decimal(settings.hold_outstanding_max_per_user):
        raise _fail(
            f"Your open holds would exceed ${settings.hold_outstanding_max_per_user} in total."
        )


async def start_hold(bloc: Bloc, user_id: str, max_price: Decimal, test_case: str = "") -> dict:
    """Create the PayPal order for a join. The buyer then approves it on PayPal."""
    pp = get_paypal()
    if pp is None:
        raise _fail("Payments are turned off.")
    if audit.payments_frozen():
        raise _fail("New holds are paused for maintenance. Nothing was charged. Try again later.")
    if max_price > Decimal(settings.hold_max_amount):
        raise _fail(f"A single hold is limited to ${settings.hold_max_amount}.")
    if bloc.origin == "demo_tour" and not user_id.startswith("demo-buyer-"):
        raise _fail("This Bloc belongs to a seller tour demo and is not open to buyers.")
    _check_limits(user_id, max_price)
    from maxx.sellers import store as seller_store

    own = seller_store.by_user(user_id)
    if own and any(
        o["product_key"] == bloc.product_key for o in seller_store.offers_for(own["id"])
    ):
        raise _fail("Sellers cannot buy a product they have an offer on.")
    # Validate with the same rules as joining, on a throwaway copy, before touching PayPal.
    add_member(bloc.model_copy(deep=True), user_id, str(max_price))
    if any(m.user_id == user_id and m.status == "HELD" for m in bloc.members):
        raise _fail("You already joined this Bloc. Leave it to change your maximum.")
    stale = ledger.active_hold(bloc.id, bloc.generation, user_id)
    if stale and stale["status"] in {"CREATED", "APPROVED"}:
        if Decimal(stale["max_amount"]) == max_price and stale["meta"] == test_case:
            return stale
        ledger.update_payment(stale["id"], status="FAILED", error="replaced")
    elif stale:
        raise _fail("You already have a hold on this Bloc.")
    order = await pp.create_order(
        max_price,
        reference=f"{bloc.id}",
        request_id=f"order-{uuid.uuid4()}",
        description=f"Hold for {bloc.title}"[:127],
        mock=test_case or None,
    )
    return ledger.new_payment(
        "hold",
        order["id"],
        max_price,
        pp.simulated,
        user_id=user_id,
        bloc_id=bloc.id,
        generation=bloc.generation,
        meta=test_case,
    )


async def authorize_hold(store, user_id: str, order_id: str) -> tuple[Bloc, dict]:
    pp = get_paypal()
    if pp is None:
        raise _fail("Payments are turned off.")
    payment = ledger.by_order(order_id)
    if not payment or payment["user_id"] != user_id or payment["kind"] != "hold":
        raise LookupError("Order not found.")
    if payment["status"] == "AUTHORIZED":
        return store.get(payment["bloc_id"]), payment
    if payment["status"] not in {"CREATED", "APPROVED"}:
        raise _fail("This order can no longer be used.")
    bloc = store.get(payment["bloc_id"])
    if bloc.generation != payment["generation"] or bloc.status != "OPEN":
        ledger.update_payment(payment["id"], status="FAILED", error="bloc_closed")
        raise _fail("This Bloc is no longer open for joining.")
    order = await pp.get_order(order_id)
    if order["status"] != "APPROVED":
        raise _fail("Approve the hold in PayPal first.")
    try:
        auth = await pp.authorize_order(order_id, request_id=f"auth-{payment['id']}")
    except PayPalError as exc:
        ledger.update_payment(payment["id"], status="FAILED", error=exc.name[:60] or "declined")
        raise _fail("PayPal could not place the hold. Try another payment method.") from exc
    return await _seat(store, pp, bloc, payment, user_id, auth["authorization_id"])


async def _seat(store, pp, bloc: Bloc, payment: dict, user_id: str, authorization_id: str):
    """Record an authorized hold and give its buyer a seat, or release the hold."""
    ledger.update_payment(payment["id"], status="AUTHORIZED", authorization_id=authorization_id)
    for _ in range(5):
        try:
            add_member(bloc, user_id, str(payment["max_amount"]))
            store.save(bloc)
            break
        except Conflict:
            bloc = store.get(payment["bloc_id"])
        except ValueError as exc:
            await _void(pp, payment["id"], authorization_id, "join_failed")
            raise _fail(str(exc)) from exc
    else:
        await _void(pp, payment["id"], authorization_id, "join_conflict")
        raise _fail("The Bloc changed while you joined. Your hold was released; try again.")
    member = next(m for m in bloc.members if m.user_id == user_id and m.status == "HELD")
    ledger.update_payment(payment["id"], member_id=member.id)
    # Two racing hold requests (a double click) can each create an order. Only one can be the
    # join; the other was never approved and holds no money, so retire it.
    for other in ledger.for_bloc(bloc.id, payment["generation"]):
        if (
            other["id"] != payment["id"]
            and other["kind"] == "hold"
            and other["user_id"] == user_id
            and other["status"] in {"CREATED", "APPROVED"}
        ):
            ledger.update_payment(other["id"], status="FAILED", error="replaced")
    audit.record(f"user:{user_id[:8]}", "hold.placed", payment["id"], f"{payment['max_amount']}")
    return bloc, ledger.get(payment["id"])


async def card_hold(store, bloc_id: str, user_id: str, max_price: Decimal) -> tuple[Bloc, dict]:
    """A scripted sandbox buyer's hold, paid with PayPal's test card in one call (no popup).
    Used only by the card-buyer tool to fill a shared demo Bloc with real sandbox holds."""
    pp = get_paypal()
    if pp is None or settings.paypal_mode not in {"sandbox", "simulator"}:
        raise _fail("Card holds are only for the PayPal sandbox.")
    if audit.payments_frozen():
        raise _fail("New holds are paused for maintenance.")
    bloc = store.get(bloc_id)
    if bloc.status != "OPEN":
        raise _fail("This Bloc is no longer open for joining.")
    if max_price > Decimal(settings.hold_max_amount):
        raise _fail(f"A single hold is limited to ${settings.hold_max_amount}.")
    add_member(bloc.model_copy(deep=True), user_id, str(max_price))
    auth = await pp.authorize_card(
        max_price,
        reference=bloc.id,
        request_id=f"card-{uuid.uuid4()}",
        description=f"Hold for {bloc.title}",
    )
    payment = ledger.new_payment(
        "hold",
        auth["order_id"],
        max_price,
        pp.simulated,
        user_id=user_id,
        bloc_id=bloc.id,
        generation=bloc.generation,
        meta="",
    )
    return await _seat(store, pp, bloc, payment, user_id, auth["authorization_id"])


async def _void(pp, payment_id: str, authorization_id: str, reason: str) -> bool:
    try:
        await pp.void_authorization(authorization_id, request_id=f"void-{payment_id}")
    except PayPalError:
        ledger.update_payment(payment_id, status="VOID_PENDING", error=reason)
        return False
    ledger.update_payment(payment_id, status="VOIDED", error=reason)
    return True


async def leave(store, bloc: Bloc, user_id: str) -> None:
    """Leave a Bloc and release the hold. The member is marked LEFT first, so a PayPal outage can
    only delay the release, never leave a buyer committed."""
    held = next((m for m in bloc.members if m.user_id == user_id and m.status == "HELD"), None)
    leave_member(bloc, user_id)
    store.save(bloc)
    pp = get_paypal()
    if pp is None or held is None:
        return
    for payment in ledger.for_bloc(bloc.id, bloc.generation):
        if payment["member_id"] == held.id and payment["status"] == "AUTHORIZED":
            await _void(pp, payment["id"], payment["authorization_id"], "left")


async def cancel_unfinished(user_id: str, order_id: str) -> str:
    """Drop a hold the person never finished approving. Returns the payment's status afterwards,
    so a hold that was already approved, charged or released is reported as it really is."""
    payment = ledger.by_order(order_id)
    if not payment or payment["user_id"] != user_id:
        raise LookupError("Hold not found.")
    if payment["status"] in {"CREATED", "APPROVED"}:
        ledger.update_payment(payment["id"], status="FAILED", error="cancelled")
        return "CANCELLED"
    return payment["status"]


# ---- settlement -------------------------------------------------------------------------------


def _claim(bloc_id: str, generation: int) -> bool:
    """Take the settlement for this Bloc, unless it is done or another worker is on it."""
    table = schema.settlements
    stamp = int(time.time())
    engine = storage.get_store().engine
    try:
        with engine.begin() as db:
            db.execute(
                table.insert().values(
                    bloc_id=bloc_id, generation=generation, status="RUNNING", started_at=stamp
                )
            )
        return True
    except IntegrityError:
        pass
    with engine.begin() as db:
        row = db.execute(
            select(table.c.status, table.c.started_at).where(
                table.c.bloc_id == bloc_id, table.c.generation == generation
            )
        ).first()
        fresh = row.status == "RUNNING" and stamp - row.started_at < CLAIM_STALE_SECONDS
        if row.status == "DONE" or fresh:
            return False
        taken = db.execute(
            update(table)
            .where(
                table.c.bloc_id == bloc_id,
                table.c.generation == generation,
                table.c.status == row.status,
                table.c.started_at == row.started_at,
            )
            .values(status="RUNNING", started_at=stamp)
        )
        return taken.rowcount == 1


def _heartbeat(bloc_id: str, generation: int) -> None:
    """Keep a long settlement's claim fresh, so no other worker takes it over mid-way."""
    with storage.get_store().engine.begin() as db:
        db.execute(
            update(schema.settlements)
            .where(
                schema.settlements.c.bloc_id == bloc_id,
                schema.settlements.c.generation == generation,
                schema.settlements.c.status == "RUNNING",
            )
            .values(started_at=int(time.time()))
        )


def _finish(bloc_id: str, generation: int, status: str, summary: dict) -> None:
    with storage.get_store().engine.begin() as db:
        db.execute(
            update(schema.settlements)
            .where(
                schema.settlements.c.bloc_id == bloc_id,
                schema.settlements.c.generation == generation,
            )
            .values(status=status, finished_at=int(time.time()), summary=json.dumps(summary))
        )


def settlement_status(bloc_id: str, generation: int) -> str | None:
    with storage.get_store().engine.connect() as db:
        return db.execute(
            select(schema.settlements.c.status).where(
                schema.settlements.c.bloc_id == bloc_id,
                schema.settlements.c.generation == generation,
            )
        ).scalar()


CLAIM_STALE_SECONDS = 300


def _running_is_stale(bloc_id: str, generation: int) -> bool:
    """A RUNNING settlement whose worker stopped (a restart) and no longer keeps its claim fresh."""
    with storage.get_store().engine.connect() as db:
        started = db.execute(
            select(schema.settlements.c.started_at).where(
                schema.settlements.c.bloc_id == bloc_id,
                schema.settlements.c.generation == generation,
                schema.settlements.c.status == "RUNNING",
            )
        ).scalar()
    return started is not None and time.time() - started >= CLAIM_STALE_SECONDS


def pending_bloc_ids(store) -> list[str]:
    """Finished Blocs that owe PayPal work now, found without loading any Bloc document."""
    with storage.get_store().engine.connect() as db:
        holds = db.execute(
            select(schema.payments.c.bloc_id, schema.payments.c.generation)
            .where(
                schema.payments.c.kind == "hold",
                schema.payments.c.status.in_(["AUTHORIZED", "VOID_PENDING"]),
            )
            .distinct()
        ).all()
        partial = db.execute(
            select(schema.settlements.c.bloc_id, schema.settlements.c.generation).where(
                schema.settlements.c.status == "PARTIAL"
            )
        ).all()
    found = []
    for bloc_id, generation in {*map(tuple, holds), *map(tuple, partial)}:
        meta = store.meta(bloc_id)
        if (
            meta
            and meta["generation"] == generation
            and _settlement_due(bloc_id, generation, meta["status"])
        ):
            found.append(bloc_id)
    return found


def needs_settlement(bloc: Bloc) -> bool:
    return _settlement_due(bloc.id, bloc.generation, bloc.status)


def _settlement_due(bloc_id: str, generation: int, bloc_status: str) -> bool:
    """Asked every second, for up to an hour while a large group settles: small queries only."""
    if not enabled() or bloc_status not in {"SETTLED", "FAILED"}:
        return False
    status = settlement_status(bloc_id, generation)
    if status == "DONE":
        return False
    if status == "RUNNING" and not _running_is_stale(bloc_id, generation):
        return False
    if status == "PARTIAL":
        return True
    p = schema.payments.c
    with storage.get_store().engine.connect() as db:
        waiting = db.execute(
            select(p.id)
            .where(
                p.bloc_id == bloc_id,
                p.generation == generation,
                p.status.in_(["AUTHORIZED", "VOID_PENDING"]),
            )
            .limit(1)
        ).first()
    return waiting is not None


async def settle_bloc(store, bloc_id: str) -> dict:
    """Capture winners, release everyone else, pay sellers. Safe to run again after a crash."""
    pp = get_paypal()
    bloc = store.get(bloc_id)
    if pp is None or bloc.status not in {"SETTLED", "FAILED"}:
        return {}
    if not _claim(bloc.id, bloc.generation):
        return {}
    outcome = {"captured": 0, "voided": 0, "failed": 0, "retry": 0}
    frozen = audit.payments_frozen()
    members = {m.id: m for m in bloc.members}
    gate = asyncio.Semaphore(settings.settlement_concurrency)

    beat = [time.monotonic()]

    async def one(payment: dict):
        async with gate:
            if time.monotonic() - beat[0] > 60:
                beat[0] = time.monotonic()
                _heartbeat(bloc.id, bloc.generation)
            member = members.get(payment["member_id"] or "")
            winner = (
                bloc.status == "SETTLED"
                and member is not None
                and member.status == "WIN"
                and member.final_price is not None
            )
            try:
                if winner and frozen:
                    outcome["retry"] += 1  # paused: the hold stays safely in place
                    return
                if payment["status"] == "VOID_PENDING" or not winner:
                    ok = await _void(
                        pp, payment["id"], payment["authorization_id"], "not_allocated"
                    )
                    outcome["voided" if ok else "retry"] += 1
                    return
                amount = min(
                    Decimal(member.final_price), Decimal(payment["max_amount"]), member.max_price
                )
                capture = await pp.capture_authorization(
                    payment["authorization_id"],
                    amount,
                    request_id=f"cap-{payment['id']}",
                    mock=payment["meta"] or None,
                )
                ledger.update_payment(
                    payment["id"],
                    status="CAPTURED",
                    capture_id=capture["capture_id"],
                    captured_amount=amount,
                    paypal_fee=capture.get("paypal_fee"),
                )
                outcome["captured"] += 1
                audit.record("system", "payment.captured", payment["id"], str(amount))
            except PayPalError as exc:
                if exc.retryable:
                    outcome["retry"] += 1
                else:
                    ledger.update_payment(
                        payment["id"], status="CAPTURE_FAILED", error=exc.name[:60] or "failed"
                    )
                    outcome["failed"] += 1

    work = [
        p
        for p in ledger.for_bloc(bloc.id, bloc.generation)
        if p["kind"] == "hold" and p["status"] in {"AUTHORIZED", "VOID_PENDING"}
    ]
    await asyncio.gather(*(one(p) for p in work))
    if bloc.status == "SETTLED":
        from maxx.fulfilment import service as fulfilment

        # Every winner gets an order; each seller (real or simulated) is paid per order, when the
        # carrier confirms it shipped (see fulfilment). Nothing is paid out at settlement.
        fulfilment.create_orders(bloc)
    _tell_outcome(bloc)
    done = outcome["retry"] == 0
    _finish(bloc.id, bloc.generation, "DONE" if done else "PARTIAL", outcome)
    return outcome


def _tell_outcome(bloc: Bloc) -> None:
    """Tell buyers whose hold was released, and real sellers what their offer won."""
    from maxx.notify.service import notify, safe_text

    members = {m.id: m for m in bloc.members}
    title = safe_text(bloc.title)
    for payment in ledger.for_bloc(bloc.id, bloc.generation):
        member = members.get(payment["member_id"] or "")
        if (
            payment["kind"] != "hold"
            or payment["status"] != "VOIDED"
            or payment["error"] != "not_allocated"  # released at settlement, not by leaving
            or member is None
        ):
            continue
        reason = (
            "No seller met the group's prices, so there was no deal."
            if bloc.status == "FAILED"
            else "The deal could not serve every buyer within their maximum, and yours was not "
            "reached."
        )
        notify(
            payment["user_id"],
            "bloc.released",
            f"Your hold for {title} was released",
            f"{reason} Nothing was charged; PayPal releases the hold.",
            f"/blocs/{bloc.id}/room",
            f"released:{payment['id']}",
        )
    if bloc.status != "SETTLED" or bloc.outcome is None:
        return
    for seller in bloc.sellers:
        if not seller.account_id:
            continue
        units = [a for a in bloc.outcome.allocations if a.seller_id == seller.id]
        notify(
            seller.account_id,
            "seller.bloc_result",
            f"Your offer won {len(units)} unit{'s' if len(units) != 1 else ''} of {title}"
            if units
            else f"Your offer did not win in {title}",
            "Orders from paying buyers appear in your seller console; ship each one when the "
            "buyer gives an address."
            if units
            else "Other offers were cheaper this time. Your standing offer stays on file.",
            "/sell",
            f"bloc-result:{bloc.id}:{bloc.generation}:{seller.id}",
        )


async def release_orphans(store) -> int:
    """Void holds that belong to a Bloc generation that no longer exists (for example after a demo
    reset), so nobody's money stays held for a negotiation that can never settle."""
    pp = get_paypal()
    if pp is None:
        return 0
    released = 0
    p = schema.payments.c
    live_hold = (p.kind == "hold", p.status.in_(["AUTHORIZED", "VOID_PENDING"]))
    with storage.get_store().engine.connect() as db:
        groups = db.execute(select(p.bloc_id, p.generation).where(*live_hold).distinct()).all()
    if not groups:
        return 0
    current = store.generations()
    for bloc_id, generation in groups:
        if current.get(bloc_id) == generation:
            continue
        with storage.get_store().engine.connect() as db:
            rows = db.execute(
                select(p.id, p.authorization_id).where(
                    *live_hold, p.bloc_id == bloc_id, p.generation == generation
                )
            ).all()
        for payment_id, authorization_id in rows:
            released += await _void(pp, payment_id, authorization_id, "bloc_replaced")
    return released


def placed(payment: dict) -> bool:
    """False for a hold that never got past the order: still waiting for the buyer's approval, or
    abandoned (cancelled, replaced by a racing request, Bloc closed first). No money was ever held,
    so it is not a hold in the books or a receipt. A declined authorization still counts: the buyer
    tried, and PayPal said no."""
    if payment["kind"] != "hold" or payment["authorization_id"]:
        return True
    return payment["status"] == "FAILED" and payment["error"] not in {
        "cancelled",
        "replaced",
        "bloc_closed",
    }


def payout_rows(bloc_id: str, generation: int | None = None) -> list[dict]:
    query = select(schema.payouts).where(schema.payouts.c.bloc_id == bloc_id)
    if generation is not None:
        query = query.where(schema.payouts.c.generation == generation)
    with storage.get_store().engine.connect() as db:
        return [dict(r._mapping) for r in db.execute(query.order_by(schema.payouts.c.seller_id))]


def reconcile(bloc_id: str, generation: int | None = None) -> dict:
    """Tie out the books: money still captured is either paid out (fee plus seller share), or
    being held until the seller ships. Refunded money is accounted for separately."""
    from maxx.fulfilment import store as fulfilment

    payments = [
        p for p in ledger.for_bloc(bloc_id, generation) if p["kind"] == "hold" and placed(p)
    ]
    payouts = payout_rows(bloc_id, generation)
    orders = [
        o
        for o in fulfilment.orders_where(bloc_id=bloc_id)
        if generation is None or o["generation"] == generation
    ]
    refunded_orders = {
        o["id"] for o in orders if (ledger.get(o["payment_id"]) or {}).get("status") == "REFUNDED"
    }
    ordered_payments = {o["payment_id"]: o["id"] for o in orders}
    paid_orders = {p["order_id"] for p in payouts if p.get("order_id")}

    def total(rows, key):
        return sum((Decimal(r[key]) for r in rows), Decimal("0.00")).quantize(CENTS)

    held = [p for p in payments if p["status"] == "AUTHORIZED"]
    captured = [p for p in payments if p["status"] == "CAPTURED"]
    refunded = [p for p in payments if p["status"] == "REFUNDED"]
    voided = [p for p in payments if p["status"] == "VOIDED"]
    # Payouts for refunded orders are the seller's debt, not part of the live books.
    live = [p for p in payouts if p.get("order_id") not in refunded_orders]
    sent = [p for p in live if p["status"] in {"SENT", "OFFSET"}]
    waiting = [
        p
        for p in captured
        if p["id"] in ordered_payments and ordered_payments[p["id"]] not in paid_orders
    ]
    captured_total = total(captured, "captured_amount")

    def known(rows, key):
        return [r for r in rows if r.get(key) is not None]

    # PayPal's own fees come out of the Maxx fee, not the seller's share. A fee PayPal has not
    # reported yet is counted as unknown rather than guessed.
    # A payout that went out cost its PayPal fee even if the order was refunded later, so the fee
    # stays in the books while the payout itself becomes the seller's debt.
    paid_out = [p for p in payouts if p["status"] == "SENT"]
    capture_fees = total(known(captured, "paypal_fee"), "paypal_fee")
    payout_fees = total(known(paid_out, "paypal_fee"), "paypal_fee")
    fees_unknown = sum(r.get("paypal_fee") is None and not r["simulated"] for r in captured)
    # The simulator reports payout fees later too, so a missing one is counted as not yet known.
    fees_unknown += sum(r.get("paypal_fee") is None and r["method"] == "paypal" for r in paid_out)
    platform_fee = total(live, "fee_amount")
    grouped: dict[str, dict] = {}
    for row in live:
        seller = grouped.setdefault(
            row["seller_id"],
            {
                "seller": row["seller_id"],
                "method": row["method"],
                "units": 0,
                "gross": Decimal(0),
                "fee": Decimal(0),
                "net": Decimal(0),
                "statuses": set(),
                "simulated": bool(row["simulated"]),
            },
        )
        seller["units"] += row["units"]
        seller["gross"] += Decimal(row["gross_amount"])
        seller["fee"] += Decimal(row["fee_amount"])
        seller["net"] += Decimal(row["net_amount"])
        seller["statuses"].add(row["status"])
    return {
        "currency": settings.paypal_currency,
        "holds": len(payments),
        "held_total": str(total(held, "max_amount")),
        "captured_count": len(captured),
        "captured_total": str(captured_total),
        "voided_count": len(voided),
        "voided_total": str(total(voided, "max_amount")),
        "refunded_count": len(refunded),
        "refunded_total": str(total(refunded, "captured_amount")),
        "failed_count": sum(p["status"] in {"CAPTURE_FAILED", "FAILED"} for p in payments),
        "platform_fee": str(platform_fee),
        "paypal_capture_fees": str(capture_fees),
        "paypal_payout_fees": str(payout_fees),
        "paypal_fees_unknown": fees_unknown,
        "maxx_margin": str((platform_fee - capture_fees - payout_fees).quantize(CENTS)),
        "seller_payouts": str(total(sent, "net_amount")),
        "held_for_shipping": str(total(waiting, "captured_amount")),
        "payouts": [
            {
                "seller": g["seller"],
                "method": g["method"],
                "units": g["units"],
                "gross": str(g["gross"].quantize(CENTS)),
                "fee": str(g["fee"].quantize(CENTS)),
                "net": str(g["net"].quantize(CENTS)),
                "status": next(iter(g["statuses"])) if len(g["statuses"]) == 1 else "MIXED",
                "simulated": g["simulated"],
            }
            for g in grouped.values()
        ],
        "reconciled": bool(captured)
        and captured_total == total(live, "gross_amount") + total(waiting, "captured_amount")
        and all(p["status"] in {"SENT", "OFFSET"} for p in live),
    }


async def verify_remote(limit: int = 200) -> dict:
    """Compare what the ledger believes with what PayPal says, for recent payments.
    Returns the mismatches. Safe to run any time; it only reads."""
    pp = get_paypal()
    if pp is None:
        return {"checked": 0, "mismatches": []}
    expected = {
        "AUTHORIZED": {"CREATED", "PENDING"},
        "VOIDED": {"VOIDED"},
        "CAPTURED": {"CAPTURED"},
    }
    with storage.get_store().engine.connect() as db:
        rows = [
            dict(r._mapping)
            for r in db.execute(
                select(schema.payments)
                .where(
                    schema.payments.c.kind == "hold",
                    schema.payments.c.authorization_id.is_not(None),
                    schema.payments.c.status.in_(list(expected)),
                    # Only payments made through the client in use now: asking the simulator
                    # about a sandbox payment (or the reverse) can only answer "not found".
                    schema.payments.c.simulated.is_(bool(pp.simulated)),
                )
                .order_by(schema.payments.c.updated_at.desc())
                .limit(limit)
            )
        ]
    mismatches = []
    for payment in rows:
        try:
            remote = await pp.get_authorization(payment["authorization_id"])
        except PayPalError as exc:
            mismatches.append(
                {
                    "payment": payment["id"],
                    "ledger": payment["status"],
                    "paypal": exc.name or "error",
                }
            )
            continue
        if remote not in expected[payment["status"]] and not (
            payment["status"] == "CAPTURED" and remote in {"PARTIALLY_CAPTURED", "CAPTURED"}
        ):
            mismatches.append(
                {"payment": payment["id"], "ledger": payment["status"], "paypal": remote}
            )
    if mismatches:
        audit.record("system", "reconcile.mismatch", "", f"{len(mismatches)} payments differ")
    return {"checked": len(rows), "mismatches": mismatches}

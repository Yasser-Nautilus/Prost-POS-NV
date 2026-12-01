"""Automatic kitchen print retries: bounded, tracked, never a duplicate ticket.

Before: a kitchen ticket that failed was tried once, then lost unless a
cashier noticed and resent it by hand.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta

import pytest

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.infrastructure.printing.escpos_printer import JobOutcome
from broast_pos.infrastructure.printing.kitchen_queue import KitchenPrintQueue


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 1, 12, 0, 0)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class FakeKitchen:
    """Kitchen printer with a script of outcomes; records every ticket it gets."""

    def __init__(self, script=None):
        self.script = list(script or [])
        self.tickets: list[dict] = []
        self.amendments: list[tuple] = []

    def _next(self):
        return self.script.pop(0) if self.script else JobOutcome(True, True)

    def kitchen_ticket_outcome(self, order):
        out = self._next()
        if out.ok:
            self.tickets.append(order)
        return out

    def amendment_ticket_outcome(self, order, changes):
        out = self._next()
        if out.ok:
            self.amendments.append((order, changes))
        return out


DOWN = JobOutcome(False, False, "connection refused")   # nothing reached the printer
HALF = JobOutcome(False, True, "timed out mid-ticket")  # part of the ticket got out


@pytest.fixture
def db():
    DatabaseConnection.reset()
    conn = DatabaseConnection(":memory:")
    DatabaseConnection._instance = conn
    initialise_database(conn)
    yield conn
    DatabaseConnection.reset()


def order(oid=None, invoice=7):
    return {"id": oid, "invoice_no": invoice, "order_type": "takeaway", "items": [{"product_name": "x", "quantity": 1}]}


def jobs(db):
    return [dict(r) for r in db.fetch_all("SELECT * FROM kitchen_print_jobs ORDER BY id")]


def test_first_attempt_ok_prints_once(db):
    k = FakeKitchen()
    q = KitchenPrintQueue(db, k, clock=Clock())
    assert q.submit(order()) == "printed"
    assert len(k.tickets) == 1
    assert q.run_due() == 0  # nothing left to do: printed rows are never printed again
    assert jobs(db)[0]["status"] == "printed" and jobs(db)[0]["attempts"] == 1


def test_retries_with_backoff_then_prints_exactly_once(db):
    clock = Clock()
    k = FakeKitchen([DOWN, DOWN])
    q = KitchenPrintQueue(db, k, clock=clock, backoff=(5, 15, 30))
    assert q.submit(order()) == "pending"
    assert q.run_due() == 0            # not due before the 5 s delay
    clock.advance(5)
    assert q.run_due() == 1            # attempt 2 fails
    clock.advance(10)
    assert q.run_due() == 0            # next one is 15 s after attempt 2
    clock.advance(5)
    assert q.run_due() == 1            # attempt 3 prints
    assert len(k.tickets) == 1
    assert not k.tickets[0].get("is_reprint")  # nothing reached the kitchen before: a normal ticket
    clock.advance(600)
    assert q.run_due() == 0
    row = jobs(db)[0]
    assert (row["status"], row["attempts"]) == ("printed", 3)


def test_retry_limit_ends_in_failed_for_manual_fallback(db):
    clock = Clock()
    k = FakeKitchen([DOWN] * 10)
    q = KitchenPrintQueue(db, k, clock=clock, backoff=(1, 1), max_attempts=3)
    q.submit(order(invoice=9))
    for _ in range(5):
        clock.advance(1)
        q.run_due()
    row = jobs(db)[0]
    assert (row["status"], row["attempts"]) == ("failed", 3)
    assert row["last_error"] == "connection refused"
    assert k.tickets == []
    assert q.failed_jobs()[0]["invoice_no"] == 9


def test_partial_first_attempt_is_retried_as_reprint(db):
    clock = Clock()
    k = FakeKitchen([HALF])
    q = KitchenPrintQueue(db, k, clock=clock, backoff=(1,))
    q.submit(order())
    clock.advance(1)
    q.run_due()
    assert k.tickets[0]["is_reprint"] is True  # the kitchen may hold half a ticket already
    assert jobs(db)[0]["partial"] == 1


def test_job_interrupted_mid_print_is_not_retried_automatically(db):
    clock = Clock()
    q = KitchenPrintQueue(db, FakeKitchen(), clock=clock)
    db.execute("INSERT INTO kitchen_print_jobs (order_id, invoice_no, kind, payload, status, attempts, max_attempts, "
               "next_attempt_at, created_at, updated_at) VALUES (NULL, 3, 'new', ?, 'printing', 1, 6, ?, ?, ?)",
               (json.dumps({"order": order(), "changes": None}),) + (clock.now.strftime("%Y-%m-%d %H:%M:%S"),) * 3)
    db.commit()
    assert q.recover_on_start() == {"interrupted": 1, "stale": 0}
    assert q.run_due() == 0
    assert jobs(db)[0]["status"] == "failed"  # a person decides: it may have printed


def test_old_pending_jobs_are_not_printed_after_restart(db):
    clock = Clock()
    k = FakeKitchen([DOWN])
    q = KitchenPrintQueue(db, k, clock=clock, stale_minutes=15)
    q.submit(order())
    clock.advance(16 * 60)
    q2 = KitchenPrintQueue(db, k, clock=clock, stale_minutes=15)
    assert q2.recover_on_start() == {"interrupted": 0, "stale": 1}
    assert q2.run_due() == 0
    assert k.tickets == []


def test_cancelled_order_is_not_retried(db, monkeypatch):
    clock = Clock()
    k = FakeKitchen([DOWN])
    q = KitchenPrintQueue(db, k, clock=clock, backoff=(1,))
    q.submit(order(oid=41))
    cancelled = {"v": True}
    real = db.fetch_one

    def fetch_one(sql, args=()):
        if "FROM orders WHERE id = ? AND status = 'cancelled'" in sql:
            return {"1": 1} if cancelled["v"] else None
        return real(sql, args)

    monkeypatch.setattr(db, "fetch_one", fetch_one)
    clock.advance(1)
    q.run_due()
    assert k.tickets == []
    assert jobs(db)[0]["status"] == "cancelled"


def test_manual_resend_closes_open_jobs_so_no_duplicate_follows(db):
    clock = Clock()
    k = FakeKitchen([DOWN])
    q = KitchenPrintQueue(db, k, clock=clock, backoff=(1,))
    q.submit(order(oid=5, invoice=5))
    assert q.resend(order(invoice=5) | {"id": 5}) == "printed"
    clock.advance(60)
    assert q.run_due() == 0
    assert len(k.tickets) == 1 and k.tickets[0]["is_reprint"] is True
    assert [r["status"] for r in jobs(db)] == ["superseded", "printed"]


def test_manual_resend_refused_while_ticket_is_printing(db):
    q = KitchenPrintQueue(db, FakeKitchen(), clock=Clock())
    q.submit(order() | {"id": 8})
    db.execute("UPDATE kitchen_print_jobs SET status = 'printing'")
    db.commit()
    with pytest.raises(RuntimeError, match="busy"):
        q.resend(order() | {"id": 8})
    assert len(jobs(db)) == 1


def test_claim_is_atomic_so_two_workers_print_once(db):
    clock = Clock()
    k = FakeKitchen([DOWN])
    q1 = KitchenPrintQueue(db, k, clock=clock, backoff=(1,))
    q2 = KitchenPrintQueue(db, k, clock=clock, backoff=(1,))
    q1.submit(order())
    clock.advance(1)
    job_id = jobs(db)[0]["id"]
    barrier = threading.Barrier(2)

    def run(q):
        barrier.wait()
        q.run_job(job_id)

    threads = [threading.Thread(target=run, args=(q,)) for q in (q1, q2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(k.tickets) == 1


def test_amendment_tickets_go_through_the_queue(db):
    k = FakeKitchen()
    q = KitchenPrintQueue(db, k, clock=Clock())
    assert q.submit(order(), "amend", changes=[{"product_name": "x", "change": "+1"}]) == "printed"
    assert k.amendments[0][1] == [{"product_name": "x", "change": "+1"}]


def test_open_status_reports_failed_and_pending_per_order(db):
    clock = Clock()
    q = KitchenPrintQueue(db, FakeKitchen([DOWN, DOWN, DOWN]), clock=clock, backoff=(1,), max_attempts=1)
    q.submit(order() | {"id": 1})
    q2 = KitchenPrintQueue(db, FakeKitchen([DOWN]), clock=clock, backoff=(60,))
    q2.submit(order() | {"id": 2})
    assert q.open_status([1, 2, 3]) == {1: "failed", 2: "pending"}


def test_worker_thread_keeps_the_screen_free_from_a_slow_printer(db):
    release = threading.Event()

    class SlowKitchen(FakeKitchen):
        def kitchen_ticket_outcome(self, order):
            release.wait(5)
            return super().kitchen_ticket_outcome(order)

    k = SlowKitchen()
    q = KitchenPrintQueue(db, k, wait_s=0.3)
    q.start()
    try:
        t = time.perf_counter()
        assert q.submit(order()) == "pending"
        assert time.perf_counter() - t < 1.0  # the caller waited ~wait_s, not for the printer
        release.set()
        deadline = time.time() + 5
        while jobs(db)[0]["status"] != "printed" and time.time() < deadline:
            time.sleep(0.05)
        assert jobs(db)[0]["status"] == "printed" and len(k.tickets) == 1
    finally:
        q.stop()


def test_listeners_hear_about_final_failures(db):
    events = []
    q = KitchenPrintQueue(db, FakeKitchen([DOWN]), clock=Clock(), max_attempts=1)
    q.on_change(events.append)
    q.submit(order(invoice=12))
    assert events and events[0]["status"] == "failed" and events[0]["invoice_no"] == 12


# ── Through the real bridge, wired like main.py ─────────────────────────────

@pytest.fixture
def pos():
    from PyQt6.QtCore import QCoreApplication
    from test_e2e_user_flows import _build_test_bridge

    app = QCoreApplication.instance() or QCoreApplication(["kitchen-queue-test"])
    DatabaseConnection.reset()
    bridge, conn = _build_test_bridge(app)
    kitchen = FakeKitchen()
    clock = Clock()
    queue = KitchenPrintQueue(conn, kitchen, clock=clock, backoff=(5,), max_attempts=2)
    bridge._print.kitchen_queue = queue

    def call(action, payload=None, ok=True):
        r = json.loads(bridge.dispatch(action, json.dumps(payload or {})))
        assert r["success"] is ok, (action, r)
        return r.get("data") if ok else r

    call("login", {"pin": "1234"})
    call("open_shift")
    call("session.open", {"station": "ALL", "opening_float_egp": 0})
    yield call, kitchen, queue, clock, conn
    DatabaseConnection.reset()


def _confirm(call, kind="pickup"):
    call("new_order", {"order_type": kind})
    call("add_item", {"product_id": 1, "quantity": 1})
    if kind == "pickup":
        call("set_customer_info", {"phone": "01012345678", "name": "x"})
    return call("confirm_order")


def test_confirm_reports_pending_not_failed_while_retries_remain(pos):
    call, kitchen, queue, clock, db = pos
    kitchen.script = [DOWN]
    res = _confirm(call)
    assert res["print_pending"] is True and res["print_failed"] is False
    active = {o["id"]: o for o in call("get_active_orders")}
    assert active[res["order_id"]]["kitchen_print"] == "pending"
    clock.advance(5)
    queue.run_due()
    assert "kitchen_print" not in {o["id"]: o for o in call("get_active_orders")}[res["order_id"]]
    assert len(kitchen.tickets) == 1


def test_order_list_flags_tickets_that_need_a_manual_resend(pos):
    call, kitchen, queue, clock, db = pos
    kitchen.script = [DOWN, DOWN]
    res = _confirm(call)
    clock.advance(5)
    queue.run_due()
    active = {o["id"]: o for o in call("get_active_orders")}
    assert active[res["order_id"]]["kitchen_print"] == "failed"
    assert call("reprint_kitchen_ticket", {"order_id": res["order_id"]}) == {"printed": True}
    assert "kitchen_print" not in {o["id"]: o for o in call("get_active_orders")}[res["order_id"]]
    assert len(kitchen.tickets) == 1 and kitchen.tickets[0]["is_reprint"] is True


def test_resend_while_printing_is_refused_with_a_clear_message(pos):
    call, kitchen, queue, clock, db = pos
    res = _confirm(call)
    db.execute("UPDATE kitchen_print_jobs SET status = 'printing'")
    db.commit()
    r = call("reprint_kitchen_ticket", {"order_id": res["order_id"]}, ok=False)
    assert "قيد الطباعة" in r["error"]


def test_amendment_ticket_goes_through_the_queue(pos):
    call, kitchen, queue, clock, db = pos
    res = _confirm(call, "takeaway")
    call("load_order", {"order_id": res["order_id"]})
    call("add_item", {"product_id": 2, "quantity": 1})
    call("save_amendment", {})
    kinds = [r["kind"] for r in db.fetch_all("SELECT kind FROM kitchen_print_jobs ORDER BY id")]
    assert kinds == ["new", "amend"] and len(kitchen.amendments) == 1


def test_a_clean_print_is_not_marked_partial(db):
    q = KitchenPrintQueue(db, FakeKitchen(), clock=Clock())
    q.submit(order())
    assert jobs(db)[0]["partial"] == 0


def test_no_extra_wait_when_older_tickets_are_still_queued(db):
    release = threading.Event()

    class Stuck(FakeKitchen):
        def kitchen_ticket_outcome(self, order):
            release.wait(5)
            return super().kitchen_ticket_outcome(order)

    q = KitchenPrintQueue(db, Stuck(), wait_s=1.0)
    q.start()
    try:
        assert q.submit(order(invoice=1)) == "pending"   # waited up to 1 s for the first
        t = time.perf_counter()
        assert q.submit(order(invoice=2)) == "pending"   # printer already in trouble: no wait
        assert time.perf_counter() - t < 0.3
    finally:
        release.set()
        q.stop()

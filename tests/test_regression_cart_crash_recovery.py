"""N13: an unconfirmed cart survives a crash and is confirmed exactly once.

Before: the cart lived only in memory until the cashier parked it. A crash,
power cut or forced close lost every item the cashier had entered.

A "restart" here builds a fresh bridge (new controllers, nothing in memory)
on the same database, which is exactly what a new process sees. The audit
scripts repeat these checks with real killed processes.
"""
from __future__ import annotations

import json

import pytest
from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.infrastructure.web_bridge.bridge import POSBridge


@pytest.fixture
def env():
    app = QCoreApplication.instance() or QCoreApplication(["cart-crash-test"])
    DatabaseConnection.reset()
    bridge, db = _build_test_bridge(app)
    state = {"bridge": bridge}

    def call(action, payload=None, ok=True):
        result = json.loads(state["bridge"].dispatch(action, json.dumps(payload or {})))
        assert result["success"] is ok, (action, result)
        return result.get("data")

    def restart():
        """Drop every in-memory object of the running app, keep only the database."""
        old = state["bridge"]
        old._auth._current_user = None
        state["bridge"] = POSBridge(
            auth_service=old._auth, product_service=old._product, customer_service=old._customer,
            delivery_service=old._delivery, financial_service=old._financial, order_service=old._order_svc,
            report_service=old._report, print_triggers=old._print, printer_manager=old._printer,
            settlement_service=old._settlement, audit_service=old._audit_svc,
            session_service=old._session_svc, business_day_service=old._business_day_svc)
        call("login", {"pin": "1234"})

    call("login", {"pin": "1234"})
    call("open_shift")
    call("session.open", {"station": "ALL", "opening_float_egp": 0})
    yield call, restart, db, state
    DatabaseConnection.reset()


def n(db, table, where="1=1"):
    return db.fetch_one(f"SELECT count(*) c FROM {table} WHERE {where}")["c"]


def build_cart(call, kind="takeaway"):
    call("new_order", {"order_type": kind})
    call("add_item", {"product_id": 1, "quantity": 2})
    call("add_item", {"product_id": 2, "quantity": 1})
    return call("get_current_order")


def test_cart_is_on_disk_after_the_first_item(env):
    call, restart, db, _ = env
    call("new_order", {"order_type": "takeaway"})
    assert n(db, "parked_order_drafts") == 0  # an empty cart is nothing to recover
    call("add_item", {"product_id": 1, "quantity": 1})
    assert n(db, "parked_order_drafts") == 1
    call("add_item", {"product_id": 1, "quantity": 1})
    payload = json.loads(db.fetch_one("SELECT payload FROM parked_order_drafts")["payload"])
    assert sum(i["quantity"] for i in payload["items"]) == 2  # every change is saved, not just the first


@pytest.mark.parametrize("step", ["after_items", "after_table", "after_discount", "after_note"])
def test_crash_at_each_step_restores_the_same_cart(env, step):
    call, restart, db, _ = env
    kind = "dine_in" if step == "after_table" else "takeaway"
    cart = build_cart(call, kind)
    if step == "after_table":
        call("set_table", {"table_number": 3})
    if step == "after_discount":
        call("apply_discount", {"value": 10, "discount_type": "flat", "manager_pin": "1234"})
    if step == "after_note":
        call("set_item_note", {"index": 0, "note": "بدون ثوم"})
    before = call("get_current_order")

    restart()  # crash: nothing in memory survives

    parked = call("get_parked_orders")
    assert len(parked) == 1
    call("resume_parked_order", {"index": 0})
    after = call("get_current_order")
    assert [(i["product_id"], i["quantity"]) for i in after["items"]] == \
        [(i["product_id"], i["quantity"]) for i in before["items"]]
    assert after["total"] == before["total"]
    assert after.get("table_no") == before.get("table_no")
    if step == "after_note":
        assert after["items"][0]["notes"] == "بدون ثوم"
    assert cart["items"]


def test_recovered_cart_confirms_once_with_the_right_total(env):
    call, restart, db, _ = env
    before = build_cart(call)
    restart()
    call("resume_parked_order", {"index": 0})
    res = call("confirm_order")
    assert n(db, "orders") == 1
    assert db.fetch_one("SELECT total FROM orders WHERE id = ?", (res["order_id"],))["total"] == before["total"]
    assert n(db, "parked_order_drafts") == 0  # the draft went away with the confirm, in one transaction
    restart()
    assert call("get_parked_orders") == []   # nothing left that could be confirmed a second time


def test_crash_right_after_confirm_leaves_one_order_and_no_draft(env):
    call, restart, db, _ = env
    build_cart(call)
    call("confirm_order")
    restart()
    assert n(db, "orders") == 1 and call("get_parked_orders") == []


def test_failed_confirm_keeps_the_draft_and_creates_nothing(env):
    call, restart, db, _ = env
    build_cart(call)
    db.execute("CREATE TRIGGER t_fail BEFORE INSERT ON order_items BEGIN SELECT RAISE(ABORT,'disk failure'); END")
    db.commit()
    call("confirm_order", ok=False)
    db.execute("DROP TRIGGER t_fail")
    db.commit()
    assert n(db, "orders") == 0 and n(db, "parked_order_drafts") == 1
    restart()
    call("resume_parked_order", {"index": 0})
    call("confirm_order")
    assert n(db, "orders") == 1 and n(db, "parked_order_drafts") == 0


def test_clearing_or_emptying_the_cart_drops_its_draft(env):
    call, restart, db, _ = env
    build_cart(call)
    call("new_order", {"order_type": "takeaway"})  # "clear order" in the POS
    assert n(db, "parked_order_drafts") == 0
    call("add_item", {"product_id": 1, "quantity": 1})
    assert n(db, "parked_order_drafts") == 1
    call("change_item_quantity", {"index": 0, "delta": -1})
    assert n(db, "parked_order_drafts") == 0
    restart()
    assert call("get_parked_orders") == []


def test_opening_another_order_parks_the_cart_instead_of_losing_it(env):
    call, restart, db, _ = env
    build_cart(call)
    saved = call("confirm_order")["order_id"]
    build_cart(call)
    call("load_order", {"order_id": saved})
    parked = call("get_parked_orders")
    assert len(parked) == 1 and len(parked[0]["items"]) == 2


def test_viewing_or_paying_a_saved_order_creates_no_draft(env):
    call, restart, db, _ = env
    build_cart(call)
    oid = call("confirm_order")["order_id"]
    call("load_order", {"order_id": oid})
    total = db.fetch_one("SELECT total FROM orders WHERE id = ?", (oid,))["total"]
    call("complete_payment", {"order_id": oid, "payment_method": "cash", "amount_paid": total})
    assert n(db, "parked_order_drafts") == 0


def test_each_cashier_recovers_only_their_own_cart(env):
    call, restart, db, state = env
    uid = call("create_user", {"username": "sara", "display_name": "سارة", "role": "cashier",
                               "pin": "4071", "cashier_slot": 2})["id"]
    build_cart(call)
    call("logout")
    call("login", {"pin": "4071"})
    assert uid and call("get_parked_orders") == []
    call("logout")
    call("login", {"pin": "1234"})
    assert len(call("get_parked_orders")) == 1


def test_draft_write_failure_never_blocks_the_cashier(env, monkeypatch):
    call, restart, db, state = env
    call("new_order", {"order_type": "takeaway"})
    ctrl = state["bridge"]._order_ctrl

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ctrl._drafts, "save", broken)
    call("add_item", {"product_id": 1, "quantity": 1})  # still works in memory
    assert len(call("get_current_order")["items"]) == 1


def test_cart_autosave_waits_only_briefly_for_a_busy_database(tmp_path):
    """Another terminal holding the write lock must not hold the cashier for 5 s."""
    import sqlite3
    import time

    db = DatabaseConnection(str(tmp_path / "busy.db"))
    db.execute("CREATE TABLE t (x INTEGER)")
    db.commit()
    other = sqlite3.connect(str(tmp_path / "busy.db"))
    other.execute("BEGIN IMMEDIATE")
    try:
        t = time.perf_counter()
        with pytest.raises(sqlite3.OperationalError):
            with db.busy_timeout(300):
                db.execute("INSERT INTO t VALUES (1)")
        assert time.perf_counter() - t < 1.5
        assert db.fetch_one("PRAGMA busy_timeout")[0] == 5000  # normal writes keep the full wait
    finally:
        other.rollback()
        other.close()
        db.close()

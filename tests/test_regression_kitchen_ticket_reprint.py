"""A kitchen ticket that failed at confirm time can be resent, marked as a reprint.

Before: a confirmed order whose kitchen ticket failed was saved but never reached
the kitchen, and nothing in the app could send it again.
"""
from __future__ import annotations

from unittest.mock import MagicMock

from test_e2e_user_flows import (  # noqa: F401
    POSUserClient,
    _build_test_bridge,
    qapp,
    reset_db_singleton,
)

from broast_pos.infrastructure.printing import receipt_templates


def _cashier_with_order(qapp, kitchen_ok: bool):
    bridge, db = _build_test_bridge(qapp)
    sent: list[dict] = []
    state = {"ok": kitchen_ok}

    def fake_kitchen(order):
        sent.append(order)
        return state["ok"]

    bridge._printer.print_kitchen_ticket_job = fake_kitchen
    c = POSUserClient(bridge)
    assert c.call("login", {"pin": "1234"})["success"]
    uid = c.call("create_user", {"username": "sara", "display_name": "سارة", "role": "cashier",
                                 "pin": "4071", "cashier_slot": 1})["data"]["id"]
    c.call("logout")
    assert c.call("login", {"pin": "4071"})["success"]
    day = c.call("open_shift")["data"]["id"]
    assert c.call("session.open", {"day_id": day, "user_id": uid, "station": "ALL",
                                   "opening_float_egp": 0})["success"]
    prod = c.call("get_all_products")["data"][0]
    assert c.call("new_order", {"order_type": "takeaway"})["success"]
    assert c.call("add_item", {"product_id": prod["id"], "quantity": 2})["success"]
    res = c.call("confirm_order")
    assert res["success"], res
    return c, db, res["data"], sent, state


def test_failed_kitchen_ticket_is_reported_and_can_be_resent(qapp):
    c, db, confirm, sent, state = _cashier_with_order(qapp, kitchen_ok=False)
    assert confirm["print_failed"] is True
    assert len(sent) == 1 and not sent[0].get("is_reprint")

    r = c.call("reprint_kitchen_ticket", {"order_id": confirm["order_id"]})
    assert r["success"] is False  # printer still down: the cashier is told, nothing faked

    state["ok"] = True
    r = c.call("reprint_kitchen_ticket", {"order_id": confirm["order_id"]})
    assert r["success"] is True
    assert sent[-1]["is_reprint"] is True
    assert sent[-1]["invoice_no"] == confirm["invoice_no"]
    assert sent[-1]["items"][0]["quantity"] == 2

    rows = db.fetch_all(
        "SELECT action FROM audit_log WHERE event_type = 'kitchen_ticket_reprinted' AND order_id = ?",
        (confirm["order_id"],),
    )
    assert len(rows) == 2  # failed and successful attempts are both audited


def test_cancelled_order_is_not_sent_to_kitchen_again(qapp):
    c, db, confirm, sent, state = _cashier_with_order(qapp, kitchen_ok=True)
    assert c.call("cancel_order", {"order_id": confirm["order_id"], "reason": "العميل ألغى",
                                   "manager_pin": "1234"})["success"]
    n = len(sent)
    r = c.call("reprint_kitchen_ticket", {"order_id": confirm["order_id"]})
    assert r["success"] is False
    assert len(sent) == n


def test_reprint_rejects_bad_order_ids(qapp):
    c, db, confirm, sent, state = _cashier_with_order(qapp, kitchen_ok=True)
    for bad in (None, 0, -1, "1", 999999):
        assert c.call("reprint_kitchen_ticket", {"order_id": bad})["success"] is False


def test_reprint_requires_login(qapp):
    c, db, confirm, sent, state = _cashier_with_order(qapp, kitchen_ok=True)
    c.call("logout")
    assert c.call("reprint_kitchen_ticket", {"order_id": confirm["order_id"]})["success"] is False


def test_kitchen_ticket_template_marks_reprints(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(receipt_templates, "_center", lambda p, text, **kw: lines.append(text) or True)
    monkeypatch.setattr(receipt_templates, "_lr", lambda p, *a, **kw: True)
    monkeypatch.setattr(receipt_templates, "_rule", lambda p: True)
    monkeypatch.setattr(receipt_templates, "_print_items_table", lambda p, items, **kw: True)
    printer = MagicMock()
    printer.cut.return_value = True
    order = {"order_type": "takeaway", "invoice_no": 7, "items": []}

    assert receipt_templates.print_kitchen_ticket(printer, order)
    assert not any("REPRINT" in t for t in lines)

    lines.clear()
    assert receipt_templates.print_kitchen_ticket(printer, dict(order, is_reprint=True))
    assert lines[0] == "إعادة طباعة / REPRINT"

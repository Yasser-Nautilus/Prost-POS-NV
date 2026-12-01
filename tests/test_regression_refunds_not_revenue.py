"""A refunded order is not revenue anywhere; reports show it on its own refunds line.

Before: daily/shift/monthly reports, bestsellers, the owner bot and the Google
sheet kept counting a refunded sale as revenue (and as cash), while the drawer
ledger had already paid the money back.
"""
from __future__ import annotations

import sqlite3

from test_e2e_user_flows import (  # noqa: F401
    POSUserClient,
    _build_test_bridge,
    qapp,
    reset_db_singleton,
)

from broast_pos.operations import sheet_sync
from broast_pos.operations.telegram_bot import OwnerReports


def _day_with_one_refund(qapp):
    bridge, db = _build_test_bridge(qapp)
    bridge._printer.print_kitchen_ticket_job = lambda order: True
    bridge._printer.print_receipt = lambda *a, **k: True
    c = POSUserClient(bridge)
    assert c.call("login", {"pin": "1234"})["success"]
    uid = c.call("create_user", {"username": "sara", "display_name": "سارة", "role": "cashier",
                                 "pin": "4071", "cashier_slot": 1})["data"]["id"]
    c.call("logout")
    assert c.call("login", {"pin": "4071"})["success"]
    day = c.call("open_shift")["data"]["id"]
    assert c.call("session.open", {"day_id": day, "user_id": uid, "station": "ALL",
                                   "opening_float_egp": 0})["success"]
    products = c.call("get_all_products")["data"]
    kept, refunded = products[0], products[1]

    ids = []
    for prod, qty in ((kept, 1), (refunded, 2)):
        assert c.call("new_order", {"order_type": "takeaway"})["success"]
        assert c.call("add_item", {"product_id": prod["id"], "quantity": qty})["success"]
        oid = c.call("confirm_order")["data"]["order_id"]
        total = db.fetch_one("SELECT total FROM orders WHERE id = ?", (oid,))["total"]
        assert c.call("complete_payment", {"order_id": oid, "payment_method": "cash",
                                           "amount_paid": total})["success"]
        ids.append((oid, total))
    assert c.call("refund_order", {"order_id": ids[1][0], "manager_pin": "1234"})["success"]
    c.call("logout")
    assert c.call("login", {"pin": "1234"})["success"]
    return c, db, day, kept, refunded, ids


def test_daily_report_excludes_refund_and_lists_it(qapp):
    c, db, day, kept, refunded, ((_, kept_total), (rid, refund_total)) = _day_with_one_refund(qapp)
    rep = c.call("get_report_daily_sales")["data"]

    assert rep["gross_revenue"] == kept_total
    assert rep["sales_by_type"]["grand_total"] == {"count": 1, "revenue": kept_total}
    cash = next(p for p in rep["payment_breakdown"]["payments"] if p["method"] == "cash")
    assert cash["revenue"] == kept_total and cash["count"] == 1
    assert [b["product_name"] for b in rep["bestsellers"]] == [kept["name"]]
    assert rep["refunds"]["count"] == 1
    assert rep["refunds"]["total"] == refund_total
    assert rep["refunds"]["orders"][0]["order_id"] == rid


def test_report_cash_matches_drawer_ledger(qapp):
    c, db, day, *_ = _day_with_one_refund(qapp)
    rep = c.call("get_report_daily_sales")["data"]
    cash = next(p for p in rep["payment_breakdown"]["payments"] if p["method"] == "cash")
    ledger = db.fetch_one(
        "SELECT COALESCE(SUM(amount_pt), 0) s FROM cash_ledger WHERE entry_type IN ('SALE_CASH', 'REFUND')"
    )["s"]
    assert round(cash["revenue"] * 100) == ledger


def test_shift_and_monthly_figures_exclude_refund(qapp):
    c, db, day, kept, refunded, ((_, kept_total), _) = _day_with_one_refund(qapp)
    from broast_pos.data.repositories.financial_repository import FinancialRepository
    from broast_pos.data.repositories.order_repository import OrderRepository

    orders = OrderRepository(db)
    assert orders.get_daily_revenue_for_shift(day) == kept_total
    refunded_id = orders.get_refunded_for_shift(day)[0].id
    assert refunded_id not in [o.id for o in orders.get_completed_for_shift(day)]
    summary = FinancialRepository(db).build_shift_summary(day)
    assert summary.total_sales == kept_total
    assert summary.cash_sales == kept_total
    assert FinancialRepository(db).get_shift_order_summary(day)["takeaway"]["count"] == 1

    ym = db.fetch_one("SELECT business_date d FROM shifts WHERE id = ?", (day,))["d"]
    month = c.call("get_report_monthly", {"year": int(ym[:4]), "month": int(ym[5:7])})["data"]
    assert month["summary"]["total_sales"] == kept_total
    assert [b["product_name"] for b in month["bestsellers"]] == [kept["name"]]


def test_owner_bot_and_sheet_exclude_refund(qapp):
    c, db, day, kept, refunded, ((_, kept_total), (_, refund_total)) = _day_with_one_refund(qapp)
    conn = db._conn
    conn.row_factory = sqlite3.Row
    text = OwnerReports(conn).sales()
    assert f"{kept_total:,.2f}" in text or f"{kept_total:.2f}" in text or str(int(kept_total)) in text
    assert "مرتجعات" in text
    assert sheet_sync.build_payload(db, day)["total_sales"] == kept_total

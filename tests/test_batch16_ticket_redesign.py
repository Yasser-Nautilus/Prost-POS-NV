"""Batch 16: compact tickets (one font, one row per line, thin rules), slot
fallback to cashier_1, and the payments/expenses block of the sales report.
No hardware: a recording printer and the escpos Dummy transport are used."""
from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from broast_pos.infrastructure.printing import arabic_raster
from broast_pos.infrastructure.printing import receipt_templates as rt
from broast_pos.infrastructure.printing.escpos_printer import EscPosPrinter
from broast_pos.infrastructure.printing.printer_config import PrinterEntry
from broast_pos.infrastructure.printing.printer_manager import PrinterManager

needs_raster = pytest.mark.skipif(not arabic_raster.RASTER_AVAILABLE, reason="Arabic libs not installed")


class Rows:
    """Records rows/rules instead of drawing them."""

    def __init__(self):
        self.rows = []
        self.rules = 0
        self.cuts = 0

    def print_columns(self, cells, **style):
        self.rows.append(([c[0] for c in cells], style))
        return True

    def print_rule(self):
        self.rules += 1
        return True

    def print_text(self, text, **_):
        raise AssertionError(f"plain text line on a redesigned ticket: {text!r}")

    def cut(self):
        self.cuts += 1
        return True

    @property
    def text(self):
        return "\n".join("  ".join(r[0]) for r in self.rows)


ORDER = {
    "invoice_no": 6, "created_at": "2026-11-30 19:55:01", "cashier_slot": 2, "cashier_name": "محمد",
    "order_type": "delivery", "customer_name": "ياسر", "customer_phone": "0102", "customer_address": "المنيا",
    "customer_zone": "الدروس", "driver_name": "فارس", "subtotal": 625, "online_fee": 10, "delivery_fee": 25,
    "total": 660, "payment_method": "online", "amount_paid": 660, "change_given": 0,
    "items": [{"product_name": "قطع دجاج", "quantity": 2, "unit_price": 215, "total_price": 430, "notes": "حار"}],
}


@pytest.fixture(autouse=True)
def _brand(monkeypatch):
    monkeypatch.setattr(rt, "_get_branding", lambda: {
        "name_ar": "بروستش", "name_en": "Prostsh", "slogan_ar": "سلوجان", "receipt_footer": "Thanks"})


def test_no_scissors_glyph_in_any_ticket_text():
    assert "\u2702" not in rt.CUT_LINE and rt.CUT_LINE.isascii()


def test_receipt_has_order_number_first_and_12h_time():
    p = Rows()
    assert rt.print_delivery_receipt(p, ORDER)
    lines = p.text.splitlines()
    assert lines[1] == "Order NO: 20261130-0006"
    assert "2026-11-30  07:55 PM" in p.text
    assert p.rules <= 5 and p.cuts == 1


def test_kitchen_ticket_is_qty_and_item_rows_without_prices():
    p = Rows()
    assert rt.print_kitchen_ticket(p, ORDER)
    assert ["قطع دجاج", "2"] in [r[0] for r in p.rows]
    assert "215" not in p.text and "660" not in p.text
    assert p.rules == 2


def test_driver_slip_keeps_delivery_fee_after_total_and_no_paid():
    p = Rows()
    assert rt.print_delivery_receipt(p, {**ORDER, "driver_slip": True})
    assert "Paid:" not in p.text
    assert p.text.index("Total") < p.text.index("Delivery Fee")


def test_sales_report_prints_payments_expenses_and_arabic_types():
    p = Rows()
    report = {
        "date": "2026-11-30", "shift_id": 8,
        "breakdown": [{"type": "takeaway", "count": 3, "revenue": 660.0}],
        "grand_total": {"count": 3, "revenue": 660.0},
        "payments": [{"method": "cash", "count": 2, "revenue": 500.0},
                     {"method": "visa", "count": 1, "revenue": 160.0}],
        "expenses": {"items": [{"description": "غاز", "amount": 120.0}], "total": 120.0},
    }
    assert rt.print_daily_sales_report(p, report, {"from_date": "d", "from_time": "15:33",
                                                    "to_date": "d", "to_time": "19:18"})
    text = p.text
    assert "تيك اواي" in text and "takeaway" not in text
    assert "كاش" in text and "فيزا" in text and "500.00" in text
    assert "المصروفات" in text and "120.00" in text
    assert "03:33 PM" in text and "07:18 PM" in text


def test_sales_report_without_new_blocks_still_prints():
    p = Rows()
    assert rt.print_daily_sales_report(
        p, {"date": "2026-11-30", "breakdown": [], "grand_total": {"count": 0, "revenue": 0}})
    assert "المصروفات" not in p.text


@needs_raster
def test_row_never_wraps_it_shrinks():
    long_name = "قطع دجاج كرسبي بالجبنة والصوص الحار مع البطاطس والكولسلو والتومية الاضافية"
    img = arabic_raster.render_columns([(long_name, None, "right")], 576)
    short = arabic_raster.render_columns([("قطع", None, "right")], 576)
    assert img.height <= short.height          # still one row (smaller font), never two
    assert img.width == 576


@needs_raster
def test_rule_and_rows_print_through_dummy_printer():
    p = EscPosPrinter(PrinterEntry(key="kitchen", conn_type="dummy"))
    assert p.connect()
    assert p.print_rule()
    assert p.print_columns([("Total", 0.5, "left"), ("660.00", 0.5, "right")], invert=True)
    assert rt.print_kitchen_ticket(p, ORDER)


@needs_raster
def test_columns_reports_failure_when_libraries_missing(monkeypatch):
    monkeypatch.setattr(arabic_raster, "RASTER_AVAILABLE", False)
    p = EscPosPrinter(PrinterEntry(key="kitchen", conn_type="dummy"))
    assert p.print_columns([("x", 1.0, "left")]) is False


def _manager(*keys):
    pm = PrinterManager()
    for key in keys:
        pm._printers[key] = MagicMock(name=key)
    return pm


def test_missing_slot_2_falls_back_to_cashier_1_with_warning(caplog):
    pm = _manager("kitchen", "cashier_1")
    with patch("broast_pos.infrastructure.printing.printer_manager.print_customer_receipt",
               return_value=True) as fn, caplog.at_level(logging.WARNING):
        assert pm.print_receipt(ORDER, cashier_slot=2) is True
    assert fn.call_args.args[0] is pm._printers["cashier_1"]
    assert "cashier_2" in caplog.text and "cashier_1" in caplog.text


def test_configured_slot_2_is_still_used():
    pm = _manager("cashier_1", "cashier_2")
    with patch("broast_pos.infrastructure.printing.printer_manager.print_customer_receipt",
               return_value=True) as fn:
        assert pm.print_receipt(ORDER, cashier_slot=2) is True
    assert fn.call_args.args[0] is pm._printers["cashier_2"]


def test_no_cashier_printer_at_all_still_fails_loudly(caplog):
    pm = _manager("kitchen")
    with caplog.at_level(logging.ERROR):
        assert pm.print_receipt(ORDER, cashier_slot=2) is False
    assert "not configured" in caplog.text


# ---------------------------------------------------------------------------
# Batch 17: kitchen ticket header — order type (and the dine-in table) as the
# big lines above the order number, on every order type.
# ---------------------------------------------------------------------------

def _kitchen_order(**kw):
    order = dict(ORDER)
    order.update({
        "order_type": "dine_in", "table_no": "7", "invoice_no": "1042",
        "cashier_slot": 1, "cashier_name": "أحمد",
        "items": [
            {"product_name": "بروست ربع", "quantity": 2, "notes": ""},
            {"product_name": "شيش طاووق", "quantity": 1, "notes": "بدون بصل"},
        ],
    })
    order.update(kw)
    return order


def _header_lines(p):
    return [cell for cells, _ in p.rows for cell in cells if cell]


def _scales(p):
    return {cells[0]: style.get("scale", 1.0) for cells, style in p.rows if cells}


def test_batch17_dinein_header_is_type_then_table_then_order_number():
    p = Rows()
    assert rt.print_kitchen_ticket(p, _kitchen_order())
    lines = _header_lines(p)
    assert lines[0] == "Station: 1"
    assert lines[1] == "DINE IN - صالة"
    assert lines[2] == "Table: 7"
    assert lines[3] == "Order NO: 1042"
    assert lines[4] == "Cashier: أحمد"
    scales = _scales(p)
    assert scales["DINE IN - صالة"] == rt._KITCHEN_TYPE_SCALE
    assert scales["Table: 7"] == rt._KITCHEN_TABLE_SCALE
    assert scales["Order NO: 1042"] == 2.0
    assert p.rules == 2 and p.cuts == 1


@pytest.mark.parametrize(("order_type", "label"), [
    ("delivery", "DELIVERY - دليفري"),
    ("takeaway", "TAKEAWAY - تيك اواي"),
    ("pickup", "PICKUP - استلام محل"),
])
def test_batch17_every_order_type_names_itself_above_the_order_number(order_type, label):
    p = Rows()
    assert rt.print_kitchen_ticket(p, _kitchen_order(order_type=order_type, invoice_no="1043"))
    lines = _header_lines(p)
    assert lines[1] == label
    assert lines[2] == "Order NO: 1043"
    assert not any(line.startswith("Table:") for line in lines)


def test_batch17_kitchen_ticket_still_prints_no_money():
    p = Rows()
    order = _kitchen_order(total=660, payment_method="cash", amount_paid=660)
    order["items"][0]["unit_price"] = 215
    assert rt.print_kitchen_ticket(p, order)
    assert "660" not in p.text and "215" not in p.text
    assert "Payment:" not in p.text and "Total" not in p.text

"""
Regression tests — M7: customer receipts must show date/time, a
subtotal/discount breakdown, and a unique daily receipt number
(e.g. ``20261126-0007``), not just a bare counter that repeats every day.

Root cause:
  - Date/time was only ever printed for reprinted copies (via the copy
    label), never on a normal first print.
  - No template printed the subtotal or the discount actually applied —
    only the final total, so a customer could not see what was deducted.
  - The invoice number printed was the bare per-day counter, which repeats
    every day and is not a unique receipt identifier on its own.

Fix verified here:
  - `_format_invoice_number` combines the order's date with the counter
    into a daily-unique string, and falls back to the bare counter when no
    usable date is available.
  - `_print_order_number_and_time` / `_print_totals_breakdown` are used by
    all four customer receipt templates (dine-in, delivery, takeaway,
    pickup), so every one of them now shows date/time and, when non-zero,
    the subtotal and discount lines.
"""
from __future__ import annotations

import pytest
from test_regression_h15_print_success_accuracy import _FakePrinter, _order

from broast_pos.infrastructure.printing import receipt_templates as tpl


def _order_with(**overrides) -> dict:
    return {**_order(), "created_at": "2026-11-26 13:45:00", **overrides}


class TestFormatInvoiceNumber:

    def test_combines_date_and_counter(self):
        order = _order_with(invoice_no=7, created_at="2026-11-26 13:45:00")
        assert tpl._format_invoice_number(order) == "20261126-0007"

    def test_pads_counter_to_four_digits(self):
        order = _order_with(invoice_no=123456, created_at="2026-11-26 13:45:00")
        assert tpl._format_invoice_number(order) == "20261126-123456"

    @pytest.mark.parametrize("created_at", [None, "", "bad-date", "2026/11/26"])
    def test_falls_back_to_bare_counter_without_a_usable_date(self, created_at):
        order = _order_with(invoice_no=9, created_at=created_at)
        assert tpl._format_invoice_number(order) == "9"


@pytest.mark.parametrize(
    "fn",
    [tpl.print_dinein_receipt, tpl.print_delivery_receipt, tpl.print_takeaway_receipt, tpl.print_pickup_receipt],
)
class TestEveryCustomerReceiptShowsDateTimeAndUniqueNumber:

    def test_order_number_and_timestamp_are_printed(self, fn):
        p = _FakePrinter()
        order = _order_with(invoice_no=7)
        assert fn(p, order)
        assert any("Order NO: 20261126-0007" in c for c in p.calls)
        assert any("2026-11-26  01:45 PM" in c for c in p.calls)

    def test_missing_timestamp_still_prints_without_crashing(self, fn):
        p = _FakePrinter()
        order = {**_order(), "created_at": None}
        assert fn(p, order)
        assert any("Order NO:" in c for c in p.calls)


@pytest.mark.parametrize(
    "fn",
    [tpl.print_dinein_receipt, tpl.print_delivery_receipt, tpl.print_takeaway_receipt, tpl.print_pickup_receipt],
)
class TestEveryCustomerReceiptShowsSubtotalAndDiscount:

    def test_subtotal_and_discount_lines_appear_when_present(self, fn):
        p = _FakePrinter()
        order = _order_with(subtotal=120.0, discount_amount=20.0, total=100.0)
        assert fn(p, order)
        assert any("Subtotal:" in c and "120" in c for c in p.calls)
        assert any("Discount:" in c and "20" in c for c in p.calls)

    def test_no_discount_line_when_discount_is_zero(self, fn):
        p = _FakePrinter()
        order = _order_with(subtotal=100.0, discount_amount=0, total=100.0)
        assert fn(p, order)
        assert any("Subtotal:" in c for c in p.calls)
        assert not any("Discount:" in c for c in p.calls)

    def test_no_subtotal_line_when_subtotal_missing(self, fn):
        p = _FakePrinter()
        order = _order_with(total=100.0)
        order.pop("subtotal", None)
        assert fn(p, order)
        assert not any("Subtotal:" in c for c in p.calls)


def test_kitchen_ticket_is_unaffected_by_m7():
    """The kitchen ticket is an internal prep slip, not a customer
    receipt — M7 is about what the customer sees, so it keeps the bare
    order number and prints no money at all."""
    p = _FakePrinter()
    order = _order_with(invoice_no=7, subtotal=120.0, discount_amount=20.0)
    assert tpl.print_kitchen_ticket(p, order)
    assert any("Order NO: 7" in c for c in p.calls)
    assert not any("Subtotal:" in c or "Discount:" in c for c in p.calls)

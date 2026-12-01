"""
Receipt templates — all print layouts for 80mm thermal format.

Generates ESC/POS command sequences via :class:`EscPosPrinter`.
ALL branding text (name, slogan, footer) is loaded from ``restaurant.json``
via :func:`broast_pos.config.config.get_restaurant_info`. **No hardcoded
Arabic branding strings in this file.**

H15: every low-level EscPosPrinter call returns a bool. Each template
aggregates those results with AND and returns the aggregate, instead of
unconditionally returning True — a failed text/cut/etc. step now makes the
whole job report failure, matching what actually reached the paper.

Template catalogue:
    1. Customer receipt — Dine-In
    2. Customer receipt — Delivery
    3. Customer receipt — Takeaway
    4. Customer receipt — Pickup
    5. Kitchen ticket
    6. Amendment kitchen ticket (تابع)
    7. End-of-day sales report
    8. Shift transfer report
    9. Driver settlement receipt
   10. Driver summary
   11. Driver end-of-day settlement sheet

Layout: one font size, one row per line (a row that is too long shrinks, it
never wraps), Arabic right-to-left on the right, English centred or on the
left, a single thin rule between sections and no scissors glyph.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from broast_pos.config.config import get_restaurant_info
from broast_pos.infrastructure.printing.escpos_printer import EscPosPrinter

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
LINE_WIDTH = 32           # width of the plain-text separators (reports)
SEPARATOR = "-" * LINE_WIDTH
DOUBLE_SEP = "=" * LINE_WIDTH
CUT_LINE = "- " * 8 + "-" + " -" * 8   # plain dashes: the old scissors glyph printed as "?"

# Order type display labels
ORDER_TYPE_LABELS: dict[str, dict[str, str]] = {
    "dine_in":  {"ar": "صالة",       "en": "Dine IN"},
    "takeaway": {"ar": "تيك اواي",   "en": "Takeaway"},
    "delivery": {"ar": "دليفري",     "en": "Delivery"},
    "pickup":   {"ar": "استلام محل", "en": "Pickup"},
}

PAYMENT_LABELS: dict[str, str] = {
    "cash":   "كاش",
    "visa":   "فيزا",
    "online": "اونلاين",
}

# Item table columns, left to right: Total | Price | Qty | Item (Arabic on the right)
_ITEM_COLS = (0.20, 0.20, 0.10, 0.50)
# Kitchen table, left to right: Item | Qty (quantity on the right, large)
_KITCHEN_COLS = (0.82, 0.18)
_KITCHEN_SCALE = 1.25
# Kitchen header: the order type is the biggest label on the ticket, the
# dine-in table sits just under it, then the order number.
_KITCHEN_TYPE_SCALE = 1.75
_KITCHEN_TABLE_SCALE = 1.9


# ---------------------------------------------------------------------------
# Row helpers (one font size, one row per line, never wrapped)
# ---------------------------------------------------------------------------

def _rule(printer: EscPosPrinter) -> bool:
    """One thin separator."""
    fn = getattr(printer, "print_rule", None)
    if fn is not None:
        return fn()
    return printer.print_line("-", LINE_WIDTH)


def _row(printer: EscPosPrinter, cells, *, bold: bool = False, scale: float = 1.0,
         invert: bool = False) -> bool:
    """Print ``cells`` ((text, width_fraction, align) left to right) as one row.

    Printers without row support (test fakes, plain-text fallbacks) get the
    cell texts joined on one line.
    """
    fn = getattr(printer, "print_columns", None)
    if fn is not None:
        return fn(cells, bold=bold, scale=scale, invert=invert)
    return printer.print_text("  ".join(c[0] for c in cells if c[0]), bold=bold)


def _lr(printer: EscPosPrinter, left: str, right: str = "", *, bold: bool = False,
        scale: float = 1.0, invert: bool = False) -> bool:
    """``left`` at the left edge, ``right`` at the right edge."""
    return _row(printer, [(left, None, "left"), (right, None, "right")],
                bold=bold, scale=scale, invert=invert)


def _center(printer: EscPosPrinter, text: str, *, bold: bool = False, scale: float = 1.0) -> bool:
    return _row(printer, [(text, None, "center")], bold=bold, scale=scale)


def _arabic_line(printer: EscPosPrinter, text: str, *, bold: bool = False,
                 scale: float = 1.0) -> bool:
    """Arabic text, right-aligned (right-to-left)."""
    return _row(printer, [(text, None, "right")], bold=bold, scale=scale)


def _fmt_time(value: Any) -> str:
    """``2026-11-30 19:55:01`` -> ``2026-11-30  07:55 PM`` (12-hour clock)."""
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(text[:19] if "S" in fmt else text[:16], fmt)
        except ValueError:
            continue
        return _fmt_dt(dt)
    return text


def _fmt_dt(dt: datetime) -> str:
    hour12 = dt.hour % 12 or 12
    return f"{dt:%Y-%m-%d}  {hour12:02d}:{dt:%M} {'AM' if dt.hour < 12 else 'PM'}"


# ---------------------------------------------------------------------------
# Branding helpers
# ---------------------------------------------------------------------------

def _get_branding() -> dict[str, str]:
    """Return branding dict from restaurant.json."""
    info = get_restaurant_info()
    return {
        "name_ar": info.get("name_ar", ""),
        "name_en": info.get("name_en", ""),
        "slogan_ar": info.get("slogan_ar", ""),
        "receipt_footer": info.get("receipt_footer", ""),
    }


def _print_header(printer: EscPosPrinter, brand: dict[str, str]) -> bool:
    """Print the restaurant name. Returns True iff it printed."""
    return _center(printer, f"{brand['name_ar']} / {brand['name_en']}", bold=True)


def _print_copy_label(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Copies are explicit, including unpaid or cancelled historical orders."""
    if not order.get("is_copy"):
        return True
    ok = _center(printer, "نسخة / COPY", bold=True, scale=1.3)
    if order.get("status") == "cancelled":
        ok &= _center(printer, "طلب ملغي / CANCELLED", bold=True)
    if not order.get("is_paid"):
        ok &= _center(printer, "غير مدفوع / UNPAID", bold=True)
    return ok


def _format_invoice_number(order: dict[str, Any]) -> str:
    """M7: a daily-unique receipt number (e.g. ``20261126-0007``), not just
    the bare counter — the counter alone repeats every day."""
    invoice_no = order.get("invoice_no") or 0
    created_at = str(order.get("created_at") or "")
    date_part = created_at[:10].replace("-", "")
    if len(date_part) == 8 and date_part.isdigit():
        return f"{date_part}-{int(invoice_no):04d}"
    return str(invoice_no)


def _print_order_number(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """The order number, big, at the top of every receipt and driver sheet."""
    return _center(printer, f"Order NO: {_format_invoice_number(order)}", bold=True, scale=1.3)


def _print_meta(printer: EscPosPrinter, order: dict[str, Any], type_en: str, *,
                table: bool = False) -> bool:
    """Type + station, cashier, and the creation time (12-hour clock)."""
    ok = _lr(printer, type_en, f"Station: {order.get('cashier_slot', '')}")
    ok &= _lr(printer, f"Cashier: {order.get('cashier_name', '')}")
    when = _fmt_time(order.get("created_at"))
    right = f"Table: {order.get('table_no', '')}" if table else ""
    if when or right:
        ok &= _lr(printer, when, right)
    return ok


def _print_totals_breakdown(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """M7: show subtotal and the discount actually applied, not only the
    final total — the customer could not otherwise see what was deducted."""
    ok = True
    subtotal = order.get("subtotal", 0)
    if subtotal:
        ok &= _lr(printer, "Subtotal:", _fmt_money(subtotal))
    discount = order.get("discount_amount", 0)
    if discount:
        ok &= _lr(printer, "Discount:", f"-{_fmt_money(discount)}")
    online_fee = order.get("online_fee", 0)
    if online_fee:
        ok &= _lr(printer, "Online Fee:", _fmt_money(online_fee))
    return ok


def _print_tip_line(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """M8: the gratuity, printed on its own line after Paid/Change — never
    folded into the Subtotal/Discount/Total breakdown, which is revenue."""
    tip = order.get("tip_amount", 0)
    if not tip:
        return True
    return _lr(printer, "Tip:", _fmt_money(tip))


def _print_footer(printer: EscPosPrinter, brand: dict[str, str]) -> bool:
    """Print the branded footer. Returns True iff every line printed."""
    ok = _rule(printer)
    if brand["slogan_ar"]:
        ok &= _center(printer, brand["slogan_ar"])
    if brand["receipt_footer"]:
        ok &= _center(printer, brand["receipt_footer"])
    return ok


def _print_items_table(
    printer: EscPosPrinter,
    items: list[dict[str, Any]],
    *,
    show_prices: bool = True,
) -> bool:
    """Print item rows, one row per item. Returns True iff every row printed.

    Args:
        items: list of dicts with keys: product_name, quantity, unit_price,
               total_price, notes (optional).
        show_prices: False for kitchen tickets (no financial info).
    """
    ok = True
    if show_prices:
        t, pr, q, it = _ITEM_COLS
        ok &= _row(printer, [("Total", t, "right"), ("Price", pr, "right"),
                             ("Qty", q, "right"), ("Item", it, "right")])
        ok &= _rule(printer)
        for item in items:
            qty = int(item.get("quantity", 0))
            price = f"{item.get('unit_price', 0):.2f}"
            total = f"{item.get('total_price', 0):.2f}"
            name = item.get("product_name", "")
            ok &= _row(printer, [(total, t, "right"), (price, pr, "right"),
                                 (str(qty), q, "right"), (name, it, "right")])
            notes = item.get("notes", "")
            if notes:
                ok &= _arabic_line(printer, f"ملاحظة: {notes}")
    else:
        it, q = _KITCHEN_COLS
        ok &= _row(printer, [("Item", it, "right"), ("Qty", q, "right")])
        ok &= _rule(printer)
        for item in items:
            qty = int(item.get("quantity", 0))
            name = item.get("product_name", "")
            ok &= _row(printer, [(name, it, "right"), (str(qty), q, "right")],
                       bold=True, scale=_KITCHEN_SCALE)
            notes = item.get("notes", "")
            if notes:
                ok &= _arabic_line(printer, f"ملاحظة: {notes}")
    return ok


def _fmt_money(value) -> str:
    """Format a monetary value to 2 decimal places."""
    try:
        return f"{float(value):.2f}"
    except (TypeError, ValueError):
        return "0.00"


def _print_receipt(
    printer: EscPosPrinter,
    order: dict[str, Any],
    type_en: str,
    *,
    banner: str = "",
    customer: tuple[str, ...] = (),
    table: bool = False,
    delivery: bool = False,
) -> bool:
    """Shared compact layout of the four customer receipts.

    Brand, big order number, meta, one rule, optional customer block, the item
    table, totals, the dark Total bar, payment, footer. ``customer`` lists the
    customer fields to print (right-aligned Arabic), ``delivery`` adds the
    delivery fee (after the Total on a driver slip).
    """
    brand = _get_branding()
    ok = _print_header(printer, brand)
    ok &= _print_order_number(printer, order)
    ok &= _print_copy_label(printer, order)
    if banner:
        ok &= _center(printer, banner, bold=True)
    ok &= _print_meta(printer, order, type_en, table=table)
    ok &= _rule(printer)

    if customer:
        labels = {
            "name": ("العميل", "customer_name"),
            "phone": ("الهاتف", "customer_phone"),
            "address": ("العنوان", "customer_address"),
            "zone": ("المنطقة", "customer_zone"),
            "driver": ("المندوب", "driver_name"),
        }
        for field in customer:
            label, key = labels[field]
            value = order.get(key, "")
            if value:
                ok &= _arabic_line(printer, f"{label}: {value}")
        ok &= _rule(printer)

    ok &= _print_items_table(printer, order.get("items", []), show_prices=True)
    ok &= _rule(printer)

    ok &= _print_totals_breakdown(printer, order)
    service = order.get("service_amount", 0)
    if service:
        ok &= _lr(printer, "Service:", _fmt_money(service))
    slip = bool(order.get("driver_slip"))
    if delivery and not slip:
        ok &= _lr(printer, "Delivery Fee:", _fmt_money(order.get("delivery_fee", 0)))

    ok &= _lr(printer, "Total", _fmt_money(order.get("total", 0)), bold=True, scale=1.3, invert=True)
    if delivery and slip:
        # Driver slip reads like an invoice: total, then the delivery fee.
        # No Paid / Change lines (the order is still unpaid until settlement).
        ok &= _lr(printer, "Delivery Fee:", _fmt_money(order.get("delivery_fee", 0)))

    payment = PAYMENT_LABELS.get(order.get("payment_method", ""), order.get("payment_method", ""))
    ok &= _lr(printer, "Payment:", payment)
    if not (delivery and slip):
        ok &= _lr(printer, "Paid:", _fmt_money(order.get("amount_paid", 0)))
        ok &= _lr(printer, "Change:", _fmt_money(order.get("change_given", 0)))
    ok &= _print_tip_line(printer, order)

    ok &= _print_footer(printer, brand)
    ok &= printer.cut()
    return ok


# ===========================================================================
# 1-4. Customer receipts
# ===========================================================================

def print_dinein_receipt(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Print a dine-in customer receipt (True only if every step printed)."""
    return _print_receipt(printer, order, "Dine IN", table=True)


def print_delivery_receipt(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Print a delivery customer receipt / driver slip."""
    return _print_receipt(
        printer, order, "Delivery",
        customer=("name", "phone", "address", "zone", "driver"), delivery=True,
    )


def print_takeaway_receipt(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Print a takeaway customer receipt: same as dine-in without a table."""
    return _print_receipt(printer, order, "Takeaway", banner="TAKEAWAY - انتظار")


def print_pickup_receipt(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Print a pickup receipt: customer name + phone, no address or delivery fee."""
    return _print_receipt(
        printer, order, "Pickup",
        banner="PICKUP - استلام من المحل", customer=("name", "phone"),
    )


# ===========================================================================
# 5. Kitchen Ticket
# ===========================================================================

def print_kitchen_ticket(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Print a kitchen ticket — NO prices, NO customer info, NO totals.

    Order number is printed LARGE for easy identification.
    """
    order_type_key = order.get("order_type", "dine_in")
    labels = ORDER_TYPE_LABELS.get(order_type_key, {"ar": "", "en": ""})

    ok = True
    if order.get("is_reprint"):
        # The kitchen must see at once that this is not a new order to cook twice.
        ok &= _center(printer, "إعادة طباعة / REPRINT", bold=True, scale=1.3)
    ok &= _lr(printer, "", f"Station: {order.get('cashier_slot', '')}")
    type_line = f"{labels['en'].upper()} - {labels['ar']}" if labels["ar"] else labels["en"].upper()
    ok &= _center(printer, type_line, bold=True, scale=_KITCHEN_TYPE_SCALE)
    if order_type_key == "dine_in":
        ok &= _center(printer, f"Table: {order.get('table_no', '')}", bold=True,
                      scale=_KITCHEN_TABLE_SCALE)
    ok &= _center(printer, f"Order NO: {order.get('invoice_no', '')}", bold=True, scale=2.0)
    ok &= _lr(printer, f"Cashier: {order.get('cashier_name', '')}", "")
    ok &= _lr(printer, f"Print On: {_fmt_dt(datetime.now())}")
    ok &= _rule(printer)

    ok &= _print_items_table(printer, order.get("items", []), show_prices=False)
    ok &= printer.cut()
    return ok


# ===========================================================================
# 6. Amendment Kitchen Ticket (تابع)
# ===========================================================================

def print_amendment_ticket(
    printer: EscPosPrinter,
    order: dict[str, Any],
    changes: list[dict[str, Any]],
) -> bool:
    """Print an amendment kitchen ticket.

    No fixed section headers — changes are printed directly as they are.

    Args:
        order: The parent order (for invoice_no, cashier).
        changes: List of change dicts with keys:
            - product_name, quantity, notes (optional)
            Each item represents an actual change (add or remove).
    """
    ok = _center(printer, f"تابع - Order #{order.get('invoice_no', '')}", bold=True, scale=2.0)
    ok &= _lr(printer, f"Cashier: {order.get('cashier_name', '')}")
    ok &= _lr(printer, f"Print On: {_fmt_dt(datetime.now())}")
    ok &= _rule(printer)

    # Print changes directly — no section headers
    it, q = _KITCHEN_COLS
    for change in changes:
        qty = int(change.get("quantity", 0))
        name = change.get("product_name", "")
        ok &= _row(printer, [(name, it, "right"), (str(qty), q, "right")],
                   bold=True, scale=_KITCHEN_SCALE)
        notes = change.get("notes", "")
        if notes:
            ok &= _arabic_line(printer, f"ملاحظة: {notes}")

    ok &= printer.cut()
    return ok


# ===========================================================================
# 7. End-of-Day Sales Report
# ===========================================================================

def _fmt_hm(value: Any) -> str:
    """``19:18`` / ``19:18:05`` -> ``07:18 PM``; anything else is left as it is."""
    text = str(value or "").strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return f"{t.hour % 12 or 12:02d}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"
    return text


def _stat_row(printer: EscPosPrinter, label: str, count: Any, amount: str, *,
              bold: bool = False) -> bool:
    """``amount | count | label`` with the Arabic label on the right."""
    return _row(
        printer,
        [(amount, 0.34, "left"), (str(count) if count != "" else "", 0.18, "right"),
         (label, 0.48, "right")],
        bold=bold,
    )


def print_daily_sales_report(
    printer: EscPosPrinter,
    report: dict[str, Any],
    shift_period: dict[str, str] | None = None,
) -> bool:
    """Print the sales report of a shift or a calendar day.

    Args:
        report: From ReportService.generate_daily_sales(), optionally with
            ``payments`` (paid value per method), ``unpaid_total`` and
            ``expenses`` ({"items": [{description, amount}], "total": x}).
        shift_period: {"from_time": "08:00", "from_date": "...",
                       "to_time": "23:00", "to_date": "..."}.
    """
    now = datetime.now()
    ok = _center(printer, "اجمالي مبيعات", bold=True, scale=1.3)
    head = f"Report date: {report['date']}" if report.get("date") else ""
    shift = f"Shift: {report['shift_id']}" if report.get("shift_id") is not None else ""
    if head or shift:
        ok &= _lr(printer, head, shift)
    if shift_period:
        ok &= _lr(printer, f"{shift_period.get('from_date', '')}  {_fmt_hm(shift_period.get('from_time', ''))}", "من")
        ok &= _lr(printer, f"{shift_period.get('to_date', '')}  {_fmt_hm(shift_period.get('to_time', ''))}", "الى")
    elif not report.get("date"):
        ok &= _center(printer, "Report period unavailable")
    ok &= _lr(printer, f"Printed: {_fmt_dt(now)}")
    ok &= _rule(printer)

    ok &= _stat_row(printer, "نوع الاوردر", "عدد", "المبلغ")
    for entry in report.get("breakdown", []):
        t = entry.get("type", "")
        label = ORDER_TYPE_LABELS.get(t, {}).get("ar") or t
        ok &= _stat_row(printer, label, entry.get("count", 0), _fmt_money(entry.get("revenue", 0)))
    grand = report.get("grand_total", {})
    ok &= _rule(printer)
    ok &= _stat_row(printer, "الاجمالي", grand.get("count", 0),
                    _fmt_money(grand.get("revenue", 0)), bold=True)

    payments = report.get("payments")
    if payments:
        ok &= _rule(printer)
        ok &= _arabic_line(printer, "طرق الدفع", bold=True)
        for entry in payments:
            method = entry.get("method", "")
            label = entry.get("label") or PAYMENT_LABELS.get(method, method)
            ok &= _stat_row(printer, label, entry.get("count", 0),
                            _fmt_money(entry.get("revenue", 0)))

    expenses = report.get("expenses")
    if expenses is not None:
        ok &= _rule(printer)
        ok &= _arabic_line(printer, "المصروفات", bold=True)
        for item in expenses.get("items", []):
            ok &= _lr(printer, _fmt_money(item.get("amount", 0)), item.get("description") or "-")
        ok &= _stat_row(printer, "اجمالي المصروفات", "",
                        _fmt_money(expenses.get("total", 0)), bold=True)

    ok &= printer.cut()
    return ok


# ===========================================================================
# 8. Shift Transfer Report
# ===========================================================================

def print_shift_transfer_report(
    printer: EscPosPrinter,
    transfer: dict[str, Any],
) -> bool:
    """Print shift transfer report (mid-day cashier handover)."""
    now = datetime.now()

    ok = _center(printer, "تقرير تسليم وردية - Shift Transfer", bold=True)
    ok &= _lr(printer, _fmt_dt(now), now.strftime("%A"))
    ok &= _arabic_line(printer, f"من: {transfer.get('from_cashier', '')}")
    ok &= _arabic_line(printer, f"الى: {transfer.get('to_cashier', '')}")
    ok &= _rule(printer)

    ok &= _lr(printer, _fmt_money(transfer.get("total_sales", 0)), "اجمالي المبيعات")
    ok &= _lr(printer, f"-{_fmt_money(transfer.get('total_expenses', 0))}", "اجمالي المصروفات")
    ok &= _lr(printer, f"-{_fmt_money(transfer.get('pending_delivery', 0))}", "معلق دليفري")
    ok &= _lr(printer, f"-{_fmt_money(transfer.get('pending_dinein', 0))}", "معلق صالة")
    ok &= _lr(printer, f"-{_fmt_money(transfer.get('pending_kitchen', 0))}", "معلق مطبخ")
    ok &= _rule(printer)
    ok &= _lr(printer, _fmt_money(transfer.get("expected_cash", 0)), "المتوقع في الدرج",
              bold=True, scale=1.3, invert=True)
    ok &= printer.cut()
    return ok


# ===========================================================================
# 9. Driver Settlement Receipt
# ===========================================================================

def print_driver_settlement(
    printer: EscPosPrinter,
    settlement: dict[str, Any],
) -> bool:
    """Print a driver settlement receipt — one trip, or a batch of trips.

    Batch 17 item 5: when ``settlement["trips"]`` is present the receipt covers
    every ticked trip on ONE sheet, with a grand total at the bottom.
    """
    ok = _center(printer, "تسوية مندوب - Driver Settlement", bold=True)
    ok &= _arabic_line(printer, f"المندوب: {settlement.get('driver_name', '')}")

    # Order rows: Collected | Payment | Order Total | Invoice
    cols = (0.25, 0.22, 0.28, 0.25)

    def _order_block(orders) -> bool:
        good = _row(printer, [("Collected", cols[0], "right"), ("Payment", cols[1], "right"),
                              ("Total", cols[2], "right"), ("Invoice", cols[3], "right")])
        for order in orders:
            inv = order.get("invoice_no", "")
            total = _fmt_money(order.get("total", 0))
            payment = PAYMENT_LABELS.get(order.get("payment_method", ""), "")
            collected = _fmt_money(order.get("collected", 0))
            good &= _row(printer, [(collected, cols[0], "right"), (payment, cols[1], "right"),
                                   (total, cols[2], "right"), (f"#{inv}", cols[3], "right")])
        return good

    batch = settlement.get("trips")
    if batch:
        ok &= _lr(printer, f"{settlement.get('date', '')}",
                  f"عدد الرحلات: {settlement.get('trip_count', len(batch))}")
        for block in batch:
            ok &= _rule(printer)
            ok &= _lr(printer, f"{_fmt_money(block.get('cash', 0))}",
                      f"الرحلة: #{block.get('trip_number', '')}")
            ok &= _order_block(block.get("orders", []))
        ok &= _rule(printer)
    else:
        ok &= _lr(printer, f"{settlement.get('date', '')}",
                  f"الرحلة: #{settlement.get('trip_number', '')}")
        ok &= _rule(printer)
        ok &= _order_block(settlement.get("orders", []))
        ok &= _rule(printer)

    ok &= _lr(printer, _fmt_money(settlement.get("cash_collected", 0)), "اجمالي الكاش")
    ok &= _lr(printer, _fmt_money(settlement.get("delivery_fees", 0)), "عمولة التوصيل")
    ok &= _lr(printer, _fmt_money(settlement.get("cash_collected", 0)), "المبلغ المطلوب تسليمه",
              bold=True, scale=1.3, invert=True)
    ok &= printer.cut()
    return ok


# ===========================================================================
# 10. End-of-Day Driver Summary
# ===========================================================================

def print_driver_summary(
    printer: EscPosPrinter,
    summary: dict[str, Any],
) -> bool:
    """Print the daily driver summary (all drivers who worked)."""
    ok = _center(printer, "ملخص المناديب - Driver Summary", bold=True)
    ok &= _lr(printer, f"{summary.get('date', '')}", "التاريخ")
    ok &= _rule(printer)

    cols = (0.25, 0.18, 0.17, 0.40)
    ok &= _row(printer, [("Fees", cols[0], "right"), ("Orders", cols[1], "right"),
                         ("Trips", cols[2], "right"), ("Driver", cols[3], "right")])
    for driver in summary.get("drivers", []):
        ok &= _row(printer, [
            (_fmt_money(driver.get("total_fees", 0)), cols[0], "right"),
            (str(driver.get("order_count", 0)), cols[1], "right"),
            (str(driver.get("trip_count", 0)), cols[2], "right"),
            (str(driver.get("driver_name", "")), cols[3], "right"),
        ])
    ok &= _rule(printer)
    ok &= _lr(printer, _fmt_money(summary.get("total_fees", 0)), "اجمالي عمولات المناديب",
              bold=True, scale=1.3, invert=True)
    ok &= printer.cut()
    return ok


# ===========================================================================
# 11. Driver end-of-day settlement sheet (orders counted by delivery fee)
# ===========================================================================

def print_driver_day_sheet(
    printer: EscPosPrinter,
    sheet: dict[str, Any],
) -> bool:
    """Print the driver's end-of-day settlement: order count per delivery fee."""
    ok = _center(printer, "تسوية آخر اليوم - Driver Day Settlement", bold=True)
    ok &= _arabic_line(printer, f"السائق: {sheet.get('driver_name', '')}")
    if sheet.get("driver_phone"):
        ok &= _arabic_line(printer, f"التليفون: {sheet.get('driver_phone')}")
    ok &= _lr(printer, f"{sheet.get('settlement_date', '')}", "التاريخ")
    ok &= _lr(printer, f"{sheet.get('trip_count', 0)}", "الرحلات")
    ok &= _lr(printer, f"{sheet.get('order_count', 0)}", "الأوردرات")
    ok &= _rule(printer)
    cols = (0.30, 0.30, 0.40)
    ok &= _row(printer, [("الاجمالي", cols[0], "right"), ("الاوردرات", cols[1], "right"),
                         ("رسم التوصيل", cols[2], "right")])
    for row in sheet.get("fee_breakdown", []):
        ok &= _row(printer, [
            (_fmt_money(row.get("subtotal", 0)), cols[0], "right"),
            (str(row.get("order_count", 0)), cols[1], "right"),
            (_fmt_money(row.get("fee", 0)), cols[2], "right"),
        ])
    ok &= _rule(printer)
    ok &= _lr(printer, _fmt_money(sheet.get("total_delivery_fees", 0)), "إجمالي رسوم التوصيل",
              bold=True, scale=1.3, invert=True)
    ok &= _arabic_line(printer, "توقيع السائق: ______________")
    ok &= printer.cut()
    return ok


# ===========================================================================
# Template dispatcher
# ===========================================================================

RECEIPT_PRINTERS = {
    "dine_in": print_dinein_receipt,
    "takeaway": print_takeaway_receipt,
    "delivery": print_delivery_receipt,
    "pickup": print_pickup_receipt,
}


def print_customer_receipt(printer: EscPosPrinter, order: dict[str, Any]) -> bool:
    """Auto-select the correct receipt template based on order type."""
    order_type = order.get("order_type", "dine_in")
    template_fn = RECEIPT_PRINTERS.get(order_type)
    if template_fn is None:
        return False
    return template_fn(printer, order)

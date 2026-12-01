"""
Report service — data generation for daily, shift, monthly, and yearly reports.

All methods return plain dicts/dataclasses — NO print formatting here.
Print formatting is handled by receipt_templates.py in infrastructure.
Data is permanent — nothing deleted on shift close.

B-10 business-date pattern:
  Daily reports for the *current shift* should use generate_*_for_shift()
  methods which filter by shift_id (correct for midnight-spanning shifts).
  Calendar-date methods (generate_daily_sales etc.) remain for historical
  reporting where a shift_id is not available.

H16 — a report shows EITHER a shift OR a calendar day, never a mix:
  * shift report  → everything filtered by shift_id; its date is the shift's
    business date (the day it was opened).
  * day report    → everything filtered by DATE(created_at); no shift totals.
  ReportsController enforces this; asking for both at once is an error.
"""

from __future__ import annotations

from datetime import date
from typing import Any

_CSV_INJECTION_CHARS = frozenset("=+-@\t\r")


def _sanitize_csv_cell(value: str) -> str:
    """Prefix free-text cells that start with a spreadsheet formula trigger with
    a single quote so they are treated as literal text by Excel / LibreOffice.
    Only apply to free-text columns (names, reasons) — not numeric amounts."""
    if value and value[0] in _CSV_INJECTION_CHARS:
        return "'" + value
    return value

from broast_pos.data.repositories.delivery_repository import DeliveryRepository
from broast_pos.data.repositories.financial_repository import FinancialRepository
from broast_pos.data.repositories.order_repository import OrderRepository


class ReportService:
    """Generate structured report data for display and printing."""

    def __init__(
        self,
        order_repo: OrderRepository | None = None,
        financial_repo: FinancialRepository | None = None,
        delivery_repo: DeliveryRepository | None = None,
    ) -> None:
        self._orders = order_repo or OrderRepository()
        self._financial = financial_repo or FinancialRepository()
        self._delivery = delivery_repo or DeliveryRepository()

    # ------------------------------------------------------------------
    # Daily reports
    # ------------------------------------------------------------------

    def generate_daily_sales(self, target_date: date | None = None) -> dict:
        """Order type breakdown — count + revenue per type.

        Matches the receipt photo format:
          صالة: count × total
          تيك اواي: count × total
          دليفري: count × total
          استلام محل: count × total
          Grand total: count × total

        Returns:
            {
                "date": "2024-01-15",
                "breakdown": [
                    {"type": "صالة", "count": 15, "revenue": 2500.0},
                    ...
                ],
                "grand_total": {"count": 85, "revenue": 12500.0}
            }
        """
        d = (target_date or date.today()).isoformat()
        orders = self._orders.get_completed_for_date(d)

        type_map: dict[str, dict[str, Any]] = {}
        for order in orders:
            t = order.order_type.value if hasattr(order.order_type, "value") else str(order.order_type)
            if t not in type_map:
                type_map[t] = {"type": t, "count": 0, "revenue": 0.0}
            type_map[t]["count"] += 1
            type_map[t]["revenue"] += order.total

        breakdown = list(type_map.values())
        grand_count = sum(b["count"] for b in breakdown)
        grand_revenue = sum(b["revenue"] for b in breakdown)

        return {
            "date": d,
            "breakdown": breakdown,
            "grand_total": {
                "count": grand_count,
                "revenue": round(grand_revenue, 2),
            },
        }

    def _payment_bucket(self, order) -> str | None:
        """Paid method or a separate unpaid-receivable bucket.

        Selecting CASH for a delivery is not evidence of payment. These
        reports are scoped by order creation date/shift, not cash-flow dates.
        """
        if not order.is_paid:
            return "unpaid"
        pm = order.payment_method
        return pm.value if hasattr(pm, "value") else (str(pm) if pm else "unpaid")

    def _payment_parts(self, order) -> list[dict]:
        """Mixed-payment parts of an order ([] for single-method orders)."""
        try:
            rows = self._orders._db.fetch_all(
                "SELECT method, amount FROM order_payments WHERE order_id = ?",
                (order.id,),
            )
        except Exception:
            return []
        return [{"method": r["method"], "amount": r["amount"]} for r in rows]

    def generate_payment_breakdown(
        self, target_date: date | None = None,
    ) -> dict:
        """Paid order value by method, with unpaid receivables kept separate.

        ``total`` excludes the ``unpaid`` bucket; ``unpaid_total`` exposes it
        separately. All values follow order creation date, not payment date
        or the cash ledger's physical movement. Booked sales remain unchanged.

        Returns:
            {
                "date": "...",
                "payments": [
                    {"method": "cash", "count": 50, "revenue": 8000.0},
                    {"method": "visa", "count": 20, "revenue": 3000.0},
                    {"method": "online", "count": 15, "revenue": 1500.0},
                ],
                "total": 12500.0,
            }
        """
        d = (target_date or date.today()).isoformat()
        orders = self._orders.get_completed_for_date(d)

        method_map: dict[str, dict[str, Any]] = {}
        fee_count = {5: 0, 10: 0}
        fee_total = 0.0
        for order in orders:
            # Item 8: orders paid online carry a +5 / +10 fee inside their total.
            if order.is_paid and order.payment_method is not None \
                    and order.payment_method.value == "online":
                fee = order.online_fee
                if fee > 0:
                    fee_count[5 if fee <= 5.0 else 10] += 1
                    fee_total += fee
            # Open dine-in tables (confirmed but not yet paid) have no
            # payment_method yet. Decide how such orders are treated here.
            bucket = self._payment_bucket(order)
            if bucket is None:
                continue
            parts = self._payment_parts(order) if bucket != "unpaid" else []
            if parts:
                # Mixed payment: each method gets only the amount it took.
                for part in parts:
                    entry = method_map.setdefault(
                        part["method"], {"method": part["method"], "count": 0, "revenue": 0.0})
                    entry["count"] += 1
                    entry["revenue"] += part["amount"]
                continue
            if bucket not in method_map:
                method_map[bucket] = {"method": bucket, "count": 0, "revenue": 0.0}
            method_map[bucket]["count"] += 1
            method_map[bucket]["revenue"] += order.total

        payments = list(method_map.values())

        return {
            "date": d,
            "payments": payments,
            "total": round(sum(p["revenue"] for p in payments if p["method"] != "unpaid"), 2),
            "unpaid_total": round(sum(p["revenue"] for p in payments if p["method"] == "unpaid"), 2),
            "online_fees": {
                "count_5": fee_count[5],
                "count_10": fee_count[10],
                "total": round(fee_total, 2),
            },
            "basis": "order_created",
        }

    def generate_cancelled_orders(
        self, target_date: date | None = None,
    ) -> dict:
        """Cancelled orders count + reasons.

        Returns:
            {
                "date": "...",
                "count": 3,
                "orders": [
                    {"order_id": 45, "reason": "...", "cancelled_by": "..."},
                    ...
                ],
            }
        """
        d = (target_date or date.today()).isoformat()
        orders = self._orders.get_cancelled_for_date(d)

        items = []
        for o in orders:
            items.append({
                "order_id": o.id,
                "invoice_no": o.invoice_no,
                "total": o.total,
                "reason": o.cancel_reason or "",
                "cancelled_by": o.cancelled_by_name or "",
            })

        return {
            "date": d,
            "count": len(items),
            "orders": items,
        }

    def generate_product_sales(
        self, target_date: date | None = None,
    ) -> list[dict]:
        """Qty sold per product, sorted by popularity (highest first).

        Returns:
            [
                {"product_name": "...", "quantity": 45, "revenue": 1350.0},
                ...
            ]
        """
        d = (target_date or date.today()).isoformat()
        return self._orders.get_product_sales_for_date(d)

    def generate_driver_summary(
        self, target_date: date | None = None,
    ) -> list[dict]:
        """Per-driver trip/order/fee totals for the day.

        Returns:
            [
                {"driver_id": 5, "driver_name": "...", "trip_count": 8,
                 "order_count": 15, "total_fees": 120.0},
                ...
            ]
        """
        d = (target_date or date.today()).isoformat()
        return self._delivery.get_daily_summary(d)

    # ------------------------------------------------------------------
    # B-10: Shift-based daily reports (correct business date)
    # ------------------------------------------------------------------

    def generate_daily_sales_for_shift(self, shift_id: int) -> dict:
        """Order type breakdown for a specific shift (B-10 shift-based).

        Use this for the *current* or *just-closed* shift report instead of
        generate_daily_sales(). Correct for midnight-spanning shifts.

        Returns same structure as generate_daily_sales().
        """
        business_date = self._orders.get_shift_business_date(shift_id) or ""
        orders = self._orders.get_completed_for_shift(shift_id)

        type_map: dict[str, dict] = {}
        for order in orders:
            t = order.order_type.value if hasattr(order.order_type, "value") else str(order.order_type)
            if t not in type_map:
                type_map[t] = {"type": t, "count": 0, "revenue": 0.0}
            type_map[t]["count"] += 1
            type_map[t]["revenue"] += order.total

        breakdown = list(type_map.values())
        grand_count = sum(b["count"] for b in breakdown)
        grand_revenue = sum(b["revenue"] for b in breakdown)

        return {
            "date": business_date,
            "shift_id": shift_id,
            "breakdown": breakdown,
            "grand_total": {
                "count": grand_count,
                "revenue": round(grand_revenue, 2),
            },
        }

    def generate_payment_breakdown_for_shift(self, shift_id: int) -> dict:
        """Paid methods and unpaid receivables for one order shift.

        Returns the same paid-only total/unpaid_total structure as the day API.
        """
        business_date = self._orders.get_shift_business_date(shift_id) or ""
        orders = self._orders.get_completed_for_shift(shift_id)

        method_map: dict[str, dict] = {}
        for order in orders:
            method = self._payment_bucket(order)
            if method is None:
                continue
            parts = self._payment_parts(order) if method != "unpaid" else []
            if parts:
                # Mixed payment: each method gets only the amount it took
                # (same rule as the day report and the sheet).
                for part in parts:
                    entry = method_map.setdefault(
                        part["method"], {"method": part["method"], "count": 0, "revenue": 0.0})
                    entry["count"] += 1
                    entry["revenue"] += part["amount"]
                continue
            if method not in method_map:
                method_map[method] = {"method": method, "count": 0, "revenue": 0.0}
            method_map[method]["count"] += 1
            method_map[method]["revenue"] += order.total

        payments = list(method_map.values())
        return {
            "date": business_date,
            "shift_id": shift_id,
            "payments": payments,
            "total": round(sum(p["revenue"] for p in payments if p["method"] != "unpaid"), 2),
            "unpaid_total": round(sum(p["revenue"] for p in payments if p["method"] == "unpaid"), 2),
            "basis": "order_created",
        }

    def generate_cancellations_for_shift(self, shift_id: int) -> dict:
        """Cancelled orders for a specific shift (B-10 shift-based).

        Returns same structure as generate_cancellations().
        """
        business_date = self._orders.get_shift_business_date(shift_id) or ""
        orders = self._orders.get_cancelled_for_shift(shift_id)

        items = [
            {
                "order_id": o.id,
                "invoice_no": o.invoice_no,
                "total": o.total,
                "reason": o.cancel_reason or "",
                "cancelled_by": o.cancelled_by_name or "",
            }
            for o in orders
        ]
        return {
            "date": business_date,
            "shift_id": shift_id,
            "count": len(items),
            "orders": items,
        }

    def generate_refunds(self, target_date: date | None = None) -> dict:
        """Refunded orders of a date. They are excluded from every revenue figure."""
        d = (target_date or date.today()).isoformat()
        return self._refunds_dict(self._orders.get_refunded_for_date(d), {"date": d})

    def generate_refunds_for_shift(self, shift_id: int) -> dict:
        """Refunded orders of a shift. They are excluded from every revenue figure."""
        business_date = self._orders.get_shift_business_date(shift_id) or ""
        return self._refunds_dict(self._orders.get_refunded_for_shift(shift_id),
                                  {"date": business_date, "shift_id": shift_id})

    @staticmethod
    def _refunds_dict(orders, head: dict) -> dict:
        items = [
            {"order_id": o.id, "invoice_no": o.invoice_no, "total": o.total,
             "refunded_at": o.refunded_at}
            for o in orders
        ]
        return {**head, "count": len(items),
                "total": round(sum(i["total"] or 0 for i in items), 2), "orders": items}

    def generate_driver_summary_for_shift(self, shift_id: int) -> list[dict]:
        """Per-driver trip/order/fee totals for one shift (H16).

        Same structure as generate_driver_summary(), limited to trips that
        carry orders of this shift.
        """
        return self._delivery.get_all_drivers_shift_summary(shift_id)

    def generate_product_sales_for_shift(self, shift_id: int) -> list[dict]:
        """Qty sold per product for a shift, sorted by popularity (B-10).

        Returns same structure as generate_product_sales().
        """
        return self._orders.get_product_sales_for_shift(shift_id)

    def generate_shift_revenue(self, shift_id: int) -> float:
        """Total paid revenue for a shift (B-10 shift-based).

        Returns only is_paid=1, non-cancelled orders — correct for
        reconciliation (excludes in-transit, pending kitchen, etc.).
        """
        return self._orders.get_daily_revenue_for_shift(shift_id)


    def generate_shift_transfer(self, shift_id: int) -> dict:
        """Snapshot at transfer: sales, expenses, pending, expected cash."""
        summary = self._financial.get_shift_summary(shift_id)
        return {
            "shift_id": shift_id,
            "total_sales": summary.total_sales,
            "total_expenses": summary.total_expenses,
            "pending_delivery": summary.pending_delivery,
            "pending_dinein": summary.pending_dinein,
            "pending_kitchen": summary.pending_kitchen,
            "expected_cash": summary.expected_cash,
        }

    def generate_shift_close(self, shift_id: int) -> dict:
        """Final summary for end of day — same data as transfer but final."""
        return self.generate_shift_transfer(shift_id)

    # ------------------------------------------------------------------
    # Monthly reports
    # ------------------------------------------------------------------

    def generate_monthly_summary(self, year: int, month: int) -> dict:
        """Total sales + expenses + daily breakdown for a month.

        Returns:
            {
                "year": 2024, "month": 1,
                "total_sales": 250000.0,
                "total_expenses": 15000.0,
                "daily": [{"date": "2024-01-01", "sales": 8000, "expenses": 500}, ...]
            }
        """
        days_data = []
        total_sales = 0.0
        total_expenses = 0.0

        # Iterate all days in the month
        import calendar
        _, num_days = calendar.monthrange(year, month)

        for day in range(1, num_days + 1):
            d = date(year, month, day).isoformat()
            daily_sales = self._orders.get_daily_revenue(d)
            daily_expenses = self._financial.get_daily_expenses_total(d)

            days_data.append({
                "date": d,
                "sales": round(daily_sales, 2),
                "expenses": round(daily_expenses, 2),
            })
            total_sales += daily_sales
            total_expenses += daily_expenses

        return {
            "year": year,
            "month": month,
            "total_sales": round(total_sales, 2),
            "total_expenses": round(total_expenses, 2),
            "daily": days_data,
        }

    def generate_monthly_bestsellers(
        self, year: int, month: int, limit: int = 20,
    ) -> list[dict]:
        """Top products by quantity sold for a month.

        Returns:
            [{"product_name": "...", "quantity": 320, "revenue": 9600.0}, ...]
        """
        start = date(year, month, 1).isoformat()
        import calendar
        _, num_days = calendar.monthrange(year, month)
        end = date(year, month, num_days).isoformat()

        return self._orders.get_product_sales_for_range(start, end, limit)

    def generate_monthly_expenses(self, year: int, month: int) -> dict:
        """Expense breakdown by category for a month.

        Returns:
            {
                "year": 2024, "month": 1,
                "categories": {
                    "delivery_fees": 5000.0,
                    "supplies": 3000.0,
                    "other": 2000.0,
                },
                "total": 10000.0,
            }
        """
        start = date(year, month, 1).isoformat()
        import calendar
        _, num_days = calendar.monthrange(year, month)
        end = date(year, month, num_days).isoformat()

        breakdown = self._financial.get_expenses_by_category(start, end)
        return {
            "year": year,
            "month": month,
            "categories": breakdown,
            "total": round(sum(breakdown.values()), 2),
        }

    # ------------------------------------------------------------------
    # Yearly reports
    # ------------------------------------------------------------------

    def generate_yearly_summary(self, year: int) -> dict:
        """12-month sales + expenses overview.

        Returns:
            {
                "year": 2024,
                "total_sales": 3000000.0,
                "total_expenses": 180000.0,
                "months": [{"month": 1, "sales": 250000, "expenses": 15000}, ...]
            }
        """
        months_data = []
        total_sales = 0.0
        total_expenses = 0.0

        for m in range(1, 13):
            monthly = self.generate_monthly_summary(year, m)
            months_data.append({
                "month": m,
                "sales": monthly["total_sales"],
                "expenses": monthly["total_expenses"],
            })
            total_sales += monthly["total_sales"]
            total_expenses += monthly["total_expenses"]

        return {
            "year": year,
            "total_sales": round(total_sales, 2),
            "total_expenses": round(total_expenses, 2),
            "months": months_data,
        }

    def generate_yearly_bestsellers(
        self, year: int, limit: int = 20,
    ) -> list[dict]:
        """Top products for the entire year."""
        start = date(year, 1, 1).isoformat()
        end = date(year, 12, 31).isoformat()
        return self._orders.get_product_sales_for_range(start, end, limit)

    # ------------------------------------------------------------------
    # CSV export (M10)
    # ------------------------------------------------------------------

    SALES_CSV_HEADER = (
        "invoice_no", "order_type", "status", "table_no",
        "subtotal", "discount_amount", "delivery_fee", "total",
        "tip_amount", "amount_paid", "change_given",
        "payment_method", "is_paid", "is_refunded", "refunded_at",
        "customer_name", "cancel_reason", "created_at", "paid_at", "cashier",
    )

    def export_sales_csv(self, start_date: date, end_date: date) -> str:
        """Render completed/cancelled orders between two dates (inclusive)
        as CSV text, one row per order, oldest first."""
        import csv
        import io

        orders = self._orders.get_finished_for_range(
            start_date.isoformat(), end_date.isoformat(),
        )
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(self.SALES_CSV_HEADER)
        for order in orders:
            writer.writerow([
                order.invoice_no,
                order.order_type.value,
                order.status.value,
                order.table_no or "",
                f"{order.subtotal:.2f}",
                f"{order.discount_amount:.2f}",
                f"{order.delivery_fee:.2f}",
                f"{order.total:.2f}",
                f"{order.tip_amount:.2f}",
                f"{order.amount_paid:.2f}",
                f"{order.change_given:.2f}",
                order.payment_method.value if order.payment_method else "",
                order.is_paid,
                order.is_refunded,
                order.refunded_at or "",
                _sanitize_csv_cell(order.customer_name or ""),
                _sanitize_csv_cell(order.cancel_reason or ""),
                order.created_at or "",
                order.paid_at or "",
                _sanitize_csv_cell(order.created_by_name or ""),
            ])
        return buffer.getvalue()

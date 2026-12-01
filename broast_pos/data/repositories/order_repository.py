"""
Order repository — all order-related database queries.

Handles order + items as a unit. No modifier joins — items are self-contained.
"""

from __future__ import annotations

import sqlite3

from broast_pos.core.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    OrderType,
    PaymentMethod,
)
from broast_pos.data.repositories.base_repository import BaseRepository


def _now_local() -> str:
    """Local wall-clock time in the same format as SQLite's datetime('now','localtime')."""
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class OrderRepository(BaseRepository[Order]):
    """CRUD and query operations for orders and their items."""

    # ------------------------------------------------------------------
    # Core contract
    # ------------------------------------------------------------------

    def get_by_id(self, entity_id: int) -> Order | None:
        row = self._db.fetch_one("SELECT * FROM orders WHERE id = ?", (entity_id,))
        if row is None:
            return None
        order = self._row_to_order(row)
        order.items = self._load_items(entity_id)
        return order

    def save(self, entity: Order) -> Order:
        original_id = entity.id
        try:
            with self._db.transaction():
                if entity.id is None:
                    return self._insert(entity)
                return self._update(entity)
        except sqlite3.IntegrityError as exc:
            entity.id = original_id
            if "active_dine_in_table_occupied" in str(exc):
                raise ValueError("الطاولة مشغولة بطلب آخر؛ افتح الطلب الحالي لإضافة العناصر") from exc
            raise
        except BaseException:
            # A failed insert must remain retryable, not point at a rolled-back ID.
            entity.id = original_id
            raise

    def delete(self, entity_id: int) -> None:
        """Soft-delete: cancel the order (orders don't have is_active)."""
        self._db.execute(
            "UPDATE orders SET status = ? WHERE id = ?",
            (OrderStatus.CANCELLED.value, entity_id),
        )

    # ------------------------------------------------------------------
    # Query methods
    # ------------------------------------------------------------------

    def get_by_invoice(self, invoice_no: int, shift_id: int) -> Order | None:
        """Lookup order by invoice number within a shift."""
        row = self._db.fetch_one(
            "SELECT * FROM orders WHERE invoice_no = ? AND shift_id = ?",
            (invoice_no, shift_id),
        )
        if row is None:
            return None
        order = self._row_to_order(row)
        order.items = self._load_items(order.id)
        return order

    def get_by_table(self, table_number: int) -> Order | None:
        """Load the active dine-in order for a table."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE table_no = ? AND order_type = 'dine_in'
                 AND status NOT IN ('completed', 'cancelled')
               ORDER BY created_at DESC LIMIT 2""",
            (table_number,),
        )
        if len(rows) > 1:
            raise ValueError("توجد طلبات مفتوحة متعددة لهذه الطاولة؛ راجعها من قائمة الطلبات")
        if not rows:
            return None
        order = self._row_to_order(rows[0])
        order.items = self._load_items(order.id)
        return order

    def get_active_orders(self) -> list[Order]:
        """All non-completed, non-cancelled orders."""
        rows = self._db.fetch_all(
            "SELECT * FROM orders WHERE status NOT IN ('completed', 'cancelled') ORDER BY created_at"
        )
        return self._rows_to_orders_with_items(rows)

    def get_active_by_type(self, order_type: OrderType) -> list[Order]:
        """Active orders filtered by type (for tracking views)."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE order_type = ? AND status NOT IN ('completed', 'cancelled')
               ORDER BY created_at""",
            (order_type.value,),
        )
        return self._rows_to_orders_with_items(rows)

    def get_unassigned_deliveries(self) -> list[Order]:
        """Delivery orders not yet assigned to a driver (from both cashiers)."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE order_type = 'delivery' AND driver_id IS NULL
                 AND status NOT IN ('completed', 'cancelled')
               ORDER BY created_at"""
        )
        return self._rows_to_orders_with_items(rows)

    def get_today_orders(self) -> list[Order]:
        """All orders created today (current shift)."""
        rows = self._db.fetch_all(
            "SELECT * FROM orders WHERE DATE(created_at) = DATE('now', 'localtime') ORDER BY created_at"
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_orders_for_report(self, date_str: str) -> list[Order]:
        """Non-cancelled orders for a specific date (YYYY-MM-DD)."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE DATE(created_at) = ? AND status != 'cancelled' AND is_refunded = 0
               ORDER BY invoice_no""",
            (date_str,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_orders_for_trip(self, order_ids: list[int]) -> list[Order]:
        """Load multiple orders by ID list (for trip details)."""
        if not order_ids:
            return []
        placeholders = ",".join("?" for _ in order_ids)
        rows = self._db.fetch_all(
            f"SELECT * FROM orders WHERE id IN ({placeholders}) ORDER BY invoice_no",
            tuple(order_ids),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    # ------------------------------------------------------------------
    # Report query methods (used by ReportService)
    # ------------------------------------------------------------------

    def get_completed_for_date(self, date_str: str) -> list[Order]:
        """Non-cancelled orders for a date — alias for get_orders_for_report."""
        return self.get_orders_for_report(date_str)

    def get_finished_for_date(self, date_str: str) -> list[Order]:
        """Completed or cancelled orders for a date (archive/history).

        Newest first (by payment time, falling back to creation time).
        """
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE DATE(created_at) = ? AND status IN ('completed', 'cancelled')
               ORDER BY COALESCE(paid_at, created_at) DESC, invoice_no DESC""",
            (date_str,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_finished_for_range(self, start_date: str, end_date: str) -> list[Order]:
        """Completed or cancelled orders between two dates (inclusive), oldest first.

        Used for CSV sales export (M10).
        """
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE DATE(created_at) BETWEEN ? AND ? AND status IN ('completed', 'cancelled')
               ORDER BY COALESCE(paid_at, created_at), invoice_no""",
            (start_date, end_date),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_cancelled_for_date(self, date_str: str) -> list[Order]:
        """Cancelled orders for a specific date (YYYY-MM-DD)."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE DATE(created_at) = ? AND status = 'cancelled'
               ORDER BY invoice_no""",
            (date_str,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_product_sales_for_date(self, date_str: str) -> list:
        """Qty sold per product for a date, sorted by popularity (highest first).

        Returns:
            [{"product_name": "...", "quantity": 45, "revenue": 1350.0}, ...]
        """
        rows = self._db.fetch_all(
            """SELECT oi.product_name,
                      SUM(oi.quantity) AS quantity,
                      COALESCE(SUM(oi.total_price), 0) AS revenue
               FROM order_items oi
               JOIN orders o ON o.id = oi.order_id
               WHERE DATE(o.created_at) = ? AND o.status != 'cancelled' AND o.is_refunded = 0
               GROUP BY oi.product_name
               ORDER BY quantity DESC""",
            (date_str,),
        )
        return [
            {
                "product_name": r["product_name"],
                "quantity": r["quantity"],
                "revenue": r["revenue"],
            }
            for r in rows
        ]

    def get_daily_revenue(self, date_str: str) -> float:
        """Total revenue for a date: paid, non-cancelled orders only."""
        row = self._db.fetch_one(
            """SELECT COALESCE(SUM(total), 0) AS revenue
               FROM orders
               WHERE DATE(created_at) = ? AND status != 'cancelled'
                 AND is_paid = 1 AND is_refunded = 0""",
            (date_str,),
        )
        return row["revenue"] if row else 0.0

    def get_product_sales_for_range(
        self, start_date: str, end_date: str, limit: int = 20,
    ) -> list:
        """Qty sold per product for a date range (paid orders only), sorted by popularity.

        Args:
            start_date: YYYY-MM-DD inclusive start.
            end_date: YYYY-MM-DD inclusive end.
            limit: Max products to return.

        Returns:
            [{"product_name": "...", "quantity": 320, "revenue": 9600.0}, ...]
        """
        rows = self._db.fetch_all(
            """SELECT oi.product_name,
                      SUM(oi.quantity) AS quantity,
                      COALESCE(SUM(oi.total_price), 0) AS revenue
               FROM order_items oi
               JOIN orders o ON o.id = oi.order_id
               WHERE DATE(o.created_at) BETWEEN ? AND ?
                 AND o.status != 'cancelled'
                 AND o.is_paid = 1 AND o.is_refunded = 0
               GROUP BY oi.product_name
               ORDER BY quantity DESC
               LIMIT ?""",
            (start_date, end_date, limit),
        )
        return [
            {
                "product_name": r["product_name"],
                "quantity": r["quantity"],
                "revenue": r["revenue"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # B-10: Shift-based report queries (correct business date)
    # ------------------------------------------------------------------

    def get_completed_for_shift(self, shift_id: int) -> list[Order]:
        """Non-cancelled orders for a specific shift.

        B-10: Use this instead of get_completed_for_date() when you have a
        shift_id — this correctly handles midnight-spanning shifts where
        DATE(created_at) would split the shift across two calendar days.
        """
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE shift_id = ? AND status != 'cancelled' AND is_refunded = 0
               ORDER BY invoice_no""",
            (shift_id,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_refunded_for_date(self, date_str: str) -> list[Order]:
        """Refunded orders created on a date — reported apart from revenue."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE DATE(created_at) = ? AND is_refunded = 1
               ORDER BY invoice_no""",
            (date_str,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_refunded_for_shift(self, shift_id: int) -> list[Order]:
        """Refunded orders of a shift — reported apart from revenue."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE shift_id = ? AND is_refunded = 1
               ORDER BY invoice_no""",
            (shift_id,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_cancelled_for_shift(self, shift_id: int) -> list[Order]:
        """Cancelled orders for a specific shift (B-10 shift-based variant)."""
        rows = self._db.fetch_all(
            """SELECT * FROM orders
               WHERE shift_id = ? AND status = 'cancelled'
               ORDER BY invoice_no""",
            (shift_id,),
        )
        return [self._row_to_order_with_items(r) for r in rows]

    def get_product_sales_for_shift(self, shift_id: int) -> list:
        """Qty sold per product for a shift, sorted by popularity (B-10).

        Returns:
            [{"product_name": "...", "quantity": 45, "revenue": 1350.0}, ...]
        """
        rows = self._db.fetch_all(
            """SELECT oi.product_name,
                      SUM(oi.quantity) AS quantity,
                      COALESCE(SUM(oi.total_price), 0) AS revenue
               FROM order_items oi
               JOIN orders o ON o.id = oi.order_id
               WHERE o.shift_id = ? AND o.status != 'cancelled' AND o.is_refunded = 0
               GROUP BY oi.product_name
               ORDER BY quantity DESC""",
            (shift_id,),
        )
        return [
            {
                "product_name": r["product_name"],
                "quantity": r["quantity"],
                "revenue": r["revenue"],
            }
            for r in rows
        ]

    def get_daily_revenue_for_shift(self, shift_id: int) -> float:
        """Total paid revenue for a shift (B-10 shift-based variant)."""
        row = self._db.fetch_one(
            """SELECT COALESCE(SUM(total), 0) AS revenue
               FROM orders
               WHERE shift_id = ? AND is_paid = 1
                 AND status != 'cancelled' AND is_refunded = 0""",
            (shift_id,),
        )
        return row["revenue"] if row else 0.0

    def get_shift_business_date(self, shift_id: int) -> str | None:
        """Return the business date (YYYY-MM-DD) for a shift.

        Business date = DATE(shifts.opened_at) — the calendar date on which
        the shift was opened. All orders in this shift belong to this date
        for reporting purposes, regardless of when they were created.
        """
        row = self._db.fetch_one(
            "SELECT COALESCE(business_date, date(substr(opened_at,1,10))) AS business_date FROM shifts WHERE id = ?",
            (shift_id,),
        )
        return row["business_date"] if row else None

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _row_to_order(self, row: sqlite3.Row) -> Order:
        """Map a database row to an Order object."""
        return Order(
            id=row["id"],
            invoice_no=row["invoice_no"],
            shift_id=row["shift_id"],
            order_type=OrderType(row["order_type"]),
            status=OrderStatus(row["status"]),
            table_no=row["table_no"],
            customer_id=row["customer_id"],
            customer_name=row["customer_name"],
            customer_phone=row["customer_phone"],
            customer_address=row["customer_address"],
            customer_zone=row["customer_zone"],
            delivery_fee=row["delivery_fee"] or 0.0,
            driver_id=row["driver_id"],
            driver_name=row["driver_name"],
            subtotal=row["subtotal"] or 0.0,
            discount_amount=row["discount_amount"] or 0.0,
            discount_type=row["discount_type"],
            service_amount=row["service_amount"] or 0.0,
            tip_amount=row["tip_amount"] or 0.0,
            total=row["total"] or 0.0,
            payment_method=PaymentMethod(row["payment_method"]) if row["payment_method"] else None,
            amount_paid=row["amount_paid"] or 0.0,
            change_given=row["change_given"] or 0.0,
            is_paid=bool(row["is_paid"]),
            paid_at=row["paid_at"],
            created_by_id=row["created_by_id"],
            created_by_name=row["created_by_name"],
            cashier_slot=row["cashier_slot"],
            cancelled_by_id=row["cancelled_by_id"],
            cancelled_by_name=row["cancelled_by_name"],
            cancel_reason=row["cancel_reason"],
            cancelled_at=row["cancelled_at"],
            is_refunded=bool(row["is_refunded"]) if "is_refunded" in row.keys() else False,
            refunded_at=row["refunded_at"] if "refunded_at" in row.keys() else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def _load_items_for_orders(self, order_ids: list[int]) -> dict[int, list[OrderItem]]:
        """Batch load items for multiple orders in a single SQL query."""
        if not order_ids:
            return {}
        placeholders = ",".join("?" for _ in order_ids)
        rows = self._db.fetch_all(
            f"SELECT * FROM order_items WHERE order_id IN ({placeholders})",
            tuple(order_ids),
        )
        res: dict[int, list[OrderItem]] = {oid: [] for oid in order_ids}
        for r in rows:
            oid = r["order_id"]
            res[oid].append(
                OrderItem(
                    id=r["id"],
                    product_id=r["product_id"],
                    product_name=r["product_name"],
                    quantity=r["quantity"],
                    unit_price=r["unit_price"],
                    notes=r["notes"] or "",
                )
            )
        return res

    def _rows_to_orders_with_items(self, rows: list[sqlite3.Row]) -> list[Order]:
        """Batch map rows to Orders and load all items in a single query (solves N+1)."""
        if not rows:
            return []
        orders = [self._row_to_order(r) for r in rows]
        order_ids = [o.id for o in orders if o.id is not None]
        items_by_order = self._load_items_for_orders(order_ids)
        for order in orders:
            order.items = items_by_order.get(order.id, [])
        return orders

    def _row_to_order_with_items(self, row: sqlite3.Row) -> Order:
        """Map row to Order and load its items."""
        order = self._row_to_order(row)
        order.items = self._load_items(order.id)
        return order

    def _load_items(self, order_id: int) -> list[OrderItem]:
        """Load all items for an order — no modifier joins needed."""
        rows = self._db.fetch_all(
            "SELECT * FROM order_items WHERE order_id = ?",
            (order_id,),
        )
        return [
            OrderItem(
                id=r["id"],
                product_id=r["product_id"],
                product_name=r["product_name"],
                quantity=r["quantity"],
                unit_price=r["unit_price"],
                notes=r["notes"] or "",
            )
            for r in rows
        ]

    def _insert(self, order: Order) -> Order:
        """Insert a new order and its items."""
        self._db.execute(
            """INSERT INTO orders (
                   invoice_no, shift_id, order_type, status, table_no,
                   customer_id, customer_name, customer_phone,
                   customer_address, customer_zone, delivery_fee,
                   driver_id, driver_name,
                   subtotal, discount_amount, discount_type, service_amount, tip_amount, total,
                   payment_method, amount_paid, change_given, is_paid, paid_at,
                   created_by_id, created_by_name, cashier_slot,
                   cancelled_by_id, cancelled_by_name, cancel_reason, cancelled_at,
                   is_refunded, refunded_at,
                   created_at, updated_at
               ) VALUES (
                   ?, ?, ?, ?, ?,
                   ?, ?, ?,
                   ?, ?, ?,
                   ?, ?,
                   ?, ?, ?, ?, ?, ?,
                   ?, ?, ?, ?, ?,
                   ?, ?, ?,
                   ?, ?, ?, ?,
                   ?, ?,
                   ?, ?
               )""",
            (
                order.invoice_no, order.shift_id,
                order.order_type.value, order.status.value, order.table_no,
                order.customer_id, order.customer_name, order.customer_phone,
                order.customer_address, order.customer_zone, order.delivery_fee,
                order.driver_id, order.driver_name,
                order.subtotal, order.discount_amount, order.discount_type,
                order.service_amount, order.tip_amount, order.total,
                order.payment_method.value if order.payment_method else None,
                order.amount_paid, order.change_given,
                1 if order.is_paid else 0, order.paid_at,
                order.created_by_id, order.created_by_name, order.cashier_slot,
                order.cancelled_by_id, order.cancelled_by_name,
                order.cancel_reason, order.cancelled_at,
                1 if order.is_refunded else 0, order.refunded_at,
                # Stamp local time here, never rely on the column DEFAULT: a
                # database created before 2026-11-06 still defaults to UTC.
                _now_local(), _now_local(),
            ),
        )
        order.id = self._last_insert_id()
        self._save_items(order.id, order.items)
        self._db.commit()
        return order

    def _update(self, order: Order) -> Order:
        """Update an existing order and replace its items."""
        # H03: protect paid orders against unauthorised financial mutations
        existing = self._db.fetch_one(
            "SELECT is_paid, total, amount_paid, payment_method, delivery_fee, discount_amount, tip_amount, order_type FROM orders WHERE id = ?",
            (order.id,),
        )
        if existing and existing["is_paid"]:
            if abs((existing["total"] or 0.0) - (order.total or 0.0)) > 0.001:
                raise ValueError("لا يمكن تعديل إجمالي طلب مدفوع")
            if abs((existing["amount_paid"] or 0.0) - (order.amount_paid or 0.0)) > 0.001:
                raise ValueError("لا يمكن تعديل المبلغ المدفوع لطلب مدفوع")
            if abs((existing["delivery_fee"] or 0.0) - (order.delivery_fee or 0.0)) > 0.001:
                raise ValueError("لا يمكن تعديل رسوم التوصيل لطلب مدفوع")
            if abs((existing["discount_amount"] or 0.0) - (order.discount_amount or 0.0)) > 0.001:
                raise ValueError("لا يمكن تعديل خصم طلب مدفوع")
            if abs((existing["tip_amount"] or 0.0) - (order.tip_amount or 0.0)) > 0.001:
                raise ValueError("لا يمكن تعديل الإكرامية لطلب مدفوع")
            if order.payment_method and existing["payment_method"] != order.payment_method.value:
                raise ValueError("لا يمكن تعديل طريقة الدفع لطلب مدفوع")
            if order.order_type and existing["order_type"] != order.order_type.value:
                raise ValueError("لا يمكن تعديل نوع طلب مدفوع")

        self._db.execute(
            """UPDATE orders SET
                   order_type = ?, status = ?, table_no = ?,
                   customer_id = ?, customer_name = ?, customer_phone = ?,
                   customer_address = ?, customer_zone = ?, delivery_fee = ?,
                   driver_id = ?, driver_name = ?,
                   subtotal = ?, discount_amount = ?, discount_type = ?,
                   service_amount = ?, tip_amount = ?, total = ?,
                   payment_method = ?, amount_paid = ?, change_given = ?,
                   is_paid = ?, paid_at = ?,
                   cancelled_by_id = ?, cancelled_by_name = ?,
                   cancel_reason = ?, cancelled_at = ?,
                   is_refunded = ?, refunded_at = ?,
                   updated_at = datetime('now', 'localtime')
               WHERE id = ?""",
            (
                order.order_type.value, order.status.value, order.table_no,
                order.customer_id, order.customer_name, order.customer_phone,
                order.customer_address, order.customer_zone, order.delivery_fee,
                order.driver_id, order.driver_name,
                order.subtotal, order.discount_amount, order.discount_type,
                order.service_amount, order.tip_amount, order.total,
                order.payment_method.value if order.payment_method else None,
                order.amount_paid, order.change_given,
                1 if order.is_paid else 0, order.paid_at,
                order.cancelled_by_id, order.cancelled_by_name,
                order.cancel_reason, order.cancelled_at,
                1 if order.is_refunded else 0, order.refunded_at,
                order.id,
            ),
        )
        # Replace items: delete old, insert new
        self._db.execute("DELETE FROM order_items WHERE order_id = ?", (order.id,))
        self._save_items(order.id, order.items)
        self._db.commit()
        return order

    def _save_items(self, order_id: int, items: list[OrderItem]) -> None:
        """Insert all items for an order."""
        for item in items:
            if item.id is not None:
                self._db.execute(
                    """INSERT INTO order_items
                           (id, order_id, product_id, product_name, quantity,
                            unit_price, total_price, notes)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        item.id, order_id, item.product_id, item.product_name,
                        item.quantity, item.unit_price, item.total_price,
                        item.notes or None,
                    ),
                )
            else:
                self._db.execute(
                    """INSERT INTO order_items
                           (order_id, product_id, product_name, quantity,
                            unit_price, total_price, notes)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        order_id, item.product_id, item.product_name,
                        item.quantity, item.unit_price, item.total_price,
                        item.notes or None,
                    ),
                )

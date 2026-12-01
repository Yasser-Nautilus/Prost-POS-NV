"""
Financial repository — shift lifecycle, expense tracking, and reconciliation.

Shift is the primary accounting period. All orders and expenses belong to a shift.
Pending calculations are critical for expected cash — close prerequisites prevent data loss.
"""

from __future__ import annotations

import json
import sqlite3

from broast_pos.core.models.financial import (
    CashTransaction,
    Shift,
    ShiftSummary,
    ShiftTransfer,
)
from broast_pos.data.repositories.base_repository import BaseRepository


class FinancialRepository(BaseRepository[Shift]):
    """CRUD and query operations for shifts, transfers, and expenses."""

    # ------------------------------------------------------------------
    # Core contract (for Shift)
    # ------------------------------------------------------------------

    def get_by_id(self, entity_id: int) -> Shift | None:
        row = self._db.fetch_one("SELECT * FROM shifts WHERE id = ?", (entity_id,))
        return self._row_to_shift(row) if row else None

    def save(self, entity: Shift) -> Shift:
        """Persist shift state — updates mutable fields."""
        self._db.execute(
            """UPDATE shifts SET
                   closed_by = ?, closed_at = ?, is_active = ?,
                   next_invoice_no = ?, summary_printed_at = ?
               WHERE id = ?""",
            (
                entity.closed_by, entity.closed_at,
                int(entity.is_active), entity.next_invoice_no,
                entity.summary_printed_at, entity.id,
            ),
        )
        self._db.commit()
        return entity

    def delete(self, entity_id: int) -> None:
        """Shifts are never deleted — they are historical records."""
        # No-op

    # ------------------------------------------------------------------
    # Shift lifecycle
    # ------------------------------------------------------------------

    def open_shift(self, user_id: int) -> Shift:
        """Create shift record, reset invoice counter to 1."""
        self._db.execute(
            "INSERT INTO shifts (opened_by, next_invoice_no, is_active, business_date) VALUES (?, 1, 1, date('now','localtime'))",
            (user_id,),
        )
        shift_id = self._last_insert_id()
        self._db.commit()
        return self.get_by_id(shift_id)

    def close_shift(self, shift_id: int, closed_by: int) -> None:
        """Set closed_at, is_active = false."""
        self._db.execute(
            """UPDATE shifts SET
                   closed_by = ?, closed_at = datetime('now', 'localtime'), is_active = 0
               WHERE id = ?""",
            (closed_by, shift_id),
        )
        self._db.commit()

    def get_active_shift(self) -> Shift | None:
        """Currently open shift (or None)."""
        row = self._db.fetch_one(
            "SELECT * FROM shifts WHERE is_active = 1 LIMIT 1"
        )
        return self._row_to_shift(row) if row else None

    def get_last_shift(self) -> Shift | None:
        """Most recent business day, open or closed."""
        row = self._db.fetch_one("SELECT * FROM shifts ORDER BY id DESC LIMIT 1")
        return self._row_to_shift(row) if row else None

    def get_shift_history(self) -> list[Shift]:
        """Past closed shifts, most recent first."""
        rows = self._db.fetch_all(
            "SELECT * FROM shifts WHERE is_active = 0 ORDER BY closed_at DESC"
        )
        return [self._row_to_shift(r) for r in rows]

    # ------------------------------------------------------------------
    # Shift transfer
    # ------------------------------------------------------------------

    def save_transfer(self, shift_id: int, from_user: int,
                      to_user: int, snapshot: dict) -> ShiftTransfer:
        """Record transfer checkpoint with financial snapshot."""
        self._db.execute(
            """INSERT INTO shift_transfers
                   (shift_id, from_user_id, to_user_id, summary_snapshot)
               VALUES (?, ?, ?, ?)""",
            (shift_id, from_user, to_user, json.dumps(snapshot, ensure_ascii=False)),
        )
        transfer_id = self._last_insert_id()
        self._db.commit()
        return ShiftTransfer(
            id=transfer_id, shift_id=shift_id,
            from_user_id=from_user, to_user_id=to_user,
            summary_snapshot=json.dumps(snapshot, ensure_ascii=False),
        )

    def get_transfers_for_shift(self, shift_id: int) -> list[ShiftTransfer]:
        """All transfers in a shift."""
        rows = self._db.fetch_all(
            "SELECT * FROM shift_transfers WHERE shift_id = ? ORDER BY timestamp",
            (shift_id,),
        )
        return [self._row_to_transfer(r) for r in rows]

    # ------------------------------------------------------------------
    # Expenses (immutable — no update/delete)
    # ------------------------------------------------------------------

    def add_expense(self, transaction: CashTransaction) -> CashTransaction:
        """Insert cash-out entry. Immutable — cannot be edited after creation."""
        self._db.execute(
            """INSERT INTO cash_transactions
                   (shift_id, type, amount, description, category, user_id)
               VALUES (?, 'expense', ?, ?, ?, ?)""",
            (
                transaction.shift_id, transaction.amount,
                transaction.description, transaction.category,
                transaction.user_id,
            ),
        )
        transaction.id = self._last_insert_id()
        self._db.commit()
        return transaction

    def get_shift_expenses(self, shift_id: int) -> list[CashTransaction]:
        """All expenses for a shift."""
        rows = self._db.fetch_all(
            "SELECT * FROM cash_transactions WHERE shift_id = ? ORDER BY timestamp",
            (shift_id,),
        )
        return [self._row_to_transaction(r) for r in rows]

    def get_expenses_for_date(self, date_str: str) -> list[CashTransaction]:
        """All expenses for a date — for export to Excel/Sheets."""
        rows = self._db.fetch_all(
            "SELECT * FROM cash_transactions WHERE DATE(timestamp) = ? ORDER BY timestamp",
            (date_str,),
        )
        return [self._row_to_transaction(r) for r in rows]

    # ------------------------------------------------------------------
    # Aliases (match method names used by FinancialService / ReportService)
    # ------------------------------------------------------------------

    def save_expense(self, transaction: CashTransaction) -> CashTransaction:
        """Alias for add_expense — used by FinancialService."""
        return self.add_expense(transaction)

    def get_expenses(self, shift_id: int) -> list[CashTransaction]:
        """Alias for get_shift_expenses — used by FinancialService."""
        return self.get_shift_expenses(shift_id)

    def get_shift_summary(self, shift_id: int) -> ShiftSummary:
        """Alias for build_shift_summary — used by ReportService."""
        return self.build_shift_summary(shift_id)

    # ------------------------------------------------------------------
    # Date-based report queries (used by ReportService)
    # ------------------------------------------------------------------

    def get_daily_expenses_total(self, date_str: str) -> float:
        """Sum of all expenses for a date (YYYY-MM-DD)."""
        row = self._db.fetch_one(
            """SELECT COALESCE(SUM(amount), 0) AS total
               FROM cash_transactions
               WHERE DATE(timestamp) = ?""",
            (date_str,),
        )
        return row["total"] if row else 0.0

    def get_expenses_by_category(
        self, start_date: str, end_date: str,
    ) -> dict[str, float]:
        """Expense totals grouped by category for a date range.

        Returns:
            {"مشتريات": 500.0, "صيانة": 200.0, ...}
        """
        rows = self._db.fetch_all(
            """SELECT category, COALESCE(SUM(amount), 0) AS total
               FROM cash_transactions
               WHERE DATE(timestamp) BETWEEN ? AND ?
               GROUP BY category
               ORDER BY total DESC""",
            (start_date, end_date),
        )
        return {r["category"]: r["total"] for r in rows}

    # ------------------------------------------------------------------
    # Reporting queries
    # ------------------------------------------------------------------

    def get_shift_order_summary(self, shift_id: int) -> dict[str, dict]:
        """Aggregate orders by type: {type: {count, revenue}} (H5: only paid, non-cancelled orders)."""
        rows = self._db.fetch_all(
            """SELECT order_type, COUNT(*) AS count,
                      COALESCE(SUM(total - delivery_fee), 0) AS revenue
               FROM orders
               WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 1
                 AND is_refunded = 0
               GROUP BY order_type""",
            (shift_id,),
        )
        return {
            r["order_type"]: {"count": r["count"], "revenue": r["revenue"]}
            for r in rows
        }

    def get_pending_delivery_total(self, shift_id: int) -> float:
        """Unsettled CASH delivery orders — money not yet in drawer.

        B-01 fix: Only count CASH delivery orders on unsettled trips.
        ONLINE orders are pre-paid (is_paid=1 at creation); they were
        never in the cash drawer and must NOT be deducted here.
        H04 fix: Only count unpaid orders (is_paid = 0). Paid orders are
        already accounted for in cash_sales and must NOT be counted as pending.
        """
        row = self._db.fetch_one(
            """SELECT COALESCE(SUM(o.total), 0) AS pending
               FROM orders o
               JOIN delivery_trip_orders dto ON dto.order_id = o.id
               JOIN delivery_trips dt ON dt.id = dto.trip_id
               WHERE o.shift_id = ? AND dt.is_settled = 0
                 AND o.status NOT IN ('cancelled')
                 AND o.payment_method = 'cash'
                 AND o.is_paid = 0""",
            (shift_id,),
        )
        return row["pending"] if row else 0.0

    def get_pending_dinein_total(self, shift_id: int) -> float:
        """Unpaid dine-in tables total."""
        row = self._db.fetch_one(
            """SELECT COALESCE(SUM(total), 0) AS pending
               FROM orders
               WHERE shift_id = ? AND order_type = 'dine_in'
                                 AND is_paid = 0 AND status NOT IN ('cancelled')
                                 AND (payment_method = 'cash' OR payment_method IS NULL)""",
            (shift_id,),
        )
        return row["pending"] if row else 0.0

    def get_pending_kitchen_total(self, shift_id: int) -> float:
        """Orders still in preparation or ready (not yet paid) total.

        B-01 fix: add 'ready' to the status filter — a READY order has not
        been paid yet and the money is not in the drawer.

        H04 fix: exclude dine_in orders (already counted in pending_dinein)
        and orders already assigned to unsettled delivery trips (already
        counted in pending_delivery) so the three pending buckets never
        overlap. Also ensure is_paid = 0 so paid orders are never counted as pending.
        """
        row = self._db.fetch_one(
            """SELECT COALESCE(SUM(total), 0) AS pending
               FROM orders
               WHERE shift_id = ? AND status IN ('new', 'preparing', 'ready')
                 AND is_paid = 0
                 AND (payment_method = 'cash' OR payment_method IS NULL)
                 AND order_type != 'dine_in'
                 AND id NOT IN (
                     SELECT dto.order_id FROM delivery_trip_orders dto
                     JOIN delivery_trips dt ON dt.id = dto.trip_id
                     WHERE dt.is_settled = 0
                 )""",
            (shift_id,),
        )
        return row["pending"] if row else 0.0

    def has_unsettled_trips(self) -> bool:
        """Check if there are any unsettled delivery trips — prerequisite for close."""
        row = self._db.fetch_one(
            "SELECT COUNT(*) AS cnt FROM delivery_trips WHERE is_settled = 0 AND returned_at IS NOT NULL"
        )
        return (row["cnt"] if row else 0) > 0

    def has_active_trips(self) -> bool:
        """B-04: Check if any drivers are still out (dispatched, not yet returned).

        These drivers physically hold cash; the shift cannot close until they return.
        """
        row = self._db.fetch_one(
            """SELECT COUNT(*) AS cnt
               FROM delivery_trips
               WHERE dispatched_at IS NOT NULL
                 AND returned_at IS NULL
                 AND is_settled = 0"""
        )
        return (row["cnt"] if row else 0) > 0

    def has_open_orders(self, shift_id: int) -> bool:
        """B-04: Check if there are open unpaid CASH orders for the shift.

        Open = status in (new, preparing, ready, delivered) AND is_paid = 0
        AND payment_method = cash (or NULL — default cash).

        Delivery orders in DELIVERED status are handled by has_active_trips /
        has_unsettled_trips, so they are excluded here to avoid double-blocking.
        Returns True if any such order exists (blocks shift close).
        """
        # C1 & B-04: Block shift close if ANY order in new/preparing/ready is unpaid
        row = self._db.fetch_one(
            """SELECT COUNT(*) AS cnt
               FROM orders
               WHERE shift_id = ?
                 AND status IN ('new', 'preparing', 'ready')
                 AND is_paid = 0""",
            (shift_id,),
        )
        return (row["cnt"] if row else 0) > 0

    def has_printed_daily_summary(self, shift_id: int) -> bool:
        """Check if daily summary has been printed."""
        row = self._db.fetch_one(
            "SELECT summary_printed_at FROM shifts WHERE id = ?", (shift_id,)
        )
        return row is not None and row["summary_printed_at"] is not None

    def mark_summary_printed(self, shift_id: int) -> None:
        """Set summary_printed_at = NOW() — called when daily summary is first printed."""
        self._db.execute(
            "UPDATE shifts SET summary_printed_at = datetime('now', 'localtime') WHERE id = ?",
            (shift_id,),
        )
        self._db.commit()

    # ------------------------------------------------------------------
    # Invoice (atomic, race-safe for 2 cashiers)
    # ------------------------------------------------------------------

    def get_next_invoice_no(self, shift_id: int) -> int:
        """Atomic increment: UPDATE … SET next_invoice_no = next_invoice_no + 1 RETURNING …

        Race-safe because SQLite serialises writes.
        """
        # SQLite RETURNING requires 3.35+; fallback to two-step
        self._db.execute(
            "UPDATE shifts SET next_invoice_no = next_invoice_no + 1 WHERE id = ?",
            (shift_id,),
        )
        row = self._db.fetch_one(
            "SELECT next_invoice_no FROM shifts WHERE id = ?", (shift_id,)
        )
        self._db.commit()
        # We incremented, so the invoice we should use is (current - 1)
        return (row["next_invoice_no"] - 1) if row else 1

    # ------------------------------------------------------------------
    # Computed summary (not stored in DB)
    # ------------------------------------------------------------------

    def build_shift_summary(self, shift_id: int) -> ShiftSummary:
        """Build a live ShiftSummary from aggregated data."""
        # Total sales — ALL paid orders, all payment methods.
        # B-01: only count is_paid=1 so unconfirmed/unpaid orders are excluded.
        # Used for revenue reporting only; do NOT use for drawer reconciliation.
        sales_row = self._db.fetch_one(
            """SELECT COALESCE(SUM(total), 0) AS total_sales
               FROM orders
               WHERE shift_id = ? AND is_paid = 1
                 AND status != 'cancelled' AND is_refunded = 0""",
            (shift_id,),
        )
        total_sales = sales_row["total_sales"] if sales_row else 0.0

        # Cash sales — CASH orders that are actually PAID (money is in drawer).
        # B-01: add is_paid = 1 so DELIVERED (not yet collected) cash orders
        # are not counted — the driver still has that cash.
        # (FIN-001: Visa/online never enter the physical cash drawer.)
        cash_row = self._db.fetch_one(
            """SELECT COALESCE(SUM(
                          CASE
                              WHEN EXISTS (SELECT 1 FROM order_payments p WHERE p.order_id = o.id)
                              THEN (SELECT COALESCE(SUM(p.amount), 0) FROM order_payments p
                                    WHERE p.order_id = o.id AND p.method = 'cash')
                              WHEN o.payment_method = 'cash' THEN o.total
                              ELSE 0
                          END), 0) AS cash_sales
               FROM orders o
               WHERE o.shift_id = ? AND o.status != 'cancelled'
                 AND o.is_paid = 1 AND o.is_refunded = 0""",
            (shift_id,),
        )
        cash_sales = cash_row["cash_sales"] if cash_row else 0.0

        # Total expenses
        exp_row = self._db.fetch_one(
            """SELECT COALESCE(SUM(amount), 0) AS total_expenses
               FROM cash_transactions WHERE shift_id = ?""",
            (shift_id,),
        )
        total_expenses = exp_row["total_expenses"] if exp_row else 0.0

        return ShiftSummary(
            total_sales=total_sales,
            cash_sales=cash_sales,
            total_expenses=total_expenses,
            pending_delivery=self.get_pending_delivery_total(shift_id),
            pending_dinein=self.get_pending_dinein_total(shift_id),
            pending_kitchen=self.get_pending_kitchen_total(shift_id),
            order_breakdown=self.get_shift_order_summary(shift_id),
        )

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _row_to_shift(self, row: sqlite3.Row) -> Shift:
        return Shift(
            id=row["id"],
            opened_by=row["opened_by"],
            opened_at=row["opened_at"],
            closed_by=row["closed_by"],
            closed_at=row["closed_at"],
            next_invoice_no=row["next_invoice_no"],
            is_active=bool(row["is_active"]),
            summary_printed_at=row["summary_printed_at"],
        )

    def _row_to_transfer(self, row: sqlite3.Row) -> ShiftTransfer:
        return ShiftTransfer(
            id=row["id"],
            shift_id=row["shift_id"],
            from_user_id=row["from_user_id"],
            to_user_id=row["to_user_id"],
            timestamp=row["timestamp"],
            summary_snapshot=row["summary_snapshot"],
        )

    def _row_to_transaction(self, row: sqlite3.Row) -> CashTransaction:
        return CashTransaction(
            id=row["id"],
            shift_id=row["shift_id"],
            type=row["type"],
            amount=row["amount"],
            description=row["description"],
            category=row["category"],
            timestamp=row["timestamp"],
            user_id=row["user_id"],
        )

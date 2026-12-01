"""
Financial service — shift lifecycle, expenses, invoice counter, and guard.

Only one shift active at a time. Invoice counter resets to #1 on open_shift.
Expenses are immutable. Shift close requires manager PIN + all drivers settled.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING

from broast_pos.core.models.financial import (
    CashTransaction,
    Shift,
    ShiftSummary,
    ShiftTransfer,
)
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.financial_repository import FinancialRepository

if TYPE_CHECKING:
    from broast_pos.core.services.auth_service import AuthService
    from broast_pos.core.services.delivery_service import DeliveryService

logger = logging.getLogger(__name__)


# Sanity cap for a single cash-out expense (guards against typos like an extra 0).
MAX_EXPENSE_EGP = 50_000.0


class FinancialService:
    """Business logic for shift management, expenses, and invoicing."""

    def __init__(
        self,
        financial_repo: FinancialRepository | None = None,
        audit_repo: AuditRepository | None = None,
        auth_service: AuthService | None = None,
        delivery_service: DeliveryService | None = None,
        cash_ledger_repo=None,
        cashier_session_repo=None,
    ) -> None:
        self._financial = financial_repo or FinancialRepository()
        self._audit = audit_repo or AuditRepository()
        self._auth = auth_service
        self._delivery = delivery_service
        self._ledger = cash_ledger_repo        # CashLedgerRepository (optional)
        self._sessions = cashier_session_repo  # CashierSessionRepository (optional)

    # ------------------------------------------------------------------
    # Shift guard (called by OrderService before every order)
    # ------------------------------------------------------------------

    def get_active_shift(self) -> Shift | None:
        """Return the currently active shift, or None if no shift is open.

        Used by the bridge to resolve shift_id for expenses, summaries, etc.
        """
        return self._financial.get_active_shift()

    def ensure_shift_active(self) -> Shift:
        """Verify that a shift is currently open.

        Returns the active Shift.
        Raises:
            ValueError: if no shift is open — blocks order creation.
        """
        shift = self._financial.get_active_shift()
        if shift is None:
            raise ValueError("يجب فتح وردية أولاً")
        return shift

    # ------------------------------------------------------------------
    # Open shift
    # ------------------------------------------------------------------

    def open_shift(self, user_id: int) -> Shift:
        """Open a new shift — resets invoice counter to #1.

        Any role can open a shift.

        Raises:
            ValueError: if another shift is already active.
        """
        existing = self._financial.get_active_shift()
        if existing is not None:
            raise ValueError("يوجد وردية مفتوحة بالفعل")

        saved = self._financial.open_shift(user_id)

        user = self._auth.get_user_by_id(user_id) if self._auth else None
        self._audit.log(
            event_type="shift_opened",
            user_id=user_id,
            user_name=user.display_name if user else "",
            action="فتح الوردية",
            details={"shift_id": saved.id},
        )

        return saved

    # ------------------------------------------------------------------
    # Shift transfer (mid-day handover)
    # ------------------------------------------------------------------

    def transfer_shift(
        self,
        from_user_id: int,
        to_user_id: int,
        manager_pin: str | None = None,
    ) -> ShiftTransfer:
        """Transfer the active shift from one user to another.

        Records a snapshot of the current financial state.
        Invoice numbering continues — does NOT reset.
        Requires manager PIN.

        Raises:
            ValueError: if no active shift.
            PermissionError: if PIN is invalid.
        """
        shift = self.ensure_shift_active()

        # Verify manager authorization
        self._verify_manager_pin(manager_pin)

        if from_user_id == to_user_id:
            raise ValueError("لا يمكن نقل الوردية إلى نفس المستخدم")

        # Fail-closed: reject delivery drivers as handover target.
        # Drivers have cashier_slot = None and cannot operate the register.
        if self._auth is not None:
            to_user = self._auth.get_user_by_id(to_user_id)
            if to_user is None or to_user.cashier_slot is None:
                raise ValueError("المستخدم المستلم ليس كاشيراً مسجلاً — لا يمكن نقل الوردية لسائق توصيل")

        # Capture current state
        summary = self._financial.get_shift_summary(shift.id)
        snapshot = json.dumps({
            "total_sales": summary.total_sales,
            "cash_sales": summary.cash_sales,       # FIN-001: cash-only for reconciliation
            "total_expenses": summary.total_expenses,
            "pending_delivery": summary.pending_delivery,
            "pending_dinein": summary.pending_dinein,
            "pending_kitchen": summary.pending_kitchen,
            "expected_cash": summary.expected_cash,
        })

        # FIX: toter ShiftTransfer-Block entfernt — Persistenz läuft über save_transfer()
        saved = self._financial.save_transfer(
            shift.id, from_user_id, to_user_id,
            json.loads(snapshot),
        )

        from_user = self._auth.get_user_by_id(from_user_id) if self._auth else None
        self._audit.log(
            event_type="shift_transferred",
            user_id=from_user_id,
            user_name=from_user.display_name if from_user else "",
            action="تحويل الوردية",
            details={
                "shift_id": shift.id,
                "from_user_id": from_user_id,
                "to_user_id": to_user_id,
            },
        )

        return saved

    # ------------------------------------------------------------------
    # Close shift
    # ------------------------------------------------------------------

    def close_shift(self, shift_id: int, manager_pin: str | None = None) -> Shift:
        """Close the shift — manager only, with prerequisites.

        Prerequisites (in order):
          1. Daily summary must have been printed at least once.
          2. No drivers currently in transit (dispatched, not returned).
          3. All returned trips must be settled (cash handed over).
          4. No open unpaid cash orders (new / preparing / ready).

        Raises:
            ValueError: if any prerequisite not met.
            PermissionError: if PIN is invalid.
        """
        shift = self._financial.get_by_id(shift_id)
        if shift is None or not shift.is_active:
            raise ValueError("الوردية غير موجودة أو مغلقة")

        manager = self._verify_manager_pin(manager_pin)

        # Guard 1: daily summary must be printed first
        if not shift.can_close():
            raise ValueError(
                "يجب طباعة التقرير اليومي قبل إغلاق الوردية"
            )

        # Guard 2: B-04 — no drivers still out in transit
        if self._financial.has_active_trips():
            raise ValueError(
                "يوجد سائقون في الطريق — يجب انتظار عودة جميع السائقين أولاً"
            )

        # Guard 3: no returned-but-unsettled trips (cashier hasn't confirmed handover)
        if self._delivery:
            unsettled = self._delivery.get_unsettled_trips()
            if unsettled:
                raise ValueError("يوجد رحلات غير محسوبة — يجب تسوية الرحلات أولاً")

        # Guard 4: B-04 — no open cash orders still in kitchen / floor
        if self._financial.has_open_orders(shift_id):
            raise ValueError(
                "يوجد طلبات مفتوحة — يجب تأكيد أو إلغاء جميع الطلبات قبل إغلاق الوردية"
            )

        # Guard 5 (H08): all cashier sessions must be closed before shift close
        open_sess = self._get_open_sessions_for_shift(shift_id)
        if open_sess:
            names = ", ".join(
                f"{s.station.value if hasattr(s.station, 'value') else s.station}#{s.id}"
                for s in open_sess
            )
            raise ValueError(
                f"لا يمكن إغلاق الوردية بينما توجد وردية كاشير مفتوحة: {names}. "
                "أغلق جميع الورديات أولاً."
            )

        # Close it — shift save and audit must be atomic: a failed audit write
        # must roll back the shift close so the DB never shows a closed shift
        # without a corresponding audit record.
        shift.is_active = False
        shift.closed_at = datetime.now().isoformat()
        shift.closed_by = manager.id
        with self._financial._db.transaction():
            saved = self._financial.save(shift)
            # Day close checks every driver out automatically.
            checked_out = 0
            if self._delivery is not None and hasattr(self._delivery, "check_out_all_drivers"):
                checked_out = self._delivery.check_out_all_drivers() or 0
            self._audit.log(
                event_type="shift_closed",
                user_id=manager.id,
                user_name=manager.display_name,
                action="إغلاق الوردية",
                details={"shift_id": shift_id, "drivers_checked_out": int(checked_out)},
            )

        # Daily automatic backup, after the close is committed. A backup
        # problem is logged and never undoes or blocks the day close.
        from broast_pos.config import get_backup_mirror_dir
        from broast_pos.operations.auto_backup import run_day_close_backup

        self.last_backup_path = run_day_close_backup(
            self._financial._db.path, mirror_dir=get_backup_mirror_dir(),
        )

        return saved

    # ------------------------------------------------------------------
    # Invoice counter
    # ------------------------------------------------------------------

    def get_next_invoice_number(self) -> int:
        """Atomically fetch and increment the invoice counter.

        Returns the next sequential invoice number for the current shift.
        Raises:
            ValueError: if no active shift.
        """
        shift = self.ensure_shift_active()
        return self._financial.get_next_invoice_no(shift.id)

    # ------------------------------------------------------------------
    # Expense entry
    # ------------------------------------------------------------------

    def add_expense(
        self,
        shift_id: int,
        amount: float,
        description: str,
        category: str,
        user_id: int,
        manager_pin: str | None = None,
        record_ledger: bool = True,
    ) -> CashTransaction:
        """Record a cash-out expense. Immutable — cannot be edited or deleted.

        ``record_ledger=False`` books only the expense row (reports/summary);
        the caller books the drawer movement itself (driver fee payouts).

        Raises:
            ValueError: if amount is invalid or category is unknown.
        """
        # N2/C1: every user-initiated expense requires manager/admin authorisation.
        # record_ledger=False is an internal trusted call (e.g. driver fee payout) —
        # the settlement flow carries its own auth; no interactive PIN available.
        if record_ledger:
            self._verify_manager_pin(manager_pin)
        # H09: reject expenses against a closed business day
        shift = self._financial.get_by_id(shift_id)
        if shift is None or not shift.is_active:
            raise ValueError("لا يمكن تسجيل مصروف في وردية مغلقة")

        if amount <= 0:
            raise ValueError("المبلغ يجب أن يكون أكبر من صفر")
        if amount > MAX_EXPENSE_EGP:
            raise ValueError(
                f"المبلغ يتجاوز الحد الأقصى للمصروف الواحد ({MAX_EXPENSE_EGP:,.0f} ج.م)"
            )

        valid_categories = {"delivery_fees", "supplies", "other"}
        if category not in valid_categories:
            raise ValueError(
                f"فئة المصروف غير صحيحة — يجب أن تكون: {', '.join(valid_categories)}"
            )

        transaction = CashTransaction(
            shift_id=shift_id,
            type="expense",
            amount=amount,
            description=description.strip(),
            category=category,
            timestamp=datetime.now().isoformat(),
            user_id=user_id,
        )

        # Save expense, ledger entry, and audit are all atomic.
        # _record_expense_to_ledger is a no-op in legacy mode (no repos); in
        # non-legacy mode any ledger failure rolls back the expense save too.
        with self._financial._db.transaction():
            saved = self._financial.save_expense(transaction)
            if record_ledger:
                self._record_expense_to_ledger(saved)
            self._audit.log(
                event_type="expense_added",
                user_id=user_id,
                user_name="",
                details={
                    "amount": amount,
                    "category": category,
                    "description": description,
                },
            )

        return saved

    def get_expenses(self, shift_id: int) -> list[CashTransaction]:
        """All expenses for a shift."""
        return self._financial.get_expenses(shift_id)

    # ------------------------------------------------------------------
    # Summary
    # ------------------------------------------------------------------

    def get_shift_summary(self, shift_id: int) -> ShiftSummary:
        """Compute live shift summary (not stored — always fresh).

        When the cash ledger is available (v2 mode), expected_cash is
        derived from SUM(cash_ledger.amount_pt WHERE day_id = shift_id)
        instead of the orders-based approximation (ADR-1).
        """
        summary = self._financial.get_shift_summary(shift_id)
        if self._ledger is not None:
            ledger_balance_pt = self._ledger.get_day_balance_pt(shift_id)
            summary.ledger_expected_cash = round(ledger_balance_pt / 100, 2)
        return summary

    def get_last_shift(self) -> Shift | None:
        """Most recent business day (open or closed)."""
        return self._financial.get_last_shift()

    def get_shift_history(self) -> list[Shift]:
        """Past closed shifts, most recent first."""
        return self._financial.get_shift_history()

    def mark_summary_printed(self, shift_id: int) -> None:
        """Record that the daily summary was printed (prerequisite for close)."""
        shift = self._financial.get_by_id(shift_id)
        if shift is None:
            raise ValueError("الوردية غير موجودة")
        shift.summary_printed_at = datetime.now().isoformat()
        self._financial.save(shift)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _record_expense_to_ledger(self, expense: CashTransaction) -> None:
        """Create a negative EXPENSE entry in the cash ledger.

        The entry goes to the open drawer owned by the booking user. With
        session accounting configured, missing wiring or no own open drawer
        is an error: the outer transaction must roll back expense, ledger and
        audit together.
        """
        if self._ledger is None and self._sessions is None:
            return  # Explicit legacy mode — no session-based accounting.
        if self._ledger is None or self._sessions is None:
            raise ValueError("إعدادات دفتر النقد وجلسات الكاشير غير مكتملة")

        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
            Station,
        )

        day_id = expense.shift_id

        # Cash leaves the drawer of the user who books the expense, never
        # another user's drawer.
        own = [
            s for s in self._sessions.get_open_sessions_for_day(day_id)
            if s.user_id == expense.user_id
        ]
        session = next(
            (s for station in (Station.ALL, Station.COUNTER)
             for s in own if s.station == station),
            own[0] if own else None,
        )
        if session is None:
            raise ValueError("يجب فتح درج الكاشير الخاص بك قبل تسجيل المصروف")

        amount_pt = round(expense.amount * 100)
        self._ledger.append(CashLedgerEntry(
            id=None,
            day_id=day_id,
            session_id=session.id,
            entry_type=LedgerEntryType.EXPENSE,
            amount_pt=-amount_pt,  # negative: cash leaves drawer
            expense_id=expense.id,
            actor_id=expense.user_id,
            reason=f"مصروف: {expense.description}",
        ))

    def _verify_manager_pin(self, pin: str | None):
        """Verify manager/admin PIN. Returns the User.

        Raises:
            PermissionError: if PIN is invalid or user lacks role.
        """
        if self._auth is None:
            raise PermissionError("Auth service not configured")
        if not pin:
            current_user = self._auth.get_current_user()
            if current_user and current_user.is_manager_or_above():
                return current_user
            raise PermissionError("يجب إدخال رمز PIN للمدير")
        manager = self._auth.verify_pin(pin)
        if manager is None:
            raise PermissionError("PIN غير صحيح أو ليس لديك صلاحية")
        return manager

    def _get_open_sessions_for_shift(self, shift_id: int):
        """Fetch any currently open cashier sessions for shift_id."""
        sessions_repo = getattr(self, "_sessions", None)
        if sessions_repo is not None:
            return sessions_repo.get_open_sessions_for_day(shift_id)
        fin_repo = getattr(self, "_financial", None)
        db = getattr(fin_repo, "_db", None) if fin_repo is not None else None
        if db is not None:
            import sqlite3
            try:
                rows = db.fetch_all(
                    "SELECT id, station FROM cashier_sessions WHERE day_id = ? AND is_open = 1",
                    (shift_id,),
                )
                if rows:
                    from broast_pos.core.models.cashier_session import Station

                    class _StubSession:
                        def __init__(self, id, station):
                            self.id = id
                            self.station = Station(station)
                    return [_StubSession(r["id"], r["station"]) for r in rows]
            except (sqlite3.OperationalError, sqlite3.DatabaseError) as exc:
                logger.debug("Querying open sessions failed: %s", exc)
        return []

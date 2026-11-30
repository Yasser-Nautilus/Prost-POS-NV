"""Phase 7 / N9-N14 regression — full-order refunds require manager PIN,
reverse cash-ledger entries (sale + tip), are idempotent, and reject
non-paid or non-completed orders.
"""
from __future__ import annotations

import pytest

from broast_pos.core.models.audit import AuditEventType
from broast_pos.core.models.cashier_session import LedgerEntryType, Station
from broast_pos.core.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    OrderType,
    PaymentMethod,
)
from broast_pos.core.services.audit_service import AuditService
from broast_pos.core.services.auth_service import AuthService
from broast_pos.core.services.cashier_session_service import CashierSessionService
from broast_pos.core.services.financial_service import FinancialService
from broast_pos.core.services.order_service import OrderService
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.cash_ledger_repository import CashLedgerRepository
from broast_pos.data.repositories.cashier_session_repository import (
    CashierSessionRepository,
)
from broast_pos.data.repositories.financial_repository import FinancialRepository
from broast_pos.data.repositories.order_repository import OrderRepository
from broast_pos.data.repositories.order_status_history_repository import (
    OrderStatusHistoryRepository,
)
from broast_pos.data.repositories.user_repository import UserRepository

# ---------------------------------------------------------------------------
# IDs (kept well above the range auto-seeded by initialise_database)
# ---------------------------------------------------------------------------
ADMIN_ID    = 200
MANAGER_ID  = 201
CASHIER_ID  = 202

ADMIN_PIN   = "9900"
MANAGER_PIN = "5500"
CASHIER_PIN = "1100"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    conn = DatabaseConnection.get_instance(":memory:")
    initialise_database(conn)
    for uid, uname, role, pin in [
        (ADMIN_ID,   "p7_admin",   "admin",   ADMIN_PIN),
        (MANAGER_ID, "p7_manager", "manager", MANAGER_PIN),
        (CASHIER_ID, "p7_cashier", "cashier", CASHIER_PIN),
    ]:
        conn.execute(
            "INSERT OR IGNORE INTO users "
            "(id, username, display_name, role, pin_hash, is_active) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (uid, uname, uname, role, AuthService.hash_pin(pin)),
        )
    conn.execute(
        "INSERT OR IGNORE INTO categories (id, name, sort_order, is_active) "
        "VALUES (1, 'تجريبي', 0, 1)"
    )
    conn.execute(
        "INSERT OR IGNORE INTO products (id, name, price, category_id, sort_order, is_active) "
        "VALUES (1, 'وجبة', 50.0, 1, 0, 1)"
    )
    conn.commit()
    yield conn
    DatabaseConnection._instance = None


@pytest.fixture()
def services(db):
    auth        = AuthService(UserRepository(db))
    fin_repo    = FinancialRepository(db)
    session_repo = CashierSessionRepository(db)
    ledger_repo  = CashLedgerRepository(db)
    audit_repo   = AuditRepository(db)
    order_repo   = OrderRepository(db)
    history_repo = OrderStatusHistoryRepository(db)

    fin_svc = FinancialService(
        financial_repo=fin_repo,
        audit_repo=audit_repo,
        auth_service=auth,
        cash_ledger_repo=ledger_repo,
        cashier_session_repo=session_repo,
    )
    sess_svc = CashierSessionService(
        session_repo=session_repo,
        ledger_repo=ledger_repo,
    )
    order_svc = OrderService(
        order_repo=order_repo,
        audit_repo=audit_repo,
        auth_service=auth,
        financial_service=fin_svc,
        status_history_repo=history_repo,
        audit_service=AuditService(audit_repo),
        ledger_repo=ledger_repo,
        cashier_session_repo=session_repo,
    )
    return auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo


@pytest.fixture()
def open_env(db, services):
    """Open shift + cashier session. Returns (shift, session, services)."""
    auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
    shift = fin_svc.open_shift(user_id=ADMIN_ID)
    db.commit()
    session = sess_svc.open_session(
        day_id=shift.id,
        user_id=CASHIER_ID,
        station=Station.ALL,
        opening_float_pt=100_000,
    )
    db.commit()
    return shift, session, services


def _make_order(shift_id: int, payment_method=PaymentMethod.CASH) -> Order:
    return Order(
        order_type=OrderType.TAKEAWAY,
        status=OrderStatus.NEW,
        items=[OrderItem(product_id=1, product_name="وجبة", unit_price=50.0, quantity=2)],
        subtotal=100.0,
        total=100.0,
        shift_id=shift_id,
        payment_method=payment_method,
        customer_phone="01012345678",
    )


def _create_paid_order(
    db,
    services,
    shift,
    tip: float = 0.0,
    payment_method=PaymentMethod.CASH,
) -> Order:
    """Create, save, and complete payment for a takeaway order."""
    auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
    raw = _make_order(shift.id, payment_method=payment_method)
    raw.created_by_id = CASHIER_ID
    raw.created_by_name = "كاشير"
    raw.invoice_no = "T-9001"
    raw.status = OrderStatus.READY
    raw.subtotal = 100.0
    raw.total = 100.0
    raw.is_paid = False

    order_repo = OrderRepository(db)
    saved = order_repo.save(raw)
    db.commit()

    completed = order_svc.complete_order(
        order_id=saved.id,
        payment_method=payment_method,
        amount_received=100.0 + tip,
        actor_id=CASHIER_ID,
        actor_name="كاشير",
        finalize=True,
        tip_amount=tip,
    )
    db.commit()
    return completed


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestRefundOrderPinEnforcement:

    def test_refund_without_pin_rejected(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        with pytest.raises(PermissionError):
            order_svc.refund_order(order.id, manager_pin=None)

    def test_refund_with_cashier_pin_rejected(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        with pytest.raises(PermissionError):
            order_svc.refund_order(order.id, manager_pin=CASHIER_PIN)

    def test_refund_with_manager_pin_succeeds(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        refunded = order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)
        assert refunded.is_refunded is True
        assert refunded.refunded_at is not None

    def test_refund_with_admin_pin_succeeds(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        refunded = order_svc.refund_order(order.id, manager_pin=ADMIN_PIN)
        assert refunded.is_refunded is True


class TestRefundOrderCashLedger:

    def test_cash_refund_creates_negative_refund_entry(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift, tip=0.0)

        sale_before = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.SALE_CASH)
        assert sale_before is not None, "SALE_CASH entry must exist after payment"

        order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)

        refund_entry = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.REFUND)
        assert refund_entry is not None, "REFUND entry must exist after refund"
        assert refund_entry.amount_pt == -abs(sale_before.amount_pt)
        assert refund_entry.reverses_entry_id == sale_before.id

    def test_cash_refund_includes_tip_reversal(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift, tip=10.0)

        tip_entry = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.TIP_CASH)
        assert tip_entry is not None, "TIP_CASH entry must exist after payment with tip"

        order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)

        all_refunds = [
            e for e in ledger_repo.get_entries_for_day(shift.id)
            if e.entry_type == LedgerEntryType.REFUND and e.order_id == order.id
        ]
        assert len(all_refunds) == 2, "Two REFUND entries: one for sale, one for tip"
        amounts = {e.amount_pt for e in all_refunds}
        assert -10_00 in amounts, "Tip of 10.00 EGP (1000 piasters) must be reversed"

    def test_visa_refund_creates_no_ledger_entry(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift, payment_method=PaymentMethod.VISA)

        order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)

        refund_entry = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.REFUND)
        assert refund_entry is None, "VISA payment: no cash-ledger entry for refund"


class TestRefundOrderIdempotency:

    def test_already_refunded_order_rejected(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)
        with pytest.raises(ValueError, match="مُسترد بالفعل"):
            order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)


class TestRefundOrderPreconditions:

    def test_unpaid_order_rejected(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order_repo = OrderRepository(db)
        raw = _make_order(shift.id)
        raw.created_by_id = CASHIER_ID
        raw.created_by_name = "كاشير"
        raw.invoice_no = "T-9002"
        raw.status = OrderStatus.NEW
        raw.subtotal = 100.0
        raw.total = 100.0
        saved = order_repo.save(raw)
        db.commit()
        with pytest.raises(ValueError, match="غير مدفوع"):
            order_svc.refund_order(saved.id, manager_pin=MANAGER_PIN)

    def test_cancelled_order_rejected(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        order_svc.cancel_order(order.id, manager_pin=MANAGER_PIN, reason="اختبار")
        with pytest.raises(ValueError):
            order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)

    def test_nonexistent_order_rejected(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        with pytest.raises(ValueError, match="غير موجود"):
            order_svc.refund_order(99999, manager_pin=MANAGER_PIN)


class TestRefundOrderAudit:

    def test_refund_creates_audit_entry(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)
        rows = db.fetch_all(
            "SELECT * FROM audit_log WHERE event_type = ? AND order_id = ?",
            (AuditEventType.ORDER_REFUNDED, order.id),
        )
        assert len(rows) == 1, "Exactly one ORDER_REFUNDED audit entry"
        row = rows[0]
        assert row["user_id"] == MANAGER_ID

    def test_refund_status_stays_completed(self, db, open_env):
        shift, session, services = open_env
        auth, fin_svc, sess_svc, order_svc, ledger_repo, audit_repo = services
        order = _create_paid_order(db, services, shift)
        refunded = order_svc.refund_order(order.id, manager_pin=MANAGER_PIN)
        assert refunded.status == OrderStatus.COMPLETED, \
            "Refund must not change order status — order stays COMPLETED"
        assert refunded.is_refunded is True

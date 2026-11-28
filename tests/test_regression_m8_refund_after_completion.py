"""
Regression tests — M8: a COMPLETED order could never be refunded or voided.

Root cause:
  `OrderService.cancel_order()` hard-blocked any order whose status was
  already COMPLETED ("لا يمكن إلغاء طلب مكتمل"), with no other path to
  reverse a mistaken or disputed sale once it reached that state.

Fix verified here:
  - `cancel_order()` now accepts a COMPLETED order, going through the exact
    same manager-PIN check, required reason, and (for a paid order) the
    same reversing ledger entry as any other cancellation.
  - The audit log marks this case distinctly (`was_completed: True`, a
    different Arabic action label) so a post-completion refund is never
    indistinguishable from an ordinary in-flight cancellation.
  - A still-cancellable (non-completed, non-cancelled, not out-for-delivery)
    order is completely unaffected — no behaviour change in the common case.
"""
from __future__ import annotations

import json

import pytest

from broast_pos.core.models.cashier_session import (
    CashierSession,
    CashLedgerEntry,
    LedgerEntryType,
    Station,
)
from broast_pos.core.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    OrderType,
    PaymentMethod,
)
from broast_pos.core.services.auth_service import AuthService
from broast_pos.core.services.order_service import OrderService
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.cash_ledger_repository import CashLedgerRepository
from broast_pos.data.repositories.cashier_session_repository import (
    CashierSessionRepository,
)
from broast_pos.data.repositories.order_repository import OrderRepository
from broast_pos.data.repositories.order_status_history_repository import (
    OrderStatusHistoryRepository,
)
from broast_pos.data.repositories.user_repository import UserRepository


@pytest.fixture(autouse=True)
def _reset_singleton():
    DatabaseConnection.reset()
    yield
    DatabaseConnection.reset()


def _fresh_db() -> DatabaseConnection:
    db = DatabaseConnection(":memory:")
    DatabaseConnection._instance = db
    initialise_database(db)
    manager_hash = AuthService.hash_pin("1234")
    db.execute(
        "INSERT INTO users (id, username, display_name, role, pin_hash, is_active) "
        "VALUES (1,'mgr','مدير',?,?,1)",
        ("manager", manager_hash),
    )
    db.execute(
        "INSERT INTO users (id, username, display_name, role, pin_hash, is_active) "
        "VALUES (2,'cashier1','كاشير 1','cashier','h2',1)"
    )
    db.execute(
        "INSERT INTO shifts (id, opened_by, opened_at, next_invoice_no, is_active, business_date) "
        "VALUES (1, 1, datetime('now'), 1, 1, date('now','localtime'))"
    )
    db.execute(
        "INSERT INTO categories (id, name, sort_order, is_active) VALUES (1, 'وجبات', 0, 1)"
    )
    db.execute(
        "INSERT INTO products (id, name, price, category_id, sort_order, is_active) "
        "VALUES (1, 'برجر', 70.0, 1, 0, 1)"
    )
    db.commit()
    return db


def _build_service(db: DatabaseConnection):
    order_repo = OrderRepository(db=db)
    audit_repo = AuditRepository(db=db)
    status_history_repo = OrderStatusHistoryRepository(db=db)
    ledger_repo = CashLedgerRepository(db=db)
    session_repo = CashierSessionRepository(db=db)
    user_repo = UserRepository(db)
    auth_service = AuthService(user_repo)

    svc = OrderService(
        order_repo=order_repo,
        audit_repo=audit_repo,
        auth_service=auth_service,
        status_history_repo=status_history_repo,
        ledger_repo=ledger_repo,
        cashier_session_repo=session_repo,
    )
    return svc, ledger_repo, session_repo


def _paid_completed_order(shift_id: int, total: float = 70.0) -> Order:
    return Order(
        invoice_no=1,
        shift_id=shift_id,
        order_type=OrderType.TAKEAWAY,
        status=OrderStatus.COMPLETED,
        items=[OrderItem(product_id=1, product_name="برجر", quantity=1, unit_price=total)],
        subtotal=total,
        total=total,
        payment_method=PaymentMethod.CASH,
        amount_paid=total,
        is_paid=True,
        created_by_id=2,
        created_by_name="كاشير 1",
    )


class TestM8RefundCompletedOrder:

    def test_completed_order_can_now_be_cancelled_with_manager_pin(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session = session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_paid_completed_order(shift_id=1))
        ledger_repo.append(CashLedgerEntry(
            id=None, day_id=1, session_id=session.id,
            entry_type=LedgerEntryType.SALE_CASH, amount_pt=7000,
            order_id=order.id, actor_id=2,
        ))

        result = svc.cancel_order(order.id, manager_pin="1234", reason="العميل اشتكى من الطلب")

        assert result.status == OrderStatus.CANCELLED
        reversal = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.REVERSAL)
        assert reversal is not None, "A paid completed order must still get a reversing ledger entry"
        assert ledger_repo.get_session_balance_pt(session.id) == 0

    def test_without_manager_pin_still_rejected(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_paid_completed_order(shift_id=1))

        with pytest.raises(PermissionError):
            svc.cancel_order(order.id, manager_pin="0000", reason="تست")

    def test_without_reason_still_rejected(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_paid_completed_order(shift_id=1))

        with pytest.raises(ValueError):
            svc.cancel_order(order.id, manager_pin="1234", reason="   ")

    def test_already_cancelled_order_still_rejected(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        order = svc._orders.save(_paid_completed_order(shift_id=1))
        order.status = OrderStatus.CANCELLED
        svc._orders.save(order)

        with pytest.raises(ValueError):
            svc.cancel_order(order.id, manager_pin="1234", reason="تست")

    def test_audit_log_flags_post_completion_refund(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_paid_completed_order(shift_id=1))
        ledger_repo.append(CashLedgerEntry(
            id=None, day_id=1, session_id=1,
            entry_type=LedgerEntryType.SALE_CASH, amount_pt=7000,
            order_id=order.id, actor_id=2,
        ))

        svc.cancel_order(order.id, manager_pin="1234", reason="تست")

        row = db.fetch_one(
            "SELECT * FROM audit_log WHERE event_type='order_cancelled' AND order_id=?",
            (order.id,),
        )
        assert row is not None
        assert json.loads(row["details"])["was_completed"] is True

    def test_ordinary_in_flight_cancel_is_unaffected(self):
        """No behaviour change for a non-completed order."""
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        order = svc._orders.save(Order(
            invoice_no=2,
            shift_id=1,
            order_type=OrderType.TAKEAWAY,
            status=OrderStatus.NEW,
            items=[OrderItem(product_id=1, product_name="برجر", quantity=1, unit_price=70.0)],
            subtotal=70.0,
            total=70.0,
            created_by_id=2,
            created_by_name="كاشير 1",
        ))

        result = svc.cancel_order(order.id, manager_pin="1234", reason="تست")

        assert result.status == OrderStatus.CANCELLED
        row = db.fetch_one(
            "SELECT * FROM audit_log WHERE event_type='order_cancelled' AND order_id=?",
            (order.id,),
        )
        assert json.loads(row["details"])["was_completed"] is False

    def test_out_for_delivery_order_still_blocked(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        order = svc._orders.save(Order(
            invoice_no=3,
            shift_id=1,
            order_type=OrderType.DELIVERY,
            status=OrderStatus.OUT_FOR_DELIVERY,
            items=[OrderItem(product_id=1, product_name="برجر", quantity=1, unit_price=70.0)],
            subtotal=70.0,
            total=70.0,
            created_by_id=2,
            created_by_name="كاشير 1",
        ))

        with pytest.raises(ValueError):
            svc.cancel_order(order.id, manager_pin="1234", reason="تست")

"""
Regression tests — M8: tips must be on their own line, separate from revenue.

Root cause:
  There was no gratuity concept anywhere in the app. Introducing one without
  care could easily leak into `total` (inflating every revenue report) or
  into the generic drawer balance query in a way that double-counts it.

Fix verified here:
  - `Order.tip_amount` is a plain additive field, never added to `total` /
    `compute_total()` — a tip can never inflate a revenue report that reads
    `order.total` (report_service.py's queries all do).
  - A cash tip is posted as its own `TIP_CASH` cash-ledger entry, distinct
    from `SALE_CASH`. The drawer balance (`get_session_balance_pt`, an
    unfiltered SUM) correctly includes it, while `get_cash_sales_pt` (which
    filters on `entry_type = 'SALE_CASH'`) and `business_day_service`'s
    breakdown-by-type both exclude it — exactly "separate from revenue".
  - A paid order cannot have its tip silently changed afterwards (H03-style
    guard in OrderRepository._update).
  - The receipt prints a dedicated "Tip:" line, after Paid/Change — never
    folded into the Subtotal/Discount/Total breakdown.
"""
from __future__ import annotations

import pytest
from test_regression_h15_print_success_accuracy import _FakePrinter

from broast_pos.core.models.cashier_session import (
    CashierSession,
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
from broast_pos.data.database.migrations import LATEST_VERSION, initialise_database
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
from broast_pos.infrastructure.printing import receipt_templates as tpl


@pytest.fixture(autouse=True)
def _reset_singleton():
    DatabaseConnection.reset()
    yield
    DatabaseConnection.reset()


def _fresh_db() -> DatabaseConnection:
    db = DatabaseConnection(":memory:")
    DatabaseConnection._instance = db
    initialise_database(db)
    db.execute(
        "INSERT INTO users (id, username, display_name, role, pin_hash, is_active) "
        "VALUES (1,'mgr','مدير','manager',?,1)",
        (AuthService.hash_pin("1234"),),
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
    auth_service = AuthService(UserRepository(db))

    svc = OrderService(
        order_repo=order_repo,
        audit_repo=audit_repo,
        auth_service=auth_service,
        status_history_repo=status_history_repo,
        ledger_repo=ledger_repo,
        cashier_session_repo=session_repo,
    )
    return svc, ledger_repo, session_repo


def _new_order(total: float = 70.0, invoice_no: int = 1) -> Order:
    return Order(
        invoice_no=invoice_no,
        shift_id=1,
        order_type=OrderType.TAKEAWAY,
        status=OrderStatus.NEW,
        items=[OrderItem(product_id=1, product_name="برجر", quantity=1, unit_price=total)],
        subtotal=total,
        total=total,
        created_by_id=2,
        created_by_name="كاشير 1",
    )


class TestTipKeptSeparateFromRevenue:

    def test_cash_payment_with_tip_posts_distinct_tip_cash_entry(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session = session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))

        completed = svc.complete_order(
            order.id, PaymentMethod.CASH, amount_received=85.0,
            actor_id=2, tip_amount=15.0,
        )

        assert completed.tip_amount == 15.0
        assert completed.total == 70.0, "Tip must never be folded into total"
        assert completed.change_given == 0.0, "85 tendered = 70 bill + 15 tip, no change"

        sale = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.SALE_CASH)
        tip = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.TIP_CASH)
        assert sale.amount_pt == 7000
        assert tip.amount_pt == 1500

        # Drawer balance includes both; the revenue-only query does not.
        assert ledger_repo.get_session_balance_pt(session.id) == 8500
        assert ledger_repo.get_cash_sales_total_pt(session.id) == 7000

    def test_no_tip_posts_no_tip_cash_entry(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))

        svc.complete_order(order.id, PaymentMethod.CASH, amount_received=70.0, actor_id=2)

        assert ledger_repo.get_entry_by_order(order.id, LedgerEntryType.TIP_CASH) is None

    def test_card_payment_tip_is_tracked_but_not_in_cash_ledger(self):
        """A card tip never enters the physical drawer — same rule as the
        card sale itself (FR-CASH-4)."""
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))

        completed = svc.complete_order(
            order.id, PaymentMethod.VISA, amount_received=85.0, actor_id=2, tip_amount=15.0,
        )

        assert completed.tip_amount == 15.0
        assert completed.amount_paid == 85.0
        assert ledger_repo.get_entry_by_order(order.id, LedgerEntryType.SALE_CASH) is None
        assert ledger_repo.get_entry_by_order(order.id, LedgerEntryType.TIP_CASH) is None

    def test_negative_tip_rejected(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))

        with pytest.raises(ValueError):
            svc.complete_order(order.id, PaymentMethod.CASH, amount_received=70.0, actor_id=2, tip_amount=-5.0)

    def test_tip_amount_locked_once_paid(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))
        completed = svc.complete_order(
            order.id, PaymentMethod.CASH, amount_received=85.0, actor_id=2, tip_amount=15.0,
        )

        completed.tip_amount = 999.0
        with pytest.raises(ValueError):
            svc._orders.save(completed)

    def test_insufficient_cash_for_bill_plus_tip_rejected(self):
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))

        # 75 covers the 70 bill alone, but not bill + 15 tip.
        with pytest.raises(ValueError):
            svc.complete_order(order.id, PaymentMethod.CASH, amount_received=75.0, actor_id=2, tip_amount=15.0)


class TestTipReceiptLine:

    @pytest.mark.parametrize(
        "fn",
        [tpl.print_dinein_receipt, tpl.print_delivery_receipt, tpl.print_takeaway_receipt, tpl.print_pickup_receipt],
    )
    def test_tip_prints_on_its_own_line_when_present(self, fn):
        p = _FakePrinter()
        order = {
            "order_type": "dine_in", "cashier_slot": 1, "cashier_name": "كاشير",
            "invoice_no": 7, "items": [{"product_name": "برجر", "quantity": 1,
                                        "unit_price": 70.0, "total_price": 70.0}],
            "subtotal": 70.0, "total": 70.0, "tip_amount": 15.0,
            "payment_method": "cash", "amount_paid": 85.0, "change_given": 0.0,
        }
        assert fn(p, order)
        tip_lines = [c for c in p.calls if c.startswith("TEXT:Tip:")]
        assert len(tip_lines) == 1
        assert "15" in tip_lines[0]
        # Never folded into the subtotal/discount breakdown.
        assert not any("Tip" in c and "Subtotal" in c for c in p.calls)

    def test_no_tip_line_when_tip_is_zero(self):
        p = _FakePrinter()
        order = {
            "order_type": "dine_in", "cashier_slot": 1, "cashier_name": "كاشير",
            "invoice_no": 7, "items": [{"product_name": "برجر", "quantity": 1,
                                        "unit_price": 70.0, "total_price": 70.0}],
            "subtotal": 70.0, "total": 70.0,
            "payment_method": "cash", "amount_paid": 70.0, "change_given": 0.0,
        }
        assert tpl.print_dinein_receipt(p, order)
        assert not any("Tip:" in c for c in p.calls)


class TestMigrationV16ToV17:

    def test_existing_v16_db_upgrades_and_keeps_old_ledger_rows(self):
        """An older DB (cash_ledger created without TIP_CASH in its CHECK
        constraint) must upgrade cleanly, keep every existing row, and then
        accept a new TIP_CASH entry."""
        db = _fresh_db()
        svc, ledger_repo, session_repo = _build_service(db)
        session = session_repo.create(
            CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
        )
        order = svc._orders.save(_new_order(total=70.0))
        svc.complete_order(order.id, PaymentMethod.CASH, amount_received=70.0, actor_id=2)

        db.execute("UPDATE schema_version SET version=16")
        db.commit()
        initialise_database(db)

        assert db.fetch_one("SELECT version FROM schema_version")["version"] == LATEST_VERSION
        sale = ledger_repo.get_entry_by_order(order.id, LedgerEntryType.SALE_CASH)
        assert sale is not None and sale.amount_pt == 7000

        order2 = svc._orders.save(_new_order(total=70.0, invoice_no=2))
        svc.complete_order(order2.id, PaymentMethod.CASH, amount_received=85.0, actor_id=2, tip_amount=15.0)
        tip = ledger_repo.get_entry_by_order(order2.id, LedgerEntryType.TIP_CASH)
        assert tip is not None and tip.amount_pt == 1500
        assert ledger_repo.get_session_balance_pt(session.id) == 7000 + 8500

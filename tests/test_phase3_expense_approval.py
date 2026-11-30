"""
Phase 3 / N2-C1 regression — expenses must require manager PIN approval.
"""
from __future__ import annotations

import pytest

from broast_pos.core.models.cashier_session import Station
from broast_pos.core.services.auth_service import AuthService
from broast_pos.core.services.cashier_session_service import CashierSessionService
from broast_pos.core.services.financial_service import FinancialService
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.cash_ledger_repository import CashLedgerRepository
from broast_pos.data.repositories.cashier_session_repository import (
    CashierSessionRepository,
)
from broast_pos.data.repositories.financial_repository import FinancialRepository
from broast_pos.data.repositories.user_repository import UserRepository


@pytest.fixture()
def db():
    conn = DatabaseConnection.get_instance(":memory:")
    initialise_database(conn)
    conn.execute(
        "INSERT OR IGNORE INTO users (id, username, display_name, role, pin_hash, is_active) "
        "VALUES (100, 'p3_admin', 'Admin P3', 'admin', ?, 1)",
        (AuthService.hash_pin("9999"),),
    )
    conn.execute(
        "INSERT OR IGNORE INTO users (id, username, display_name, role, pin_hash, is_active) "
        "VALUES (101, 'p3_manager', 'Manager P3', 'manager', ?, 1)",
        (AuthService.hash_pin("5555"),),
    )
    conn.execute(
        "INSERT OR IGNORE INTO users (id, username, display_name, role, pin_hash, is_active) "
        "VALUES (102, 'p3_cashier', 'Cashier P3', 'cashier', ?, 1)",
        (AuthService.hash_pin("1111"),),
    )
    conn.commit()
    yield conn
    DatabaseConnection._instance = None


@pytest.fixture()
def services(db):
    auth = AuthService(UserRepository(db))
    fin_repo = FinancialRepository(db)
    session_repo = CashierSessionRepository(db)
    ledger_repo = CashLedgerRepository(db)
    audit_repo = AuditRepository(db)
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
    return fin_svc, sess_svc, ledger_repo


@pytest.fixture()
def open_shift_with_session(db, services):
    fin_svc, sess_svc, ledger_repo = services
    shift = fin_svc.open_shift(user_id=100)
    db.commit()
    session = sess_svc.open_session(
        day_id=shift.id,
        user_id=102,
        station=Station.ALL,
        opening_float_pt=50000,
    )
    db.commit()
    return shift, session


class TestExpenseRequiresManagerPin:
    def test_expense_without_pin_rejected(self, open_shift_with_session, services):
        shift, _ = open_shift_with_session
        fin_svc, _, _ = services
        with pytest.raises(PermissionError):
            fin_svc.add_expense(
                shift_id=shift.id, amount=10.00,
                description="test", category="supplies",
                user_id=102, manager_pin=None,
            )

    def test_expense_with_wrong_pin_rejected(self, open_shift_with_session, services):
        shift, _ = open_shift_with_session
        fin_svc, _, _ = services
        with pytest.raises(PermissionError):
            fin_svc.add_expense(
                shift_id=shift.id, amount=10.00,
                description="test", category="supplies",
                user_id=102, manager_pin="0000",
            )

    def test_cashier_pin_rejected(self, open_shift_with_session, services):
        shift, _ = open_shift_with_session
        fin_svc, _, _ = services
        with pytest.raises(PermissionError):
            fin_svc.add_expense(
                shift_id=shift.id, amount=10.00,
                description="test", category="supplies",
                user_id=102, manager_pin="1111",
            )

    def test_manager_pin_accepted(self, open_shift_with_session, services, db):
        shift, _ = open_shift_with_session
        fin_svc, _, _ = services
        exp = fin_svc.add_expense(
            shift_id=shift.id, amount=25.00,
            description="مستلزمات", category="supplies",
            user_id=102, manager_pin="5555",
        )
        db.commit()
        assert exp.id is not None
        assert exp.amount == 25.00

    def test_admin_pin_accepted(self, open_shift_with_session, services, db):
        shift, _ = open_shift_with_session
        fin_svc, _, _ = services
        exp = fin_svc.add_expense(
            shift_id=shift.id, amount=15.00,
            description="other", category="other",
            user_id=102, manager_pin="9999",
        )
        db.commit()
        assert exp.id is not None

    def test_expense_no_session_no_pin_raises_permission_error(self, db, services):
        fin_svc, _, _ = services
        shift = fin_svc.open_shift(user_id=100)
        db.commit()
        with pytest.raises(PermissionError):
            fin_svc.add_expense(
                shift_id=shift.id, amount=10.00,
                description="test", category="supplies",
                user_id=102, manager_pin=None,
            )

    def test_expense_no_session_valid_pin_raises_drawer_error(self, db, services):
        fin_svc, _, _ = services
        shift = fin_svc.open_shift(user_id=100)
        db.commit()
        with pytest.raises(ValueError, match="درج"):
            fin_svc.add_expense(
                shift_id=shift.id, amount=10.00,
                description="test", category="supplies",
                user_id=102, manager_pin="5555",
            )

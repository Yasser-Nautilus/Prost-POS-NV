"""M5 + L3 — PIN policy: trivial PINs rejected, managers/admins need 6
digits, and the login lockout survives a process restart (persisted to
the auth_throttle table instead of an in-memory dict)."""
from __future__ import annotations

import pytest

from broast_pos.core.models.user import UserRole
from broast_pos.core.services.auth_service import _MAX_ATTEMPTS, AuthService
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.data.repositories.user_repository import UserRepository


@pytest.fixture
def svc(tmp_path):
    DatabaseConnection.reset()
    db = DatabaseConnection.get_instance(str(tmp_path / "t.db"))
    initialise_database(db)
    yield AuthService(UserRepository(db))
    DatabaseConnection.reset()


@pytest.mark.parametrize("pin", ["0000", "1111", "1234", "4321", "9999"])
def test_trivial_cashier_pins_rejected(svc, pin):
    with pytest.raises(ValueError, match="ضعيف"):
        svc.create_user("u", "U", UserRole.CASHIER, pin, cashier_slot=1)


@pytest.mark.parametrize("pin", ["123456", "987654", "555555"])
def test_trivial_manager_pins_rejected(svc, pin):
    with pytest.raises(ValueError, match="ضعيف"):
        svc.create_user("u", "U", UserRole.MANAGER, pin)


def test_non_sequential_repeated_digit_pairs_are_not_trivial(svc):
    # 1,1,2,2 is neither a single repeated digit nor a monotonic run.
    svc.create_user("u", "U", UserRole.CASHIER, "1122", cashier_slot=1)


def test_manager_needs_six_digits(svc):
    with pytest.raises(ValueError, match="6"):
        svc.create_user("u", "U", UserRole.MANAGER, "4071")
    svc.create_user("u", "U", UserRole.MANAGER, "407213")


def test_cashier_still_only_needs_four_digits(svc):
    svc.create_user("u", "U", UserRole.CASHIER, "4071", cashier_slot=1)


def test_promoting_to_manager_with_a_short_pin_in_the_same_call_is_rejected(svc):
    user = svc.create_user("u", "U", UserRole.CASHIER, "4071", cashier_slot=1)
    with pytest.raises(ValueError, match="6"):
        svc.update_user(user.id, role=UserRole.MANAGER, pin="4071")
    svc.update_user(user.id, role=UserRole.MANAGER, pin="407213")


def test_lockout_persists_across_a_new_authservice_instance(svc, tmp_path):
    """Simulates an app restart: a fresh AuthService wrapping the SAME
    database must still see the lockout — it must not reset just because
    the in-memory object was recreated."""
    db = DatabaseConnection.get_instance()
    key = "pin-only-login"
    for _ in range(_MAX_ATTEMPTS):
        with pytest.raises(ValueError):
            svc.login_by_pin("nope")
    count, locked = svc.get_throttle_state(key)
    assert count == _MAX_ATTEMPTS and locked

    # A brand-new AuthService, same repo/db — as if the process restarted.
    restarted = AuthService(UserRepository(db))
    count2, locked2 = restarted.get_throttle_state(key)
    assert count2 == _MAX_ATTEMPTS
    assert locked2, "lockout must survive across AuthService instances backed by the same DB"
    with pytest.raises(ValueError, match="ثانية"):
        restarted.login_by_pin("still-nope")


def test_lockout_row_is_stored_in_auth_throttle_table(svc):
    for _ in range(_MAX_ATTEMPTS):
        with pytest.raises(ValueError):
            svc.login_by_pin("nope")
    db = DatabaseConnection.get_instance()
    row = db.fetch_one(
        "SELECT attempt_count FROM auth_throttle WHERE throttle_key = 'pin-only-login'",
    )
    assert row is not None
    assert row["attempt_count"] == _MAX_ATTEMPTS


def test_successful_login_clears_the_persisted_lockout_row(svc):
    svc.create_user("u", "U", UserRole.CASHIER, "4071", cashier_slot=1)
    for _ in range(_MAX_ATTEMPTS - 1):
        with pytest.raises(ValueError):
            svc.login_by_pin("nope")
    assert svc.login_by_pin("4071").username == "u"
    db = DatabaseConnection.get_instance()
    assert db.fetch_one(
        "SELECT 1 FROM auth_throttle WHERE throttle_key = 'pin-only-login'",
    ) is None


def test_mock_repo_without_real_db_falls_back_to_in_memory_throttle():
    """A unit test that injects a bare mock repository (no real DB) must
    keep working exactly as before M5 — the in-memory fallback path."""
    from unittest.mock import MagicMock

    repo = MagicMock()
    repo.get_by_pin.return_value = None
    repo.pin_exists.return_value = False
    svc = AuthService(user_repo=repo)
    for _ in range(_MAX_ATTEMPTS):
        with pytest.raises(ValueError):
            svc.login_by_pin("nope")
    count, locked = svc.get_throttle_state("pin-only-login")
    assert count == _MAX_ATTEMPTS and locked

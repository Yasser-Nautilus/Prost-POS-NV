"""
Phase 4 / N6-L3 + N7-M5 regression tests.

N6/L3: manager-override throttle is per requesting cashier, not global.
N7/M5: progressive backoff — lockout duration doubles each cycle (30s, 60s, …, 300s).
"""
from __future__ import annotations

import pytest

from broast_pos.core.models.user import User, UserRole
from broast_pos.core.services.auth_service import (
    _MAX_ATTEMPTS,
    AuthService,
    _lockout_duration,
)
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.data.repositories.user_repository import UserRepository

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _make_user(user_id: int, role: UserRole, pin: str) -> User:
    return User(
        id=user_id,
        username=f"u{user_id}",
        display_name=f"User {user_id}",
        role=role,
        pin_hash=AuthService.hash_pin(pin),
        pin_salt=None,
        cashier_slot=1 if role == UserRole.CASHIER else None,
        is_active=True,
    )


@pytest.fixture()
def db():
    conn = DatabaseConnection.get_instance(":memory:")
    initialise_database(conn)
    # admin (id=100, pin=9999), manager (id=101, pin=5555), cashier A (id=1, pin=1111)
    for uid, role, pin in (
        (100, "admin",   "9999"),
        (101, "manager", "5555"),
        (1,   "cashier", "1111"),
        (2,   "cashier", "2222"),
    ):
        conn.execute(
            "INSERT OR IGNORE INTO users "
            "(id, username, display_name, role, pin_hash, is_active) "
            "VALUES (?, ?, ?, ?, ?, 1)",
            (uid, f"u{uid}", f"User {uid}", role, AuthService.hash_pin(pin)),
        )
    conn.commit()
    yield conn
    DatabaseConnection._instance = None


@pytest.fixture()
def auth(db):
    return AuthService(UserRepository(db))


# ---------------------------------------------------------------------------
# _lockout_duration formula
# ---------------------------------------------------------------------------

class TestLockoutDurationFormula:
    def test_cycle0_is_base(self):
        assert _lockout_duration(0) == 30

    def test_cycle1_doubles(self):
        assert _lockout_duration(1) == 60

    def test_cycle2(self):
        assert _lockout_duration(2) == 120

    def test_cycle3(self):
        assert _lockout_duration(3) == 240

    def test_cycle4_capped(self):
        assert _lockout_duration(4) == 300

    def test_cycle10_still_capped(self):
        assert _lockout_duration(10) == 300


# ---------------------------------------------------------------------------
# N6/L3 — per-cashier override throttle isolation
# ---------------------------------------------------------------------------

class TestPerCashierOverrideThrottle:
    """Cashier A's failed overrides must not lock out cashier B's overrides."""

    def test_independent_lockout_keys(self, auth):
        """Failing 5 times as cashier A does not block cashier B."""
        cashier_a = _make_user(1, UserRole.CASHIER, "1111")
        cashier_b = _make_user(2, UserRole.CASHIER, "2222")

        # Set current user to cashier A and exhaust its override attempts
        auth._current_user = cashier_a
        for _ in range(_MAX_ATTEMPTS):
            auth.verify_pin("0000")  # wrong PIN — returns None, records failure

        # Cashier A is now locked out
        with pytest.raises(ValueError, match="ثانية"):
            auth.verify_pin("0000")

        # Switch to cashier B — must NOT be locked out
        auth._current_user = cashier_b
        # B has had 0 failures — should not raise throttle error
        result = auth.verify_pin("5555")  # manager PIN
        assert result is not None and result.role == UserRole.MANAGER

    def test_key_scoped_to_user_id(self, auth):
        """The throttle key contains the cashier's user id."""
        cashier_a = _make_user(1, UserRole.CASHIER, "1111")
        auth._current_user = cashier_a
        auth.verify_pin("0000")  # one failure
        count_a, _ = auth.get_throttle_state("manager-override:1")
        count_anon, _ = auth.get_throttle_state("manager-override:anonymous")
        assert count_a == 1
        assert count_anon == 0

    def test_anonymous_key_when_no_session(self, auth):
        """With no active session the key falls back to 'manager-override:anonymous'."""
        auth._current_user = None
        auth.verify_pin("0000")
        count, _ = auth.get_throttle_state("manager-override:anonymous")
        assert count == 1


# ---------------------------------------------------------------------------
# N7/M5 — progressive backoff (DB-backed path exercises the migration)
# ---------------------------------------------------------------------------

class TestProgressiveBackoff:
    """Lockout duration grows each cycle; a successful auth resets everything."""

    def _exhaust_and_expire(self, auth, key: str, cycle: int) -> None:
        """Fail MAX_ATTEMPTS times, then monkeypatch time to simulate lockout expiry."""
        duration = _lockout_duration(cycle)
        for _ in range(_MAX_ATTEMPTS):
            with pytest.raises(ValueError):
                auth.login_by_pin("nope")
        # Advance clock past this cycle's lockout window
        record = auth._get_throttle_record(key)
        assert record is not None
        count, first_ts, cycles = record
        auth._set_throttle_record(key, count, first_ts - duration - 1, cycles)

    def test_second_cycle_longer_than_first(self, auth):
        """After one expiry the next lockout's required wait must be longer."""
        key = "pin-only-login"

        # --- Cycle 0: fail 5 times, lockout kicks in ---
        for _ in range(_MAX_ATTEMPTS):
            with pytest.raises(ValueError):
                auth.login_by_pin("nope")
        _, locked_cycle0 = auth.get_throttle_state(key)
        assert locked_cycle0, "Should be locked after first batch"

        # Simulate cycle 0 expiry by backdating the first_ts
        record = auth._get_throttle_record(key)
        count, first_ts, cycles = record
        assert cycles == 0
        auth._set_throttle_record(key, count, first_ts - _lockout_duration(0) - 1, cycles)

        # _check_throttle sees expiry → escalates cycle to 1
        # (the next attempt after expiry triggers that path)
        for _ in range(_MAX_ATTEMPTS):
            with pytest.raises(ValueError):
                auth.login_by_pin("nope")

        # --- Cycle 1 lockout should be in effect ---
        _, locked_cycle1 = auth.get_throttle_state(key)
        assert locked_cycle1, "Should be locked in cycle 1"

        record1 = auth._get_throttle_record(key)
        _, _, cycles_now = record1
        assert cycles_now == 1

        cycle0_duration = _lockout_duration(0)
        cycle1_duration = _lockout_duration(1)
        assert cycle1_duration > cycle0_duration, (
            f"Cycle 1 duration ({cycle1_duration}s) must exceed cycle 0 ({cycle0_duration}s)"
        )

    def test_successful_auth_resets_cycles(self, auth):
        """A fully successful authentication clears count and cycles entirely."""
        key = "pin-only-login"

        # Exhaust cycle 0, let it expire, exhaust again (now cycle 1)
        for _ in range(_MAX_ATTEMPTS):
            with pytest.raises(ValueError):
                auth.login_by_pin("nope")
        record = auth._get_throttle_record(key)
        count, first_ts, _ = record
        # Expire cycle 0
        auth._set_throttle_record(key, count, first_ts - _lockout_duration(0) - 1, 0)

        for _ in range(_MAX_ATTEMPTS):
            with pytest.raises(ValueError):
                auth.login_by_pin("nope")

        # Expire cycle 1 lockout, then succeed
        record1 = auth._get_throttle_record(key)
        count1, first_ts1, cycles1 = record1
        auth._set_throttle_record(key, count1, first_ts1 - _lockout_duration(cycles1) - 1, cycles1)

        auth.login_by_pin("9999")  # admin PIN

        # Key must be gone — a fresh failure should start at cycle 0 again
        record_after = auth._get_throttle_record(key)
        assert record_after is None, "Successful auth must delete the throttle record"

        count_after, locked_after = auth.get_throttle_state(key)
        assert count_after == 0
        assert not locked_after

    def test_migration_adds_lockout_cycles_column(self, db):
        """The v19→v20 migration must have added lockout_cycles to auth_throttle."""
        cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(auth_throttle)")}
        assert "lockout_cycles" in cols

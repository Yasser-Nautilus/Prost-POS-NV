# ruff: noqa: F811
"""
Regression tests — Step 11 (L1, L5, L6, L8 from the 2026-11-26 QA audit).

L4 is deliberately not covered here: the fix was frontend-only (POSView.tsx
treats the backend's existing, unchanged "already completed" rejection as a
benign double-tap instead of an error). The backend behavior it relies on
(an exact-retry payment on a COMPLETED order is rejected) is already covered
by tests/test_prepaid_delivery_cash.py and tests/test_regression_m8_tips.py.

L1: get_all_users (reachable pre-login, for the login tile picker) must not
    leak phone numbers — only what the tiles actually show.
L5: two active CASHIER-role users must never share a cashier_slot. Scoped to
    CASHIER only, since the seeded admin's own cashier_slot default (1) is
    not an operational till assignment and must not block a real cashier.
L6: an invalid role string must return a plain Arabic error, not the raw
    Python enum ValueError text; the PIN-collision message must not name
    "another user" explicitly.
L8: audit_log is append-only at the DB level (UPDATE/DELETE both raise), and
    an existing v17 DB migrates cleanly to v18 with the triggers active.
"""
from __future__ import annotations

import sqlite3

import pytest
from test_batch_workflow_e2e import _setup
from test_e2e_user_flows import qapp, reset_db_singleton  # noqa: F401

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import LATEST_VERSION, initialise_database


def _as_admin(c):
    """create_user/update_user need admin rights — _setup() leaves the
    session logged in as "sara" (a cashier) after opening her shift."""
    c.call("logout")
    assert c.call("login", {"pin": "1234"})["success"]


class TestL1NoPhoneBeforeLogin:

    def test_get_all_users_excludes_phone_but_keeps_role(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        c.call("logout")

        result = c.call("get_all_users")
        assert result["success"]
        for user in result["data"]:
            assert "phone" not in user
            assert "role" in user


class TestL5CashierSlotUniqueness:

    def test_second_cashier_cannot_take_an_occupied_slot(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        # _setup already created cashier "sara" on cashier_slot=1.
        result = c.call("create_user", {
            "username": "another_cashier", "display_name": "كاشير آخر",
            "role": "cashier", "pin": "5566", "cashier_slot": 1,
        })
        assert result["success"] is False
        assert "مستخدم بالفعل" in result["error"]

    def test_second_cashier_can_take_a_free_slot(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        result = c.call("create_user", {
            "username": "another_cashier", "display_name": "كاشير آخر",
            "role": "cashier", "pin": "5566", "cashier_slot": 2,
        })
        assert result["success"], result

    def test_admin_and_a_cashier_may_share_the_same_slot_number(self, qapp):
        # The seeded admin has cashier_slot=1 by default (from seeding, not
        # an operational till assignment). _setup() creates cashier "sara"
        # on cashier_slot=1 too and asserts success — so reaching this
        # point at all (i.e. _setup() not raising) is the regression check:
        # the admin's slot is out of scope for the CASHIER-only uniqueness
        # rule, so it never blocks a real cashier from using slot 1.
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        admin = c.call("get_current_user")["data"]
        assert admin["role"] == "admin"
        assert admin["cashier_slot"] == 1

    def test_reassigning_a_freed_slot_to_a_new_cashier_works(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        users = c.call("get_all_users")["data"]
        sara = next(u for u in users if u["username"] == "sara")
        assert c.call("deactivate_user", {"user_id": sara["id"]})["success"]

        result = c.call("create_user", {
            "username": "nour", "display_name": "نور",
            "role": "cashier", "pin": "9911", "cashier_slot": 1,
        })
        assert result["success"], result

    def test_update_user_rejects_moving_into_an_occupied_slot(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        second = c.call("create_user", {
            "username": "another_cashier", "display_name": "كاشير آخر",
            "role": "cashier", "pin": "5566", "cashier_slot": 2,
        })["data"]["id"]

        result = c.call("update_user", {"user_id": second, "cashier_slot": 1})
        assert result["success"] is False
        assert "مستخدم بالفعل" in result["error"]


class TestL6RoleAndPinErrorMessages:

    def test_create_user_with_invalid_role_returns_arabic_message(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        result = c.call("create_user", {
            "username": "ghost", "display_name": "شبح",
            "role": "superadmin", "pin": "1357",
        })
        assert result["success"] is False
        assert result["error"] == "الدور غير صحيح"

    def test_update_user_with_invalid_role_returns_arabic_message(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        users = c.call("get_all_users")["data"]
        sara = next(u for u in users if u["username"] == "sara")

        result = c.call("update_user", {"user_id": sara["id"], "role": "superadmin"})
        assert result["success"] is False
        assert result["error"] == "الدور غير صحيح"

    def test_pin_collision_message_does_not_name_another_user(self, qapp):
        c, db, shift, drivers = _setup(qapp)
        _as_admin(c)
        result = c.call("create_user", {
            "username": "copycat", "display_name": "ناسخ",
            "role": "cashier", "pin": "4071", "cashier_slot": 3,
        })
        assert result["success"] is False
        assert "لمستخدم آخر" not in result["error"]
        assert "PIN" not in result["error"]


class TestL8AuditLogAppendOnly:

    def _fresh_db(self) -> DatabaseConnection:
        db = DatabaseConnection(":memory:")
        DatabaseConnection._instance = db
        initialise_database(db)
        db.execute(
            "INSERT INTO audit_log (user_id, user_name, event_type, details, timestamp) "
            "VALUES (NULL, 'مدير', 'login', '{}', datetime('now'))"
        )
        db.commit()
        return db

    def test_update_is_rejected(self):
        db = self._fresh_db()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("UPDATE audit_log SET action='tampered' WHERE id=1")

    def test_delete_is_rejected(self):
        db = self._fresh_db()
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM audit_log WHERE id=1")

    def test_existing_v17_db_migrates_to_v18_and_triggers_become_active(self):
        db = self._fresh_db()
        db.execute("UPDATE schema_version SET version=17")
        db.commit()

        initialise_database(db)

        assert db.fetch_one("SELECT version FROM schema_version")["version"] == LATEST_VERSION
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            db.execute("DELETE FROM audit_log WHERE id=1")

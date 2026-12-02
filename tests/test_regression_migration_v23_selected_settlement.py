"""
Regression test: v22 -> v23 migration (driver_settlements.settlement_kind 'selected').

Settling several ticked trips wrote settlement_kind='selected', but the v19 CHECK
only allowed ('trip', 'day'), so the settlement failed with a constraint error.

Verified here: a v22-shaped table (old CHECK) with rows linked from
driver_business_day_closures is rebuilt, rows and ids survive, the links still
resolve, and 'selected' is now accepted.
"""
from __future__ import annotations

import re
import sqlite3

import pytest
from test_regression_m8_tips import _fresh_db

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import LATEST_VERSION, initialise_database


@pytest.fixture(autouse=True)
def _reset_singleton():
    DatabaseConnection.reset()
    yield
    DatabaseConnection.reset()


_INSERT = (
    "INSERT INTO driver_settlements (driver_id, driver_name, settlement_date, settled_by_id, "
    "settled_by_name, settlement_kind) VALUES (1, 'سواق', '2026-12-01', 1, 'مدير', ?)"
)


def _to_v22(db):
    live = db.fetch_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='driver_settlements'")["sql"]
    old = live.replace("'trip', 'selected', 'day'", "'trip', 'day'")
    assert "'trip', 'day'" in old
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    db.execute("DROP TABLE driver_settlements")
    db.execute(old)
    old_cash = db.fetch_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cash_transactions'")["sql"]
    old_cash = re.sub(r",\s*'electricity',.*?'transport'", "", old_cash, flags=re.S)
    assert "'electricity'" not in old_cash
    db.execute("DROP TABLE cash_transactions")
    db.execute(old_cash)
    db.execute("PRAGMA foreign_keys = ON")


def test_v22_to_v23_keeps_rows_and_links_and_accepts_selected():
    db = _fresh_db()
    _to_v22(db)
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(_INSERT, ("selected",))
    db.rollback()
    db.execute(_INSERT, ("trip",))
    db.execute(_INSERT, ("day",))
    db.execute(
        "INSERT INTO cash_transactions (id, shift_id, amount, description, category, user_id) "
        "VALUES (7, 1, 15, 'fee', 'delivery_fees', 1)")
    db.execute(
        "INSERT INTO driver_business_day_closures (driver_id, day_id, settlement_id, expense_id, paid_amount) "
        "VALUES (1, 1, 2, 7, 15)")
    db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO cash_transactions (shift_id, amount, description, category, user_id) "
            "VALUES (1, 5, 'x', 'electricity', 1)")
    db.rollback()
    db.execute("UPDATE schema_version SET version=22")
    db.commit()

    initialise_database(db)

    assert db.fetch_one("SELECT version FROM schema_version")["version"] == LATEST_VERSION
    sql = db.fetch_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='driver_settlements'")["sql"]
    assert "'trip', 'selected', 'day'" in sql and "driver_settlements_v23" not in sql
    rows = db.fetch_all("SELECT id, settlement_kind FROM driver_settlements ORDER BY id")
    assert [(r["id"], r["settlement_kind"]) for r in rows] == [(1, "trip"), (2, "day")]
    assert db.fetch_one("SELECT settlement_id FROM driver_business_day_closures")["settlement_id"] == 2
    assert db.fetch_all("PRAGMA foreign_key_check") == []
    assert re.search(r"idx_driver_settlements_driver_date",
                     " ".join(r["name"] for r in db.fetch_all(
                         "SELECT name FROM sqlite_master WHERE type='index'")))

    assert db.fetch_one("SELECT expense_id FROM driver_business_day_closures")["expense_id"] == 7
    assert db.fetch_one("SELECT category FROM cash_transactions WHERE id = 7")["category"] == "delivery_fees"

    db.execute(_INSERT, ("selected",))
    for cat in ("electricity", "restaurant_breakfast", "warehouse_breakfast", "transport"):
        db.execute(
            "INSERT INTO cash_transactions (shift_id, amount, description, category, user_id) "
            "VALUES (1, 5, 'x', ?, 1)", (cat,))
    db.commit()
    assert db.fetch_one("SELECT COUNT(*) AS n FROM driver_settlements")["n"] == 3
    assert db.fetch_one("SELECT COUNT(*) AS n FROM cash_transactions")["n"] == 5

"""
Regression test: v20 -> v21 migration with REVERSAL rows in cash_ledger.

Root cause:
  _migrate_v20_to_v21 rebuilt cash_ledger from the schema.sql DDL but renamed
  only the first "cash_ledger" in it. The self-referencing foreign key
  (reverses_entry_id) kept pointing at the OLD table, so once any REVERSAL row
  existed, DROP TABLE cash_ledger failed with "FOREIGN KEY constraint failed"
  and the migration rolled back.

Fix verified here: every occurrence is renamed, so the rebuilt table points at
itself, the migration succeeds, and all rows and links survive.
"""
from __future__ import annotations

import re

import pytest
from test_regression_m8_tips import _fresh_db

from broast_pos.core.models.cashier_session import CashierSession, Station
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import LATEST_VERSION, initialise_database
from broast_pos.data.repositories.cashier_session_repository import (
    CashierSessionRepository,
)


@pytest.fixture(autouse=True)
def _reset_singleton():
    DatabaseConnection.reset()
    yield
    DatabaseConnection.reset()


def _insert(db, entry_type, amount, reverses=None):
    db.execute(
        "INSERT INTO cash_ledger (day_id, session_id, entry_type, amount_pt, "
        "reverses_entry_id, actor_id, created_at) "
        "VALUES (1, ?, ?, ?, ?, 1, datetime('now'))",
        (_insert.session_id, entry_type, amount, reverses),
    )


def test_v20_to_v21_with_reversal_rows_keeps_rows_and_self_reference():
    db = _fresh_db()
    session = CashierSessionRepository(db=db).create(
        CashierSession(id=None, day_id=1, user_id=2, station=Station.ALL, opening_float_pt=0)
    )
    _insert.session_id = session.id

    # Recreate the v20 table: same DDL, but without 'REFUND' in the CHECK.
    live_sql = db.fetch_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cash_ledger'"
    )["sql"]
    old_sql = re.sub(r",\s*'REFUND'", "", live_sql)
    assert "'REFUND'" not in old_sql
    db.commit()
    db.execute("DROP TABLE cash_ledger")
    db.execute(old_sql)
    _insert(db, "SALE_CASH", 7000)
    _insert(db, "REVERSAL", -7000, reverses=1)  # the row that broke the migration
    db.execute("UPDATE schema_version SET version=20")
    db.commit()

    initialise_database(db)

    assert db.fetch_one("SELECT version FROM schema_version")["version"] == LATEST_VERSION
    new_sql = db.fetch_one(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='cash_ledger'"
    )["sql"]
    assert "'REFUND'" in new_sql
    assert "cash_ledger_v21" not in new_sql
    assert re.search(r'REFERENCES "?cash_ledger"?\(id\)', new_sql)

    rows = db.fetch_all(
        "SELECT id, entry_type, amount_pt, reverses_entry_id FROM cash_ledger ORDER BY id"
    )
    assert [(r["id"], r["entry_type"], r["amount_pt"], r["reverses_entry_id"]) for r in rows] == [
        (1, "SALE_CASH", 7000, None),
        (2, "REVERSAL", -7000, 1),
    ]

    _insert(db, "REFUND", -3000)  # the new entry type is accepted
    db.commit()
    assert db.fetch_one("SELECT COUNT(*) AS n FROM cash_ledger")["n"] == 3
    assert db.fetch_all("PRAGMA foreign_key_check") == []

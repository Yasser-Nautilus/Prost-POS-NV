"""
Schema migration system — version-tracked, forward-only migrations.

Runs automatically at app startup via ``initialise_database()``.  Each
migration is a plain function (``_migrate_v1_to_v2``, etc.) that receives
the database connection and applies ``ALTER TABLE`` / ``CREATE INDEX``
statements.  Data is never dropped.

Flow:
    1. Read ``schema.sql`` and execute it (idempotent — all CREATE IF NOT EXISTS).
    2. Ensure ``schema_version`` table exists and has a row.
    3. Check current version against ``LATEST_VERSION``.
    4. Apply each pending migration in order.
    5. Update ``schema_version`` to the new version.

Adding a new migration:
    1. Increment ``LATEST_VERSION``.
    2. Write a ``_migrate_vN_to_vN+1(db)`` function below.
    3. Register it in ``_MIGRATIONS`` (at the BOTTOM of the file).

Migration history:
    v1 → v2: Add order_status_history table + indexes.
    v2 → v3: Extend audit_log with entity_type, entity_id, action, reason, before_data, after_data.
    v3 → v4: Add driver_settlements table + index.
    v5 → v6: Add users.pin_salt column (salted+peppered PIN hashing).
    v6 → v7: Durable user-owned parked drafts, separate from orders.
    v7 → v8: Guard new duplicate active dine-in table occupancy.
    v8 → v9: Soft-delete customer addresses without changing order history.
    v9 → v10: Reject new fractional order-item quantities.
    v10 → v11: Nullable audit actor for unauthenticated/system events.
    v11 → v12: Backfill only missing business dates from local opening dates.
    v15 → v16: Add auth_throttle table (persisted login lockout, M5).
    v16 → v17: Add orders.tip_amount + cash_ledger TIP_CASH entry type (M8).
    v17 → v18: audit_log is append-only at the DB level (L8).
    v18 → v19: Add app_settings table (admin-managed table count) and
              driver_settlements.settlement_kind (trip / day), batch 7.
    v19 → v20: Add auth_throttle.lockout_cycles for progressive backoff (N7/M5).
    v21 → v22: Add kitchen_print_jobs (automatic kitchen print retries).
    v22 → v23: driver_settlements.settlement_kind accepts a batch of ticked
              trips; cash_transactions.category gains the quick expense items
              (electricity, restaurant/warehouse breakfast, transport).
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from broast_pos.data.database.connection import DatabaseConnection

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Version tracking (bumped when a new migration is added)
# ---------------------------------------------------------------------------
LATEST_VERSION = 23

# ---------------------------------------------------------------------------
# Path to the schema file (sibling of this module)
# ---------------------------------------------------------------------------
_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def initialise_database(db: DatabaseConnection) -> None:
    """Create tables (if missing) and run any pending migrations.

    Call once at application startup, right after obtaining the singleton.
    """
    _apply_schema(db)
    _ensure_version_row(db)
    _run_pending_migrations(db)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _apply_schema(db: DatabaseConnection) -> None:
    """Execute schema.sql to create all tables and indexes (idempotent)."""
    schema_sql = _SCHEMA_PATH.read_text(encoding="utf-8")
    db.executescript(schema_sql)
    logger.info("Schema applied from %s", _SCHEMA_PATH.name)


def _ensure_version_row(db: DatabaseConnection) -> None:
    """Guarantee that schema_version has exactly one row."""
    row = db.fetch_one("SELECT version FROM schema_version LIMIT 1")
    if row is None:
        db.execute(
            "INSERT INTO schema_version (version) VALUES (?)",
            (LATEST_VERSION,),
        )
        db.commit()
        logger.info("Initialised schema_version to v%d (fresh install)", LATEST_VERSION)


def _get_current_version(db: DatabaseConnection) -> int:
    row = db.fetch_one("SELECT version FROM schema_version LIMIT 1")
    return row["version"]


def _set_version(db: DatabaseConnection, version: int) -> None:
    db.execute(
        "UPDATE schema_version SET version = ?, applied_at = datetime('now', 'localtime')",
        (version,),
    )
    db.commit()


def _run_pending_migrations(db: DatabaseConnection) -> None:
    """Apply every migration between the current version and LATEST_VERSION."""
    current = _get_current_version(db)

    if current >= LATEST_VERSION:
        logger.debug("Schema is up-to-date at v%d", current)
        return

    logger.info("Schema at v%d — migrating to v%d …", current, LATEST_VERSION)

    for from_version in range(current, LATEST_VERSION):
        migration_fn = _MIGRATIONS.get(from_version)
        if migration_fn is None:
            # No migration registered for this step — skip (e.g. initial install)
            continue

        target = from_version + 1
        logger.info("  Applying migration v%d → v%d …", from_version, target)
        try:
            migration_fn(db)
            logger.info("  ✓ Migration v%d → v%d complete", from_version, target)
        except Exception:
            logger.exception(
                "  ✗ Migration v%d → v%d FAILED — rolling back", from_version, target,
            )
            db.rollback()
            raise

    _set_version(db, LATEST_VERSION)
    logger.info("Schema migrated successfully to v%d", LATEST_VERSION)


# ============================================================================
# Migration functions (defined BEFORE _MIGRATIONS dict)
# ============================================================================

def _migrate_v1_to_v2(db: DatabaseConnection) -> None:
    """v1 → v2: Add order_status_history table and its indexes."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS order_status_history (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            order_id         INTEGER NOT NULL REFERENCES orders(id),
            old_status       TEXT,
            new_status       TEXT    NOT NULL,
            changed_by_id    INTEGER,
            changed_by_name  TEXT,
            reason           TEXT,
            changed_at       TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_status_history_order
        ON order_status_history(order_id)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_order_status_history_changed_at
        ON order_status_history(changed_at)
    """)
    db.commit()


def _migrate_v2_to_v3(db: DatabaseConnection) -> None:
    """v2 → v3: Extend audit_log with entity and before/after fields.

    All new columns are nullable — existing rows stay valid.
    """
    new_columns = [
        ("entity_type", "TEXT"),
        ("entity_id",   "INTEGER"),
        ("action",      "TEXT"),
        ("reason",      "TEXT"),
        ("before_data", "TEXT"),
        ("after_data",  "TEXT"),
    ]
    for col_name, col_type in new_columns:
        try:
            db.execute(
                f"ALTER TABLE audit_log ADD COLUMN {col_name} {col_type}"
            )
        except Exception as exc:
            if "duplicate column name" in str(exc).lower():
                logger.debug("audit_log.%s already exists — skipping", col_name)
            else:
                raise
    db.commit()


def _migrate_v3_to_v4(db: DatabaseConnection) -> None:
    """v3 → v4: Add driver_settlements table and index."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS driver_settlements (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            driver_id           INTEGER NOT NULL,
            driver_name         TEXT    NOT NULL,
            settlement_date     TEXT    NOT NULL,
            trip_count          INTEGER NOT NULL DEFAULT 0,
            order_count         INTEGER NOT NULL DEFAULT 0,
            total_order_value   REAL    NOT NULL DEFAULT 0,
            cash_collected      REAL    NOT NULL DEFAULT 0,
            online_paid         REAL    NOT NULL DEFAULT 0,
            total_delivery_fees REAL    NOT NULL DEFAULT 0,
            settled_by_id       INTEGER NOT NULL,
            settled_by_name     TEXT    NOT NULL,
            notes               TEXT,
            settled_at          TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_driver_settlements_driver_date
        ON driver_settlements(driver_id, settlement_date)
    """)
    db.commit()


def _migrate_v4_to_v5(db: DatabaseConnection) -> None:
    """v4 → v5: Add cashier_sessions + cash_ledger tables (Phase 1 of v2)."""

    # ── 1. Extend shifts table with business-date + close metadata ────
    # SQLite does not support ADD COLUMN IF NOT EXISTS, so we check first.
    existing_cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(shifts)")}

    for col_def in (
        ("business_date",     "TEXT"),
        ("opened_float_note", "TEXT"),
        ("closed_reason",     "TEXT"),
    ):
        col_name, col_type = col_def
        if col_name not in existing_cols:
            db.execute(f"ALTER TABLE shifts ADD COLUMN {col_name} {col_type}")

    # opened_at is local wall time already, never apply localtime twice.
    # Back-fill business_date for all existing rows
    db.execute(
        "UPDATE shifts SET business_date = date(substr(opened_at,1,10)) WHERE business_date IS NULL"
    )

    # ── 2. cashier_sessions ───────────────────────────────────────────
    db.execute("""
        CREATE TABLE IF NOT EXISTS cashier_sessions (
            id                    INTEGER PRIMARY KEY AUTOINCREMENT,
            day_id                INTEGER NOT NULL REFERENCES shifts(id),
            user_id               INTEGER NOT NULL REFERENCES users(id),
            station               TEXT    NOT NULL
                                    CHECK (station IN ('ALL','COUNTER','DELIVERY')),
            is_open               INTEGER NOT NULL DEFAULT 1
                                    CHECK (is_open IN (0, 1)),
            opened_at             TEXT    NOT NULL,
            closed_at             TEXT,
            opening_float_pt      INTEGER NOT NULL DEFAULT 0
                                    CHECK (opening_float_pt >= 0),
            counted_cash_pt       INTEGER,
            expected_cash_pt      INTEGER,
            variance_pt           INTEGER,
            variance_approved_by  INTEGER REFERENCES users(id),
            variance_reason       TEXT,
            handover_to_session   INTEGER REFERENCES cashier_sessions(id)
        )
    """)

    # At most one open session per station per day
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_open_station
        ON cashier_sessions(day_id, station) WHERE is_open = 1
    """)

    # ALL station cannot coexist with COUNTER or DELIVERY (and vice-versa)
    # Checked here at the service layer with a clear Arabic message;
    # the trigger is a second line of defence.
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_station_exclusive
        BEFORE INSERT ON cashier_sessions
        WHEN NEW.is_open = 1
          AND EXISTS (
              SELECT 1 FROM cashier_sessions s
              WHERE s.day_id = NEW.day_id
                AND s.is_open = 1
                AND (
                    NEW.station = 'ALL'
                    OR s.station = 'ALL'
                )
          )
        BEGIN
            SELECT RAISE(ABORT, 'station_conflict:لا يمكن فتح وردية الكل مع وردية تخصص في نفس اليوم');
        END
    """)

    # ── 3. cash_ledger ────────────────────────────────────────────────
    db.execute("""
        CREATE TABLE IF NOT EXISTS cash_ledger (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            day_id            INTEGER NOT NULL REFERENCES shifts(id),
            session_id        INTEGER NOT NULL REFERENCES cashier_sessions(id),
            entry_type        TEXT NOT NULL CHECK (entry_type IN (
                'OPENING_FLOAT','HANDOVER_IN','HANDOVER_OUT','SALE_CASH',
                'DRIVER_REMITTANCE','DRIVER_FEE_PAYOUT','EXPENSE',
                'CASH_DROP','REVERSAL','ADJUSTMENT'
            )),
            amount_pt         INTEGER NOT NULL,
            order_id          INTEGER REFERENCES orders(id),
            trip_id           INTEGER REFERENCES delivery_trips(id),
            expense_id        INTEGER,
            reverses_entry_id INTEGER REFERENCES cash_ledger(id),
            actor_id          INTEGER NOT NULL REFERENCES users(id),
            approved_by       INTEGER REFERENCES users(id),
            reason            TEXT,
            created_at        TEXT NOT NULL
        )
    """)

    # Indexes for performance
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_ledger_session
        ON cash_ledger(session_id)
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_ledger_day
        ON cash_ledger(day_id)
    """)

    # Append-only enforcement: no UPDATE or DELETE ever
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS cash_ledger_no_update
        BEFORE UPDATE ON cash_ledger
        BEGIN SELECT RAISE(ABORT, 'cash_ledger is append-only'); END
    """)
    db.execute("""
        CREATE TRIGGER IF NOT EXISTS cash_ledger_no_delete
        BEFORE DELETE ON cash_ledger
        BEGIN SELECT RAISE(ABORT, 'cash_ledger is append-only'); END
    """)

    # Idempotency: one SALE_CASH per order, one DRIVER_REMITTANCE per trip
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_sale
        ON cash_ledger(order_id) WHERE entry_type = 'SALE_CASH'
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_remit
        ON cash_ledger(trip_id) WHERE entry_type = 'DRIVER_REMITTANCE'
    """)
    db.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_driver_payout
        ON cash_ledger(trip_id) WHERE entry_type = 'DRIVER_FEE_PAYOUT'
    """)

    db.commit()


def _migrate_v5_to_v6(db: DatabaseConnection) -> None:
    """v5 → v6: Add users.pin_salt for salted+peppered PIN hashing.

    The column is nullable. Existing users keep their legacy (unsalted)
    hash — pin_salt stays NULL and they are transparently upgraded to a
    salted hash on their next successful login (see AuthService).
    """
    existing_cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(users)")}
    if "pin_salt" not in existing_cols:
        db.execute("ALTER TABLE users ADD COLUMN pin_salt TEXT")
    db.commit()


def _migrate_v6_to_v7(db: DatabaseConnection) -> None:
    """Add recoverable private work without touching confirmed orders."""
    db.execute("""
        CREATE TABLE IF NOT EXISTS parked_order_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            payload TEXT NOT NULL,
            baseline TEXT,
            updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_parked_draft_user ON parked_order_drafts(user_id,id)")
    db.commit()


def _migrate_v7_to_v8(db: DatabaseConnection) -> None:
    """Guard new occupancy without rewriting pre-existing duplicate orders."""
    # Idempotent schema creates the triggers for fresh installs and upgrades.
    _apply_schema(db)


def _migrate_v8_to_v9(db: DatabaseConnection) -> None:
    """Keep deleted addresses as history, hide them from future selection."""
    columns = {row["name"] for row in db.fetch_all("PRAGMA table_info(customer_addresses)")}
    if "is_active" not in columns:
        db.execute("ALTER TABLE customer_addresses ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1))")
    db.commit()


def _migrate_v9_to_v10(db: DatabaseConnection) -> None:
    """Reject new fractional unit counts without rewriting old order lines."""
    _apply_schema(db)


def _migrate_v10_to_v11(db: DatabaseConnection) -> None:
    """Allow unknown audit actors, preserving IDs and every historical field."""
    columns = db.fetch_all("PRAGMA table_info(audit_log)")
    if not next(row for row in columns if row["name"] == "user_id")["notnull"]:
        return
    schema = _SCHEMA_PATH.read_text(encoding="utf-8")
    ddl = schema[schema.index("CREATE TABLE IF NOT EXISTS audit_log ("):]
    ddl = ddl[:ddl.index(");") + 2].replace("audit_log", "audit_log_v11", 1)
    names = ",".join(row["name"] for row in columns)
    with db.transaction():
        db.execute(ddl)
        db.execute(f"INSERT INTO audit_log_v11 ({names}) SELECT {names} FROM audit_log")
        db.execute("DROP TABLE audit_log")
        db.execute("ALTER TABLE audit_log_v11 RENAME TO audit_log")


def _migrate_v11_to_v12(db: DatabaseConnection) -> None:
    """Fill only missing dates from stored local wall-clock dates.

    Non-NULL historical dates may be explicit choices or old backfills. They
    cannot be distinguished safely, so do not automatically rewrite them.
    """
    with db.transaction():
        db.execute("UPDATE shifts SET business_date=date(substr(opened_at,1,10)) WHERE business_date IS NULL")


def _migrate_v12_to_v13(db: DatabaseConnection) -> None:
    """Add users.phone (drivers must have a phone number)."""
    cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(users)")}
    if "phone" not in cols:
        with db.transaction():
            db.execute("ALTER TABLE users ADD COLUMN phone TEXT")


def _migrate_v16_to_v17(db: DatabaseConnection) -> None:
    """M8: orders.tip_amount + a TIP_CASH ledger entry type.

    tip_amount is a plain additive column. cash_ledger's entry_type CHECK
    constraint is baked into the table at creation, so SQLite can't just
    ALTER it — the table is rebuilt from the current schema.sql DDL (same
    approach as v10→v11), data copied across, then _apply_schema recreates
    its indexes/triggers (idempotent, safe to re-run).
    """
    order_cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(orders)")}
    with db.transaction():
        if "tip_amount" not in order_cols:
            db.execute("ALTER TABLE orders ADD COLUMN tip_amount REAL NOT NULL DEFAULT 0")

        ledger_cols = [row["name"] for row in db.fetch_all("PRAGMA table_info(cash_ledger)")]
        if ledger_cols:
            schema = _SCHEMA_PATH.read_text(encoding="utf-8")
            start = schema.index("CREATE TABLE IF NOT EXISTS cash_ledger (")
            ddl = schema[start:schema.index(");", start) + 2].replace("cash_ledger", "cash_ledger_v17")
            names = ",".join(ledger_cols)
            db.execute(ddl)
            db.execute(f"INSERT INTO cash_ledger_v17 ({names}) SELECT {names} FROM cash_ledger")
            db.execute("DROP TABLE cash_ledger")
            db.execute("ALTER TABLE cash_ledger_v17 RENAME TO cash_ledger")
    _apply_schema(db)


def _migrate_v20_to_v21(db: DatabaseConnection) -> None:
    """v20 → v21: Add is_refunded + refunded_at to orders; add REFUND to cash_ledger entry_type.

    cash_ledger's CHECK constraint is baked in at CREATE TABLE time (SQLite can't
    ALTER it), so the table is rebuilt from the updated schema.sql DDL exactly as
    _migrate_v16_to_v17 did for TIP_CASH, then _apply_schema recreates indices/triggers.
    """
    order_cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(orders)")}
    with db.transaction():
        if "is_refunded" not in order_cols:
            db.execute(
                "ALTER TABLE orders ADD COLUMN is_refunded INTEGER NOT NULL DEFAULT 0 "
                "CHECK (is_refunded IN (0, 1))"
            )
        if "refunded_at" not in order_cols:
            db.execute("ALTER TABLE orders ADD COLUMN refunded_at TEXT")

        ledger_row = db.fetch_one(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='cash_ledger'"
        )
        if ledger_row and "'REFUND'" not in ledger_row["sql"]:
            ledger_cols = [row["name"] for row in db.fetch_all("PRAGMA table_info(cash_ledger)")]
            schema = _SCHEMA_PATH.read_text(encoding="utf-8")
            start = schema.index("CREATE TABLE IF NOT EXISTS cash_ledger (")
            ddl = schema[start:schema.index(");", start) + 2].replace("cash_ledger", "cash_ledger_v21")
            names = ",".join(ledger_cols)
            db.execute(ddl)
            db.execute(f"INSERT INTO cash_ledger_v21 ({names}) SELECT {names} FROM cash_ledger")
            db.execute("DROP TABLE cash_ledger")
            db.execute("ALTER TABLE cash_ledger_v21 RENAME TO cash_ledger")
    _apply_schema(db)


def _migrate_v19_to_v20(db: DatabaseConnection) -> None:
    """v19 → v20: Add lockout_cycles to auth_throttle for progressive backoff (N7/M5)."""
    cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(auth_throttle)")}
    if "lockout_cycles" not in cols:
        with db.transaction():
            db.execute(
                "ALTER TABLE auth_throttle ADD COLUMN lockout_cycles INTEGER NOT NULL DEFAULT 0"
            )


def _migrate_v18_to_v19(db: DatabaseConnection) -> None:
    """Batch 7: driver_settlements.settlement_kind + app_settings table.

    Existing rows are 'trip' unless a day-closure marker points at them, which
    identifies the old end-of-day settlements (items 4/5).
    """
    cols = {row["name"] for row in db.fetch_all("PRAGMA table_info(driver_settlements)")}
    with db.transaction():
        if "settlement_kind" not in cols:
            db.execute(
                "ALTER TABLE driver_settlements ADD COLUMN settlement_kind TEXT NOT NULL "
                "DEFAULT 'trip' CHECK (settlement_kind IN ('trip', 'day'))"
            )
        for closures in ("driver_day_closures", "driver_business_day_closures"):
            if db.fetch_one("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (closures,)):
                db.execute(
                    f"UPDATE driver_settlements SET settlement_kind='day' "
                    f"WHERE id IN (SELECT settlement_id FROM {closures} WHERE settlement_id IS NOT NULL)"
                )
    _apply_schema(db)


# (table, text that is present in its CHECK once rebuilt) for the v23 rebuilds.
_V23_REBUILDS = (
    ("driver_settlements", "'trip', 'selected', 'day'"),
    ("cash_transactions", "'electricity'"),
)


def _migrate_v22_to_v23(db: DatabaseConnection) -> None:
    """v22 → v23: widen two CHECK constraints (SQLite cannot alter a CHECK).

    * driver_settlements.settlement_kind also accepts selected (several ticked
      trips settled as one record; the v19 CHECK only allowed trip/day).
    * cash_transactions.category also accepts electricity, restaurant_breakfast,
      warehouse_breakfast and transport (quick expense items that map to fixed
      cells in the day sheet).

    Each table is rebuilt from the schema.sql DDL and its rows copied across with
    their ids, so every foreign key that points at it still resolves (checked
    before commit). A snapshot of the database file is taken first.
    """
    todo = []
    for table, marker in _V23_REBUILDS:
        row = db.fetch_one(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))
        if row is not None and marker not in row["sql"]:
            todo.append(table)
    if not todo:
        _apply_schema(db)
        return

    path = str(getattr(db, "path", "") or "")
    if path and path != ":memory:":
        try:
            from broast_pos.operations.auto_backup import run_backup

            snap = run_backup(path, reason="pre-v23")
            logger.info("  pre-v23 backup: %s", snap)
        except Exception:  # noqa: BLE001 - a failed snapshot must not hide the real error
            logger.exception("  pre-v23 backup failed (continuing)")

    schema = _SCHEMA_PATH.read_text(encoding="utf-8")
    plans = []
    for table in todo:
        cols = [r["name"] for r in db.fetch_all(f"PRAGMA table_info({table})")]
        start = schema.index(f"CREATE TABLE IF NOT EXISTS {table} (")
        ddl = schema[start:schema.index(");", start) + 2].replace(table, f"{table}_v23")
        plans.append((table, ",".join(cols), ddl))

    # SQLite's documented table-rebuild recipe: foreign keys are switched off
    # OUTSIDE the transaction (the pragma is a no-op inside one), the tables are
    # rebuilt, the links are re-checked, then enforcement is restored.
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    try:
        with db.transaction():
            for table, names, ddl in plans:
                db.execute(ddl)
                db.execute(
                    f"INSERT INTO {table}_v23 ({names}) SELECT {names} FROM {table}")
                db.execute(f"DROP TABLE {table}")
                db.execute(f"ALTER TABLE {table}_v23 RENAME TO {table}")
            broken = db.fetch_all("PRAGMA foreign_key_check")
            if broken:
                raise RuntimeError(f"v23 rebuild broke {len(broken)} foreign key link(s)")
    finally:
        db.execute("PRAGMA foreign_keys = ON")
    _apply_schema(db)


# ---------------------------------------------------------------------------
# Migration registry — maps from_version → migration function
# NOTE: Must be defined AFTER all migration functions are declared.
# ---------------------------------------------------------------------------
_MIGRATIONS: dict = {
    1: _migrate_v1_to_v2,
    2: _migrate_v2_to_v3,
    3: _migrate_v3_to_v4,
    4: _migrate_v4_to_v5,
    5: _migrate_v5_to_v6,
    6: _migrate_v6_to_v7,
    7: _migrate_v7_to_v8,
    8: _migrate_v8_to_v9,
    9: _migrate_v9_to_v10,
    10: _migrate_v10_to_v11,
    11: _migrate_v11_to_v12,
    12: _migrate_v12_to_v13,
    13: _apply_schema,
    14: _apply_schema,
    15: _apply_schema,
    16: _migrate_v16_to_v17,
    17: _apply_schema,
    18: _migrate_v18_to_v19,
    19: _migrate_v19_to_v20,
    20: _migrate_v20_to_v21,
    21: _apply_schema,  # v22: kitchen_print_jobs (durable kitchen print queue)
    22: _migrate_v22_to_v23,
}

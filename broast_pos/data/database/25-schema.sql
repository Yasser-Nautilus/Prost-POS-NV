-- ============================================================================
-- Prost POS — Database Schema (v4)
--
-- 14 core tables + 1 meta table (schema_version).
-- NO modifier tables — product variations are separate product rows.
--
-- Conventions:
--   • All IDs are INTEGER PRIMARY KEY AUTOINCREMENT.
--   • All timestamps are TEXT in ISO 8601 format (YYYY-MM-DDTHH:MM:SS).
--   • Booleans are INTEGER (0/1) with CHECK constraints.
--   • Foreign keys reference parent(id) and are enforced via PRAGMA.
--   • UNIQUE constraints noted in PROGRESS.md are applied here.
-- ============================================================================


-- ---------------------------------------------------------------------------
-- Meta: schema version tracking (used by migrations.py)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_version (
    version     INTEGER NOT NULL DEFAULT 1,
    applied_at  TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);


-- ---------------------------------------------------------------------------
-- 1. users
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT    NOT NULL,
    display_name  TEXT    NOT NULL,
    avatar_path   TEXT,
    pin_hash      TEXT    NOT NULL UNIQUE,   -- SHA-256, enables identification by PIN alone
    pin_salt      TEXT,                       -- per-user random salt (NULL = legacy unsalted hash)
    role          TEXT    NOT NULL CHECK (role IN ('cashier', 'manager', 'admin')),
    cashier_slot  INTEGER CHECK (cashier_slot IN (1, 2) OR cashier_slot IS NULL),  -- NULL for drivers
    phone         TEXT,                       -- required for drivers (delivery staff)
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);


-- ---------------------------------------------------------------------------
-- 2. categories
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS categories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    sort_order  INTEGER NOT NULL DEFAULT 0,
    is_active   INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);


-- ---------------------------------------------------------------------------
-- 3. products
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    price         REAL    NOT NULL CHECK (price >= 0),
    category_id   INTEGER NOT NULL REFERENCES categories(id),
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    sort_order    INTEGER NOT NULL DEFAULT 0
);


-- ---------------------------------------------------------------------------
-- 4. customers
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS customers (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT    NOT NULL,
    phone       TEXT    NOT NULL UNIQUE,  -- 11-digit Egyptian (starts with 01)
    notes       TEXT,
    created_at  TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);


-- ---------------------------------------------------------------------------
-- 5. zones
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS zones (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT    NOT NULL,
    delivery_fee  REAL    NOT NULL CHECK (delivery_fee >= 0),
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1))
);


-- ---------------------------------------------------------------------------
-- 6. customer_addresses
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS customer_addresses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id   INTEGER NOT NULL REFERENCES customers(id),
    street_name   TEXT    NOT NULL,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    zone_id       INTEGER NOT NULL REFERENCES zones(id),
    zone_name     TEXT    NOT NULL,        -- denormalized for display
    delivery_fee  REAL    NOT NULL         -- copied from zone at creation time
);


-- ---------------------------------------------------------------------------
-- 7. shifts
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shifts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_by          INTEGER NOT NULL REFERENCES users(id),
    opened_at          TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    closed_by          INTEGER REFERENCES users(id),
    closed_at          TEXT,
    next_invoice_no    INTEGER NOT NULL DEFAULT 1,
    is_active          INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    summary_printed_at TEXT,
    -- v5 additions
    business_date      TEXT,            -- Local opening date, no second timezone conversion
    opened_float_note  TEXT,
    closed_reason      TEXT             -- e.g. 'closed_without_print: printer down'
);

-- ---------------------------------------------------------------------------
-- 8. orders
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Invoice
    invoice_no        INTEGER NOT NULL,
    shift_id          INTEGER NOT NULL REFERENCES shifts(id),

    -- Type & status
    order_type        TEXT    NOT NULL CHECK (order_type IN ('dine_in', 'takeaway', 'delivery', 'pickup')),
    status            TEXT    NOT NULL DEFAULT 'new'
                              CHECK (status IN ('new', 'preparing', 'ready', 'out_for_delivery', 'delivered', 'completed', 'cancelled')),
    table_no          INTEGER,                              -- dine-in only

    -- Customer info (denormalized for receipt / history)
    customer_id       INTEGER REFERENCES customers(id),
    customer_name     TEXT,
    customer_phone    TEXT,
    customer_address  TEXT,
    customer_zone     TEXT,
    delivery_fee      REAL    NOT NULL DEFAULT 0,

    -- Driver (delivery only)
    driver_id         INTEGER REFERENCES users(id),
    driver_name       TEXT,

    -- Financial breakdown
    subtotal          REAL    NOT NULL DEFAULT 0,
    discount_amount   REAL    NOT NULL DEFAULT 0,
    discount_type     TEXT    CHECK (discount_type IN ('flat', 'percent') OR discount_type IS NULL),
    service_amount    REAL    NOT NULL DEFAULT 0,
    tip_amount        REAL    NOT NULL DEFAULT 0,  -- M8: gratuity, kept out of `total` and revenue reports
    total             REAL    NOT NULL DEFAULT 0,

    -- Payment
    payment_method    TEXT    CHECK (payment_method IN ('cash', 'visa', 'online') OR payment_method IS NULL),
    amount_paid       REAL    NOT NULL DEFAULT 0,
    change_given      REAL    NOT NULL DEFAULT 0,
    is_paid           INTEGER NOT NULL DEFAULT 0 CHECK (is_paid IN (0, 1)),
    paid_at           TEXT,

    -- Creator
    created_by_id     INTEGER NOT NULL REFERENCES users(id),
    created_by_name   TEXT    NOT NULL,
    cashier_slot      INTEGER NOT NULL CHECK (cashier_slot IN (1, 2)),

    -- Cancellation
    cancelled_by_id   INTEGER REFERENCES users(id),
    cancelled_by_name TEXT,
    cancel_reason     TEXT,
    cancelled_at      TEXT,

    -- Refund (N9/N14)
    is_refunded       INTEGER NOT NULL DEFAULT 0 CHECK (is_refunded IN (0, 1)),
    refunded_at       TEXT,

    -- Timestamps
    created_at        TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at        TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),

    -- Table constraints
    UNIQUE(invoice_no, shift_id)                           -- unique per shift
);


-- ---------------------------------------------------------------------------
-- 9. order_items
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_items (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id      INTEGER NOT NULL REFERENCES orders(id),
    product_id    INTEGER NOT NULL REFERENCES products(id),
    product_name  TEXT    NOT NULL,           -- denormalized for receipts
    quantity      INTEGER NOT NULL CHECK (quantity > 0),  -- INTEGER, not REAL
    unit_price    REAL    NOT NULL CHECK (unit_price >= 0),
    total_price   REAL    NOT NULL CHECK (total_price >= 0),
    notes         TEXT                        -- per-item special instructions
);


-- ---------------------------------------------------------------------------
-- 10. delivery_trips
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS delivery_trips (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    driver_id           INTEGER NOT NULL REFERENCES users(id),
    driver_name         TEXT    NOT NULL,
    created_at          TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    dispatched_at       TEXT,
    returned_at         TEXT,
    settled_at          TEXT,
    cash_collected      REAL,    -- calculated & stored at settlement (snapshot)
    total_delivery_fees REAL,    -- calculated & stored at settlement (snapshot)
    is_settled          INTEGER NOT NULL DEFAULT 0 CHECK (is_settled IN (0, 1))
);


-- ---------------------------------------------------------------------------
-- 11. delivery_trip_orders (join table — no autoincrement PK)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS delivery_trip_orders (
    trip_id   INTEGER NOT NULL REFERENCES delivery_trips(id),
    order_id  INTEGER NOT NULL REFERENCES orders(id),
    PRIMARY KEY (trip_id, order_id)
);


-- ---------------------------------------------------------------------------
-- 12. driver_attendance
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS driver_attendance (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    driver_id     INTEGER NOT NULL REFERENCES users(id),
    check_in_at   TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    check_out_at  TEXT                  -- NULL = still checked in
);


-- ---------------------------------------------------------------------------
-- 13. shift_transfers
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS shift_transfers (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id          INTEGER NOT NULL REFERENCES shifts(id),
    from_user_id      INTEGER NOT NULL REFERENCES users(id),
    to_user_id        INTEGER NOT NULL REFERENCES users(id),
    timestamp         TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    summary_snapshot  TEXT    NOT NULL   -- JSON: sales, expenses, pending at transfer time
);


-- ---------------------------------------------------------------------------
-- 14. cash_transactions
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cash_transactions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    shift_id      INTEGER NOT NULL REFERENCES shifts(id),
    type          TEXT    NOT NULL DEFAULT 'expense' CHECK (type = 'expense'),  -- expense only
    amount        REAL    NOT NULL CHECK (amount > 0),
    description   TEXT    NOT NULL,
    category      TEXT    NOT NULL CHECK (category IN (
        'delivery_fees', 'supplies', 'other',
        'electricity', 'restaurant_breakfast', 'warehouse_breakfast', 'transport')),
    timestamp     TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    user_id       INTEGER NOT NULL REFERENCES users(id)
    -- IMMUTABLE: application layer enforces no UPDATE / DELETE
);


-- ---------------------------------------------------------------------------
-- 15. audit_log
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_log (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type   TEXT    NOT NULL,
    user_id      INTEGER REFERENCES users(id), -- NULL for unauthenticated/system events
    user_name    TEXT    NOT NULL,
    order_id     INTEGER REFERENCES orders(id),  -- nullable (not all events are order-related)
    details      TEXT,                            -- JSON: cancel reason, discount info, etc.
    -- Extended fields (added in v3 migration):
    entity_type  TEXT,                            -- 'order', 'trip', 'customer', 'user', 'shift'
    entity_id    INTEGER,                         -- ID of the affected entity
    action       TEXT,                            -- human-readable action description
    reason       TEXT,                            -- why this action was performed
    before_data  TEXT,                            -- JSON snapshot before change
    after_data   TEXT,                            -- JSON snapshot after change
    timestamp    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- L8: append-only at the DB level, same protection as cash_ledger — nothing
-- in the app ever updates or deletes an audit_log row, so a tampered trail
-- can only mean an external tool bypassed the app, and this makes that fail.
CREATE TRIGGER IF NOT EXISTS audit_log_no_update
BEFORE UPDATE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;

CREATE TRIGGER IF NOT EXISTS audit_log_no_delete
BEFORE DELETE ON audit_log
BEGIN SELECT RAISE(ABORT, 'audit_log is append-only'); END;


-- ============================================================================
-- PERFORMANCE INDEXES
--
-- At 300+ orders/day, unindexed queries degrade within weeks.
-- These cover all critical query paths used by repositories.
-- ============================================================================

-- Orders: filter by status (active orders, completed, cancelled)
CREATE INDEX IF NOT EXISTS idx_orders_status
    ON orders(status);

-- Orders: filter by type (dine_in, takeaway, delivery, pickup)
CREATE INDEX IF NOT EXISTS idx_orders_type
    ON orders(order_type);

-- Orders: date-range queries (daily reports, shift summaries)
CREATE INDEX IF NOT EXISTS idx_orders_created_at
    ON orders(created_at);

-- Orders: find all orders assigned to a driver
CREATE INDEX IF NOT EXISTS idx_orders_driver
    ON orders(driver_id);

-- Orders: find active dine-in order by table number (pay/edit flow)
CREATE INDEX IF NOT EXISTS idx_orders_table_no
    ON orders(table_no);

-- Customers: exact phone lookup (11-digit Egyptian number)
CREATE INDEX IF NOT EXISTS idx_customers_phone
    ON customers(phone);

-- Customer addresses: all addresses for a given customer
CREATE INDEX IF NOT EXISTS idx_addresses_customer
    ON customer_addresses(customer_id);

-- Products: fast category-based filtering for POS grid
CREATE INDEX IF NOT EXISTS idx_products_category
    ON products(category_id);

-- Delivery trips: all trips for a specific driver
CREATE INDEX IF NOT EXISTS idx_trips_driver
    ON delivery_trips(driver_id);

-- Delivery trips: find unsettled trips quickly
CREATE INDEX IF NOT EXISTS idx_trips_settled
    ON delivery_trips(is_settled);

-- Driver attendance: check-in status for a driver
CREATE INDEX IF NOT EXISTS idx_attendance_driver
    ON driver_attendance(driver_id);


-- ---------------------------------------------------------------------------
-- 16. order_status_history  (added in v2 migration)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_status_history (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id         INTEGER NOT NULL REFERENCES orders(id),
    old_status       TEXT,                            -- NULL for the initial NEW record
    new_status       TEXT    NOT NULL,
    changed_by_id    INTEGER,
    changed_by_name  TEXT,
    reason           TEXT,                            -- optional (e.g. cancellation reason)
    changed_at       TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_order_status_history_order
    ON order_status_history(order_id);

CREATE INDEX IF NOT EXISTS idx_order_status_history_changed_at
    ON order_status_history(changed_at);


-- ---------------------------------------------------------------------------
-- 17. driver_settlements  (added in v4 migration)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS driver_settlements (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,

    driver_id           INTEGER NOT NULL,
    driver_name         TEXT    NOT NULL,

    settlement_date     TEXT    NOT NULL,    -- YYYY-MM-DD (business date)

    -- Counts
    trip_count          INTEGER NOT NULL DEFAULT 0,
    order_count         INTEGER NOT NULL DEFAULT 0,

    -- Financial snapshot (calculated server-side at settlement time)
    total_order_value   REAL    NOT NULL DEFAULT 0,
    cash_collected      REAL    NOT NULL DEFAULT 0,
    online_paid         REAL    NOT NULL DEFAULT 0,
    total_delivery_fees REAL    NOT NULL DEFAULT 0,

    -- Who performed the settlement
    settled_by_id       INTEGER NOT NULL,
    settled_by_name     TEXT    NOT NULL,

    notes               TEXT,

    -- Batch 7 (item 5): 'trip' = one trip settled on its own; 'day' = the
    -- end-of-day settlement (the whole day's total, books the delivery fee),
    -- selected (v23) = several ticked trips settled as one record.
    settlement_kind     TEXT    NOT NULL DEFAULT 'trip' CHECK (settlement_kind IN ('trip', 'selected', 'day')),

    settled_at          TEXT    NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_driver_settlements_driver_date
    ON driver_settlements(driver_id, settlement_date);


-- ---------------------------------------------------------------------------
-- 18. cashier_sessions  (added in v5 migration)
-- ---------------------------------------------------------------------------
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
                            CHECK (opening_float_pt >= 0),  -- piasters
    counted_cash_pt       INTEGER,          -- blind count at close
    expected_cash_pt      INTEGER,          -- SUM(ledger) snapshot at close
    variance_pt           INTEGER,          -- counted − expected
    variance_approved_by  INTEGER REFERENCES users(id),
    variance_reason       TEXT,
    handover_to_session   INTEGER REFERENCES cashier_sessions(id)
);

-- At most one open session per station per day
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_station
    ON cashier_sessions(day_id, station) WHERE is_open = 1;

-- ALL station cannot coexist with COUNTER or DELIVERY (second line of defence;
-- the service layer provides the Arabic error message)
CREATE TRIGGER IF NOT EXISTS trg_station_exclusive
BEFORE INSERT ON cashier_sessions
WHEN NEW.is_open = 1
  AND EXISTS (
      SELECT 1 FROM cashier_sessions s
      WHERE s.day_id = NEW.day_id
        AND s.is_open = 1
        AND (NEW.station = 'ALL' OR s.station = 'ALL')
  )
BEGIN
    SELECT RAISE(ABORT, 'station_conflict:لا يمكن فتح وردية الكل مع وردية تخصص في نفس اليوم');
END;


-- ---------------------------------------------------------------------------
-- 19. cash_ledger  (added in v5 migration)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cash_ledger (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    day_id            INTEGER NOT NULL REFERENCES shifts(id),
    session_id        INTEGER NOT NULL REFERENCES cashier_sessions(id),
    entry_type        TEXT NOT NULL CHECK (entry_type IN (
        'OPENING_FLOAT','HANDOVER_IN','HANDOVER_OUT','SALE_CASH','TIP_CASH',
        'DRIVER_REMITTANCE','DRIVER_FEE_PAYOUT','EXPENSE',
        'CASH_DROP','REVERSAL','ADJUSTMENT','REFUND'
    )),
    amount_pt         INTEGER NOT NULL,   -- signed piasters: + into drawer, − out
    order_id          INTEGER REFERENCES orders(id),
    trip_id           INTEGER REFERENCES delivery_trips(id),
    expense_id        INTEGER,
    reverses_entry_id INTEGER REFERENCES cash_ledger(id),
    actor_id          INTEGER NOT NULL REFERENCES users(id),
    approved_by       INTEGER REFERENCES users(id),
    reason            TEXT,
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_session ON cash_ledger(session_id);
CREATE INDEX IF NOT EXISTS idx_ledger_day     ON cash_ledger(day_id);

-- Append-only enforcement at DB level
CREATE TRIGGER IF NOT EXISTS cash_ledger_no_update
BEFORE UPDATE ON cash_ledger
BEGIN SELECT RAISE(ABORT, 'cash_ledger is append-only'); END;

CREATE TRIGGER IF NOT EXISTS cash_ledger_no_delete
BEFORE DELETE ON cash_ledger
BEGIN SELECT RAISE(ABORT, 'cash_ledger is append-only'); END;

-- Idempotency: one SALE_CASH per order, one DRIVER_REMITTANCE / DRIVER_FEE_PAYOUT per trip
CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_sale
    ON cash_ledger(order_id) WHERE entry_type = 'SALE_CASH';

-- M8: one TIP_CASH per order (the gratuity entry, kept separate from SALE_CASH revenue)
CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_tip
    ON cash_ledger(order_id) WHERE entry_type = 'TIP_CASH';

CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_remit
    ON cash_ledger(trip_id) WHERE entry_type = 'DRIVER_REMITTANCE';

CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_driver_payout
    ON cash_ledger(trip_id) WHERE entry_type = 'DRIVER_FEE_PAYOUT';

-- Private cashier drafts, separate from confirmed orders and accounting.
CREATE TABLE IF NOT EXISTS parked_order_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    payload TEXT NOT NULL,
    baseline TEXT,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
CREATE INDEX IF NOT EXISTS idx_parked_draft_user ON parked_order_drafts(user_id,id);
-- Kitchen tickets waiting for, or done with, the kitchen printer (v22).
-- One row per ticket; see infrastructure/printing/kitchen_queue.py.
CREATE TABLE IF NOT EXISTS kitchen_print_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER,  -- orders.id; no FK so a ticket record never blocks an order write
    invoice_no INTEGER,
    kind TEXT NOT NULL CHECK (kind IN ('new', 'amend', 'resend')),
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'printing', 'printed', 'failed', 'cancelled', 'superseded')),
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 6,
    partial INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TEXT NOT NULL,
    printed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_kitchen_jobs_status ON kitchen_print_jobs(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_kitchen_jobs_order ON kitchen_print_jobs(order_id);
-- Guard entry into an occupied confirmed dine-in table at the database boundary.
-- Existing duplicates remain intact and can still be amended, paid, cancelled,
-- or moved away. No automatic merge, deletion, or historical rewrite.
CREATE TRIGGER IF NOT EXISTS trg_orders_table_insert
BEFORE INSERT ON orders
WHEN NEW.order_type = 'dine_in'
 AND NEW.status NOT IN ('completed','cancelled') AND NEW.table_no IS NOT NULL
 AND EXISTS (
    SELECT 1 FROM orders WHERE order_type='dine_in'
    AND status NOT IN ('completed','cancelled') AND table_no=NEW.table_no
 )
BEGIN
    SELECT RAISE(ABORT,'active_dine_in_table_occupied');
END;

CREATE TRIGGER IF NOT EXISTS trg_orders_table_update
BEFORE UPDATE OF table_no,order_type,status ON orders
WHEN NEW.order_type = 'dine_in'
 AND NEW.status NOT IN ('completed','cancelled') AND NEW.table_no IS NOT NULL
 AND NOT (OLD.order_type='dine_in'
          AND OLD.status NOT IN ('completed','cancelled')
          AND OLD.table_no IS NEW.table_no)
 AND EXISTS (
    SELECT 1 FROM orders WHERE order_type='dine_in'
    AND status NOT IN ('completed','cancelled') AND table_no=NEW.table_no
    AND id != OLD.id
 )
BEGIN
    SELECT RAISE(ABORT,'active_dine_in_table_occupied');
END;

-- SQLite INTEGER affinity alone still stores real fractions. Guard all writers.
CREATE TRIGGER IF NOT EXISTS trg_order_items_unit_insert
BEFORE INSERT ON order_items
WHEN typeof(NEW.quantity) != 'integer' OR NEW.quantity <= 0
BEGIN
    SELECT RAISE(ABORT,'quantity_must_be_positive_integer');
END;
CREATE TRIGGER IF NOT EXISTS trg_order_items_unit_update
BEFORE UPDATE OF quantity ON order_items
WHEN typeof(NEW.quantity) != 'integer' OR NEW.quantity <= 0
BEGIN
    SELECT RAISE(ABORT,'quantity_must_be_positive_integer');
END;

-- Mixed payment / split bill: one row per part. Orders paid with a single
-- method have no rows here (orders.payment_method stays authoritative).
CREATE TABLE IF NOT EXISTS order_payments (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id  INTEGER NOT NULL REFERENCES orders(id),
    method    TEXT    NOT NULL CHECK (method IN ('cash', 'visa', 'online')),
    amount    REAL    NOT NULL CHECK (amount > 0)
);
CREATE INDEX IF NOT EXISTS idx_order_payments_order ON order_payments(order_id);

-- Daily fee payment is separate from immutable individual-trip settlements.
CREATE TABLE IF NOT EXISTS driver_day_closures (
    driver_id INTEGER NOT NULL REFERENCES users(id),
    settlement_date TEXT NOT NULL,
    settlement_id INTEGER REFERENCES driver_settlements(id),
    expense_id INTEGER REFERENCES cash_transactions(id),
    paid_amount REAL NOT NULL,
    PRIMARY KEY(driver_id, settlement_date)
);

-- Keep date-scoped historical markers unchanged; new payments use business day.
CREATE TABLE IF NOT EXISTS driver_business_day_closures (
    driver_id INTEGER NOT NULL REFERENCES users(id),
    day_id INTEGER NOT NULL REFERENCES shifts(id),
    settlement_id INTEGER REFERENCES driver_settlements(id),
    expense_id INTEGER REFERENCES cash_transactions(id),
    paid_amount REAL NOT NULL,
    PRIMARY KEY(driver_id, day_id)
);

-- M5: login lockout state, persisted so an app restart cannot be used to
-- reset a brute-force counter. One row per throttle key (a per-user key
-- such as "uid:7", or the single shared "pin-only-login" key — see
-- auth_service.py).
CREATE TABLE IF NOT EXISTS auth_throttle (
    throttle_key     TEXT    PRIMARY KEY,
    attempt_count    INTEGER NOT NULL,
    first_attempt_at REAL    NOT NULL,  -- time.time() (wall clock) at first failure
    lockout_cycles   INTEGER NOT NULL DEFAULT 0  -- N7/M5: progressive backoff cycle count
);

-- Batch 7 (item 4): admin-managed settings (key/value). First key:
-- "table_count" (dine-in tables). Missing key = config.TABLE_COUNT default.
CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

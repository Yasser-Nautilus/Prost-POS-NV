# Core Services — Progress

> **Last Updated:** 2026-11-26
> **Source of Truth:** Actual implementation files in `broast_pos/core/services/`

---

## Overview

The service layer contains **11 service files** implementing all business logic. Services are instantiated in `main.py` with explicit dependency injection (repositories and other services passed as constructor arguments).

---

## Services

### 1. OrderService (`order_service.py` — 893 lines)

**Status:** Implemented

The largest service, responsible for the full order lifecycle.

**Key responsibilities:**
- **Order creation** with type-aware validation (dine-in, takeaway, delivery, pickup).
- **7-state machine** with type-aware valid transitions enforced programmatically.
- **Order amendment** (modify items on non-terminal orders).
- **Order completion** with payment method recording.
- **Order cancellation** with reason tracking.
- **Cash ledger integration:** Creates `SALE_CASH` / `SALE_CARD` / `SALE_MOBILE` entries on completion; creates `REVERSAL` entries on cancellation of previously completed orders.
- **Unpaid completion policy:** Orders can be completed without prior payment flag.
- **Takeaway auto-complete:** `auto_complete_expired_takeaways()` method called by a 60-second QTimer in `main.py`.
- **Discount computation** via `compute_discount` policy.
- **Order status history** recording on every transition.
- **Audit logging** on create, amend, complete, cancel, and status change.

**Public API (key methods):**
- `create_order(order_data, user) → Order`
- `get_order(order_id) → Order`
- `get_orders(filters) → List[Order]`
- `update_order_status(order_id, new_status, user) → Order`
- `amend_order(order_id, items, user) → Order`
- `complete_order(order_id, payment_method, user) → Order`
- `cancel_order(order_id, reason, user) → Order`
- `auto_complete_expired_takeaways()`

---

### 2. AuthService (`auth_service.py` — 514 lines)

**Status:** Implemented

Handles all authentication and user management.

**Key responsibilities:**
- **PIN authentication** using PBKDF2-HMAC-SHA256 with per-user salt and application-level pepper.
- **Legacy SHA-256 auto-upgrade:** Users with `pin_salt=NULL` are verified against the legacy hash and transparently upgraded to PBKDF2 on successful login.
- **Brute-force throttling:** Tracks failed login attempts per user with configurable lockout.
- **User CRUD:** Create, update, deactivate users.
- **PIN changes** with re-hashing.
- **Role-based permission checking.**
- **Permission definitions:** Each role has a set of allowed permissions.
  - Manager permissions include `MANAGE_USERS` (line 88).

**Public API (key methods):**
- `authenticate(username, pin) → User`
- `create_user(user_data, acting_user) → User`
- `update_user(user_id, updates, acting_user) → User`
- `change_pin(user_id, new_pin, acting_user)`
- `deactivate_user(user_id, acting_user)`
- `has_permission(user, permission) → bool`
- `get_users() → List[User]`

> [!WARNING]
> There is an authorization inconsistency: `AuthService` grants Managers `MANAGE_USERS` permission, but `bridge.py` (lines 266, 284, 302) independently checks `role.value != "admin"` for user management operations, effectively restricting user management to Admin only regardless of AuthService permissions.

---

### 3. DeliveryService (`delivery_service.py` — 604 lines)

**Status:** Implemented

Manages the full delivery driver lifecycle.

**Key responsibilities:**
- **Driver attendance:** Clock in/out, status tracking (`AVAILABLE`, `ON_DELIVERY`, `OFF_DUTY`).
- **Trip management:** Assign orders to drivers, track pickup and delivery.
- **Trip completion:** Mark trips as delivered, record timestamps.
- **Settlement integration:** Works with `DriverSettlementService` for financial settlement.
- **Status changes through OrderService:** Delivery status transitions (e.g., `OUT_FOR_DELIVERY`, `DELIVERED`) route through `OrderService` for state machine validation.
- **Atomic transactions** for multi-step operations.

**Public API (key methods):**
- `clock_in(user_id) → DriverAttendance`
- `clock_out(user_id) → DriverAttendance`
- `get_available_drivers() → List[DriverAttendance]`
- `assign_trip(order_id, driver_id, user) → DeliveryTrip`
- `mark_picked_up(trip_id, user) → DeliveryTrip`
- `mark_delivered(trip_id, user) → DeliveryTrip`
- `get_driver_trips(driver_id) → List[DeliveryTrip]`
- `get_unsettled_trips(driver_id) → List[DeliveryTrip]`

> [!NOTE]
> A circular dependency exists: `main.py` line 144 sets `delivery_service._order_svc = order_service` after both services are constructed.

---

### 4. DriverSettlementService (`driver_settlement_service.py` — 543 lines)

**Status:** Implemented

Handles per-trip and daily financial settlement with drivers.

**Key responsibilities:**
- **Settlement preview:** Calculate what a driver owes/is owed before committing.
- **Per-trip settlement:** Settle individual delivery trips.
- **Daily settlement:** Batch-settle all unsettled trips for a driver.
- **Server-side amount calculation:** `amount_to_remit = amount_collected - delivery_fee`.
- **Cash ledger integration:** Creates `DRIVER_REMITTANCE` entries for each settlement.
- **Duplicate prevention:** Checks for already-settled trips.
- **In-transit guard:** Rejects settlement of trips with `OUT_FOR_DELIVERY` status.
- **Audit logging** for all settlements.

**Public API (key methods):**
- `preview_settlement(driver_id) → dict`
- `settle_trip(trip_id, user) → DriverSettlement`
- `settle_daily(driver_id, user) → List[DriverSettlement]`
- `get_driver_settlement_history(driver_id) → List[DriverSettlement]`

---

### 5. ReportService (`report_service.py` — 451 lines)

**Status:** Implemented

Generates financial and operational reports.

**Key responsibilities:**
- **Daily reports:** Sales summary for a specific date.
- **Shift-based reports (B-10 pattern):** Revenue and order counts grouped by cashier shift rather than calendar date.
- **Monthly reports:** Aggregated monthly statistics.
- **Yearly reports:** Aggregated yearly statistics.
- **Report formatting** for display and printing.

**Public API (key methods):**
- `get_daily_report(date) → dict`
- `get_shift_report(shift_id) → dict`
- `get_monthly_report(year, month) → dict`
- `get_yearly_report(year) → dict`

> [!NOTE]
> The B-10 shift-based reporting pattern queries by shift boundaries (open/close timestamps) rather than calendar dates, ensuring reports align with actual cashier sessions even when shifts cross midnight.

---

### 6. CashierSessionService (`cashier_session_service.py` — 398 lines)

**Status:** Implemented

Manages station-based cashier sessions with full ledger integration.

**Key responsibilities:**
- **Open session:** Assign a cashier to a station (ALL, COUNTER, DELIVERY) with an opening float.
- **Close session:** Record cash count, calculate expected cash, determine variance.
- **Station conflict prevention:** Prevents opening a session on a station that already has an active session.
- **Session handover:** Transfer a session from one cashier to another.
- **Ledger integration:** Creates `FLOAT` entry on open; variance entries on close.
- **Manager approval:** Sessions with significant variance may require manager approval.
- **Active session queries.**

**Public API (key methods):**
- `open_session(user_id, station, opening_float, user) → CashierSession`
- `close_session(session_id, closing_float, user) → CashierSession`
- `handover_session(session_id, to_user_id, user) → CashierSession`
- `get_active_sessions() → List[CashierSession]`
- `get_session(session_id) → CashierSession`

---

### 7. BusinessDayService (`business_day_service.py` — 358 lines)

**Status:** Implemented

Handles end-of-day accounting operations.

**Key responsibilities:**
- **X-Report generation:** Read-only interim report of current business day activity.
- **Z-Report generation:** Final end-of-day report that freezes the business day.
- **Business-day close:** Validates all sessions are closed, generates Z-Report, records closing.
- **Open-session guard:** Prevents closing the business day while cashier sessions are active.
- **Cashier session snapshots:** Includes per-session summaries in reports.
- **Driver fee payout entries:** Generates batch `DRIVER_FEE_PAYOUT` ledger entries during business-day close.
- **Ledger-based reconciliation:** Reports are built from cash ledger data for accuracy.

**Public API (key methods):**
- `generate_x_report() → dict`
- `generate_z_report(user) → dict`
- `close_business_day(user) → dict`

---

### 8. FinancialService (`financial_service.py` — 320 lines)

**Status:** Implemented

Manages the legacy shift lifecycle and cash transactions.

**Key responsibilities:**
- **Shift lifecycle:** Open, close, transfer shifts.
- **4 close guards:** Validates shift state before closing (open status, same user, etc.).
- **Expense recording:** Create expense entries against active shifts.
- **Invoice counter:** Sequential invoice numbering.
- **Cash transaction logging.**

**Public API (key methods):**
- `open_shift(user_id, opening_amount) → Shift`
- `close_shift(shift_id, closing_amount, user) → Shift`
- `transfer_shift(from_shift_id, to_shift_id, amount) → ShiftTransfer`
- `add_expense(shift_id, amount, description, user) → CashTransaction`
- `get_next_invoice_number() → str`

> [!NOTE]
> The legacy `ShiftDialog` in the frontend still uses `FinancialService`. The newer `CashierSessionService` is intended to replace it, but both coexist in the current codebase.

---

### 9. CustomerService (`customer_service.py` — 251 lines)

**Status:** Implemented

Manages customer records, addresses, and delivery zones.

**Key responsibilities:**
- **Phone-based lookup** for returning customers.
- **Customer CRUD.**
- **Address management** with default address selection.
- **Zone configuration** for delivery fee calculation.
- **Customer history/statistics** queries.

**Public API (key methods):**
- `find_by_phone(phone) → Customer`
- `create_customer(data) → Customer`
- `update_customer(customer_id, data) → Customer`
- `add_address(customer_id, address_data) → CustomerAddress`
- `get_zones() → List[Zone]`
- `get_customer_history(customer_id) → dict`
- `get_customer_statistics(customer_id) → dict`

---

### 10. ProductService (`product_service.py` — 195 lines)

**Status:** Implemented

Manages product catalog and categories.

**Key responsibilities:**
- **Product CRUD** with availability toggling.
- **Category CRUD** with activation/deactivation.
- **Search** by name (English and Arabic).
- **Sort order management.**

**Public API (key methods):**
- `get_products(category_id=None) → List[Product]`
- `create_product(data) → Product`
- `update_product(product_id, data) → Product`
- `get_categories() → List[Category]`
- `create_category(data) → Category`
- `update_category(category_id, data) → Category`
- `search_products(query) → List[Product]`

---

### 11. AuditService (`audit_service.py` — 168 lines)

**Status:** Implemented

Provides centralized audit logging used by all other services.

**Key responsibilities:**
- **Event logging** with user identification, entity type, entity ID, and event description.
- **Before/after snapshots** for change tracking where supported by the calling service.
- **`log_from_user()` convenience** method that extracts user information from a User object.
- **Filtered queries** by event type, date range, and entity.
- **Date-based and order-based queries** for the audit trail viewer.

**Public API (key methods):**
- `log(event_type, user_id, username, entity_type, entity_id, description, old_value, new_value)`
- `log_from_user(event_type, user, entity_type, entity_id, description, old_value, new_value)`
- `get_audit_log(filters) → List[dict]`
- `get_audit_log_for_order(order_id) → List[dict]`
- `get_audit_log_for_date(date) → List[dict]`

---

## Dependency Graph

```
OrderService
  ├── order_repository
  ├── order_status_history_repository
  ├── cash_ledger_repository
  ├── audit_service
  └── discount policy

AuthService
  └── user_repository

DeliveryService
  ├── delivery_repository
  ├── order_service (circular, set post-construction)
  └── audit_service

DriverSettlementService
  ├── driver_settlement_repository
  ├── delivery_repository
  ├── cash_ledger_repository
  └── audit_service

CashierSessionService
  ├── cashier_session_repository
  ├── cash_ledger_repository
  └── audit_service

BusinessDayService
  ├── cashier_session_service
  ├── cash_ledger_repository
  ├── delivery_repository
  └── audit_service

FinancialService
  ├── financial_repository
  └── audit_service

ReportService
  └── report_repository

CustomerService
  └── customer_repository

ProductService
  └── product_repository

AuditService
  └── audit_repository
```

---

## Summary

| Service | File | Lines | Status |
|---|---|---|---|
| OrderService | `order_service.py` | 893 | Implemented |
| AuthService | `auth_service.py` | 514 | Implemented |
| DeliveryService | `delivery_service.py` | 604 | Implemented |
| DriverSettlementService | `driver_settlement_service.py` | 543 | Implemented |
| ReportService | `report_service.py` | 451 | Implemented |
| CashierSessionService | `cashier_session_service.py` | 398 | Implemented |
| BusinessDayService | `business_day_service.py` | 358 | Implemented |
| FinancialService | `financial_service.py` | 320 | Implemented |
| CustomerService | `customer_service.py` | 251 | Implemented |
| ProductService | `product_service.py` | 195 | Implemented |
| AuditService | `audit_service.py` | 168 | Implemented |
| **Total** | **11 files** | **4,696** | |

## Update 2026-11-27 (Batch 5: menu and products)

- `ProductService.remove_product`: permanent delete, refused with an Arabic message when the product appears on any past order (use hide instead).
- `ProductService.reorder_products(category_id, ordered_ids)`: saves a manual order; the list must contain every product of the category (hidden ones too) exactly once.
---

## Updates since 2026-11-20 (PRs #59 to #110)

> Added 2026-11-26. Details come from the merged PR descriptions (PR numbers in brackets).

### OrderService / PaymentCoordinator
- Cash sales post to the authenticated cashier's session; the actor comes from `AuthService.get_current_user()`, not a caller-supplied id [#70, #72].
- Paid active orders cannot be paid again (idempotency guard) and `amend_order()` rejects paid orders [#72, #91].
- `add_item()` resolves name and price from `ProductService` by `product_id`; delivery fee comes from the zone lookup [#88].
- `_check_items_available()` rejects missing or inactive products [#64].
- Cancellation refunds route to the currently open till when the original session is closed (`_resolve_refund_session_id()`) [#81].
- Mixed payment: new table `order_payments`, pay with several methods or split equally between N people (not for delivery orders) [#100].
- Discounts re-validate after item removal; in-memory discount path now audits `DISCOUNT_APPLIED` [#62, #98].
- `can_transition()` added (read-only) [#59].

### CashierSessionService / FinancialService / BusinessDayService
- `open_session()` and `close_session()` run in one transaction; `get_all_sessions_for_day()` is a public method [#60, #75].
- `close_shift` is atomic with its audit write; shift audit events populate `audit_log.action` [#63, #66].
- Expected cash comes from the cash ledger: `SUM(cash_ledger.amount_pt)` for the session is the one authorised formula; the orders-based `cash_sales − expenses` is only a fallback, and unpaid (pending) amounts are shown separately, never subtracted twice (H04) [#73].
- Expense cap of 50,000 EGP; `add_expense` is atomic; expenses cannot post to a closed shift [#97, #77].
- `transfer_shift` rejects same-user transfers and targets without a cashier slot [#97].
- Day close runs through one guarded atomic operation that checks out all drivers [#77, #94]; schema v15 adds business-day closure keys [#104].

### DriverSettlementService / DeliveryService
- Remittance write failures are no longer treated as duplicates (only `sqlite3.IntegrityError`) [#82].
- Dispatch and return update trip and orders atomically [#83].
- Live previews, remittance, daily fee payment, print sheets and paid-state guards are scoped to the active business-day ID [#104]; daily fee closure is independent of per-trip settlement [#104].

### AuthService / ProductService / CustomerService / ReportService / AuditService
- PIN-only throttle uses a fixed key per surface; deactivation or demotion revokes authority immediately; last active admin and self-demotion are protected [#87, #89].
- Duplicate usernames and active product names are rejected (case-insensitive) [#108].
- Product prices validated from 0 to 50,000 EGP [#93].
- Customer lookup by phone, edit name/phone, repeat-customer history [#95, #100].
- Report endpoints need manager role; period reports count paid orders only [#80, #98].
- `AuditService` is exposed through a public `audit_svc` property on `OrderService` (always a real `AuditService`, never None or bypassed) [#63].

## Update 2026-11-27 (Batch 6: shifts, keyboard, live orders)

- `AuthService.create_user` / `update_user`: a second **active** system admin is refused (`allow_second_admin=True` exists only for seeding and test fixtures). The bridge already refused it; the service now refuses direct callers too.
- `ProductService.delete_category`: permanent delete, refused with an Arabic message while any product (hidden ones included) still references the category — hiding stays a separate action.
- `BusinessDayService.close_business_day`: `_guard_drivers_settled()` blocks the close while a driver has a returned, unsettled trip on that day and names the driver in the Arabic message.
- `FinancialService.get_last_shift()`: the most recent business day, open or closed, so a closed day can still be shown.
- `DriverSettlementService` preview: each trip order now carries `cash_due` and `online_paid`, which the trip-sheet print uses.
- `core/clock.py`: `configure_process_timezone()` pins the process to Africa/Cairo (called at database import), so Python `datetime.now()` and SQLite's `datetime('now','localtime')` defaults agree with the restaurant clock instead of the OS timezone.

---

## Update 2026-11-28 (QA audit fixes, fix/expense-own-drawer branch, PR #114)

- `FinancialService._record_expense_to_ledger`: an expense now always books to the **booking user's own** open drawer (ALL/COUNTER preferred among their own, else their first open one), never to another cashier's or the admin's drawer. Raises if the booking user has no own open drawer. Closes the audit finding where a cashier with no drawer, or with a different drawer open, could still move cash out of someone else's till with no manager PIN.
- `OrderService._compute_total`: rounds the total to piasters (2 decimals) immediately, instead of leaving the raw float sum around.
- `PaymentCoordinator.calculate`: cash received vs. total is now compared as whole piasters (`round(x * 100)`), not raw floats — fixes an exact cash payment (e.g. 0.10 + 0.20 EGP) being wrongly rejected as "less than total" from binary float drift.
- `OrderService._check_items_available` / `OrderController.add_item` / `change_quantity`: item quantity per line is capped at `MAX_ITEM_QUANTITY` (99); previously unbounded (a quantity of 1e9 produced a paid order of EGP 50 trillion).
- `OrderService._validate_order` / `change_table`: a dine-in table number must be within `1..TABLE_COUNT`; previously any integer was accepted (table 999 on a 10-table grid).
- Regression tests: `tests/test_expense_integrity.py` (2 new cases), `tests/test_regression_m1_float_cash.py`, `tests/test_regression_m2_quantity_table_caps.py`. Full suite green (1,084 passed) on `dev` @ `00ae73d`.
- `OrderService._enforce_station_routing`: an order can no longer be created at all when the acting user has no open cashier session — previously this silently skipped routing ("legacy mode") and let an order through with no drawer attached. Now raises before `create_order` persists anything.
- Fixed 15 tests across the suite whose setup never opened a cashier session (they relied on the old silent-skip behavior incidentally): `tests/test_customer_workflow_integrity.py`, `tests/test_durable_parking.py` (7), `tests/test_transaction_integrity.py` (4), `tests/test_e2e_user_flows.py` (1), `tests/test_regression_h01_cash_payment.py` (2, one rewritten to assert the new rejection instead of the old payment-only failure). `tests/test_v2_phase2_sessions.py` updated to test the new contract directly.
- Full suite green: 1,085 passed, 3 skipped on `dev` @ `00ae73d`. Ruff (`F,E9,I`) clean.
- Source: [[qa-audit-2026-11-26]] project memory — fix-order items C1, M1, M2, L2, M6. Pushed, PR #114 (`dev` ← `fix/expense-own-drawer`).

---

## Update 2026-11-28 (M4 + M10 data safety, fix/expense-own-drawer branch, PR #114)

- `financial_service.py::close_shift` now also passes a configured mirror dir into the day-close backup. `report_service.py` gained `export_sales_csv()`. Full detail in [`broast_pos/operations/PROGRESS.md`](../../operations/PROGRESS.md). Source: [[qa-audit-2026-11-26]] project memory, finding M4/M10.

---

## Update 2026-11-28 (M5 + L3 PIN policy, fix/expense-own-drawer branch, PR #114)

- `auth_service.py`: new `_validate_pin_policy()` shared by `create_user`/`update_user` — rejects trivial PINs (all-same-digit like `0000`/`1111`, and ascending/descending runs like `1234`/`4321`/`123456`) regardless of role, and requires 6 digits for `manager`/`admin` (was 4 for everyone). Promoting a user to manager/admin and changing their PIN in the same `update_user` call is checked against the new minimum immediately (`user.role` is applied before the PIN check runs).
- Login lockout (`_check_throttle`/`_record_failure`/`_reset_throttle`/`get_throttle_state`) is now persisted to a new `auth_throttle` table (migration v16) instead of an in-memory dict, so an app restart can no longer be used to reset a brute-force counter. Falls back to the old in-memory dict only when the injected user repository isn't backed by a real `DatabaseConnection` (e.g. a unit test with a bare `MagicMock` repo) — same behavior as before M5 for those tests. Per-user lockout (`uid:{user_id}`, used by `login()`) already existed before M5; only persistence was missing.
- New `broast_pos/data/database/schema.sql` table `auth_throttle`; `LATEST_VERSION` bumped 15 → 16 (migration just re-runs `_apply_schema`, same pattern as v13/v14).
- Fixed ~130 test failures across the suite from shared fixtures that created users with trivial or (for managers) too-short PINs incidentally (not testing PIN policy itself) — mechanical PIN-literal swaps, no behavior changes to those tests. Also fixed 4 tests hardcoding the old `schema_version == 15`.
- Regression tests: new `tests/test_regression_m5_pin_policy.py` (16 cases — trivial-PIN rejection for both roles, non-trivial repeated-pair PINs still accepted, manager 6-digit minimum, promotion-time check, lockout persistence across a fresh `AuthService` instance backed by the same DB, the `auth_throttle` row itself, lockout clearing on success, and the in-memory fallback for mock repos).
- Frontend: `UsersView`'s PIN field hint is now role-aware (6 digits for manager) and mentions the trivial-PIN rule.
- Full suite green: 1,114 passed, 3 skipped. Ruff (`F,E9,I`) clean. Frontend build clean.
- Source: [[qa-audit-2026-11-26]] project memory — fix-order item M5/L3. Pushed, PR #114 (`dev` ← `fix/expense-own-drawer`).

---

## Update 2026-11-28 (M8: refund after completion + tips, fix/expense-own-drawer branch, PR #114)

- `order_service.py::cancel_order`: no longer blocks a COMPLETED order — it now goes through the same manager-PIN check, required reason, and (for a paid order) the same reversing ledger entry as any other cancellation. The audit log flags this case (`details.was_completed: true`, action label "استرجاع طلب مكتمل") so a post-completion refund/void is never indistinguishable from an ordinary in-flight cancel. `OUT_FOR_DELIVERY` and already-cancelled orders are still blocked, unchanged.
- `complete_order()` gains `tip_amount: float = 0.0` (M8 "tips on their own line, separate from revenue"): stored on `Order.tip_amount`, which is deliberately never added to `total`/`compute_total()`, so every existing revenue report (all of which read `order.total`) is unaffected by a tip's presence. Cash tendered/change is computed against `total + tip_amount`. A cash tip posts its own `TIP_CASH` cash-ledger entry (new `_create_tip_cash_entry`, mirrors `_create_sale_cash_entry`) — the drawer's unfiltered balance includes it, but `get_cash_sales_total_pt` (filtered on `SALE_CASH`) and `business_day_service`'s breakdown-by-type both exclude it. A card tip is tracked on the order but never enters the cash ledger, same rule as a card sale. Negative tips rejected; tip is locked once the order is paid (`OrderRepository._update`'s H03-style guard). `complete_order_split` (mixed/split-bill payment) is **not** covered — tip attribution across multiple payers on a split bill is a materially different problem, left out of this pass.
- New `LedgerEntryType.TIP_CASH`; `schema.sql`/migration v17 adds `orders.tip_amount` and rebuilds `cash_ledger`'s CHECK constraint to allow it (same table-rebuild approach as v10→v11), plus a `UNIQUE(order_id) WHERE entry_type='TIP_CASH'` idempotency index.
- New `tests/test_regression_m8_refund_after_completion.py` (7 cases) and `tests/test_regression_m8_tips.py` (12 cases, including a migration-path test).
- Full suite: 1,160 passed, 3 skipped. Ruff (`F,E9,I`) clean. Frontend `tsc -b && vite build` clean. Source: [[qa-audit-2026-11-26]] project memory, finding M8.

---

## Update 2026-11-28 (L1, L4, L5, L6, L8, fix/expense-own-drawer branch, PR #114)

- `auth_service.py`: new `_ensure_unique_cashier_slot(slot, role, exclude_id=None)`, scoped to `CASHIER`-role users only, called from `create_user` (after the username-uniqueness check) and `update_user` (right before applying `cashier_slot`). Two active cashiers can no longer share a till/printer slot. Deliberately scoped to CASHIER only: the seeded admin's own `cashier_slot=1` default (set directly in SQL at seed time, bypassing `create_user`'s validation) is not an operational till assignment, so it must not permanently block a real cashier from also using slot 1 — confirmed by the existing `_setup()` test fixture, which creates admin (seed, slot 1) and cashier "sara" (slot 1) side by side without conflict.
- `auth_service.py`: the PIN-collision error message (`create_user`/`update_user`) no longer names "another user" (`"رمز PIN مستخدم بالفعل لمستخدم آخر"` → `"رمز PIN غير متاح — اختر رمزاً آخر"`), so a probing attacker can no longer use it to confirm a given PIN belongs to a specific other account. See `web_bridge/PROGRESS.md` for the matching L6 role-error fix.
- `order_service.py`: L4 ("double-tap on Pay shows an error even though the order already went through") was investigated as a possible backend reordering of `complete_order`'s checks, but that broke `test_prepaid_delivery_cash.py` — a late/out-of-band repeat payment on an order that already went through driver settlement must still be rejected even if it matches the original payment exactly, and a naive "same method/amount on a COMPLETED order is a harmless idempotent no-op" rule would have silently allowed that. **Fixed in the frontend instead** (see `frontend/PROGRESS.md`) — the backend's rejection behavior for a COMPLETED order is unchanged.
- `schema.sql`/`migrations.py`: L8 — `audit_log` gets the same append-only triggers as `cash_ledger` (`BEFORE UPDATE`/`BEFORE DELETE` → `RAISE(ABORT, ...)`); confirmed via grep that no code path ever updates or deletes an `audit_log` row, so only an external tool bypassing the app could ever hit this. `LATEST_VERSION` 17 → 18, migration 17 just re-runs `_apply_schema` (purely additive, `CREATE TRIGGER IF NOT EXISTS`). The other half of the audit's L8 note — autosaving an unconfirmed cart so it survives a crash — is **not** addressed in this pass: it's a materially larger feature (crash-safe draft persistence) not warranted by a "Low" severity finding about a fully separate concern (log tampering).
- New `tests/test_regression_l_findings.py` (12 cases) covering L1/L5/L6/L8; L4 has no new backend test since the fix is frontend-only and the backend behavior it depends on is already covered by `test_prepaid_delivery_cash.py`/`test_regression_m8_tips.py`.
- Full suite: 1,172 passed, 3 skipped. Ruff (`F,E9,I`) clean. Frontend `tsc -b && vite build` clean. Source: [[qa-audit-2026-11-26]] project memory, findings L1/L4/L5/L6/L8.

---

## Update 2026-11-29 (Batch 7)

- `OrderService`: table count read from `app_settings` (`_table_count`); new `convert_order_type` (any type to any type, delivery fee from the zone row, refused for paid/closed/dispatched/on-trip orders, audit `order_type_converted`). `ProductService.remove_category` (refuses categories with products). `DeliveryService.is_driver_day_settled`: check-in and create_trip refused after the day settlement. `DriverSettlementService` sets `settlement_kind` (day/trip).

---

## Update 2026-11-30 (Batch 9, item 10)

- `DriverSettlementService.record_trip_settlement()`: a trip settled from the delivery window (`DeliveryService.settle_trip`) now also writes a `driver_settlements` row (`settlement_kind="trip"`, notes `رحلة #id`), inside the same transaction, so it shows in "سجل التسويات السابقة". Before, only the end-of-day driver settlement wrote that row. Trips settled before this change are not backfilled.

## Update 2026-11-30 (Batch 16)

- `ReportService.generate_payment_breakdown_for_shift()`: a mixed-payment order is split by method (cash part and online part) like the day report and the Google Sheet, instead of counting the whole order under one method. Single-method orders are unchanged.

## Update 2026-12-01 (batch 17, item 4: printers present / absent)

- Settings has one switch: **الطابعات موجودة على الجهاز**. Unchecked means the shop has no printers, and the whole app keeps working — orders, day close and driver settlement never wait on paper or show a print error.
- `printer_manager` owns a process-wide flag (`printers_enabled` / `set_printers_enabled`). Every print job returns success without touching hardware while it is off, and startup skips printer detection entirely.
- `SettingsRepository` stores it as `printers_enabled` in `app_settings` (default: printers exist), `main._configure_printing` applies it before connecting anything, and the bridge's `get_app_settings` / `set_app_settings` read and write it (admin only, audited).
- Tests: `tests/test_regression_h14_printer_lifecycle.py` covers the default, the round-trip, the invalid value, silent-success print jobs with no hardware, and startup skipping detection.

## Update 2026-12-01 (batch 17, item 7: no order-type restriction per cashier)

- `order_service.py`: `_enforce_station_routing()` became `_require_own_drawer()`. The counter/delivery station no longer restricts which order type a cashier may create — any cashier on any station can make dine-in, takeaway, pickup or delivery orders. The cashier name is already stored on every order, so the owner can see who made it.
- Kept: a cashier still needs **their own** open drawer before creating an order (an order with no drawer behind it could be sent to the kitchen but never paid). Another cashier's drawer still does not count.
- Tests: `TestStationRouting` in `tests/test_v2_phase2_sessions.py` now asserts counter→delivery, delivery→takeaway and delivery/counter→dine-in and pickup all succeed, and that the drawer rule still rejects.

## Update 2026-12-01 (batch 17, item 5: settle ticked trips as one settlement)

- `driver_settlement_service.settle_driver()` takes `trip_ids`: it settles exactly the ticked trips as **one** `driver_settlements` record with one total (`settlement_kind="selected"`). Trips that are missing, not yet returned or already settled are rejected by trip number before anything is written.
- A batch of ticked trips is not the end of the day: it creates no `driver_business_day_closures` row and books no delivery-fee expense, so the end-of-day settlement still pays the driver's fees exactly once. Cash handover, trip marking, ledger remittance and order completion reuse the existing path inside the same transaction.
- `delivery_controller.settle_driver()` passes `trip_ids` through and only checks the driver out on a full-day settlement. New `print_trips_sheet()` builds one handover receipt for the ticked trips.
- `receipt_templates.print_driver_settlement()` prints a `trips` batch on one receipt with a grand total; the single-trip receipt is unchanged.
- `web_bridge`: `settle_driver` accepts `trip_ids`, new `print_trips_sheet` action.
- `frontend/src/views/DriverSettlementView.tsx`: a checkbox per unsettled trip, "تحديد الكل" for the selected driver, and a bar that settles the ticked trips as one settlement and prints one receipt. The old per-trip "تسوية هذه الرحلة" button stays.
- Tests: `tests/test_b07_unified_settlement.py` Part C covers the subset, the untouched trip, no day closure, and the two rejections.
## Update 2026-12-01 (batch 17, item 6: sheet sync per business date)

- `operations/sheet_sync.py`: `build_payload` now resolves the business date first and sums **every shift row that shares it**. Before, it used only the shift that was being closed, so a day with two shifts (closed and reopened, or a second counter) wrote only half the day's figures into the tab.
- Driver settlements are grouped per driver across those shifts; expenses, paid sales, online sales and split online parts are summed over all of them.
- The tab name and month still come from the business date, so both shifts write to the same `day N` tab.
- `tests/test_batch8_features.py`: new test opens a second shift on the same business date and asserts the totals cover both.

## Update 2026-12-01 (batch 17, item 2: bot sales message)

- `operations/telegram_bot.py`: the sales message now prints `المتوقع في الدرج` right under the paid total. It is `SUM(cash_ledger.amount_pt)` for the business day, divided by 100 — the same figure the session screen shows as the expected drawer cash, not a second calculation.
- `tests/test_batch9_features.py`: new test seeds a `SALE_CASH` ledger row and asserts the line appears with the right amount.

## Update 2026-12-02

- `FinancialService.add_expense`: no manager PIN check (owner decision, reversing the N2/C1 gate from PR #122); `manager_pin` is still accepted and ignored. Valid categories now come from `EXPENSE_CATEGORIES`. Amount limit, closed-day check and drawer ledger entry are unchanged.

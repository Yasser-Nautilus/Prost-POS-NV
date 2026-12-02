# Tests — Progress

> **Last Updated:** 2026-11-26
> **Source of Truth:** File listing of `tests/` directory

---

## Overview

The test suite contains **23 test files** with a combined **6,369 lines** of test code. Tests cover services, controllers, integration scenarios, and the v2 feature phases.

> [!CAUTION]
> **Tests have NOT been executed.** Pass/fail status is unknown. The information below describes what the test files contain based on file names and structure, not verified test results.

---

## Test Files

| # | File | Description |
|---|---|---|
| 1 | `test_b01_order_service.py` | Order service unit tests |
| 2 | `test_b02_financial_service.py` | Financial service unit tests |
| 3 | `test_b03_delivery_service.py` | Delivery service unit tests |
| 4 | `test_b04_customer_service.py` | Customer service unit tests |
| 5 | `test_b05_auth_service.py` | Authentication service unit tests |
| 6 | `test_b06_product_service.py` | Product service unit tests |
| 7 | `test_b07_integration.py` | Cross-service integration tests |
| 8 | `test_b08_order_completion.py` | Order completion flow tests |
| 9 | `test_b09_report_service.py` | Report service unit tests |
| 10 | `test_b10_shift_reports.py` | Shift-based reporting tests (B-10 pattern) |
| 11 | `test_b11_cashier_session.py` | Cashier session service tests |
| 12 | `test_b12_cash_ledger.py` | Cash ledger repository and integration tests |
| 13 | `test_b13_business_day.py` | Business day service tests (X/Z reports, close) |
| 14 | `test_b14_driver_settlement.py` | Driver settlement service tests |
| 15 | `test_b15_audit.py` | Audit service tests |
| 16 | `test_b16_session_controller.py` | Session controller bridge tests |
| 17 | `test_b17_reports_controller.py` | Reports controller bridge tests |
| 18 | `test_b18_order_lifecycle.py` | End-to-end order lifecycle tests |
| 19 | `test_b19_permissions.py` | Permission and authorization tests |
| 20 | `test_v2_phase1.py` | V2 phase 1 feature tests |
| 21 | `test_v2_phase2.py` | V2 phase 2 feature tests |
| 22 | `test_v2_phase3.py` | V2 phase 3 feature tests |
| 23 | `test_v2_phase4.py` | V2 phase 4 feature tests |
|    | `test_v2_phase5.py` | V2 phase 5 feature tests |

---

## Coverage Areas

Based on file names, the test suite covers:

- **Core services:** Order, financial, delivery, customer, auth, product, report, audit.
- **New services:** Cashier session, cash ledger, business day, driver settlement.
- **Controllers:** Session controller, reports controller.
- **Integration:** Cross-service workflows, order lifecycle end-to-end.
- **Permissions:** Authorization and role-based access.
- **V2 phases:** Incremental feature development tests (phases 1–5).

---

## Statistics

| Metric | Value |
|---|---|
| Total test files | 23 |
| Total lines | 6,369 |
| Execution status | **Not executed** |
| Pass/fail | **Unknown** |

---

## Recommendations

1. Execute the full test suite and record results.
2. Measure code coverage.
3. Identify and fix any failing tests.
4. Add frontend tests (currently no React/TypeScript tests exist).
5. Add printing infrastructure tests (mocked, since hardware is unavailable).

## Update 2026-11-27 (Batch 5: menu and products)

- `test_batch5_products_reset.py`: hide/show, remove (blocked when ordered), reorder validation, fresh and upgraded regular/spicy menu split, and the data reset script.
- `test_user_admin_menu_batch.py`: menu import check updated for the split names.
---

## Updates since 2026-11-20 (PRs #59 to #110)

> Added 2026-11-26.

- Suite grew past 800 tests (814 test functions on 2026-11-26). New files include regression tests for the driver picker, duplicate names, QA findings, and combined audit fixes [#67, #92, #97, #108].
- `tests/test_frontend_bridge_actions.py` checks every frontend action is routed in the real `POSBridge`; `tests/test_visible_flows_extended.py` runs rendered UI flows (split payment, repeat customer, park/resume) through the real React app, QWebChannel bridge and SQLite [#102].
- CI installs a headless Qt runtime so the Qt bridge tests run in GitHub Actions [#93, #110].

## Update 2026-11-27 (Batch 6: shifts, keyboard, live orders)

- `test_h20_pin_change_sessions` and `test_expense_integrity` seed their second admin with `allow_second_admin=True`, because the service now refuses a second active admin (batch 6).

---

## Update 2026-11-28 (QA audit fixes, fix/expense-own-drawer branch, in progress)

- `test_expense_integrity.py`: 2 new cases — an expense never leaves another user's drawer, and a user's own drawer is used even when a different drawer would otherwise be preferred.
- New `test_regression_m1_float_cash.py`: an exact cash payment built from fractional-EGP items (0.10 + 0.20) must be accepted, not rejected by binary float drift.
- New `test_regression_m2_quantity_table_caps.py`: item quantity is capped at `MAX_ITEM_QUANTITY` (99), and a dine-in table number must be within `1..TABLE_COUNT`.
- `test_e2e_user_flows.py::test_complete_restaurant_day_workflow`: table-move step changed from table 12 to table 7 — 12 is outside `TABLE_COUNT=10` and was never reachable from the real table grid; this was a pre-existing test gap, not a product fix.
- Full suite: 1,084 passed, 3 skipped on `dev` @ `00ae73d`. Source: [[qa-audit-2026-11-26]] project memory.

---

## Update 2026-11-28 (M6: order requires open session, fix/expense-own-drawer branch, in progress)

- `test_v2_phase2_sessions.py`: replaced `test_no_session_skips_routing_gracefully` with `test_no_session_rejects_order` and `test_other_users_open_session_does_not_count`, matching the new `_enforce_station_routing` contract (raise, not silent skip).
- `test_regression_h01_cash_payment.py`: `test_no_session_means_no_sale_cash` rewritten to `test_no_session_means_order_is_rejected` — order creation itself now fails, not just payment; `test_total_matches_100_plus_70` now opens a session first.
- `test_durable_parking.py`, `test_transaction_integrity.py`, `test_customer_workflow_integrity.py`: added a `session.open` call to shared test setup/fixtures (12 tests affected, none testing session behavior itself).
- `test_e2e_user_flows.py::test_complete_restaurant_day_workflow`: the cashier reopens a drawer for the table-8 order after closing the first one, and closes it again before the shift-close guard checks — both now required since a drawer-less order is rejected and a closed day needs every session closed.
- Full suite: 1,085 passed, 3 skipped on `dev` @ `00ae73d`. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, finding M6.

---

## Update 2026-11-28 (M4/M10 data safety + M5/L3 PIN policy, fix/expense-own-drawer branch, in progress)

- New `test_regression_m4_data_safety.py` (9 cases: synchronous=FULL, hourly backup + mirror copy, missing-mirror-dir doesn't fail the backup, `list_backups` ordering, bridge role guards for the 4 new backup/export actions, CSV header, restore never overwriting an existing destination) and `test_regression_m5_pin_policy.py` (16 cases: trivial-PIN rejection for cashier and manager, non-trivial repeated-pair PINs accepted, manager 6-digit minimum, promotion-time check, lockout persistence across a fresh `AuthService` instance on the same DB, the `auth_throttle` row, lockout clearing on success, in-memory fallback for mock repos).
- The PIN policy change (M5) had wide fallout: ~130 test failures/errors across the suite from shared fixtures that created users with trivial or (for managers) too-short PINs incidentally — not testing PIN policy itself. Fixed with mechanical PIN-literal swaps across `test_qa_findings.py`, `test_h20_pin_change_sessions.py`, `test_visible_trip_slips.py`, `test_batch_workflow_e2e.py` (and its dependents `test_driver_business_day.py`, `test_visible_flows_extended.py`), `test_auth_audit_integrity.py`, `test_user_admin_menu_batch.py`, `test_ux_parity_batch.py`, `test_e2e_user_flows.py`, `test_b08_auth_hardening.py`, `test_b13_pin_salt.py`, `test_customer_workflow_integrity.py`, `test_duplicate_names.py`, `test_expense_integrity.py`, `test_durable_parking.py`, `test_blind_count_disclosure.py`, `test_input_boundary_integrity.py` — no behavior changes to what those tests actually check.
- `test_v2_phase1_schema.py`, `test_customer_workflow_integrity.py`, `test_driver_business_day.py`, `test_durable_parking.py`, `test_table_occupancy_integrity.py`: hardcoded `schema_version == 15` updated to `16` (migration v16, the new `auth_throttle` table).
- Full suite: 1,114 passed, 3 skipped on `dev` @ `00ae73d`. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, findings M4/M5/M10/L3.

---

## Update 2026-11-28 (M7: receipt content, fix/expense-own-drawer branch, in progress)

- New `test_regression_m7_receipt_content.py` (27 cases): `_format_invoice_number` combines date + counter into a daily-unique number (padding, fallback without a usable date), every customer receipt template (dine-in/delivery/takeaway/pickup) prints date/time and, when non-zero, subtotal/discount lines, and the kitchen ticket stays unaffected.
- Full suite: 1,141 passed, 3 skipped on `dev` @ `00ae73d`. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, finding M7.

---

## Update 2026-11-28 (M8: refund after completion + tips, fix/expense-own-drawer branch, in progress)

- New `test_regression_m8_refund_after_completion.py` (7 cases): a paid COMPLETED order can be cancelled with manager PIN + reason and gets a reversing ledger entry; still rejected without a valid PIN, without a reason, if already cancelled, or if `OUT_FOR_DELIVERY`; audit log correctly flags `was_completed` true/false.
- New `test_regression_m8_tips.py` (12 cases): a cash tip posts a distinct `TIP_CASH` ledger entry and is included in the drawer balance but excluded from the revenue-only `SALE_CASH` sum; no tip → no `TIP_CASH` row; a card tip is tracked on the order but never enters the cash ledger; negative tips rejected; tip locked once paid; insufficient cash for bill+tip rejected; the receipt prints a dedicated "Tip:" line (never folded into Subtotal/Discount) on all four customer receipt types, only when non-zero; a v16→v17 migration test (existing `cash_ledger` rows survive, a new `TIP_CASH` entry works afterward).
- Hardcoded `schema_version == 16` (6 call sites across `test_customer_workflow_integrity.py`, `test_driver_business_day.py`, `test_durable_parking.py` ×2, `test_table_occupancy_integrity.py`, `test_v2_phase1_schema.py`) updated to `17` for migration v17 (`orders.tip_amount` + `cash_ledger` TIP_CASH). `test_v2_phase1_schema.py::test_ledger_entry_type_has_all_types` updated to include `TIP_CASH`.
- Full suite: 1,160 passed, 3 skipped. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, finding M8.

---

## Update 2026-11-28 (L1/L5/L6/L8, fix/expense-own-drawer branch, in progress)

- New `test_regression_l_findings.py` (12 cases): `get_all_users` excludes `phone` but keeps `role` before login (L1); a second cashier cannot take an already-occupied `cashier_slot`, can take a free one, the admin's own default slot=1 doesn't block a cashier from using slot 1, a freed slot can be reassigned, and `update_user` is likewise guarded (L5); `create_user`/`update_user` with an invalid role string return a plain `"الدور غير صحيح"` instead of the raw enum error, and the PIN-collision message no longer names "another user" (L6); direct `UPDATE`/`DELETE` on `audit_log` both raise `sqlite3.IntegrityError`, and an existing v17 DB migrates cleanly to v18 with the triggers active (L8). L4 has no dedicated test here — it's a frontend-only fix; the backend rejection path it relies on is already covered elsewhere.
- Hardcoded `schema_version == 17` (same 6 call sites as the v16→v17 bump, plus `test_regression_m8_tips.py`'s own migration test) updated to `18` for migration v18 (`audit_log` append-only triggers).
- Full suite: 1,172 passed, 3 skipped. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, findings L1/L5/L6/L8.

---

## Update 2026-11-29 (Batch 7)

- New `test_batch7_features.py` (table count, default delivery, unsent removal, order clock, convert type, category hide vs delete). Version asserts moved to 19; day-settlement e2e now expects the settled driver auto-checked-out.

---

## Update 2026-11-29 (Batch 8)

- New `tests/test_batch8_features.py` (16 cases): explicit local-time order stamps, online-fee rule (500 -> +5, above -> +10), cash no fee, report fee counts, SystemUpdater with a fake runner (dirty tree, backup first, pull failure), admin-only guards, sheet sync with a fake client (cells, missing tab/key, overflow). Full suite: 1201+ passed.

## Update 2026-11-30 (Batch 9)

- New `tests/test_batch9_features.py` (11 cases): bot buttons answer only for allowed IDs, idle without token/IDs, token change picked up live, shift-closed text, admin-only Telegram settings that never return the token, per-trip settlement history row.

## Update 2026-11-30 (Batch 11)

- New `tests/test_batch11_features.py` (14 cases): new buttons, top items, pending by type, drivers, compare and past days, alerts (no replay, fire once, limits off, limit change, flaky send), close summary to allowed IDs only, read-only connection, threshold parsing, admin-only alert limits.

## Update 2026-11-30 (Batch 12)

- New `tests/test_batch12_features.py` (13 cases with item 12): closed-days list with tab names, re-sync calls `sync_day` for a closed day, skipped result is returned, a fake Sheets client receives the writes for the new sheet ID, open/unknown/bad day refused, admin-only.
- Same file, item 12 (7 more cases): a button press edits the same message, "not modified" ignored, edit failure falls back to a new message, day picker keeps its buttons, alerts/close summary are new messages with a menu button, the menu button opens a new menu, strangers still ignored.
- Same file: a new menu message deletes the previous menu message, and a failed delete is ignored.
- test_batch12_features.py: +2 tests for `SystemUpdater.relaunch` (refused before a finished update; same Python and folder).
- Batch 15: new `test_batch15_arabic_printing.py` (20 cases): Arabic detection, image size/alignment/indent/double height/wrapping, Arabic goes out as a raster image and ASCII as text, raster width follows `paper_dots`, missing libraries fail loudly, `paper_dots` validation, the controller reports a False trigger result as a failure, `refresh_status`, roles on the same USB device share one handle (second claim used to fail with Resource busy), stale handle closed before reconnect. `test_regression_h16_report_print_shape.py` reads Arabic lines from the text passed to the renderer, since they are now images.
- test_batch14_features.py: 14 tests. Figures: money/date format, expenses exclude delivery_fees, online includes the split online part. Offline: failed alert kept and sent once, alert queued while getUpdates is down, event while closed sent late at restart, no replay on a quiet restart, 24h expiry, late mark, offset saved, old button press, network drop keeps the update, repeated presses answered once. Old batch 9/11 assertions updated from 2-decimal money to whole numbers.

- Batch 16: new `test_batch16_ticket_redesign.py` (12 cases): no scissors glyph, order number first and 12-hour time on receipts, kitchen rows without prices, driver slip order, sales report with payments/expenses and Arabic type names, a row shrinks instead of wrapping, rule and rows print through the dummy printer, missing libraries fail loudly, slot 2 falls back to cashier_1 with a warning, a configured slot 2 is still used, no cashier printer still fails. Existing print tests (batch date, H16, M7, trip slips) updated to the new 12-hour text and row layout.

## Update 2026-12-01 (v20 → v21 migration fix)

- New `test_regression_migration_v21_reversal_fk.py` (1 case): a v20 `cash_ledger` with a `SALE_CASH` row and a `REVERSAL` row that points at it migrates to the latest version, keeps both rows and the link, the rebuilt table references itself (not `cash_ledger_v21`), a `REFUND` entry is accepted afterwards, and `PRAGMA foreign_key_check` is clean. The test fails without the fix.

## Update 2026-12-02 (v23, expenses, bot, shifts, sheets upload)

- New `test_regression_migration_v23_selected_settlement.py`: a v22-shaped DB (old CHECKs, linked closures) migrates to v23 with rows, ids and links intact; `selected` and the four new categories are accepted afterwards.
- New `test_sheets_config_upload.py` (12 cases) and a bridge case in `test_batch12_features.py`; `test_batch8_features.py` updated and extended for fixed-row/free-row/merge/overflow mapping; `test_batch14_features.py` for settlement lines and shift tags; `test_batch12_features.py` for one row per date.
- `test_phase3_expense_approval.py` rewritten: adding an expense needs no manager PIN (a passed PIN is ignored). Hard-coded `schema_version == 22` checks now use `LATEST_VERSION`.

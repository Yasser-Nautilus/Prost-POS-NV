# Audit Progress

Tracking file for the phased security & quality audit of Prost-POS-NV.
Do not merge or delete phases without approval.

---

## Phase 0 — Read-only orientation
**Status:** DONE

- Baseline commit: `b3694a5` (branch `dev`)
- Audit findings catalogued: N1–N14, M1–M6, C1–C3, L1–L8, B-01–B-14
- No code changes in this phase.

---

## Phase 1 — N1: Test isolation / live-DB protection
**Status:** IN REVIEW (PR open)
**Branch:** `feat/n1-test-isolation`

### Problem
`DatabaseConnection.get_instance()` with no path defaulted to the on-disk live
restaurant database. No global `conftest.py` existed, so tests that forgot to
supply an explicit path silently shared the singleton — and sometimes hit the
live file.

### Fix
1. `tests/conftest.py` — global autouse fixture resets the singleton before/after
   every test.
2. `broast_pos/data/database/connection.py` — `_safe_db_path_for_tests()` detects
   `PYTEST_CURRENT_TEST` and redirects the default path to `:memory:`.
3. `tests/test_n1_live_db_guard.py` — 5 regression tests (all pass).
4. `tests/test_p0_remediation.py` — fixed bare `DeliveryService()` call that
   triggered the guard unintentionally.

### Result
1174 passed, 3 failed (pre-existing Qt libEGL — unrelated).

---

## Phase 2 — N8/M3: ENV configuration validation
**Status:** PENDING APPROVAL

Proposed: add strict validation in `config.py` so unknown `APP_ENV` values raise
a clear error rather than silently falling back to dev mode.

---

## Phases 3–9
Not yet started. Require explicit approval before beginning each phase.

| Phase | Finding(s) | Topic | Status |
|-------|-----------|-------|--------|
| 3 | N2 / C1 | Manager PIN required for expenses | Pending |
| 4 | N6 / N7 | Order state machine guards | Pending |
| 5 | N3 | Backup retention pools | Pending |
| 6 | N4 / N5 / N11 | Audit log completeness | Pending |
| 7 | N9 / N14 | Partial refund / tip refund policy | Pending (policy Q needed) |
| 8 | N10 / L5 / L8 | Void & discount ledger entries | Pending |
| 9 | Regression | Full suite + smoke | Pending |

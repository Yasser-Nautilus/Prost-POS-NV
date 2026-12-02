# Operations — Progress

> **Last Updated:** 2026-11-28
> **Source of Truth:** `auto_backup.py`, `exports.py`, `recovery.py`, `reset_data.py`

---

## Overview

Backup/restore, CSV export, and the dev data-reset script live here. Backups
and exports are plain files written next to the live database (never
overwritten in place); restore always targets a new file.

---

## Update 2026-11-28 (M4 + M10 data safety, fix/expense-own-drawer branch, PR #114)

- `auto_backup.py`: generalized `run_day_close_backup` into `run_backup(db_path, reason=...)`, with `run_day_close_backup` and the new `run_hourly_backup` as thin wrappers (so the on-demand "backup now" action can reuse the same prefix+prune logic with `reason="manual"`). Added `_mirror()`: when a mirror directory is configured, every backup is also copied there — a disk failure on the restaurant PC no longer takes the only backup with it. Added `list_backups(db_path)`.
- `config.py` / `config/__init__.py`: new `get_backup_mirror_dir()`, reading `BROAST_BACKUP_MIRROR_DIR` (a mounted USB drive or a synced Google Drive folder). `None` disables the mirror copy — nothing changes for an installation that doesn't set it.
- `financial_service.py::close_shift` and `main.py`'s new hourly `QTimer` (on top of the existing 60s takeaway-auto-complete timer) both pass `mirror_dir=get_backup_mirror_dir()` into the backup call.
- New `exports.py::write_sales_csv()`: writes a CSV string to `exports/sales-<start>_<end>.csv` next to the database, UTF-8 with BOM (`utf-8-sig`) so Excel shows the Arabic cashier names and order types correctly.
- `report_service.py`: new `export_sales_csv(start_date, end_date)`, backed by a new `OrderRepository.get_finished_for_range()`.
- Bridge (`infrastructure/web_bridge/bridge.py`): new actions `export_sales_csv` (manager/admin), `list_backups` / `create_backup_now` / `restore_backup` (admin-only). `restore_backup` always validates and writes to an explicit new destination path — it never swaps the live database; switching to a restored copy is still a manual step for the admin.
- Frontend: a "تصدير مبيعات اليوم CSV" button on `ReportsView`; a "النسخ الاحتياطية" admin-only panel on `UsersView` listing backups with size/date and a "استعادة إلى ملف جديد" action per row.
- Regression tests: new `tests/test_regression_m4_data_safety.py` (9 cases — synchronous=FULL, hourly backup + mirror, missing-mirror-dir doesn't fail the backup, `list_backups` ordering, bridge role guards for all four new actions, CSV header, and restore never overwriting an existing destination).
- Full suite green: 1,098 passed, 3 skipped. Ruff (`F,E9,I`) clean. Frontend `tsc -b && vite build` clean.
- Source: [[qa-audit-2026-11-26]] project memory — fix-order item M4 + M10. Pushed, PR #114 (`dev` ← `fix/expense-own-drawer`).

---

## Update 2026-11-29 (Batch 8: system update + Google Sheet day-close sync)

- `self_update.py` (`SystemUpdater`): admin "تحديث النظام" button. Refuses on uncommitted tracked changes, backs up the DB (`run_backup(reason="preupdate")`) BEFORE `git pull --ff-only`, then `npm install` + `npm run build`; background thread with pollable status; any failure stops and is shown. Does not auto-restart: tells the admin to restart. Bridge actions `start_system_update` / `get_system_update_status` (admin only).
- `sheet_sync.py`: at day close writes A7:A17/E7:E17 (driver names + settlement amounts), H7:H17 (cashier expenses, delivery-fee payouts excluded), E21 (total of PAID non-cancelled orders, all shifts, matches the drawer), I33 (online total incl. fee) into tab `day N` (N = day the work day started). Never touches other cells. Never blocks closing (result returned as `sheet_sync`). Key + `sheets.json` live in gitignored `secrets/` (or `PROST_SHEETS_DIR`, `GOOGLE_APPLICATION_CREDENTIALS`, `PROST_SHEET_ID`). Needs `google-auth` + `requests` (lazy import; sync is skipped without the key file).

## Update 2026-11-30 (Batch 9: owner Telegram bot)

- `telegram_bot.py`: owner-only, read-only bot with inline buttons (current cashier, sales so far, expenses, shift open/closed). Long polling from the shop PC (stdlib only), started as a daemon thread in `main.py`. It reads the DB through its own read-only connection and has no write path.
- Token (`telegram_bot_token`) and allowed Telegram IDs (`telegram_allowed_ids`) live in `app_settings`, are edited by the admin on the Settings page and re-read every polling cycle (no restart, nothing in code or git). The token is write-only: `get_telegram_settings` returns only `token_set`. Messages from any other ID are ignored and only counted in the log. Idle with no token or no IDs; network errors back off and retry.

## Update 2026-11-30 (Batch 11: owner bot v2)

- New read-only buttons in `telegram_bot.py`: drivers (who is out, trips today, unsettled), top items today, pending orders by type, "مقارنة بأمس", and past days (pick a day, shown with a comparison to the day before). Still no write path; the allowed-ID check is unchanged.
- Automatic summary pushed to every allowed ID when a work day is closed (sales by method, expenses, cancelled count, comparison to the previous day).
- Instant alerts (checked every polling cycle, 8 s): order cancelled (always on), discount amount >= `telegram_alert_discount`, expense >= `telegram_alert_expense` (delivery-fee rows excluded). 0 or empty turns a limit off; both limits are admin-only Settings fields (`get/set_telegram_settings`). Alert state is in memory: on start, or when a limit changes, existing events are remembered silently, so nothing replays; an event while the app is closed is not alerted. A failed send (e.g. owner never pressed /start) is logged and skipped.

## Update 2026-11-30 (Batch 12: sheet re-sync)

- Bridge actions `get_closed_days` (last 15 closed work days with their tab name) and `resync_sheet` (admin only, `day_id`): re-runs `sync_day` for a CLOSED day and returns its `{status, message}`. It overwrites the same cells the close wrote; an open or unknown day is refused. Audit event `sheet_resync`. The automatic sync at close is unchanged and still has no retry.
- Settings page: new "مزامنة الشيت" section listing the closed days, each with an "إعادة مزامنة الشيت" button and the result line (green ok, yellow skipped, red error).
- Day-close report: the sheet line now also shows when the status is `skipped` (key file missing), in yellow.
- Item 12 (bot): a button press now EDITS the message it sits on (`editMessageText`) instead of sending a new one. "message is not modified" (same answer twice) is ignored; any other edit failure falls back to a new message. Alerts and the close summary stay separate new messages and carry one "📋 القائمة" button, which opens a fresh menu below them (so an alert is never overwritten). Messages from non-allowed IDs are still ignored.
- Fewer messages: when a NEW menu message is unavoidable (/start, or the "القائمة" button on an alert), the bot deletes its previous menu message (kept in memory per chat; best effort, a failed delete is ignored). Navigation never adds messages. Alerts and the close summary are never deleted.
- Update button auto-restart (reverses the batch 8 "no auto restart"): `SystemUpdater.relaunch()` starts a new `python -m broast_pos.main` with the same interpreter (same venv) from the repo folder, detached, after a 3 s `sleep` so the old process releases the DB. Refused unless an update finished (`needs_restart`). Bridge action `restart_app` (admin only, audit `system_restart`) calls it and then quits the Qt app. No process manager is involved; if the new process fails to start, the app stays closed and must be opened by hand.
- Batch 14 (owner bot figures): the bot now uses the SAME definitions as the sheet, without being connected to it. Expenses exclude `delivery_fees` payout rows (day totals, the expenses button; the expense alert already did). Online = online-paid orders plus the online part of mixed payments (`order_payments.method='online'`), in the day block, close summary and the sales button. Formatting: money is whole pounds with thousands separators (`12,450 ج.م`), dates are `DD/MM/YYYY` and times `HH:MM`.
- Batch 14 (offline, "like WhatsApp"): the bot now has an outbox. New alerts are written to `bot_outbox` and sent from there; a failed send (no internet) stays queued and is retried every cycle, per chat and in order. Anything queued for more than 24 h is dropped. A message delivered more than 5 minutes after it was queued is prefixed "⏰ متأخر". If getUpdates fails (offline) alerts are still queued.
- Events that happened while the app was closed: which events were already alerted is saved (`bot_seen`), so at the next start new ones (last 24 h) are sent, prefixed "⏰ متأخر (حصل والبرنامج كان مقفول)". The very first run ever still seeds silently, and changed alert limits still do not replay old events. Close summary and cancels included.
- Requests: the Telegram update offset is saved (`bot_state`, tied to the token), so a request waiting on Telegram (kept ~24 h) is answered once after a restart. An old button press (Telegram refuses `answerCallbackQuery` after about a minute) no longer aborts the cycle: it is skipped for the spinner and still answered. A network failure while answering keeps the update for the next cycle; any other error skips only that update. Several presses of the same button waiting in a row are answered once. The answer shows the numbers at answer time.
- The bot creates its own three tables with `CREATE TABLE IF NOT EXISTS` through a short write connection (no schema migration, no POS table is touched). Reads stay on the read-only connection.

## Update 2026-12-01 (Batch 10: monthly sheet routing)

- `sheet_sync.py`: the target spreadsheet is now picked by the YEAR-MONTH of the shift's business date (`business_date`, falling back to `opened_at` only when empty), never the close time, from `months` in `sheets.json` (`{"months": {"2026-12": "<id>", "2027-01": "<id>", ...}}`, one entry per month, 2026 and 2027). A work day opened Dec 31 and closed after midnight still goes to the December sheet.
- No fallback sheet: the old `default` key and the `PROST_SHEET_ID` env override are no longer used for routing. A month missing from `months` returns `{"status": "error"}` (Arabic message naming the month), logs an ERROR, and writes nothing. Closing the day is still never blocked; add the month to `sheets.json` and re-sync that day from Settings (the resync uses the day's own month, so any past day works).
- Action for the cashier machine: put all 12 + 12 ids in `secrets/sheets.json` (outside git) before December 2026 closes; a stale file that only has `default` now errors loudly instead of writing.
- Tests (`tests/test_batch12_features.py`): month boundaries, Dec 31 closed in January, business date beating open time, missing month (no write, error log, retry works), env override ignored, resync of an old day. Existing sheet tests moved to `months`.

## Update 2026-12-02 (expenses in the sheet, bot settlements, shift numbers, sheets.json upload)

- `sheet_sync.py`: cashier expenses are no longer written in entry order. The four fixed rows are written BY NAME, 0 when none: H7 electricity, H8 restaurant breakfast, H9 warehouse breakfast, H10 transport (labels in F7:F10 are the template's and are never written). Every other expense (supplies/other) goes to the free rows F11:F17 (description) and H11:H17 (amount), the same description merged into one row (summed), unused rows cleared on a re-sync. More than 7 free items: the last row is "أخرى" with the sum of the rest and a warning (nothing is dropped). A description starting with = + - @ is written with a leading apostrophe so it can't become a formula. H18 (the SUM) and delivery_fees rows (driver settlements, column E) are untouched. The payload `expenses` is now a list of {category, description, amount}.
- Quick expense categories: `electricity`, `restaurant_breakfast`, `warehouse_breakfast`, `transport` added next to supplies/delivery_fees/other (`core/models/financial.py EXPENSE_CATEGORIES`, DB CHECK, all three UIs). Old rows keep their category.
- `telegram_bot.py`: the expenses message and the day totals count driver settlements as expense lines, one per driver ("تسوية محسن: 75 ج.م"), grouped by driver name. Close summary, day report and the days buttons show the shift number and its cashier ("وردية #12 · سعيد"). The shift number is `shifts.id` (global running number, no schema change); the owner is the cashier who opened it.
- Bridge: `get_closed_days` returns ONE row per business date with `shift_ids`, `owners`, `opened_at`, `closed_at` (`id` = the latest shift of that date, which is what resync uses; a sync always sums all shifts of the date). New admin actions `get_sheets_config` / `save_sheets_config`: upload `sheets.json` from Settings. Accepts `{"months": {"2028-01": id}}`, the bare map, or `{"2028": {"1": id}}`; validates keys and ids, merges into the file on disk (months it doesn't mention are kept, old file saved as `sheets.json.bak`), audit event `sheets_config_saved`, and returns configured/missing months through 2028-12. Spreadsheet ids are never sent back. Month routing needed no code change (it already reads `months`), so any later year works by upload.

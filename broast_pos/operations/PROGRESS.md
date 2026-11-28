# Operations — Progress

> **Last Updated:** 2026-11-28
> **Source of Truth:** `auto_backup.py`, `exports.py`, `recovery.py`, `reset_data.py`

---

## Overview

Backup/restore, CSV export, and the dev data-reset script live here. Backups
and exports are plain files written next to the live database (never
overwritten in place); restore always targets a new file.

---

## Update 2026-11-28 (M4 + M10 data safety, fix/expense-own-drawer branch, in progress)

- `auto_backup.py`: generalized `run_day_close_backup` into `run_backup(db_path, reason=...)`, with `run_day_close_backup` and the new `run_hourly_backup` as thin wrappers (so the on-demand "backup now" action can reuse the same prefix+prune logic with `reason="manual"`). Added `_mirror()`: when a mirror directory is configured, every backup is also copied there — a disk failure on the restaurant PC no longer takes the only backup with it. Added `list_backups(db_path)`.
- `config.py` / `config/__init__.py`: new `get_backup_mirror_dir()`, reading `BROAST_BACKUP_MIRROR_DIR` (a mounted USB drive or a synced Google Drive folder). `None` disables the mirror copy — nothing changes for an installation that doesn't set it.
- `financial_service.py::close_shift` and `main.py`'s new hourly `QTimer` (on top of the existing 60s takeaway-auto-complete timer) both pass `mirror_dir=get_backup_mirror_dir()` into the backup call.
- New `exports.py::write_sales_csv()`: writes a CSV string to `exports/sales-<start>_<end>.csv` next to the database, UTF-8 with BOM (`utf-8-sig`) so Excel shows the Arabic cashier names and order types correctly.
- `report_service.py`: new `export_sales_csv(start_date, end_date)`, backed by a new `OrderRepository.get_finished_for_range()`.
- Bridge (`infrastructure/web_bridge/bridge.py`): new actions `export_sales_csv` (manager/admin), `list_backups` / `create_backup_now` / `restore_backup` (admin-only). `restore_backup` always validates and writes to an explicit new destination path — it never swaps the live database; switching to a restored copy is still a manual step for the admin.
- Frontend: a "تصدير مبيعات اليوم CSV" button on `ReportsView`; a "النسخ الاحتياطية" admin-only panel on `UsersView` listing backups with size/date and a "استعادة إلى ملف جديد" action per row.
- Regression tests: new `tests/test_regression_m4_data_safety.py` (9 cases — synchronous=FULL, hourly backup + mirror, missing-mirror-dir doesn't fail the backup, `list_backups` ordering, bridge role guards for all four new actions, CSV header, and restore never overwriting an existing destination).
- Full suite green: 1,098 passed, 3 skipped. Ruff (`F,E9,I`) clean. Frontend `tsc -b && vite build` clean.
- Source: [[qa-audit-2026-11-26]] project memory — fix-order item M4 + M10. Not yet pushed/PR'd (waiting on MO's PC for Remote Control).

---

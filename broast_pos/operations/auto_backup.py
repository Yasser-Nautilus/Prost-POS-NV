"""Automatic database backup, taken on day close and on an hourly timer.

A consistent snapshot (SQLite backup API, includes committed WAL data) is
written next to the database file under ``backups/`` and old snapshots are
pruned. When ``BACKUP_MIRROR_DIR`` is configured, the same snapshot is also
copied there (M10: a second copy off the restaurant's own disk, e.g. a USB
drive or a synced Google Drive folder) so a disk failure does not take the
only backup with it. A backup failure never blocks the caller: it is logged
and reported as ``None``, not raised.
"""

from __future__ import annotations

import logging
import shutil
from datetime import datetime
from pathlib import Path

from broast_pos.operations.recovery import backup

logger = logging.getLogger(__name__)

BACKUP_DIR_NAME = "backups"
KEEP_LAST = 30


def run_backup(
    db_path: str | Path,
    *,
    reason: str = "manual",
    keep: int = KEEP_LAST,
    now: datetime | None = None,
    mirror_dir: str | Path | None = None,
) -> Path | None:
    """Snapshot the live database. Returns the new file, or ``None`` when
    there is nothing to back up or the backup failed."""
    try:
        source = Path(db_path)
        if str(db_path) in ("", ":memory:") or not source.is_file():
            return None
        folder = source.parent / BACKUP_DIR_NAME
        folder.mkdir(parents=True, exist_ok=True)
        prefix = f"prost-{reason}-"
        stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
        target = folder / f"{prefix}{stamp}.db"
        counter = 1
        while target.exists():
            counter += 1
            target = folder / f"{prefix}{stamp}-{counter}.db"
        result = backup(source, target)
        _prune(folder, keep)
        logger.info("%s backup written: %s", reason, result)
        _mirror(result, mirror_dir, keep)
        return result
    except Exception:
        logger.exception("%s backup failed (caller is not affected)", reason)
        return None


def run_day_close_backup(
    db_path: str | Path, *, keep: int = KEEP_LAST, now: datetime | None = None,
    mirror_dir: str | Path | None = None,
) -> Path | None:
    """Snapshot the live database after a day close."""
    return run_backup(db_path, reason="dayclose", keep=keep, now=now, mirror_dir=mirror_dir)


def run_hourly_backup(
    db_path: str | Path, *, keep: int = KEEP_LAST, now: datetime | None = None,
    mirror_dir: str | Path | None = None,
) -> Path | None:
    """Snapshot the live database on the hourly timer (M10)."""
    return run_backup(db_path, reason="hourly", keep=keep, now=now, mirror_dir=mirror_dir)


def _extract_type(path: Path) -> str:
    """Extract the backup type from a filename.

    Filename format: ``prost-{type}-{YYYYMMDD-HHMMSS}[-{counter}].db``
    Unrecognised names fall into a ``legacy`` pool so they are still pruned.
    """
    parts = path.stem.split("-", 2)  # ['prost', '<type>', '<rest>']
    if len(parts) >= 2 and parts[0] == "prost":
        return parts[1]
    return "legacy"


def _prune(folder: Path, keep: int) -> None:
    """Prune old backups, keeping the ``keep`` most recent files *per backup type*.

    Types are derived from the filename (hourly, dayclose, manual, …).
    Unrecognised legacy names form their own pool, pruned by the same limit.
    This prevents hourly backups from evicting day-close backups and vice-versa.
    """
    all_files = sorted(folder.glob("prost-*.db"), key=lambda p: p.stat().st_mtime)
    by_type: dict[str, list[Path]] = {}
    for f in all_files:
        t = _extract_type(f)
        by_type.setdefault(t, []).append(f)
    for files in by_type.values():
        for old in files[: max(0, len(files) - keep)]:
            old.unlink(missing_ok=True)


def _mirror(backup_file: Path, mirror_dir: str | Path | None, keep: int) -> None:
    """Best-effort copy of a backup to a second, off-disk location.

    Logs a warning (N3/M4) when no mirror is configured so admins notice the gap.
    Prunes the mirror directory with the same per-type retention as the primary.
    """
    if not mirror_dir:
        logger.warning(
            "No backup mirror directory configured (BROAST_BACKUP_MIRROR_DIR unset). "
            "A single disk failure could destroy all local backups."
        )
        return
    try:
        destination_folder = Path(mirror_dir)
        destination_folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_file, destination_folder / backup_file.name)
        _prune(destination_folder, keep)
    except OSError:
        logger.exception("Backup mirror copy to %s failed (local backup is still safe)", mirror_dir)


def list_backups(db_path: str | Path) -> list[Path]:
    """List local backup files for this database, newest first."""
    source = Path(db_path)
    folder = source.parent / BACKUP_DIR_NAME
    if not folder.is_dir():
        return []
    return sorted(folder.glob("prost-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)

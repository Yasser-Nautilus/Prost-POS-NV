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
        _mirror(result, mirror_dir)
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


def _mirror(backup_file: Path, mirror_dir: str | Path | None) -> None:
    """Best-effort copy of a backup to a second, off-disk location."""
    if not mirror_dir:
        return
    try:
        destination_folder = Path(mirror_dir)
        destination_folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(backup_file, destination_folder / backup_file.name)
    except OSError:
        logger.exception("Backup mirror copy to %s failed (local backup is still safe)", mirror_dir)


def _prune(folder: Path, keep: int) -> None:
    files = sorted(folder.glob("prost-*.db"), key=lambda p: p.stat().st_mtime)
    for old in files[: max(0, len(files) - keep)]:
        old.unlink(missing_ok=True)


def list_backups(db_path: str | Path) -> list[Path]:
    """List local backup files for this database, newest first."""
    source = Path(db_path)
    folder = source.parent / BACKUP_DIR_NAME
    if not folder.is_dir():
        return []
    return sorted(folder.glob("prost-*.db"), key=lambda p: p.stat().st_mtime, reverse=True)

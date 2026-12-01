"""Tests for per-type backup retention and mirror pruning (N3/M4)."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from broast_pos.operations.auto_backup import (
    _extract_type,
    _mirror,
    _prune,
    run_day_close_backup,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fake(folder: Path, name: str, age_secs: float) -> Path:
    """Create an empty fake backup file with a controlled mtime (age in seconds past)."""
    p = folder / name
    p.write_bytes(b"")
    t = time.time() - age_secs
    os.utime(p, (t, t))
    return p


# ---------------------------------------------------------------------------
# 1. Per-type independent retention
# ---------------------------------------------------------------------------

def test_hourly_and_dayclose_pruned_independently(tmp_path):
    """35 hourly + 5 dayclose files: after pruning (keep=30) all 5 dayclose
    survive and only the 5 oldest hourly files are removed."""
    folder = tmp_path / "backups"
    folder.mkdir()

    # Create 35 hourly backups, oldest first (highest age)
    for i in range(35):
        age = (35 - i) * 60  # oldest has highest age
        _fake(folder, f"prost-hourly-202611{i+1:02d}-120000.db", age_secs=age)

    # Create 5 dayclose backups, all older than any hourly backup
    for i in range(5):
        age = (200 - i) * 60
        _fake(folder, f"prost-dayclose-20261101-{i+1:02d}0000.db", age_secs=age)

    _prune(folder, keep=30)

    remaining = list(folder.glob("prost-*.db"))
    hourly_left = [p for p in remaining if "hourly" in p.name]
    dayclose_left = [p for p in remaining if "dayclose" in p.name]

    assert len(dayclose_left) == 5, "All day-close backups must survive"
    assert len(hourly_left) == 30, "Only the 30 most-recent hourly files kept"


# ---------------------------------------------------------------------------
# 2. Day-close not evicted by later hourly accumulation (the original bug)
# ---------------------------------------------------------------------------

def test_dayclose_survives_hourly_accumulation(tmp_path):
    """A single day-close backup must not be deleted even when 35 hourly
    backups pile up after it (the shared-pool bug from N3)."""
    folder = tmp_path / "backups"
    folder.mkdir()

    # Day-close backup is old (created before any hourly backup)
    _fake(folder, "prost-dayclose-20261101-230000.db", age_secs=36 * 3600)

    # 35 hourly backups, all newer than the day-close
    for i in range(35):
        age = (35 - i) * 3600
        _fake(folder, f"prost-hourly-20261102-{i:02d}0000.db", age_secs=age)

    _prune(folder, keep=30)

    dayclose = list(folder.glob("prost-dayclose-*.db"))
    assert len(dayclose) == 1, "Day-close backup must not be evicted by hourly accumulation"


# ---------------------------------------------------------------------------
# 3. Mirror directory pruned independently from primary
# ---------------------------------------------------------------------------

def test_mirror_pruned_independently_from_primary(tmp_path):
    """Mirror and primary can have completely different file sets;
    pruning one must not affect the other."""
    primary = tmp_path / "primary_backups"
    mirror = tmp_path / "mirror_backups"
    primary.mkdir()
    mirror.mkdir()

    # Primary: 5 dayclose files only
    for i in range(5):
        _fake(primary, f"prost-dayclose-202611{i+1:02d}-120000.db", age_secs=(5 - i) * 60)

    # Mirror: 35 hourly files, different set from primary
    for i in range(35):
        age = (35 - i) * 60
        _fake(mirror, f"prost-hourly-202612{i+1:02d}-060000.db", age_secs=age)

    _prune(primary, keep=3)
    _prune(mirror, keep=30)

    primary_left = list(primary.glob("prost-*.db"))
    mirror_left = list(mirror.glob("prost-*.db"))

    assert len(primary_left) == 3, "Primary pruned to keep=3"
    assert len(mirror_left) == 30, "Mirror pruned to keep=30"
    # Primary must contain no hourly files, mirror no dayclose files
    assert all("dayclose" in p.name for p in primary_left)
    assert all("hourly" in p.name for p in mirror_left)


def test_mirror_via_run_backup_uses_per_type_pruning(tmp_path):
    """_mirror propagates per-type pruning to the mirror directory.

    We call _mirror directly (bypassing the POS-DB validation in run_backup)
    so the test stays self-contained and fast.
    """
    primary_backup = tmp_path / "primary" / "prost-hourly-20261130-120000.db"
    primary_backup.parent.mkdir()
    primary_backup.write_bytes(b"")

    mirror = tmp_path / "mirror"
    mirror.mkdir()

    # Pre-populate mirror with 32 hourly files so pruning should drop 2
    for i in range(32):
        age = (32 - i) * 60
        _fake(mirror, f"prost-hourly-202611{i+1:02d}-010000.db", age_secs=age)

    # One dayclose backup in mirror; it must survive regardless of hourly count
    _fake(mirror, "prost-dayclose-20261101-230000.db", age_secs=35 * 3600)

    _mirror(primary_backup, mirror, keep=30)

    mirror_hourly = list(mirror.glob("prost-hourly-*.db"))
    mirror_dayclose = list(mirror.glob("prost-dayclose-*.db"))

    assert len(mirror_dayclose) == 1, "Dayclose in mirror must not be pruned"
    # 32 pre-existing + 1 newly copied = 33 hourly; keep=30 → 3 removed
    assert len(mirror_hourly) == 30, "Mirror hourly pool capped at keep=30"


# ---------------------------------------------------------------------------
# 4. No mirror configured → warning logged, function still completes
# ---------------------------------------------------------------------------

def test_no_mirror_logs_warning_and_completes(tmp_path, caplog):
    """When mirror_dir is None _mirror logs a warning and returns normally."""
    import logging

    # _mirror is called with a dummy path; it must warn and not raise.
    dummy = tmp_path / "prost-dayclose-20261130-120000.db"
    dummy.write_bytes(b"")

    with caplog.at_level(logging.WARNING, logger="broast_pos.operations.auto_backup"):
        _mirror(dummy, None, keep=30)

    warning_texts = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("BROAST_BACKUP_MIRROR_DIR" in w for w in warning_texts), (
        "Expected a warning about missing mirror configuration"
    )


def test_no_mirror_warning_via_run_backup(tmp_path, caplog, monkeypatch):
    """run_backup emits the missing-mirror warning when mirror_dir=None.

    The backup() call is patched to avoid needing a fully-initialised POS database.
    """
    import logging

    import broast_pos.operations.auto_backup as ab

    db_path = tmp_path / "live.db"
    db_path.write_bytes(b"")  # just needs to be a file; backup() is patched

    def fake_backup(src, dst):
        dst.write_bytes(b"")
        return dst

    monkeypatch.setattr(ab, "backup", fake_backup)
    with caplog.at_level(logging.WARNING, logger="broast_pos.operations.auto_backup"):
        result = run_day_close_backup(db_path, mirror_dir=None)

    assert result is not None, "Backup must succeed even without a mirror"
    assert result.exists()
    warning_texts = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    assert any("BROAST_BACKUP_MIRROR_DIR" in w for w in warning_texts), (
        "Expected a warning about missing mirror configuration"
    )


# ---------------------------------------------------------------------------
# 5. Legacy / unrecognised filenames do not crash pruning
# ---------------------------------------------------------------------------

def test_legacy_filenames_do_not_crash_pruning(tmp_path):
    """Files whose names don't match the expected type pattern fall into a
    'legacy' pool and are pruned without raising."""
    folder = tmp_path / "backups"
    folder.mkdir()

    # Normal new-style files
    for i in range(5):
        _fake(folder, f"prost-hourly-20261130-{i:02d}0000.db", age_secs=(5 - i) * 60)

    # Legacy-style: only one dash segment after 'prost' (no recognisable type)
    _fake(folder, "prost-20261101-010000.db", age_secs=200)

    # Completely different prefix that still matches glob prost-*.db
    _fake(folder, "prost-unknownformat.db", age_secs=300)

    # Should not raise
    _prune(folder, keep=3)

    remaining = list(folder.glob("prost-*.db"))
    # Can't assert exact counts because legacy files may or may not remain,
    # but the function must complete and hourly files must be pruned correctly.
    hourly_left = [p for p in remaining if "hourly" in p.name]
    assert len(hourly_left) == 3


# ---------------------------------------------------------------------------
# 6. _extract_type correctness
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name,expected", [
    ("prost-hourly-20261130-120000.db", "hourly"),
    ("prost-dayclose-20261130-235959.db", "dayclose"),
    ("prost-manual-20261130-100000.db", "manual"),
    ("prost-preupdate-20261130-083000.db", "preupdate"),
    ("prost-hourly-20261130-120000-2.db", "hourly"),
    ("prost-dayclose-20261130-235959-3.db", "dayclose"),
    ("prost-20261101-010000.db", "20261101"),         # date-only segment treated as its own pool
    ("prost-unknownformat.db", "unknownformat"),     # treated as its own pool
])
def test_extract_type(name, expected):
    assert _extract_type(Path(name)) == expected

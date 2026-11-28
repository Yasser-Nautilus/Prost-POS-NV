# ruff: noqa: F811
"""M4 + M10 — data safety: durable commits, hourly backup + offsite mirror,
CSV sales export, and admin-only backup/restore via the bridge."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from test_e2e_user_flows import _build_test_bridge, qapp, reset_db_singleton  # noqa: F401

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.operations.auto_backup import (
    BACKUP_DIR_NAME,
    list_backups,
    run_hourly_backup,
)


def _make_db(tmp_path):
    path = tmp_path / "live.db"
    db = DatabaseConnection(str(path))
    initialise_database(db)
    db.commit()
    return path, db


def test_synchronous_is_full():
    """M4: every commit is fsynced, not only WAL checkpoints."""
    db = DatabaseConnection.get_instance(":memory:")
    mode = db.execute("PRAGMA synchronous").fetchone()[0]
    assert mode == 2  # SQLite reports FULL as 2 (OFF=0, NORMAL=1, FULL=2)


def test_hourly_backup_also_mirrors_to_a_second_location(tmp_path):
    path, db = _make_db(tmp_path)
    mirror = tmp_path / "usb"
    result = run_hourly_backup(path, now=datetime(2026, 11, 28, 15, 0, 0), mirror_dir=mirror)
    assert result is not None
    assert result.parent == tmp_path / BACKUP_DIR_NAME
    assert "hourly" in result.name
    mirrored = mirror / result.name
    assert mirrored.is_file()
    assert mirrored.read_bytes() == result.read_bytes()


def test_a_missing_mirror_dir_does_not_fail_the_backup(tmp_path):
    path, db = _make_db(tmp_path)
    # A path under a non-existent drive letter / unmounted USB stick.
    unreachable_mirror = tmp_path / "does" / "not" / "exist" / "yet"
    result = run_hourly_backup(path, mirror_dir=unreachable_mirror)
    assert result is not None  # local backup still succeeds
    assert unreachable_mirror.is_dir()  # mkdir(parents=True) created it


def test_list_backups_newest_first(tmp_path):
    path, db = _make_db(tmp_path)
    base = datetime(2026, 11, 1, 10, 0, 0)
    for i in range(3):
        run_hourly_backup(path, now=base + timedelta(hours=i))
    files = list_backups(path)
    assert len(files) == 3
    mtimes = [f.stat().st_mtime for f in files]
    assert mtimes == sorted(mtimes, reverse=True)


def test_list_backups_empty_for_memory_db():
    assert list_backups(":memory:") == []


# ---------------------------------------------------------------------------
# Bridge-level: CSV export and backup/restore, role guards
# ---------------------------------------------------------------------------

def _call(bridge, action, payload=None):
    return json.loads(bridge.dispatch(action, json.dumps(payload or {})))


def test_cashier_cannot_export_csv_or_touch_backups(qapp):
    bridge, _db = _build_test_bridge(qapp)
    assert _call(bridge, "login", {"pin": "1234"})["success"]  # admin seed
    res = _call(bridge, "create_user", {
        "username": "csh", "display_name": "Cashier", "role": "cashier",
        "pin": "4071", "cashier_slot": 1,
    })
    assert res["success"], res
    _call(bridge, "logout")
    assert _call(bridge, "login", {"pin": "4071"})["success"]

    assert _call(bridge, "export_sales_csv")["success"] is False
    assert _call(bridge, "list_backups")["success"] is False
    assert _call(bridge, "create_backup_now")["success"] is False
    assert _call(bridge, "restore_backup", {
        "source_path": "x", "destination_path": "y",
    })["success"] is False


def test_manager_can_export_csv_but_not_touch_backups(qapp):
    bridge, _db = _build_test_bridge(qapp)
    # seed manager pin
    assert _call(bridge, "login", {"pin": "1234"})["success"]  # admin seed
    res = _call(bridge, "create_user", {
        "username": "mgr", "display_name": "Manager", "role": "manager", "pin": "991143",
    })
    assert res["success"], res
    _call(bridge, "logout")
    _call(bridge, "login", {"pin": "991143"})

    export_res = _call(bridge, "export_sales_csv", {
        "start_date": date.today().isoformat(), "end_date": date.today().isoformat(),
    })
    assert export_res["success"], export_res

    assert _call(bridge, "list_backups")["success"] is False
    assert _call(bridge, "create_backup_now")["success"] is False


def _point_db_at_real_file(db, real_db_path, monkeypatch):
    """Snapshot the in-memory test DB to a real file and make ``db.path``
    (read via the bridge's DatabaseConnection) report that file, so backup
    and CSV export — which need a real path on disk — have somewhere to
    write."""
    import sqlite3
    raw = sqlite3.connect(str(real_db_path))
    db._conn.backup(raw)
    raw.close()
    monkeypatch.setattr(type(db), "path", property(lambda self: str(real_db_path)))


def test_admin_backup_roundtrip_and_csv_header(qapp, tmp_path, monkeypatch):
    bridge, db = _build_test_bridge(qapp)
    _call(bridge, "login", {"pin": "1234"})  # seed admin

    real_db_path = tmp_path / "live.db"
    _point_db_at_real_file(db, real_db_path, monkeypatch)

    created = _call(bridge, "create_backup_now")
    assert created["success"], created
    assert (tmp_path / "backups").is_dir()

    listing = _call(bridge, "list_backups")
    assert listing["success"]
    assert len(listing["data"]) == 1
    assert listing["data"][0]["name"].startswith("prost-manual-")

    export_res = _call(bridge, "export_sales_csv", {
        "start_date": date.today().isoformat(), "end_date": date.today().isoformat(),
    })
    assert export_res["success"], export_res
    csv_path = export_res["data"]["path"]
    text = open(csv_path, encoding="utf-8-sig").read()
    assert text.splitlines()[0].split(",")[:3] == ["invoice_no", "order_type", "status"]


def test_restore_never_overwrites_an_existing_destination(qapp, tmp_path, monkeypatch):
    bridge, db = _build_test_bridge(qapp)
    _call(bridge, "login", {"pin": "1234"})

    real_db_path = tmp_path / "live.db"
    _point_db_at_real_file(db, real_db_path, monkeypatch)

    created = _call(bridge, "create_backup_now")
    assert created["success"], created
    source = created["data"]["path"]

    existing = tmp_path / "already-here.db"
    existing.write_bytes(b"do-not-touch")
    res = _call(bridge, "restore_backup", {
        "source_path": source, "destination_path": str(existing),
    })
    assert res["success"] is False
    assert existing.read_bytes() == b"do-not-touch"

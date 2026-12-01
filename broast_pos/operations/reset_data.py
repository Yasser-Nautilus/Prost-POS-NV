"""Reset a POS database to a fresh-install state, keeping the setup data.

Usage (stop the POS app first):
    python -m broast_pos.operations.reset_data --db-path PATH [--yes] [--apply]

Kept: the admin user, categories, products, delivery zones, schema version.
Wiped: orders, shifts and sessions, cash ledger, expenses, reports data,
audit log (history), customers, delivery trips, driver data and every user
except the admin (drivers included).

Without --apply the script performs a dry run: it prints what WOULD be
deleted without changing anything.

A validated backup is written next to the database before anything is
deleted. If the backup fails, nothing is changed.
"""
from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime
from pathlib import Path

from broast_pos.operations.recovery import backup

KEEP_TABLES = {"schema_version", "users", "categories", "products", "zones"}


def _data_tables(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return [r[0] for r in rows if r[0] not in KEEP_TABLES]


def _check_wal(db_path: Path) -> None:
    """Refuse if a non-empty WAL file exists — indicates the DB may be in use."""
    wal = Path(str(db_path) + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise RuntimeError(
            f"WAL file present and non-empty: {wal}\n"
            "Stop the POS application before resetting the database."
        )


def _check_lock(db_path: Path) -> None:
    """Refuse if the database is currently locked by another process."""
    conn = sqlite3.connect(str(db_path), timeout=1)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise RuntimeError(
            f"Database is locked (another process is using it): {db_path}"
        ) from exc
    finally:
        conn.close()


def reset(db_path: str | Path, backup_path: str | Path | None = None) -> dict[str, int]:
    """Back up then wipe. Returns {table: rows deleted}."""
    db_path = Path(db_path).expanduser().resolve(strict=True)
    _check_wal(db_path)
    _check_lock(db_path)
    if backup_path is None:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = db_path.with_name(f"{db_path.stem}-before-reset-{stamp}.db")
    backup(db_path, backup_path)

    conn = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    deleted: dict[str, int] = {}
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        tables = _data_tables(conn)
        # Append-only triggers (cash ledger) would block the delete: drop them
        # inside the transaction and recreate them before it commits.
        triggers = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name IN (%s)"
            % ",".join("?" * len(tables)),
            tables,
        ).fetchall() if tables else []
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name, _sql in triggers:
                conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            for table in tables:
                deleted[table] = conn.execute(f'DELETE FROM "{table}"').rowcount
            deleted["users"] = conn.execute(
                "DELETE FROM users WHERE role != 'admin'"
            ).rowcount
            if tables:
                conn.execute(
                    "DELETE FROM sqlite_sequence WHERE name IN (%s)" % ",".join("?" * len(tables)),
                    tables,
                )
            for _name, sql in triggers:
                conn.execute(sql)
            if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise sqlite3.IntegrityError("foreign key check failed after reset")
            if conn.execute("SELECT COUNT(*) FROM users WHERE role = 'admin'").fetchone()[0] < 1:
                raise sqlite3.IntegrityError("no admin user would remain")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("VACUUM")
    finally:
        conn.close()
    return deleted


def dry_run(db_path: str | Path) -> dict[str, int]:
    """Return what reset() WOULD delete without changing anything."""
    db_path = Path(db_path).expanduser().resolve(strict=True)
    _check_wal(db_path)
    _check_lock(db_path)
    conn = sqlite3.connect(str(db_path), timeout=5)
    try:
        tables = _data_tables(conn)
        would_delete: dict[str, int] = {}
        for table in tables:
            would_delete[table] = conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
        would_delete["users"] = conn.execute(
            "SELECT COUNT(*) FROM users WHERE role != 'admin'"
        ).fetchone()[0]
    finally:
        conn.close()
    return would_delete


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db-path", required=True,
        help="path to the database file (required — no default to avoid accidental production resets)",
    )
    parser.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    parser.add_argument(
        "--apply", action="store_true",
        help="actually perform the reset (without this flag the script is a dry run)",
    )
    args = parser.parse_args()

    db_path = Path(args.db_path).expanduser()
    if not db_path.is_file():
        parser.exit(1, f"Database not found: {db_path}\n")

    if not args.apply:
        print(f"DRY RUN — database: {db_path}")
        print("Pass --apply to actually reset. Rows that WOULD be deleted:")
        try:
            result = dry_run(db_path)
        except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
            parser.exit(1, f"Dry-run check failed: {exc}\n")
        for table, count in sorted(result.items()):
            if count:
                print(f"  {table}: {count}")
        print("Nothing was changed.")
        return 0

    print(f"Database: {db_path}")
    print("This deletes ALL orders, shifts, expenses, reports, history, customers,")
    print("drivers and users except the admin. Menu, categories and zones are kept.")
    print("Close the POS app before continuing. A backup is made first.")
    if not args.yes and input("Type RESET to continue: ").strip() != "RESET":
        print("Cancelled. Nothing changed.")
        return 1
    try:
        result = reset(db_path)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Reset failed, database unchanged: {exc}\n")
    print("Done. Rows deleted:")
    for table, count in sorted(result.items()):
        if count:
            print(f"  {table}: {count}")
    backups = sorted(db_path.parent.glob(f"{db_path.stem}-before-reset-*.db"))
    if backups:
        print(f"Backup: {backups[-1]}")
        print("To undo: stop the app and restore that file over the database.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

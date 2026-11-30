"""
Phase 9 regression tests — N15 (CSV export), N16 (error handling), N17 (reset script).
"""
from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# N15 — CSV export: columns and injection sanitization
# ---------------------------------------------------------------------------
from broast_pos.core.services.report_service import ReportService, _sanitize_csv_cell


class TestSanitizeCsvCell:
    def test_safe_string_unchanged(self):
        assert _sanitize_csv_cell("فراخ مشوية") == "فراخ مشوية"

    def test_empty_string_unchanged(self):
        assert _sanitize_csv_cell("") == ""

    def test_equals_sign_prefixed(self):
        assert _sanitize_csv_cell("=1+1") == "'=1+1"

    def test_plus_sign_prefixed(self):
        assert _sanitize_csv_cell("+CMD|...") == "'+CMD|..."

    def test_at_sign_prefixed(self):
        assert _sanitize_csv_cell("@SUM(A1)") == "'@SUM(A1)"

    def test_minus_sign_prefixed(self):
        assert _sanitize_csv_cell("-2+3") == "'-2+3"

    def test_tab_prefix_neutralized(self):
        assert _sanitize_csv_cell("\tDATA") == "'\tDATA"

    def test_cr_prefix_neutralized(self):
        assert _sanitize_csv_cell("\rEVIL") == "'\rEVIL"

    def test_numeric_string_starting_with_minus_unchanged(self):
        # _sanitize_csv_cell IS applied to free-text columns only —
        # numeric amounts are written as "X.XX" strings and never pass through here.
        # But if someone did pass a negative amount string it would get prefixed.
        # This test just verifies the documented behaviour: minus IS a trigger char.
        assert _sanitize_csv_cell("-5.00").startswith("'")

    def test_arabic_name_starting_with_number_unchanged(self):
        assert _sanitize_csv_cell("3 قطع") == "3 قطع"


class TestExportSalesCsvColumns:
    def _make_order(self, **overrides):
        from broast_pos.core.models.order import (
            Order,
            OrderItem,
            OrderStatus,
            OrderType,
            PaymentMethod,
        )
        defaults = dict(
            id=1, invoice_no=1, shift_id=1,
            order_type=OrderType.TAKEAWAY,
            status=OrderStatus.COMPLETED,
            items=[OrderItem(product_id=1, product_name="برجر", quantity=1, unit_price=70.0)],
            subtotal=70.0, discount_amount=0.0, delivery_fee=0.0, total=70.0,
            tip_amount=5.0, amount_paid=75.0, change_given=0.0,
            payment_method=PaymentMethod.CASH,
            is_paid=True, is_refunded=False, refunded_at=None,
            customer_name=None, cancel_reason=None,
            created_at="2026-01-01T12:00:00", paid_at="2026-01-01T12:01:00",
            created_by_name="كاشير 1",
        )
        defaults.update(overrides)
        return Order(**defaults)

    def test_new_columns_in_header(self):
        header = ReportService.SALES_CSV_HEADER
        for col in ("tip_amount", "amount_paid", "change_given",
                    "delivery_fee", "customer_name", "is_refunded", "refunded_at"):
            assert col in header, f"Missing column: {col}"

    def test_csv_has_data_row(self):
        import csv
        import io

        order = self._make_order()
        mock_repo = MagicMock()
        mock_repo.get_finished_for_range.return_value = [order]
        svc = ReportService(order_repo=mock_repo)
        csv_text = svc.export_sales_csv(date(2026, 1, 1), date(2026, 1, 31))
        rows = list(csv.reader(io.StringIO(csv_text)))
        assert len(rows) == 2  # header + 1 data row
        header = rows[0]
        data = rows[1]
        assert data[header.index("tip_amount")] == "5.00"
        assert data[header.index("amount_paid")] == "75.00"
        assert data[header.index("change_given")] == "0.00"
        assert data[header.index("cashier")] == "كاشير 1"

    def test_injection_in_cancel_reason_neutralized(self):
        import csv
        import io

        from broast_pos.core.models.order import OrderStatus
        order = self._make_order(
            status=OrderStatus.CANCELLED,
            cancel_reason="=HYPERLINK(\"http://evil.com\",\"click\")",
            is_paid=False,
        )
        mock_repo = MagicMock()
        mock_repo.get_finished_for_range.return_value = [order]
        svc = ReportService(order_repo=mock_repo)
        csv_text = svc.export_sales_csv(date(2026, 1, 1), date(2026, 1, 31))
        rows = list(csv.reader(io.StringIO(csv_text)))
        header = rows[0]
        cancel_val = rows[1][header.index("cancel_reason")]
        assert cancel_val.startswith("'"), f"Expected injection prefix, got: {cancel_val!r}"

    def test_injection_in_customer_name_neutralized(self):
        import csv
        import io

        from broast_pos.core.models.order import OrderType
        order = self._make_order(
            order_type=OrderType.DELIVERY,
            customer_name="+cmd|/C calc",
        )
        mock_repo = MagicMock()
        mock_repo.get_finished_for_range.return_value = [order]
        svc = ReportService(order_repo=mock_repo)
        csv_text = svc.export_sales_csv(date(2026, 1, 1), date(2026, 1, 31))
        rows = list(csv.reader(io.StringIO(csv_text)))
        header = rows[0]
        name_val = rows[1][header.index("customer_name")]
        assert name_val.startswith("'"), f"Expected injection prefix, got: {name_val!r}"

    def test_numeric_amount_not_quoted(self):
        import csv
        import io

        order = self._make_order(subtotal=70.0, total=70.0)
        mock_repo = MagicMock()
        mock_repo.get_finished_for_range.return_value = [order]
        svc = ReportService(order_repo=mock_repo)
        csv_text = svc.export_sales_csv(date(2026, 1, 1), date(2026, 1, 31))
        rows = list(csv.reader(io.StringIO(csv_text)))
        header = rows[0]
        total_val = rows[1][header.index("total")]
        assert not total_val.startswith("'"), "Numeric amounts must not be injection-prefixed"
        assert total_val == "70.00"


# ---------------------------------------------------------------------------
# N16 — Error handling: _safe_error mapping + restore path constraint
# ---------------------------------------------------------------------------

from broast_pos.infrastructure.web_bridge.bridge import _safe_error


class TestSafeError:
    def test_value_error_passes_through(self):
        assert _safe_error(ValueError("رسالة خطأ")) == "رسالة خطأ"

    def test_sqlite_operational_error_mapped(self):
        msg = _safe_error(sqlite3.OperationalError("database is locked"))
        assert "database" not in msg.lower() or "قاعدة" in msg
        assert "locked" not in msg.lower()
        assert len(msg) > 5

    def test_sqlite_integrity_error_mapped(self):
        msg = _safe_error(sqlite3.IntegrityError("UNIQUE constraint failed: users.username"))
        assert "UNIQUE" not in msg
        assert "constraint" not in msg
        assert len(msg) > 5

    def test_os_error_mapped(self):
        msg = _safe_error(OSError("WinError 32: file in use"))
        assert "WinError" not in msg
        assert len(msg) > 5

    def test_type_error_mapped(self):
        msg = _safe_error(TypeError("could not convert string to float: 'abc'"))
        assert "float" not in msg.lower() or "بيانات" in msg
        assert len(msg) > 5

    def test_generic_exception_mapped(self):
        msg = _safe_error(RuntimeError("internal traceback line 42"))
        assert "traceback" not in msg
        assert "42" not in msg
        assert len(msg) > 5


class TestRestoreBackupPathConstraint:
    """restore_backup path constraint: dest must be inside the backup directory.

    POSBridge extends QObject (PyQt6 C++ class) and cannot be constructed
    without a live Qt application. The constraint itself is pure Path math —
    we test the same logic the bridge executes directly.
    """

    def _constraint_passes(self, backup_dir: Path, destination: Path) -> bool:
        """Mirror the check in bridge.py: True iff dest is inside backup_dir."""
        backup_dir_resolved = backup_dir.resolve()
        dest_resolved = destination.expanduser().resolve()
        try:
            dest_resolved.relative_to(backup_dir_resolved)
            return True
        except ValueError:
            return False

    def test_destination_outside_backup_dir_rejected(self, tmp_path):
        backup_dir = tmp_path / "backups"
        outside = tmp_path / "sneaky" / "restored.db"
        assert not self._constraint_passes(backup_dir, outside)

    def test_sibling_name_prefix_rejected(self, tmp_path):
        """'backups_evil/' must not pass a naive startswith check."""
        backup_dir = tmp_path / "backups"
        sibling = tmp_path / "backups_evil" / "restored.db"
        assert not self._constraint_passes(backup_dir, sibling)

    def test_destination_inside_backup_dir_accepted(self, tmp_path):
        backup_dir = tmp_path / "backups"
        backup_dir.mkdir()
        dest = backup_dir / "restored-candidate.db"
        assert self._constraint_passes(backup_dir, dest)

    def test_destination_nested_inside_backup_dir_accepted(self, tmp_path):
        backup_dir = tmp_path / "backups"
        nested = backup_dir / "2026" / "restored.db"
        assert self._constraint_passes(backup_dir, nested)


# ---------------------------------------------------------------------------
# N17 — Reset script safety
# ---------------------------------------------------------------------------

from broast_pos.operations.reset_data import _check_wal, dry_run, reset


class TestResetScriptSafety:
    def _fresh_db(self, path: Path) -> None:
        from broast_pos.data.database.connection import DatabaseConnection
        from broast_pos.data.database.migrations import initialise_database

        DatabaseConnection.reset()
        db = DatabaseConnection(str(path))
        DatabaseConnection._instance = db
        initialise_database(db)
        db.execute(
            "INSERT INTO users (id, username, display_name, role, pin_hash, is_active) "
            "VALUES (1,'admin','Admin','admin','x',1)"
        )
        db.commit()
        db.close()
        DatabaseConnection.reset()

    def test_missing_db_path_arg_causes_argparse_error(self):
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "broast_pos.operations.reset_data", "--apply"],
            capture_output=True, text=True,
        )
        assert result.returncode != 0
        assert "--db-path" in result.stderr or "required" in result.stderr.lower()

    def test_non_empty_wal_refused(self, tmp_path):
        db = tmp_path / "pos.db"
        db.write_bytes(b"fake")
        wal = Path(str(db) + "-wal")
        wal.write_bytes(b"X" * 100)
        with pytest.raises(RuntimeError, match="WAL"):
            _check_wal(db)

    def test_empty_wal_allowed(self, tmp_path):
        db = tmp_path / "pos.db"
        db.write_bytes(b"fake")
        wal = Path(str(db) + "-wal")
        wal.write_bytes(b"")
        _check_wal(db)  # must not raise

    def test_no_wal_file_allowed(self, tmp_path):
        db = tmp_path / "pos.db"
        db.write_bytes(b"fake")
        _check_wal(db)  # must not raise

    def test_dry_run_does_not_modify_db(self, tmp_path):
        db = tmp_path / "pos.db"
        self._fresh_db(db)
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO shifts (id, opened_by, opened_at, next_invoice_no, is_active, business_date) "
            "VALUES (1, 1, datetime('now'), 1, 1, date('now','localtime'))"
        )
        conn.commit()
        conn.close()

        would = dry_run(db)
        assert would.get("shifts", 0) >= 1

        conn2 = sqlite3.connect(str(db))
        count = conn2.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
        conn2.close()
        assert count >= 1, "dry_run must not delete rows"

    def test_reset_with_apply_wipes_data(self, tmp_path):
        db = tmp_path / "pos.db"
        self._fresh_db(db)
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO shifts (id, opened_by, opened_at, next_invoice_no, is_active, business_date) "
            "VALUES (1, 1, datetime('now'), 1, 1, date('now','localtime'))"
        )
        conn.commit()
        conn.close()

        result = reset(db)
        assert result.get("shifts", 0) >= 1

        conn2 = sqlite3.connect(str(db))
        count = conn2.execute("SELECT COUNT(*) FROM shifts").fetchone()[0]
        conn2.close()
        assert count == 0, "reset with --apply must delete data rows"

    def test_reset_keeps_admin_user(self, tmp_path):
        db = tmp_path / "pos.db"
        self._fresh_db(db)
        reset(db)
        conn = sqlite3.connect(str(db))
        admin_count = conn.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0]
        conn.close()
        assert admin_count >= 1

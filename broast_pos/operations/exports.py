"""CSV sales export to a file next to the database (M10)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

EXPORT_DIR_NAME = "exports"


def write_sales_csv(db_path: str | Path, csv_text: str, start_date: date, end_date: date) -> Path:
    """Write CSV text to ``exports/sales-<start>_<end>.csv`` next to the
    database file. Returns the written file's path."""
    folder = Path(db_path).parent / EXPORT_DIR_NAME
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"sales-{start_date.isoformat()}_{end_date.isoformat()}.csv"
    target.write_text(csv_text, encoding="utf-8-sig")
    return target

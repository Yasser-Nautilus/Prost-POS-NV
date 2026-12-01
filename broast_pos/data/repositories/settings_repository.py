"""App settings repository — admin-managed key/value settings (batch 7, item 4).

Holds the dine-in table count and (batch 17, item 4) whether the shop has
printers at all. Backend validation and the UI read both from here so they can
never disagree.
"""

from __future__ import annotations

from broast_pos.config.config import TABLE_COUNT
from broast_pos.data.database.connection import DatabaseConnection

TABLE_COUNT_KEY = "table_count"
PRINTERS_ENABLED_KEY = "printers_enabled"
MIN_TABLE_COUNT = 1
MAX_TABLE_COUNT = 99


class SettingsRepository:
    def __init__(self, db: DatabaseConnection | None = None) -> None:
        self._db = db or DatabaseConnection.get_instance()

    def get(self, key: str) -> str | None:
        row = self._db.fetch_one("SELECT value FROM app_settings WHERE key = ?", (key,))
        return None if row is None else row["value"]

    def set(self, key: str, value: str) -> None:
        with self._db.transaction():
            self._db.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                "updated_at = datetime('now', 'localtime')",
                (key, value),
            )

    def get_table_count(self) -> int:
        try:
            raw = self.get(TABLE_COUNT_KEY)
        except Exception:
            return TABLE_COUNT
        if not isinstance(raw, (str, int)) or isinstance(raw, bool):
            return TABLE_COUNT
        try:
            n = int(raw)
        except (TypeError, ValueError):
            return TABLE_COUNT
        return n if MIN_TABLE_COUNT <= n <= MAX_TABLE_COUNT else TABLE_COUNT

    def set_table_count(self, count: object) -> int:
        if isinstance(count, bool) or not isinstance(count, (int, str)):
            raise ValueError("عدد الطاولات غير صالح")
        try:
            n = int(count)
        except (TypeError, ValueError):
            raise ValueError("عدد الطاولات غير صالح") from None
        if not MIN_TABLE_COUNT <= n <= MAX_TABLE_COUNT:
            raise ValueError(f"عدد الطاولات يجب أن يكون بين {MIN_TABLE_COUNT} و {MAX_TABLE_COUNT}")
        self.set(TABLE_COUNT_KEY, str(n))
        return n

    # ------------------------------------------------------------------
    # Batch 17 item 4: does this shop have printers?
    # ------------------------------------------------------------------
    def get_printers_enabled(self) -> bool:
        """True unless an admin turned printing off (default: printers exist)."""
        try:
            raw = self.get(PRINTERS_ENABLED_KEY)
        except Exception:
            return True
        if raw is None:
            return True
        return str(raw).strip().lower() not in ("0", "false", "no", "off", "")

    def set_printers_enabled(self, enabled: object) -> bool:
        if isinstance(enabled, bool):
            value = enabled
        elif isinstance(enabled, (int, str)):
            value = str(enabled).strip().lower() not in ("0", "false", "no", "off", "")
        else:
            raise ValueError("قيمة إعداد الطابعات غير صالحة")
        self.set(PRINTERS_ENABLED_KEY, "1" if value else "0")
        return value

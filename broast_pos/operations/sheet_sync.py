"""Google Sheet day-close sync (batch 8, item 7).

When the manager closes the work day, write the day's figures into the
monthly Google Sheet, on the tab named ``day N`` (N = day of month the work
day STARTED). Unattended: a Google service account, no login screen.

Cells written (Faqous block); every other cell (formulas, G1 date, warehouse
block, fridge table) belongs to the owner and is never touched:
  A7:A17  driver names          E7:E17  driver end-of-day settlement amounts
  H7:H17  cashier expenses      E21     total of paid, non-cancelled orders, all shifts
  I33     total of orders paid online (fee included)

Safety: a sync failure NEVER blocks closing the day. ``sync_day`` returns a
result dict ({"status": "ok"|"skipped"|"error", "message": ...}) which the
close action shows to the manager and logs.

Setup (cashier machine, outside git): a folder ``secrets/`` next to the app,
or the folder in env ``PROST_SHEETS_DIR``, holding
  google-service-account.json   the service-account key (never commit it)
  sheets.json                   {"months": {"2026-11": "<spreadsheet id>",
                                            "2026-12": "<spreadsheet id>",
                                            "2027-01": "<spreadsheet id>"}}
The key path may also be given with ``GOOGLE_APPLICATION_CREDENTIALS``.

Routing: the target spreadsheet is picked by the YEAR-MONTH of the shift's
BUSINESS DATE (not the close time) from ``months``. There is no fallback
sheet: a month missing from ``months`` is an error (nothing is written, the
day can be re-synced from Settings once the id is added).
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

KEY_FILE = "google-service-account.json"
CONFIG_FILE = "sheets.json"
ROWS = 11  # rows 7..17
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
API = "https://sheets.googleapis.com/v4/spreadsheets"


def default_dir() -> Path:
    env = os.environ.get("PROST_SHEETS_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "secrets"


class SheetsClient:
    """Minimal Sheets REST client over google-auth (imported lazily)."""

    def __init__(self, key_path: Path):
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        creds = service_account.Credentials.from_service_account_file(
            str(key_path), scopes=SCOPES)
        self._http = AuthorizedSession(creds)

    def _check(self, r) -> dict:
        if r.status_code >= 400:
            try:
                msg = r.json()["error"]["message"]
            except Exception:  # noqa: BLE001
                msg = r.text[:200]
            raise RuntimeError(f"Google {r.status_code}: {msg}")
        return r.json()

    def sheet_titles(self, spreadsheet_id: str) -> list[str]:
        r = self._http.get(f"{API}/{spreadsheet_id}", params={"fields": "sheets.properties.title"}, timeout=20)
        return [s["properties"]["title"] for s in self._check(r).get("sheets", [])]

    def write(self, spreadsheet_id: str, data: list[dict]) -> None:
        r = self._http.post(
            f"{API}/{spreadsheet_id}/values:batchUpdate",
            json={"valueInputOption": "USER_ENTERED", "data": data}, timeout=20)
        self._check(r)


def build_payload(db, day_id: int) -> dict[str, Any]:
    """Collect what the sheet needs for one business day (shift)."""
    shift = db.fetch_one("SELECT id, opened_at, business_date FROM shifts WHERE id = ?", (day_id,))
    if shift is None:
        raise ValueError(f"business day {day_id} not found")
    started = (shift["business_date"] or shift["opened_at"] or "")[:10]
    start_dt = datetime.strptime(started, "%Y-%m-%d")

    # One business date can hold more than one shift row (the day is closed and
    # reopened, or a second counter opens its own shift). The sheet tab belongs
    # to the business DATE, so every figure below is summed over all shifts of
    # that date - not just the shift that triggered the close.
    same_date = db.fetch_all(
        "SELECT id FROM shifts "
        "WHERE COALESCE(NULLIF(business_date, ''), substr(opened_at, 1, 10)) = ? "
        "ORDER BY id", (started,))
    ids = [r["id"] for r in same_date] or [day_id]
    marks = ",".join("?" * len(ids))
    args = tuple(ids)

    drivers = db.fetch_all(
        "SELECT u.display_name AS name, SUM(c.paid_amount) AS amount "
        "FROM driver_business_day_closures c JOIN users u ON u.id = c.driver_id "
        f"WHERE c.day_id IN ({marks}) GROUP BY c.driver_id ORDER BY MIN(c.rowid)", args)
    # Delivery-fee payouts are the driver settlements above, not cashier expenses.
    expenses = db.fetch_all(
        "SELECT amount FROM cash_transactions "
        f"WHERE shift_id IN ({marks}) AND category != 'delivery_fees' ORDER BY id", args)
    sales = db.fetch_one(
        "SELECT COALESCE(SUM(total), 0) AS t FROM orders "
        f"WHERE shift_id IN ({marks}) AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0", args)
    online = db.fetch_one(
        "SELECT COALESCE(SUM(total), 0) AS t FROM orders "
        f"WHERE shift_id IN ({marks}) "
        "AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0 AND payment_method = 'online'", args)
    # Mixed payments: only the online part counts toward the online total.
    online_split = db.fetch_one(
        "SELECT COALESCE(SUM(p.amount), 0) AS t FROM order_payments p "
        "JOIN orders o ON o.id = p.order_id "
        f"WHERE o.shift_id IN ({marks}) "
        "AND o.status != 'cancelled' AND o.is_paid = 1 AND o.is_refunded = 0 AND p.method = 'online'", args)
    return {
        "tab": f"day {start_dt.day}",
        "shifts": ids,
        "month_key": start_dt.strftime("%Y-%m"),
        "drivers": [(r["name"], round(float(r["amount"]), 2)) for r in drivers],
        "expenses": [round(float(r["amount"]), 2) for r in expenses],
        "total_sales": round(float(sales["t"]), 2),
        "online_total": round(float(online["t"]) + float(online_split["t"]), 2),
    }


def _column(values: list, n: int = ROWS) -> list[list]:
    padded = list(values[:n]) + [""] * (n - len(values))
    return [[v] for v in padded]


def build_ranges(payload: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """Turn the payload into batchUpdate data. Returns (data, warnings)."""
    tab = payload["tab"]
    q = f"'{tab}'!"
    warnings: list[str] = []
    drivers = payload["drivers"]
    expenses = list(payload["expenses"])
    if len(drivers) > ROWS:
        warnings.append(f"عدد السائقين {len(drivers)} أكبر من {ROWS} خانة؛ الباقي لم يُكتب")
    if len(expenses) > ROWS:
        extra = round(sum(expenses[ROWS - 1:]), 2)
        expenses = expenses[:ROWS - 1] + [extra]
        warnings.append("المصروفات أكتر من 11 بند؛ آخر خانة فيها مجموع الباقي")
    data = [
        {"range": f"{q}A7:A17", "values": _column([d[0] for d in drivers])},
        {"range": f"{q}E7:E17", "values": _column([d[1] for d in drivers])},
        {"range": f"{q}H7:H17", "values": _column(expenses)},
        {"range": f"{q}E21", "values": [[payload["total_sales"]]]},
        {"range": f"{q}I33", "values": [[payload["online_total"]]]},
    ]
    return data, warnings


def resolve_sheet_id(cfg: dict, month_key: str) -> str | None:
    """Spreadsheet id for ``month_key`` (``YYYY-MM``), or None when not configured.

    Deliberately no default/fallback: writing a month into the wrong sheet is
    worse than not writing.
    """
    value = (cfg.get("months") or {}).get(month_key)
    return value.strip() if isinstance(value, str) and value.strip() else None


def _load_config(directory: Path) -> tuple[Path | None, dict]:
    key = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    key_path = Path(key) if key else directory / KEY_FILE
    cfg: dict = {}
    cfg_path = directory / CONFIG_FILE
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    return (key_path if key_path.is_file() else None), cfg


def sync_day(
    db,
    day_id: int,
    *,
    directory: Path | None = None,
    client_factory: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Write the closed day to the sheet. Never raises."""
    try:
        directory = directory or default_dir()
        key_path, cfg = _load_config(directory)
        if key_path is None:
            return {"status": "skipped", "message": "مزامنة الشيت غير مفعلة (ملف المفتاح غير موجود)"}
        payload = build_payload(db, day_id)
        sheet_id = resolve_sheet_id(cfg, payload["month_key"])
        if not sheet_id:
            logger.error("sheet sync: no sheet configured for month %s (day %s); nothing written",
                         payload["month_key"], day_id)
            return {"status": "error",
                    "message": f"مفيش شيت متسجل لشهر {payload['month_key']} في sheets.json؛ "
                               "ضيفه وأعد المزامنة من الإعدادات"}
        client = (client_factory or SheetsClient)(key_path)
        titles = client.sheet_titles(sheet_id)
        if payload["tab"] not in titles:
            return {"status": "error",
                    "message": f"التاب '{payload['tab']}' مش موجود في الشيت؛ اعمله وأعد المزامنة"}
        data, warnings = build_ranges(payload)
        client.write(sheet_id, data)
        msg = f"تم تحديث الشيت (تاب {payload['tab']})"
        if warnings:
            msg += " - " + "؛ ".join(warnings)
        logger.info("sheet sync ok: day=%s tab=%s", day_id, payload["tab"])
        return {"status": "ok", "message": msg, "tab": payload["tab"]}
    except Exception as exc:  # noqa: BLE001 - must never block closing the day
        logger.exception("sheet sync failed for day %s", day_id)
        return {"status": "error", "message": f"فشلت مزامنة الشيت: {exc}"}

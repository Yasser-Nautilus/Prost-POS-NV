"""Google Sheet day-close sync (batch 8, item 7).

When the manager closes the work day, write the day's figures into the
monthly Google Sheet, on the tab named ``day N`` (N = day of month the work
day STARTED). Unattended: a Google service account, no login screen.

Cells written (Faqous block); every other cell (formulas, G1 date, warehouse
block, fridge table) belongs to the owner and is never touched:
  A7:A17  driver names          E7:E17  driver end-of-day settlement amounts
  H7:H10  fixed cashier expenses, each in its own cell BY NAME (0 when none):
          H7 electricity, H8 restaurant breakfast, H9 warehouse breakfast, H10 transport
  F11:F17 H11:H17  every other expense: description in F, amount in H (same
          descriptions merged; past 7 items the last row is an "other" total)
  E21     total of paid, non-cancelled orders, all shifts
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
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

KEY_FILE = "google-service-account.json"
CONFIG_FILE = "sheets.json"
ROWS = 11  # driver rows 7..17
# Fixed expense rows of the day template (labels are already typed in column F).
FIXED_EXPENSE_ROWS = {
    "electricity": 7,
    "restaurant_breakfast": 8,
    "warehouse_breakfast": 9,
    "transport": 10,
}
FREE_FIRST_ROW, FREE_LAST_ROW = 11, 17
FREE_ROWS = FREE_LAST_ROW - FREE_FIRST_ROW + 1  # 7
OVERFLOW_LABEL = "أخرى"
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
        "SELECT amount, category, description FROM cash_transactions "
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
        "expenses": [
            {"category": r["category"], "description": (r["description"] or "").strip(),
             "amount": round(float(r["amount"]), 2)}
            for r in expenses
        ],
        "total_sales": round(float(sales["t"]), 2),
        "online_total": round(float(online["t"]) + float(online_split["t"]), 2),
    }


def _column(values: list, n: int = ROWS) -> list[list]:
    padded = list(values[:n]) + [""] * (n - len(values))
    return [[v] for v in padded]


def _text(value: str) -> str:
    """Sheet text cell: a leading = + - @ would be read as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def split_expenses(expenses: list[dict]) -> tuple[dict[str, float], list[tuple[str, float]], list[str]]:
    """Split expenses into (fixed totals by category, free rows, warnings).

    Fixed categories add up into their own cell. Everything else becomes a free
    row: the same description (trimmed, case-insensitive) is merged into one row
    with the summed amount, keeping the order of first appearance. When there are
    more free rows than the template has, the last row becomes an "other" total
    of the rest so no money is dropped.
    """
    fixed = {cat: 0.0 for cat in FIXED_EXPENSE_ROWS}
    merged: dict[str, list] = {}
    for e in expenses:
        amount = float(e["amount"])
        if e["category"] in fixed:
            fixed[e["category"]] = round(fixed[e["category"]] + amount, 2)
            continue
        label = (e.get("description") or "").strip() or "مصروف"
        key = " ".join(label.split()).casefold()
        if key in merged:
            merged[key][1] = round(merged[key][1] + amount, 2)
        else:
            merged[key] = [" ".join(label.split()), round(amount, 2)]
    free = [(label, amount) for label, amount in merged.values()]
    warnings: list[str] = []
    if len(free) > FREE_ROWS:
        rest = round(sum(a for _, a in free[FREE_ROWS - 1:]), 2)
        free = free[:FREE_ROWS - 1] + [(OVERFLOW_LABEL, rest)]
        warnings.append(f"المصروفات الحرة أكتر من {FREE_ROWS} بنود؛ آخر صف '{OVERFLOW_LABEL}' فيه مجموع الباقي")
    return fixed, free, warnings


def build_ranges(payload: dict[str, Any]) -> tuple[list[dict], list[str]]:
    """Turn the payload into batchUpdate data. Returns (data, warnings)."""
    tab = payload["tab"]
    q = f"'{tab}'!"
    warnings: list[str] = []
    drivers = payload["drivers"]
    fixed, free, exp_warnings = split_expenses(list(payload["expenses"]))
    warnings.extend(exp_warnings)
    if len(drivers) > ROWS:
        warnings.append(f"عدد السائقين {len(drivers)} أكبر من {ROWS} خانة؛ الباقي لم يُكتب")
    data = [
        {"range": f"{q}A7:A17", "values": _column([d[0] for d in drivers])},
        {"range": f"{q}E7:E17", "values": _column([d[1] for d in drivers])},
        # fixed items by name: H7..H10 always written, 0 when nothing was spent
        {"range": f"{q}H7:H10",
         "values": [[fixed[c]] for c, _ in sorted(FIXED_EXPENSE_ROWS.items(), key=lambda kv: kv[1])]},
        # everything else: description (F) and amount (H) in the free rows; unused rows cleared
        {"range": f"{q}F{FREE_FIRST_ROW}:F{FREE_LAST_ROW}",
         "values": _column([_text(label) for label, _ in free], FREE_ROWS)},
        {"range": f"{q}H{FREE_FIRST_ROW}:H{FREE_LAST_ROW}",
         "values": _column([amount for _, amount in free], FREE_ROWS)},
        {"range": f"{q}E21", "values": [[payload["total_sales"]]]},
        {"range": f"{q}I33", "values": [[payload["online_total"]]]},
    ]
    return data, warnings


_MONTH_KEY = re.compile(r"^(20\d{2})-(0[1-9]|1[0-2])$")
_SHEET_ID = re.compile(r"^[A-Za-z0-9_-]{20,}$")
COVERED_THROUGH = "2028-12"
MAX_CONFIG_BYTES = 64 * 1024


def normalize_months(raw: Any) -> dict[str, str]:
    """Month -> spreadsheet id from an uploaded sheets.json, whatever its shape.

    Accepted: {"months": {"2027-01": "<id>"}} (the file the app already reads),
    the same map without the "months" wrapper, and {"2028": {"1": "<id>", "02": "<id>"}}
    (one block per year, month number as key). Nothing is guessed: a bad month key
    or something that is not a plausible spreadsheet id raises ValueError.
    """
    if not isinstance(raw, dict):
        raise ValueError("الملف لازم يكون JSON على شكل قاموس")
    src = raw.get("months", raw) if isinstance(raw.get("months", None), dict) else raw
    out: dict[str, str] = {}
    for key, value in src.items():
        key = str(key).strip()
        if re.fullmatch(r"20\d{2}", key) and isinstance(value, dict):
            pairs = [(f"{key}-{int(m):02d}", v) for m, v in value.items() if str(m).strip().isdigit()]
            if len(pairs) != len(value):
                raise ValueError(f"شهر غير صالح داخل سنة {key}")
        else:
            pairs = [(key, value)]
        for month_key, sheet_id in pairs:
            if not _MONTH_KEY.match(month_key):
                raise ValueError(f"مفتاح الشهر غير صالح: {month_key} (المطلوب شكل 2028-01)")
            if not isinstance(sheet_id, str) or not _SHEET_ID.match(sheet_id.strip()):
                raise ValueError(f"رقم الشيت غير صالح للشهر {month_key}")
            out[month_key] = sheet_id.strip()
    if not out:
        raise ValueError("الملف مفيهوش أي شهر")
    return out


def months_status(months: dict[str, str], today: datetime | None = None) -> dict[str, Any]:
    """Configured months and the months still missing from this month through 2028-12."""
    now = today or datetime.now()
    y, m = now.year, now.month
    missing: list[str] = []
    end_y, end_m = int(COVERED_THROUGH[:4]), int(COVERED_THROUGH[5:])
    while (y, m) <= (end_y, end_m):
        key = f"{y}-{m:02d}"
        if key not in months:
            missing.append(key)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return {"configured": sorted(months), "missing": missing, "through": COVERED_THROUGH}


def save_sheets_config(text: str, directory: Path | None = None) -> dict[str, Any]:
    """Validate an uploaded sheets.json and merge it into the one on disk.

    New months are added and the ids of months it names are replaced; months it
    does not mention are kept. The previous file is kept as sheets.json.bak.
    """
    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ValueError("الملف كبير أوي")
    try:
        incoming = normalize_months(json.loads(text))
    except json.JSONDecodeError as exc:
        raise ValueError(f"الملف مش JSON صالح: {exc.msg}") from exc
    directory = directory or default_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / CONFIG_FILE
    current: dict = {}
    if path.is_file():
        current = json.loads(path.read_text(encoding="utf-8"))
        shutil.copyfile(path, directory / (CONFIG_FILE + ".bak"))
    merged = dict((current.get("months") or {}))
    added = sorted(k for k in incoming if k not in merged)
    changed = sorted(k for k in incoming if k in merged and merged[k] != incoming[k])
    merged.update(incoming)
    current["months"] = dict(sorted(merged.items()))
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return {"added": added, "changed": changed, **months_status(current["months"])}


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

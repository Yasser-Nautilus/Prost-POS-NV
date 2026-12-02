"""Owner-only Telegram bot (batch 9, item 9).

Shows the owner, on request and through buttons only: who the current cashier
is, sales so far, expenses, and whether the work day is closed. It never
changes anything: the bot reads the database through its own read-only
connection and has no write path into the POS.

Credentials are NOT in code or git. The bot token and the allowed Telegram
IDs are admin-only fields on the Settings page (table ``app_settings``, keys
``telegram_bot_token`` and ``telegram_allowed_ids``). They are re-read on every
polling cycle, so changing them takes effect without a restart. With no token
or no allowed IDs the bot stays idle. Messages from any other Telegram ID are
ignored (not answered) and only counted in the log.

Batch 11 adds: drivers, top items, pending orders, past days with a comparison
to the day before, an automatic summary when the work day is closed, and
instant alerts (cancelled order, a discount or an expense above a threshold
the admin sets on the Settings page, keys ``telegram_alert_discount`` and
``telegram_alert_expense``; 0 or empty turns that alert off). Alert state is
kept in memory: on start the bot only remembers what already exists, so a
restart never replays old alerts (and an event that happens while the app is
closed is not alerted).

Batch 14 (offline, "like WhatsApp"): alerts go through an outbox. A message that
cannot be sent (no internet) is stored and retried every cycle until it is
delivered or 24 hours pass; one that arrives late is marked "متأخر". The bot's
own bookkeeping lives in two tables it creates itself (``bot_outbox``,
``bot_state`` plus ``bot_seen``); it still never writes to any POS table. Which
events were already alerted is saved, so events that happened while the app was
closed are sent (marked late) at the next start, and the Telegram update offset
is saved so a request is answered once. Old button presses no longer block the
bot.

Network: long polling (``getUpdates``) from the shop PC, so no inbound port.
Needs internet; when it is down the loop backs off and retries. Standard
library only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

logger = logging.getLogger(__name__)

TOKEN_KEY = "telegram_bot_token"
IDS_KEY = "telegram_allowed_ids"
DISCOUNT_KEY = "telegram_alert_discount"
EXPENSE_KEY = "telegram_alert_expense"

BTN_CASHIER = "cashier"
BTN_SALES = "sales"
BTN_EXPENSES = "expenses"
BTN_SHIFT = "shift"
BTN_DRIVERS = "drivers"
BTN_TOP = "top"
BTN_PENDING = "pending"
BTN_DAYS = "days"
BTN_COMPARE = "compare"
DAY_PREFIX = "d:"
BTN_MENU = "menu"
# Alerts and the close summary stay separate messages, so their one button must
# open a NEW menu message instead of editing (and losing) the alert.
ALERT_MARKUP = {"inline_keyboard": [[{"text": "📋 القائمة", "callback_data": BTN_MENU}]]}
MENU = {
    "inline_keyboard": [
        [{"text": "👤 الكاشير الحالي", "callback_data": BTN_CASHIER},
         {"text": "💰 المبيعات لحد دلوقتي", "callback_data": BTN_SALES}],
        [{"text": "🧾 المصروفات", "callback_data": BTN_EXPENSES},
         {"text": "🔒 حالة الوردية", "callback_data": BTN_SHIFT}],
        [{"text": "🛵 السواقين", "callback_data": BTN_DRIVERS},
         {"text": "🏆 الأكتر مبيعا", "callback_data": BTN_TOP}],
        [{"text": "⏳ أوردرات معلقة", "callback_data": BTN_PENDING},
         {"text": "📊 مقارنة بأمس", "callback_data": BTN_COMPARE}],
        [{"text": "📅 أيام فاتت", "callback_data": BTN_DAYS}],
    ]
}
TYPE_AR = {"dine_in": "صالة", "takeaway": "تيك أواي", "delivery": "دليفري", "pickup": "استلام"}
METHOD_AR = {"cash": "نقدي", "visa": "فيزا", "online": "أونلاين"}


def parse_allowed_ids(raw: str | None) -> set[int]:
    """'123, 456\n789' -> {123, 456, 789}. Anything that is not digits is dropped."""
    out: set[int] = set()
    for part in (raw or "").replace(",", " ").replace(";", " ").split():
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


def validate_allowed_ids(raw: str) -> list[int]:
    """Strict version for the Settings page: reject anything that is not an ID."""
    ids: list[int] = []
    for part in (raw or "").replace(",", " ").replace(";", " ").split():
        if not part.isdigit() or int(part) <= 0:
            raise ValueError(f"رقم تيليجرام غير صالح: {part}")
        ids.append(int(part))
    return ids


def parse_threshold(raw: Any) -> float:
    """Alert threshold in EGP. Empty, 0, negative or not a number -> 0 (alert off)."""
    try:
        v = float(str(raw).strip().replace(",", ".")) if raw not in (None, "") else 0.0
    except ValueError:
        return 0.0
    return v if v > 0 else 0.0


def validate_threshold(raw: Any) -> float:
    """Strict version for the Settings page."""
    if raw in (None, "") or str(raw).strip() == "":
        return 0.0
    try:
        v = float(str(raw).strip().replace(",", "."))
    except ValueError:
        raise ValueError(f"قيمة التنبيه غير صالحة: {raw}") from None
    if v < 0 or v > 10_000_000:
        raise ValueError(f"قيمة التنبيه غير صالحة: {raw}")
    return v


def _egp(v: Any) -> str:
    """Whole pounds with thousands separators, e.g. 12,450 ج.م (batch 14)."""
    x = float(v or 0)
    n = int(abs(x) + 0.5)
    return f"{'-' if x < 0 and n else ''}{n:,} ج.م"


def _dt(raw: Any, with_time: bool = True) -> str:
    """'2026-11-29 09:00:00' -> '29/11/2026 09:00' (date only when with_time is False)."""
    s = str(raw or "").strip()
    if len(s) < 10 or s[4] != "-" or s[7] != "-":
        return s or "—"
    out = f"{s[8:10]}/{s[5:7]}/{s[0:4]}"
    if with_time and len(s) >= 16 and s[10] in " T":
        out += f" {s[11:16]}"
    return out


class OwnerReports:
    """Read-only questions the owner can ask. Each returns Arabic text."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        conn.row_factory = sqlite3.Row
        self._c = conn

    def _one(self, sql: str, args: tuple = ()):
        return self._c.execute(sql, args).fetchone()

    def _all(self, sql: str, args: tuple = ()):
        return self._c.execute(sql, args).fetchall()

    def _day(self):
        """Active work day, else the latest one (so numbers stay readable after close)."""
        row = self._one("SELECT * FROM shifts WHERE is_active = 1 ORDER BY id DESC LIMIT 1")
        if row is not None:
            return row, True
        return self._one("SELECT * FROM shifts ORDER BY id DESC LIMIT 1"), False

    def shift_status(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش يوم عمل متسجل لسه."
        if active:
            return f"🟢 الوردية مفتوحة\nفتحت: {_dt(day['opened_at'])}"
        return f"🔴 الوردية مقفولة\nآخر يوم: فتح {_dt(day['opened_at'])}\nقفل: {_dt(day['closed_at'])}"

    def current_cashier(self) -> str:
        day, active = self._day()
        if day is None or not active:
            return "اليوم مقفول، مفيش كاشير شغال دلوقتي."
        rows = self._all(
            "SELECT u.display_name AS name, s.station, s.opened_at FROM cashier_sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.day_id = ? AND s.is_open = 1 ORDER BY s.id",
            (day["id"],))
        if not rows:
            return "اليوم مفتوح بس مفيش كاشير فاتح جلسة دلوقتي."
        lines = ["👤 الكاشير الحالي:"]
        for r in rows:
            lines.append(f"• {r['name']} ({r['station']}) من {_dt(r['opened_at'])}")
        return "\n".join(lines)

    def sales(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش مبيعات لسه."
        head = "💰 المبيعات لحد دلوقتي" if active else "💰 مبيعات آخر يوم (مقفول)"
        paid = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0", (day["id"],))
        unpaid = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 0", (day["id"],))
        by_method = self._all(
            "SELECT payment_method AS m, COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0 "
            "GROUP BY payment_method ORDER BY t DESC", (day["id"],))
        drawer_pt = self._one(
            "SELECT COALESCE(SUM(amount_pt),0) AS pt FROM cash_ledger WHERE day_id = ?",
            (day["id"],))
        lines = [head, f"إجمالي المدفوع: {_egp(paid['t'])} ({paid['n']} أوردر)",
                 f"المتوقع في الدرج: {_egp(drawer_pt['pt'] / 100)}"]
        online = self._online(day["id"])
        shown_online = False
        for r in by_method:
            amount = r["t"]
            if r["m"] == "online":
                amount, shown_online = online, True
            lines.append(f"  - {METHOD_AR.get(r['m'], r['m'] or 'غير محدد')}: {_egp(amount)} ({r['n']})")
        if online and not shown_online:
            lines.append(f"  - أونلاين (جزء من دفع مقسم): {_egp(online)}")
        if unpaid["n"]:
            lines.append(f"لسه ماتدفعش: {_egp(unpaid['t'])} ({unpaid['n']} أوردر)")
        refunded = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND is_refunded = 1", (day["id"],))
        if refunded["n"]:
            lines.append(f"مرتجعات (مش محسوبة في المبيعات): {_egp(refunded['t'])} ({refunded['n']} أوردر)")
        return "\n".join(lines)

    def expenses(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش مصروفات."
        rows = self._all(
            "SELECT amount, description, category FROM cash_transactions "
            "WHERE shift_id = ? AND category != 'delivery_fees' ORDER BY id", (day["id"],))
        settlements = self._settlements(day["id"])
        head = "🧾 مصروفات اليوم" if active else "🧾 مصروفات آخر يوم (مقفول)"
        if not rows and not settlements:
            return head + "\nمفيش مصروفات متسجلة."
        total = sum(r["amount"] for r in rows) + sum(r["t"] for r in settlements)
        lines = [head, f"الإجمالي: {_egp(total)} ({len(rows) + len(settlements)} بند)"]
        for r in rows[-15:]:
            lines.append(f"  - {r['description']}: {_egp(r['amount'])}")
        if len(rows) > 15:
            lines.append(f"  (آخر 15 بند من {len(rows)})")
        # Driver settlements are expense lines too, one per driver ("تسوية محسن 75").
        for r in settlements:
            lines.append(f"  - تسوية {r['name']}: {_egp(r['t'])}")
        return "\n".join(lines)

    def _settlements(self, day_id: int) -> list:
        """Driver delivery-fee settlements of a day, one row per driver
        (the expense row holds the driver's name as its description)."""
        return self._all(
            "SELECT description AS name, SUM(amount) AS t FROM cash_transactions "
            "WHERE shift_id = ? AND category = 'delivery_fees' "
            "GROUP BY description ORDER BY MIN(id)", (day_id,))

    # -- batch 11 ------------------------------------------------------
    @staticmethod
    def _label(day) -> str:
        raw = day["business_date"] or (day["opened_at"] or "")[:10]
        return _dt(raw, False) if raw else f"#{day['id']}"

    def _shift_tag(self, day) -> str:
        """"وردية #12 · اسم الكاشير": the shift's global number (shifts.id) and
        the cashier who opened it."""
        row = self._one(
            "SELECT u.display_name AS name FROM shifts s LEFT JOIN users u ON u.id = s.opened_by "
            "WHERE s.id = ?", (day["id"],))
        owner = f" · {row['name']}" if row and row["name"] else ""
        return f"وردية #{day['id']}{owner}"

    def _online(self, day_id: int) -> float:
        """Online total, same definition as the sheet: online-paid orders plus the
        online part of mixed payments (batch 14)."""
        whole = self._one(
            "SELECT COALESCE(SUM(total),0) AS t FROM orders WHERE shift_id = ? "
            "AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0 AND payment_method = 'online'", (day_id,))
        split = self._one(
            "SELECT COALESCE(SUM(p.amount),0) AS t FROM order_payments p "
            "JOIN orders o ON o.id = p.order_id WHERE o.shift_id = ? "
            "AND o.status != 'cancelled' AND o.is_paid = 1 AND o.is_refunded = 0 AND p.method = 'online'", (day_id,))
        return float(whole["t"]) + float(split["t"])

    def _totals(self, day_id: int) -> dict:
        paid = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0", (day_id,))
        online = {"t": self._online(day_id)}
        cash = self._one(
            "SELECT COALESCE(SUM(total),0) AS t FROM orders WHERE shift_id = ? "
            "AND status != 'cancelled' AND is_paid = 1 AND is_refunded = 0 AND payment_method = 'cash'", (day_id,))
        # Cashier expenses plus the per-driver settlements (both are expenses).
        exp = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(amount),0) AS t FROM cash_transactions "
            "WHERE shift_id = ? AND category != 'delivery_fees'", (day_id,))
        settled = self._settlements(day_id)
        exp = {"n": exp["n"] + len(settled), "t": float(exp["t"]) + sum(r["t"] for r in settled)}
        canc = self._one("SELECT COUNT(*) AS n FROM orders WHERE shift_id = ? AND status = 'cancelled'", (day_id,))
        return {"paid_n": paid["n"], "paid": paid["t"], "online": online["t"], "cash": cash["t"],
                "exp_n": exp["n"], "exp": exp["t"], "cancelled": canc["n"]}

    def _day_by_id(self, day_id: int):
        return self._one("SELECT * FROM shifts WHERE id = ?", (day_id,))

    def _prev_day(self, day):
        return self._one("SELECT * FROM shifts WHERE id < ? ORDER BY id DESC LIMIT 1", (day["id"],))

    def _delta(self, now: float, before: float) -> str:
        diff = now - before
        sign = "+" if diff >= 0 else "-"
        pct = f" ({sign}{abs(diff) / before * 100:.0f}%)" if before else ""
        return f"{sign}{_egp(abs(diff))}{pct}"

    def _day_block(self, day, head: str) -> str:
        t = self._totals(day["id"])
        return "\n".join([
            head,
            f"المبيعات المدفوعة: {_egp(t['paid'])} ({t['paid_n']} أوردر)",
            f"  - نقدي: {_egp(t['cash'])}",
            f"  - أونلاين: {_egp(t['online'])}",
            f"المصروفات: {_egp(t['exp'])} ({t['exp_n']} بند)",
            f"أوردرات ملغية: {t['cancelled']}",
        ])

    def day_report(self, day_id: int) -> str:
        day = self._day_by_id(day_id)
        if day is None:
            return "اليوم ده مش موجود."
        text = self._day_block(day, f"📅 يوم {self._label(day)} ({self._shift_tag(day)})")
        prev = self._prev_day(day)
        if prev is not None:
            a, b = self._totals(day["id"]), self._totals(prev["id"])
            text += f"\nمقارنة بـ {self._label(prev)}: {self._delta(a['paid'], b['paid'])}"
        return text

    def compare(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش أيام متسجلة."
        prev = self._prev_day(day)
        if prev is None:
            return "مفيش يوم قبله للمقارنة."
        a, b = self._totals(day["id"]), self._totals(prev["id"])
        return "\n".join([
            f"📊 {self._label(day)}{' (لحد دلوقتي)' if active else ''} مقابل {self._label(prev)}",
            f"المبيعات: {_egp(a['paid'])} مقابل {_egp(b['paid'])}",
            f"الفرق: {self._delta(a['paid'], b['paid'])}",
            f"الأوردرات: {a['paid_n']} مقابل {b['paid_n']}",
            f"المصروفات: {_egp(a['exp'])} مقابل {_egp(b['exp'])}",
        ])

    def days_markup(self) -> dict:
        rows = self._all("SELECT * FROM shifts ORDER BY id DESC LIMIT 7")
        btns = [{"text": f"{self._label(r)} #{r['id']}", "callback_data": f"{DAY_PREFIX}{r['id']}"} for r in rows]
        kb = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        return {"inline_keyboard": kb}

    def days(self) -> str:
        return "📅 اختار اليوم:" if self._one("SELECT 1 FROM shifts LIMIT 1") else "مفيش أيام متسجلة."

    def drivers(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش يوم عمل متسجل."
        out = self._all(
            "SELECT driver_name, id, dispatched_at FROM delivery_trips "
            "WHERE dispatched_at IS NOT NULL AND returned_at IS NULL ORDER BY dispatched_at")
        counts = self._all(
            "SELECT driver_name, COUNT(*) AS n, SUM(CASE WHEN returned_at IS NOT NULL AND is_settled = 0 "
            "THEN 1 ELSE 0 END) AS unsettled FROM delivery_trips "
            "WHERE created_at >= ? GROUP BY driver_id, driver_name ORDER BY driver_name", (day["opened_at"],))
        lines = ["🛵 السواقين" + ("" if active else " (آخر يوم، مقفول)")]
        lines.append("برا دلوقتي: " + ("، ".join(f"{r['driver_name']} (رحلة #{r['id']})" for r in out) if out else "محدش"))
        if counts:
            lines.append("رحلات اليوم:")
            for r in counts:
                extra = f"، لسه ما اتسواش {r['unsettled']}" if r["unsettled"] else ""
                lines.append(f"  - {r['driver_name']}: {r['n']} رحلة{extra}")
        else:
            lines.append("مفيش رحلات اليوم.")
        return "\n".join(lines)

    def top_items(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش مبيعات لسه."
        rows = self._all(
            "SELECT i.product_name AS name, SUM(i.quantity) AS q, SUM(i.total_price) AS t "
            "FROM order_items i JOIN orders o ON o.id = i.order_id "
            "WHERE o.shift_id = ? AND o.status != 'cancelled' AND o.is_refunded = 0 "
            "GROUP BY i.product_name ORDER BY q DESC, t DESC LIMIT 10", (day["id"],))
        head = "🏆 الأكتر مبيعا النهاردة" if active else "🏆 الأكتر مبيعا آخر يوم (مقفول)"
        if not rows:
            return head + "\nمفيش أصناف مباعة."
        return "\n".join([head] + [f"{n}. {r['name']}: {r['q']} ({_egp(r['t'])})" for n, r in enumerate(rows, 1)])

    def pending(self) -> str:
        day, active = self._day()
        if day is None or not active:
            return "اليوم مقفول، مفيش أوردرات معلقة."
        rows = self._all(
            "SELECT order_type, COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status NOT IN ('delivered','completed','cancelled') "
            "GROUP BY order_type ORDER BY n DESC", (day["id"],))
        if not rows:
            return "⏳ مفيش أوردرات معلقة."
        total = sum(r["n"] for r in rows)
        return "\n".join([f"⏳ أوردرات معلقة: {total}"] + [
            f"  - {TYPE_AR.get(r['order_type'], r['order_type'])}: {r['n']} ({_egp(r['t'])})" for r in rows])

    def close_summary(self, day_id: int) -> str:
        day = self._day_by_id(day_id)
        text = self._day_block(day, f"🔒 الوردية اتقفلت ({self._label(day)} · {self._shift_tag(day)})")
        prev = self._prev_day(day)
        if prev is not None:
            text += f"\nمقارنة بـ {self._label(prev)}: {self._delta(self._totals(day['id'])['paid'], self._totals(prev['id'])['paid'])}"
        return text

    def respond(self, key: str) -> tuple[str, dict]:
        """(text, keyboard) for a pressed button."""
        if key == BTN_DAYS:
            return self.days(), self.days_markup()
        if key.startswith(DAY_PREFIX) and key[len(DAY_PREFIX):].isdigit():
            return self.day_report(int(key[len(DAY_PREFIX):])), MENU
        return self.answer(key) or "اختيار غير معروف", MENU

    def answer(self, key: str) -> str | None:
        return {
            BTN_CASHIER: self.current_cashier,
            BTN_SALES: self.sales,
            BTN_EXPENSES: self.expenses,
            BTN_SHIFT: self.shift_status,
            BTN_DRIVERS: self.drivers,
            BTN_TOP: self.top_items,
            BTN_PENDING: self.pending,
            BTN_COMPARE: self.compare,
        }.get(key, lambda: None)()


class TelegramApi:
    def __init__(self, token: str) -> None:
        self._base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, params: dict | None = None, timeout: int = 40) -> Any:
        data = json.dumps(params or {}).encode("utf-8")
        req = urllib.request.Request(
            self._base + method, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not body.get("ok"):
            raise RuntimeError(f"telegram {method} failed: {body.get('description')}")
        return body.get("result")


OUTBOX_TTL = 24 * 3600   # an alert older than this is dropped, not sent
LATE_AFTER = 300         # sent later than this after it was queued -> marked late


def _is_network_error(exc: BaseException) -> bool:
    """No internet / timeout. An HTTP answer (e.g. 400 'query is too old') is NOT one."""
    return isinstance(exc, (urllib.error.URLError, OSError, TimeoutError)) and not isinstance(
        exc, urllib.error.HTTPError)


class OwnerBot:
    def __init__(
        self,
        db_path: str,
        api_factory: Callable[[str], Any] = TelegramApi,
        poll_seconds: int = 8,
        idle_seconds: float = 15.0,
    ) -> None:
        self._db_path = str(db_path)
        self._api_factory = api_factory
        self._poll = poll_seconds
        self._idle = idle_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset = 0
        self._api: Any = None
        self._api_token: str | None = None
        self.denied = 0
        # Alert state (memory only, see module docstring). None = not seeded yet.
        self._seen: dict[str, set[int]] | None = None
        self._menu_msg: dict[int, int] = {}  # chat id -> the bot's current menu message
        self._thresholds: tuple[float, float] | None = None
        self._tables_ready = False
        self._catchup = False  # True during the first alert pass after a start

    # -- batch 14: the bot's own tables (never a POS table) ---------------
    def _wconn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        if not self._tables_ready:
            conn.executescript(
                "CREATE TABLE IF NOT EXISTS bot_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "CREATE TABLE IF NOT EXISTS bot_seen (kind TEXT NOT NULL, ident INTEGER NOT NULL, "
                "PRIMARY KEY (kind, ident));"
                "CREATE TABLE IF NOT EXISTS bot_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "chat_id INTEGER NOT NULL, text TEXT NOT NULL, markup TEXT, created_at REAL NOT NULL, "
                "late INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0, sent_at REAL);")
            conn.commit()
            self._tables_ready = True
        return conn

    @staticmethod
    def _state_get(w: sqlite3.Connection, key: str) -> str | None:
        r = w.execute("SELECT value FROM bot_state WHERE key = ?", (key,)).fetchone()
        return r["value"] if r else None

    @staticmethod
    def _state_set(w: sqlite3.Connection, key: str, value: str) -> None:
        w.execute("INSERT INTO bot_state(key, value) VALUES(?, ?) "
                  "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    @staticmethod
    def _fingerprint(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()[:12]

    def _load_offset(self, token: str) -> int:
        w = self._wconn()
        try:
            if self._state_get(w, "offset_token") != self._fingerprint(token):
                return 0  # a different bot: its update ids are unrelated
            return int(self._state_get(w, "offset") or 0)
        finally:
            w.close()

    def _save_offset(self, token: str, offset: int) -> None:
        w = self._wconn()
        try:
            self._state_set(w, "offset_token", self._fingerprint(token))
            self._state_set(w, "offset", str(offset))
            w.commit()
        finally:
            w.close()

    def enqueue(self, w: sqlite3.Connection, chat_id: int, text: str, markup: dict | None, late: bool = False) -> None:
        w.execute("INSERT INTO bot_outbox(chat_id, text, markup, created_at, late) VALUES(?,?,?,?,?)",
                  (chat_id, text, json.dumps(markup) if markup else None, time.time(), 1 if late else 0))

    def flush_outbox(self, allowed: set[int]) -> int:
        """Send queued messages in order. A failure keeps the message for the next
        cycle (per chat, so one blocked chat does not hold back the others).
        Messages older than 24 h are dropped. Returns how many were sent."""
        w = self._wconn()
        sent = 0
        try:
            now = time.time()
            w.execute("DELETE FROM bot_outbox WHERE sent_at IS NOT NULL AND sent_at < ?", (now - 2 * 86400,))
            dropped = w.execute(
                "DELETE FROM bot_outbox WHERE sent_at IS NULL AND created_at < ?", (now - OUTBOX_TTL,)).rowcount
            if dropped:
                logger.warning("owner bot: %d queued message(s) expired after 24h", dropped)
            w.commit()
            failed: set[int] = set()
            rows = w.execute("SELECT * FROM bot_outbox WHERE sent_at IS NULL ORDER BY id").fetchall()
            for r in rows:
                chat = r["chat_id"]
                if chat not in allowed or chat in failed:
                    continue
                text = r["text"]
                if r["late"]:
                    text = "⏰ متأخر (حصل والبرنامج كان مقفول)\n" + text
                elif now - r["created_at"] > LATE_AFTER:
                    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"]))
                    text = f"⏰ متأخر (اتسجل {_dt(when)})\n" + text
                params: dict = {"chat_id": chat, "text": text}
                if r["markup"]:
                    params["reply_markup"] = json.loads(r["markup"])
                try:
                    self._api.call("sendMessage", params)
                except Exception as exc:  # noqa: BLE001 - no internet, or owner never pressed /start
                    failed.add(chat)
                    w.execute("UPDATE bot_outbox SET attempts = attempts + 1 WHERE id = ?", (r["id"],))
                    w.commit()
                    logger.warning("owner bot: message kept for retry: %s", type(exc).__name__)
                    continue
                w.execute("UPDATE bot_outbox SET sent_at = ? WHERE id = ?", (time.time(), r["id"]))
                w.commit()
                sent += 1
        finally:
            w.close()
        return sent

    # -- lifecycle -----------------------------------------------------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="owner-bot", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self._db_path}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def _settings(self) -> tuple[str, set[int]]:
        conn = self._connect()
        try:
            def get(k):
                r = conn.execute("SELECT value FROM app_settings WHERE key = ?", (k,)).fetchone()
                return r["value"] if r else None
            return (get(TOKEN_KEY) or "").strip(), parse_allowed_ids(get(IDS_KEY))
        finally:
            conn.close()

    def _run(self) -> None:
        backoff = self._idle
        while not self._stop.is_set():
            try:
                if not self.poll_once():
                    self._stop.wait(self._idle)
                backoff = self._idle
            except Exception as exc:  # noqa: BLE001 - the bot must never take the POS down
                logger.warning("owner bot: %s", type(exc).__name__)  # no token/URL in logs
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 300)

    # -- one polling cycle (also used by tests) ------------------------
    def poll_once(self) -> bool:
        """Returns False when idle (no token or no allowed IDs)."""
        token, allowed = self._settings()
        if not token or not allowed:
            return False
        if token != self._api_token:
            self._api, self._api_token = self._api_factory(token), token
            self._offset = self._load_offset(token)  # batch 14: survives a restart
        poll_error: Exception | None = None
        try:
            updates = self._api.call(
                "getUpdates", {"offset": self._offset, "timeout": self._poll,
                               "allowed_updates": ["message", "callback_query"]},
                timeout=self._poll + 15) or []
        except Exception as exc:  # noqa: BLE001 - offline: still queue alerts below, then back off
            if not _is_network_error(exc):
                raise
            updates, poll_error = [], exc
        # Several presses of the same button waiting in a row: answer only the last one.
        last_press: dict[tuple, int] = {}
        for upd in updates:
            cb = upd.get("callback_query")
            if cb:
                last_press[((cb.get("message") or {}).get("message_id"), cb.get("data"))] = upd["update_id"]
        for upd in updates:
            cb = upd.get("callback_query")
            stale = bool(cb) and last_press[((cb.get("message") or {}).get("message_id"), cb.get("data"))] != upd["update_id"]
            try:
                if stale:
                    self._answer_callback(cb)
                else:
                    self.handle(upd, allowed)
            except Exception as exc:  # noqa: BLE001
                if _is_network_error(exc):
                    # Could not answer (internet dropped): keep this update for the next cycle.
                    logger.warning("owner bot: update kept for retry: %s", type(exc).__name__)
                    break
                logger.warning("owner bot: update skipped: %s", type(exc).__name__)  # must not block the rest
            self._offset = max(self._offset, upd["update_id"] + 1)
            self._save_offset(token, self._offset)
        try:
            self.check_alerts(allowed)
        except Exception as exc:  # noqa: BLE001 - an alert problem must not stop the menu
            logger.warning("owner bot alerts: %s", type(exc).__name__)
        if poll_error is not None:
            raise poll_error  # alerts are queued in the outbox; the loop backs off and retries
        try:
            self.flush_outbox(allowed)
        except Exception as exc:  # noqa: BLE001
            logger.warning("owner bot outbox: %s", type(exc).__name__)
        return True

    def _answer_callback(self, cb: dict) -> None:
        """Stop the button's spinner. An old press (Telegram refuses after about a
        minute) is fine: the answer below is a normal message anyway."""
        try:
            self._api.call("answerCallbackQuery", {"callback_query_id": cb["id"]})
        except Exception as exc:  # noqa: BLE001 - "query is too old"
            if _is_network_error(exc):
                raise
            logger.warning("owner bot: old button press: %s", type(exc).__name__)

    # -- batch 11: automatic summary + instant alerts --------------------
    _WINDOW = "datetime('now','localtime','-1 day')"

    def _events(self, conn, discount: float, expense: float) -> dict[str, list]:
        """Candidate events from the last day, keyed by kind (id, text)."""
        out: dict[str, list] = {"cancel": [], "discount": [], "expense": [], "closed": []}
        for r in conn.execute(
                "SELECT id, invoice_no, total, cancelled_by_name, cancel_reason FROM orders "
                f"WHERE status = 'cancelled' AND COALESCE(cancelled_at, updated_at, created_at) >= {self._WINDOW}"):
            who = f" بواسطة {r['cancelled_by_name']}" if r["cancelled_by_name"] else ""
            why = f"\nالسبب: {r['cancel_reason']}" if r["cancel_reason"] else ""
            out["cancel"].append((r["id"], f"❌ أوردر #{r['invoice_no']} اتلغى{who}\nالقيمة: {_egp(r['total'])}{why}"))
        if discount > 0:
            for r in conn.execute(
                    "SELECT id, invoice_no, subtotal, discount_amount, created_by_name FROM orders "
                    "WHERE status != 'cancelled' AND discount_amount >= ? "
                    f"AND COALESCE(updated_at, created_at) >= {self._WINDOW}", (discount,)):
                out["discount"].append((r["id"], (
                    f"🏷️ خصم كبير على أوردر #{r['invoice_no']}: {_egp(r['discount_amount'])} "
                    f"من {_egp(r['subtotal'])}\nالكاشير: {r['created_by_name']}")))
        if expense > 0:
            for r in conn.execute(
                    "SELECT id, amount, description, category FROM cash_transactions "
                    f"WHERE amount >= ? AND category != 'delivery_fees' AND timestamp >= {self._WINDOW}", (expense,)):
                out["expense"].append((r["id"], f"🧾 مصروف كبير: {_egp(r['amount'])}\n{r['description']}"))
        for r in conn.execute(
                "SELECT id FROM shifts WHERE is_active = 0 AND closed_at IS NOT NULL "
                f"AND closed_at >= {self._WINDOW}"):
            out["closed"].append((r["id"], ""))
        return out

    def check_alerts(self, allowed: set[int]) -> None:
        conn = self._connect()
        w = self._wconn()
        try:
            def get(k):
                r = conn.execute("SELECT value FROM app_settings WHERE key = ?", (k,)).fetchone()
                return r["value"] if r else None
            discount, expense = parse_threshold(get(DISCOUNT_KEY)), parse_threshold(get(EXPENSE_KEY))
            events = self._events(conn, discount, expense)
            thr = f"{discount}|{expense}"

            def remember(kinds) -> None:
                for k in kinds:
                    for i, _ in events.get(k, []):
                        w.execute("INSERT OR IGNORE INTO bot_seen(kind, ident) VALUES(?, ?)", (k, i))
                self._state_set(w, "thresholds", thr)
                self._state_set(w, "seeded", "1")
                w.commit()

            if self._seen is None:
                if self._state_get(w, "seeded") != "1":
                    # Very first run ever: remember what exists, alert on nothing.
                    self._seen = {k: {i for i, _ in v} for k, v in events.items()}
                    self._thresholds = (discount, expense)
                    remember(events)
                    return
                # Restart: what was already alerted comes from disk, so events that
                # happened while the app was closed are sent now, marked late.
                self._seen = {}
                for r in w.execute("SELECT kind, ident FROM bot_seen"):
                    self._seen.setdefault(r["kind"], set()).add(r["ident"])
                self._thresholds = (discount, expense)
                if self._state_get(w, "thresholds") != thr:  # limits changed while closed: no replay
                    for k in ("discount", "expense"):
                        self._seen[k] = {i for i, _ in events[k]}
                    remember(("discount", "expense"))
                self._catchup = True
            if self._thresholds != (discount, expense):  # admin changed a limit: no replay of old events
                for k in ("discount", "expense"):
                    self._seen[k] = {i for i, _ in events[k]}
                self._thresholds = (discount, expense)
                remember(("discount", "expense"))
                return
            reports = OwnerReports(conn)
            for kind, items in events.items():
                seen = self._seen.setdefault(kind, set())
                for ident, text in items:
                    if ident in seen:
                        continue
                    seen.add(ident)
                    if kind == "closed":
                        text = reports.close_summary(ident)
                    # One transaction: "alerted" and "queued" are saved together, so a
                    # crash can neither lose the alert nor send it twice.
                    w.execute("INSERT OR IGNORE INTO bot_seen(kind, ident) VALUES(?, ?)", (kind, ident))
                    for chat_id in sorted(allowed):
                        self.enqueue(w, chat_id, text, ALERT_MARKUP, late=self._catchup)
                    w.commit()
            self._catchup = False
        finally:
            w.close()
            conn.close()

    def _send_menu(self, chat_id: int) -> None:
        """Send a fresh menu and delete the previous menu message, so the chat stays short."""
        sent = self._api.call("sendMessage", {
            "chat_id": chat_id, "text": "اختار من الأزرار:", "reply_markup": MENU})
        old = self._menu_msg.pop(chat_id, None)
        if isinstance(sent, dict) and sent.get("message_id") is not None:
            self._menu_msg[chat_id] = sent["message_id"]
        if old is not None:
            try:
                self._api.call("deleteMessage", {"chat_id": chat_id, "message_id": old})
            except Exception as exc:  # noqa: BLE001 - too old or already gone: leave it
                logger.warning("owner bot: old menu not deleted: %s", type(exc).__name__)

    def handle(self, upd: dict, allowed: set[int]) -> None:
        cb = upd.get("callback_query")
        msg = upd.get("message")
        sender = (cb or msg or {}).get("from", {}).get("id")
        if sender not in allowed:
            self.denied += 1
            logger.warning("owner bot: ignored a message from a non-allowed id")
            return
        if cb:
            chat_id = cb["message"]["chat"]["id"] if cb.get("message") else sender
            message_id = (cb.get("message") or {}).get("message_id")
            self._answer_callback(cb)
            if cb.get("data") == BTN_MENU:  # from an alert: open a fresh menu below it
                self._send_menu(chat_id)
                return
            conn = self._connect()
            try:
                text, markup = OwnerReports(conn).respond(cb.get("data", ""))
            finally:
                conn.close()
            if message_id is not None:
                # Batch 12 (item 12): a button press edits the message it sits on.
                try:
                    self._api.call("editMessageText", {
                        "chat_id": chat_id, "message_id": message_id, "text": text, "reply_markup": markup})
                    return
                except Exception as exc:  # noqa: BLE001
                    if "not modified" in str(exc):  # same answer pressed twice: nothing to do
                        return
                    logger.warning("owner bot: edit failed, sending a new message: %s", type(exc).__name__)
            self._api.call("sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": markup})
        elif msg:
            self._send_menu(msg["chat"]["id"])

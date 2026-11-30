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

Network: long polling (``getUpdates``) from the shop PC, so no inbound port.
Needs internet; when it is down the loop backs off and retries. Standard
library only.
"""
from __future__ import annotations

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

BTN_CASHIER = "cashier"
BTN_SALES = "sales"
BTN_EXPENSES = "expenses"
BTN_SHIFT = "shift"
MENU = {
    "inline_keyboard": [
        [{"text": "👤 الكاشير الحالي", "callback_data": BTN_CASHIER},
         {"text": "💰 المبيعات لحد دلوقتي", "callback_data": BTN_SALES}],
        [{"text": "🧾 المصروفات", "callback_data": BTN_EXPENSES},
         {"text": "🔒 حالة الوردية", "callback_data": BTN_SHIFT}],
    ]
}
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


def _egp(v: Any) -> str:
    return f"{float(v or 0):,.2f} ج.م"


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
            return f"🟢 الوردية مفتوحة\nفتحت: {day['opened_at']}"
        return f"🔴 الوردية مقفولة\nآخر يوم: فتح {day['opened_at']}\nقفل: {day['closed_at'] or '—'}"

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
            lines.append(f"• {r['name']} ({r['station']}) من {r['opened_at']}")
        return "\n".join(lines)

    def sales(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش مبيعات لسه."
        head = "💰 المبيعات لحد دلوقتي" if active else "💰 مبيعات آخر يوم (مقفول)"
        paid = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 1", (day["id"],))
        unpaid = self._one(
            "SELECT COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 0", (day["id"],))
        by_method = self._all(
            "SELECT payment_method AS m, COUNT(*) AS n, COALESCE(SUM(total),0) AS t FROM orders "
            "WHERE shift_id = ? AND status != 'cancelled' AND is_paid = 1 "
            "GROUP BY payment_method ORDER BY t DESC", (day["id"],))
        lines = [head, f"إجمالي المدفوع: {_egp(paid['t'])} ({paid['n']} أوردر)"]
        for r in by_method:
            lines.append(f"  - {METHOD_AR.get(r['m'], r['m'] or 'غير محدد')}: {_egp(r['t'])} ({r['n']})")
        if unpaid["n"]:
            lines.append(f"لسه ماتدفعش: {_egp(unpaid['t'])} ({unpaid['n']} أوردر)")
        return "\n".join(lines)

    def expenses(self) -> str:
        day, active = self._day()
        if day is None:
            return "مفيش مصروفات."
        rows = self._all(
            "SELECT amount, description, category FROM cash_transactions "
            "WHERE shift_id = ? ORDER BY id", (day["id"],))
        head = "🧾 مصروفات اليوم" if active else "🧾 مصروفات آخر يوم (مقفول)"
        if not rows:
            return head + "\nمفيش مصروفات متسجلة."
        total = sum(r["amount"] for r in rows)
        lines = [head, f"الإجمالي: {_egp(total)} ({len(rows)} بند)"]
        for r in rows[-15:]:
            lines.append(f"  - {r['description']}: {_egp(r['amount'])}")
        if len(rows) > 15:
            lines.append(f"  (آخر 15 بند من {len(rows)})")
        return "\n".join(lines)

    def answer(self, key: str) -> str | None:
        return {
            BTN_CASHIER: self.current_cashier,
            BTN_SALES: self.sales,
            BTN_EXPENSES: self.expenses,
            BTN_SHIFT: self.shift_status,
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


class OwnerBot:
    def __init__(
        self,
        db_path: str,
        api_factory: Callable[[str], Any] = TelegramApi,
        poll_seconds: int = 25,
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
            self._api, self._api_token, self._offset = self._api_factory(token), token, 0
        updates = self._api.call(
            "getUpdates", {"offset": self._offset, "timeout": self._poll,
                           "allowed_updates": ["message", "callback_query"]},
            timeout=self._poll + 15) or []
        for upd in updates:
            self._offset = max(self._offset, upd["update_id"] + 1)
            self.handle(upd, allowed)
        return True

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
            conn = self._connect()
            try:
                text = OwnerReports(conn).answer(cb.get("data", "")) or "اختيار غير معروف"
            finally:
                conn.close()
            self._api.call("answerCallbackQuery", {"callback_query_id": cb["id"]})
            self._api.call("sendMessage", {"chat_id": chat_id, "text": text, "reply_markup": MENU})
        elif msg:
            self._api.call("sendMessage", {
                "chat_id": msg["chat"]["id"], "text": "اختار من الأزرار:", "reply_markup": MENU})

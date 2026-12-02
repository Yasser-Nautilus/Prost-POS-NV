"""Batch 14: owner bot uses the sheet's definitions and tidier number/date formats."""
import sqlite3
from pathlib import Path

import pytest

from broast_pos.operations import telegram_bot as tb


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "bot.db"
    schema = Path(__file__).resolve().parents[1] / "broast_pos" / "data" / "database" / "schema.sql"
    conn = sqlite3.connect(path)
    conn.executescript(schema.read_text(encoding="utf-8"))
    conn.execute("INSERT INTO users(username,display_name,pin_hash,role) VALUES('c1','سعيد','h1','cashier')")
    conn.execute("INSERT INTO shifts(opened_by,opened_at,is_active,business_date) VALUES(1,'2026-11-30 09:00:00',1,'2026-11-30')")
    conn.commit()
    return path, conn


def _order(conn, total, method, paid=1):
    n = conn.execute("SELECT COUNT(*)+1 FROM orders").fetchone()[0]
    cur = conn.execute(
        "INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,payment_method,is_paid,created_by_id,created_by_name,cashier_slot) "
        "VALUES(?,?,?,?,?,?,?,?,1,'c',1)", (n, 1, "takeaway", "completed", total, total, method, paid))
    conn.commit()
    return cur.lastrowid


def test_money_is_whole_with_thousands_separator():
    assert tb._egp(12450) == "12,450 ج.م"
    assert tb._egp(1234567.4) == "1,234,567 ج.م"
    assert tb._egp(0.5) == "1 ج.م"
    assert tb._egp(None) == "0 ج.م"
    assert tb._egp(-30) == "-30 ج.م"


def test_dates_are_day_month_year():
    assert tb._dt("2026-11-29 09:05:00") == "29/11/2026 09:05"
    assert tb._dt("2026-11-29", False) == "29/11/2026"
    assert tb._dt(None) == "—"


def test_expenses_list_driver_settlements_as_per_driver_lines(db):
    path, conn = db
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',250,'غاز','supplies',1)")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',75,'محسن','delivery_fees',1)")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',40,'كريم','delivery_fees',1)")
    conn.commit()
    r = tb.OwnerReports(sqlite3.connect(path))
    t = r._totals(1)
    assert t["exp"] == 365 and t["exp_n"] == 3
    text = r.expenses()
    assert "غاز: 250 ج.م" in text
    assert "تسوية محسن: 75 ج.م" in text and "تسوية كريم: 40 ج.م" in text
    assert "الإجمالي: 365 ج.م (3 بند)" in text


def test_online_includes_online_part_of_mixed_payments_like_the_sheet(db):
    path, conn = db
    _order(conn, 400, "online")
    mixed = _order(conn, 300, "cash")  # mixed order: payment_method is not 'online'
    conn.execute("INSERT INTO order_payments(order_id,method,amount) VALUES(?,?,?)", (mixed, "cash", 100))
    conn.execute("INSERT INTO order_payments(order_id,method,amount) VALUES(?,?,?)", (mixed, "online", 200))
    conn.commit()
    r = tb.OwnerReports(sqlite3.connect(path))
    assert r._totals(1)["online"] == 600
    assert "أونلاين: 600 ج.م" in r.close_summary(1) or "أونلاين: 600 ج.م" in r._day_block(r._day_by_id(1), "x")
    assert "600 ج.م" in r.sales()


# ---- offline outbox and catch-up -------------------------------------------
import time
import urllib.error


class Api:
    """Fake Telegram. `down` simulates no internet, `fail` maps a method to an error."""

    def __init__(self, updates=None):
        self.updates, self.sent, self.polls = list(updates or []), [], []
        self.down = False
        self.fail = {}

    def call(self, method, params=None, timeout=0):
        if self.down:
            raise urllib.error.URLError("no internet")
        if method in self.fail:
            raise self.fail[method]
        if method == "getUpdates":
            self.polls.append(params["offset"])
            out, self.updates = self.updates, []
            return out
        self.sent.append((method, params))
        return {"message_id": 100 + len(self.sent)}

    def texts(self):
        return [p["text"] for m, p in self.sent if m == "sendMessage"]


def _setup(conn, ids="5032066464"):
    conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (tb.TOKEN_KEY, "TKN"))
    conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (tb.IDS_KEY, ids))
    conn.commit()


def _bot(path, api):
    return tb.OwnerBot(str(path), api_factory=lambda token: api)


def _cancel(conn):
    n = conn.execute("SELECT COUNT(*)+1 FROM orders").fetchone()[0]
    conn.execute(
        "INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,payment_method,is_paid,created_by_id,"
        "created_by_name,cashier_slot,cancelled_at) VALUES(?,1,'takeaway','cancelled',100,100,'cash',0,1,'c',1,"
        "datetime('now','localtime'))", (n,))
    conn.commit()


def test_failed_alert_is_kept_and_sent_once_when_internet_returns(db):
    path, conn = db
    _setup(conn)
    api = Api()
    bot = _bot(path, api)
    bot.poll_once()  # seeds
    _cancel(conn)
    api.fail["sendMessage"] = urllib.error.URLError("no internet")
    bot.poll_once()
    assert api.texts() == []
    del api.fail["sendMessage"]
    bot.poll_once()
    assert len(api.texts()) == 1 and "اتلغى" in api.texts()[0]
    bot.poll_once()
    assert len(api.texts()) == 1  # delivered once only


def test_alert_is_queued_even_when_getupdates_fails(db):
    path, conn = db
    _setup(conn)
    api = Api()
    bot = _bot(path, api)
    bot.poll_once()
    _cancel(conn)
    api.down = True
    with pytest.raises(urllib.error.URLError):
        bot.poll_once()
    api.down = False
    bot.poll_once()
    assert len(api.texts()) == 1


def test_event_while_app_closed_is_sent_at_next_start_marked_late(db):
    path, conn = db
    _setup(conn)
    first = _bot(path, Api())
    first.poll_once()  # seeded, app then "closes"
    _cancel(conn)      # happens while the app is closed
    api = Api()
    second = _bot(path, api)  # new start
    second.poll_once()
    assert len(api.texts()) == 1
    assert api.texts()[0].startswith("⏰ متأخر") and "اتلغى" in api.texts()[0]


def test_restart_with_nothing_new_replays_nothing(db):
    path, conn = db
    _setup(conn)
    a = Api()
    b1 = _bot(path, a)
    b1.poll_once()
    _cancel(conn)
    b1.poll_once()
    assert len(a.texts()) == 1
    api = Api()
    _bot(path, api).poll_once()
    assert api.texts() == []


def test_queued_message_older_than_24h_is_dropped(db):
    path, conn = db
    _setup(conn)
    api = Api()
    bot = _bot(path, api)
    bot.poll_once()
    w = bot._wconn()
    w.execute("INSERT INTO bot_outbox(chat_id,text,created_at) VALUES(5032066464,'old',?)", (time.time() - 25 * 3600,))
    w.commit()
    w.close()
    bot.poll_once()
    assert api.texts() == []
    w = bot._wconn()
    assert w.execute("SELECT COUNT(*) FROM bot_outbox WHERE sent_at IS NULL").fetchone()[0] == 0


def test_message_queued_for_a_while_is_marked_late(db):
    path, conn = db
    _setup(conn)
    api = Api()
    bot = _bot(path, api)
    bot.poll_once()
    w = bot._wconn()
    w.execute("INSERT INTO bot_outbox(chat_id,text,created_at) VALUES(5032066464,'hello',?)", (time.time() - 3600,))
    w.commit()
    w.close()
    bot.poll_once()
    assert api.texts()[0].startswith("⏰ متأخر") and api.texts()[0].endswith("hello")


def _press(update_id, data="sales", uid=5032066464):
    return {"update_id": update_id, "callback_query": {
        "id": f"cb{update_id}", "data": data, "from": {"id": uid}, "message": {"chat": {"id": uid}, "message_id": 7}}}


def test_offset_is_saved_so_a_request_is_answered_once_after_restart(db):
    path, conn = db
    _setup(conn)
    api = Api([_press(41)])
    _bot(path, api).poll_once()
    assert api.polls == [0]
    api2 = Api()
    _bot(path, api2).poll_once()
    assert api2.polls == [42]  # resumes after the last answered update


def test_old_button_press_does_not_block_the_bot(db):
    path, conn = db
    _setup(conn)
    err = urllib.error.HTTPError("u", 400, "query is too old", {}, None)
    api = Api([_press(1), _press(2, "shift")])
    api.fail["answerCallbackQuery"] = err
    bot = _bot(path, api)
    bot.poll_once()
    edits = [p for m, p in api.sent if m == "editMessageText"]
    assert len(edits) == 2  # both still answered
    assert bot._offset == 3


def test_request_is_kept_when_internet_drops_while_answering(db):
    path, conn = db
    _setup(conn)
    api = Api([_press(5)])
    api.fail["answerCallbackQuery"] = urllib.error.URLError("no internet")
    bot = _bot(path, api)
    bot.poll_once()
    assert bot._offset == 0  # not advanced: Telegram will deliver it again
    del api.fail["answerCallbackQuery"]
    api.updates = [_press(5)]
    bot.poll_once()
    assert bot._offset == 6


def test_repeated_presses_of_one_button_are_answered_once(db):
    path, conn = db
    _setup(conn)
    api = Api([_press(1), _press(2), _press(3)])
    _bot(path, api).poll_once()
    edits = [p for m, p in api.sent if m == "editMessageText"]
    assert len(edits) == 1


def test_bot_shows_shift_number_and_owner(db):
    path, conn = db
    conn.execute("UPDATE shifts SET is_active=0, closed_at='2026-11-30 23:00:00' WHERE id=1")
    conn.commit()
    r = tb.OwnerReports(sqlite3.connect(path))
    assert "وردية #1 · سعيد" in r.close_summary(1)
    assert "وردية #1 · سعيد" in r.day_report(1)
    assert r.days_markup()["inline_keyboard"][0][0]["text"].endswith("#1")

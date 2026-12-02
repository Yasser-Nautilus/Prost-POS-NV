"""Batch 11: owner Telegram bot v2 (drivers, top items, pending, past days, alerts, close summary)."""
from __future__ import annotations

import json
import sqlite3

import pytest
from PyQt6.QtCore import QCoreApplication
from test_batch9_features import (  # noqa: F401
    OWNER,
    STRANGER,
    FakeApi,
    _bot,
    _order,
    _press,
    _settings,
    botdb,
)
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.operations import telegram_bot as tb


def _texts(api):
    return [p["text"] for m, p in api.sent if m == "sendMessage"]


def _item(conn, order_id, name, qty, price):
    conn.execute("INSERT OR IGNORE INTO categories(id,name) VALUES(1,'c')")
    conn.execute("INSERT OR IGNORE INTO products(id,category_id,name,price) VALUES(1,1,'p',1)")
    conn.execute("INSERT INTO order_items(order_id,product_id,product_name,quantity,unit_price,total_price) VALUES(?,1,?,?,?,?)",
                 (order_id, name, qty, price, qty * price))
    conn.commit()


def test_menu_has_a_button_for_every_feature():
    keys = {b["callback_data"] for row in tb.MENU["inline_keyboard"] for b in row}
    assert {tb.BTN_DRIVERS, tb.BTN_TOP, tb.BTN_PENDING, tb.BTN_DAYS, tb.BTN_COMPARE} <= keys


def test_top_items_and_pending_by_type(botdb):
    path, conn = botdb
    _order(conn, 100, "cash")
    _order(conn, 50, "cash", status="cancelled")
    _item(conn, 1, "برجر", 3, 20)
    _item(conn, 1, "بطاطس", 1, 10)
    _item(conn, 2, "ملغي", 9, 5)
    conn.execute("INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,is_paid,created_by_id,created_by_name,cashier_slot) VALUES(9,1,'delivery','preparing',80,80,0,1,'c',1)")
    conn.execute("INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,is_paid,created_by_id,created_by_name,cashier_slot) VALUES(10,1,'dine_in','new',40,40,0,1,'c',1)")
    conn.commit()
    r = tb.OwnerReports(sqlite3.connect(path))
    top = r.top_items()
    assert "1. برجر: 3" in top and "بطاطس" in top and "ملغي" not in top
    pend = r.pending()
    assert "دليفري: 1" in pend and "صالة: 1" in pend and "تيك" not in pend


def test_drivers_out_trips_and_unsettled(botdb):
    path, conn = botdb
    conn.execute("INSERT INTO delivery_trips(driver_id,driver_name,created_at,dispatched_at) VALUES(1,'فارس','2026-11-30 10:00:00','2026-11-30 10:05:00')")
    conn.execute("INSERT INTO delivery_trips(driver_id,driver_name,created_at,dispatched_at,returned_at,is_settled) VALUES(1,'فارس','2026-11-30 11:00:00','2026-11-30 11:05:00','2026-11-30 11:30:00',0)")
    conn.execute("INSERT INTO delivery_trips(driver_id,driver_name,created_at,dispatched_at,returned_at,is_settled) VALUES(1,'فارس','2026-11-30 12:00:00','2026-11-30 12:05:00','2026-11-30 12:30:00',1)")
    conn.commit()
    text = tb.OwnerReports(sqlite3.connect(path)).drivers()
    assert "برا دلوقتي: فارس (رحلة #1)" in text
    assert "فارس: 3 رحلة، لسه ما اتسواش 1" in text


def test_drivers_when_nobody_is_out(botdb):
    path, _ = botdb
    assert "محدش" in tb.OwnerReports(sqlite3.connect(path)).drivers()


def _two_days(conn):
    conn.execute("UPDATE shifts SET is_active=0, closed_at='2026-11-29 23:00:00', opened_at='2026-11-29 09:00:00', business_date='2026-11-29'")
    conn.execute("INSERT INTO shifts(opened_by,opened_at,is_active,business_date) VALUES(1,'2026-11-30 09:00:00',1,'2026-11-30')")
    conn.commit()
    for total, shift in ((100, 1), (150, 2), (50, 2)):
        n = conn.execute("SELECT COUNT(*)+1 FROM orders").fetchone()[0]
        conn.execute("INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,payment_method,is_paid,created_by_id,created_by_name,cashier_slot) VALUES(?,?,'takeaway','completed',?,?,'cash',1,1,'c',1)", (n, shift, total, total))
    conn.commit()


def test_compare_and_past_days(botdb):
    path, conn = botdb
    _two_days(conn)
    r = tb.OwnerReports(sqlite3.connect(path))
    cmp_ = r.compare()
    assert "200 ج.م" in cmp_ and "100 ج.م" in cmp_ and "+100 ج.م" in cmp_ and "+100%" in cmp_
    text, markup = r.respond(tb.BTN_DAYS)
    labels = [b["text"] for row in markup["inline_keyboard"] for b in row]
    assert labels == ["30/11/2026 #2", "29/11/2026 #1"]
    day, kb = r.respond(markup["inline_keyboard"][0][1]["callback_data"])
    assert "29/11/2026" in day and "100 ج.م" in day and kb == tb.MENU
    assert r.respond("d:999")[0] == "اليوم ده مش موجود."


def test_days_button_over_the_wire(botdb):
    path, conn = botdb
    _settings(conn)
    _two_days(conn)
    api = FakeApi([_press(OWNER, tb.BTN_DAYS)])
    _bot(path, api).poll_once()
    method, params = api.sent[-1]
    assert params["reply_markup"] != tb.MENU and "inline_keyboard" in params["reply_markup"]


def _alert_conn(conn, discount="", expense=""):
    for k, v in ((tb.DISCOUNT_KEY, discount), (tb.EXPENSE_KEY, expense)):
        conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (k, v))
    conn.commit()


def test_alerts_do_not_replay_old_events_and_fire_once(botdb):
    path, conn = botdb
    _settings(conn)
    _alert_conn(conn, "50", "100")
    _order(conn, 300, "cash", status="cancelled")  # exists before the bot starts
    conn.execute("UPDATE orders SET cancelled_at=datetime('now','localtime')")
    conn.commit()
    api = FakeApi([])
    bot = _bot(path, api)
    bot.poll_once()
    assert api.sent == []  # seeded, no replay
    _order(conn, 400, "cash", status="cancelled")
    conn.execute("UPDATE orders SET cancelled_at=datetime('now','localtime'), cancelled_by_name='سعيد', cancel_reason='غلط' WHERE id=2")
    _order(conn, 400, "cash")
    conn.execute("UPDATE orders SET discount_amount=60, subtotal=460 WHERE id=3")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',250,'غاز','supplies',1)")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',20,'ثلج','supplies',1)")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',999,'رسوم توصيل','delivery_fees',1)")
    conn.commit()
    bot.poll_once()
    texts = _texts(api)
    assert len(texts) == 3
    assert any("اتلغى" in t and "سعيد" in t and "غلط" in t for t in texts)
    assert any("خصم" in t and "60 ج.م" in t for t in texts)
    assert any("غاز" in t and "250 ج.م" in t for t in texts)
    assert all("ثلج" not in t and "رسوم توصيل" not in t for t in texts)
    api.sent.clear()
    bot.poll_once()
    assert api.sent == []  # once only


def test_alerts_off_when_threshold_empty_and_cancel_always_on(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([])
    bot = _bot(path, api)
    bot.poll_once()
    _order(conn, 10, "cash")
    conn.execute("UPDATE orders SET discount_amount=500")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',5000,'x','other',1)")
    conn.commit()
    bot.poll_once()
    assert api.sent == []
    _order(conn, 20, "cash", status="cancelled")
    conn.execute("UPDATE orders SET cancelled_at=datetime('now','localtime') WHERE id=2")
    conn.commit()
    bot.poll_once()
    assert len(_texts(api)) == 1


def test_changing_threshold_does_not_replay_old_events(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([])
    bot = _bot(path, api)
    bot.poll_once()
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',500,'قديم','other',1)")
    conn.commit()
    _alert_conn(conn, "", "100")
    bot.poll_once()
    assert api.sent == []
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',700,'جديد','other',1)")
    conn.commit()
    bot.poll_once()
    assert len(_texts(api)) == 1 and "جديد" in _texts(api)[0]


def test_close_summary_is_pushed_to_allowed_ids_only(botdb):
    path, conn = botdb
    _settings(conn, ids="5032066464, 7")
    _order(conn, 405, "online")
    _order(conn, 100, "cash")
    _order(conn, 999, "cash", status="cancelled")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',30,'ثلج','supplies',1)")
    conn.commit()
    api = FakeApi([])
    bot = _bot(path, api)
    bot.poll_once()
    assert api.sent == []
    conn.execute("UPDATE shifts SET is_active=0, closed_at=datetime('now','localtime')")
    conn.commit()
    bot.poll_once()
    sent = [(p["chat_id"], p["text"]) for m, p in api.sent]
    assert sorted(c for c, _ in sent) == [7, OWNER]
    body = sent[0][1]
    assert "اتقفلت" in body and "505 ج.م" in body and "405 ج.م" in body and "30 ج.م" in body and "ملغية: 1" in body
    api.sent.clear()
    bot.poll_once()
    assert api.sent == []


def test_a_failed_alert_send_does_not_break_the_bot(botdb):
    path, conn = botdb
    _settings(conn)

    class Flaky(FakeApi):
        def call(self, method, params=None, timeout=0):
            if method == "sendMessage":
                raise RuntimeError("403 bot was blocked")
            return super().call(method, params, timeout)

    bot = tb.OwnerBot(str(path), api_factory=lambda t: Flaky([]))
    bot.poll_once()
    _order(conn, 20, "cash", status="cancelled")
    conn.execute("UPDATE orders SET cancelled_at=datetime('now','localtime')")
    conn.commit()
    assert bot.poll_once() is True


def test_bot_stays_read_only(botdb):
    path, conn = botdb
    _settings(conn)
    ro = tb.OwnerBot(str(path), api_factory=lambda t: FakeApi([]))._connect()
    with pytest.raises(sqlite3.OperationalError):
        ro.execute("DELETE FROM orders")


def test_threshold_parsing():
    assert tb.parse_threshold("") == 0 and tb.parse_threshold("abc") == 0 and tb.parse_threshold("-5") == 0
    assert tb.parse_threshold("150.5") == 150.5
    assert tb.validate_threshold("") == 0 and tb.validate_threshold("75") == 75
    with pytest.raises(ValueError):
        tb.validate_threshold("abc")
    with pytest.raises(ValueError):
        tb.validate_threshold("-1")


@pytest.fixture
def call():
    app = QCoreApplication.instance() or QCoreApplication(["b11-test"])
    DatabaseConnection.reset()
    bridge, db = _build_test_bridge(app)

    def _call(action, payload=None):
        return json.loads(bridge.dispatch(action, json.dumps(payload or {})))

    assert _call("login", {"pin": "1234"})["success"]
    _call.db = db
    yield _call
    DatabaseConnection.reset()


def test_alert_thresholds_are_admin_settings(call):
    r = call("set_telegram_settings", {"alert_discount": "50", "alert_expense": "250.5"})
    assert r["success"] and r["data"]["alert_discount"] == 50 and r["data"]["alert_expense"] == 250.5
    assert call("get_telegram_settings")["data"]["alert_expense"] == 250.5
    assert call("set_telegram_settings", {"alert_discount": ""})["data"]["alert_discount"] == 0
    assert call("set_telegram_settings", {"alert_expense": "abc"})["success"] is False
    call("create_user", {"username": "mgr11", "display_name": "m", "role": "manager", "pin": "275913"})
    call("logout")
    assert call("login", {"pin": "275913"})["success"]
    assert call("set_telegram_settings", {"alert_discount": "1"})["success"] is False

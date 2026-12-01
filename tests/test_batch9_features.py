"""Batch 9: owner Telegram bot (item 9) and per-trip settlement history (item 10)."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.operations import telegram_bot as tb

OWNER = 5032066464
STRANGER = 111222333


# ---- item 9: helpers --------------------------------------------------------
@pytest.fixture
def botdb(tmp_path):
    path = tmp_path / "bot.db"
    schema = Path(__file__).resolve().parents[1] / "broast_pos" / "data" / "database" / "schema.sql"
    conn = sqlite3.connect(path)
    conn.executescript(schema.read_text(encoding="utf-8"))
    conn.execute("INSERT INTO users(username,display_name,pin_hash,role) VALUES('c1','سعيد','h1','cashier')")
    conn.execute("INSERT INTO shifts(opened_by,opened_at,is_active) VALUES(1,'2026-11-30 09:00:00',1)")
    conn.execute("INSERT INTO cashier_sessions(day_id,user_id,station,is_open,opened_at) VALUES(1,1,'ALL',1,'2026-11-30 09:05:00')")
    conn.commit()
    return path, conn


def _order(conn, total, method, paid=1, status="completed"):
    n = conn.execute("SELECT COUNT(*)+1 FROM orders").fetchone()[0]
    conn.execute(
        "INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,payment_method,is_paid,created_by_id,created_by_name,cashier_slot) "
        "VALUES(?,?,?,?,?,?,?,?,1,'c',1)", (n, 1, "takeaway", status, total, total, method, paid))
    conn.commit()


class FakeApi:
    def __init__(self, updates):
        self.updates, self.sent = list(updates), []

    def call(self, method, params=None, timeout=0):
        if method == "getUpdates":
            out, self.updates = self.updates, []
            return out
        self.sent.append((method, params))
        return True


def _settings(conn, token="TKN", ids="5032066464"):
    conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (tb.TOKEN_KEY, token))
    conn.execute("INSERT OR REPLACE INTO app_settings(key,value) VALUES(?,?)", (tb.IDS_KEY, ids))
    conn.commit()


def _bot(path, api):
    return tb.OwnerBot(str(path), api_factory=lambda token: api)


def _press(uid, data, update_id=1):
    return {"update_id": update_id, "callback_query": {
        "id": "cb1", "data": data, "from": {"id": uid}, "message": {"chat": {"id": uid}}}}


def test_allowed_ids_parsing_and_validation():
    assert tb.parse_allowed_ids("5032066464, 7\n9;x") == {5032066464, 7, 9}
    assert tb.validate_allowed_ids("1, 2 3") == [1, 2, 3]
    with pytest.raises(ValueError):
        tb.validate_allowed_ids("12, abc")


def test_bot_idle_without_token_or_ids(botdb):
    path, conn = botdb
    api = FakeApi([_press(OWNER, tb.BTN_SALES)])
    bot = _bot(path, api)
    assert bot.poll_once() is False
    _settings(conn, token="", ids="5032066464")
    assert bot.poll_once() is False
    _settings(conn, token="T", ids="")
    assert bot.poll_once() is False
    assert api.sent == []


def test_buttons_answer_for_owner(botdb):
    path, conn = botdb
    _settings(conn)
    _order(conn, 405, "online")
    _order(conn, 100, "cash")
    _order(conn, 70, "cash", paid=0)
    _order(conn, 999, "cash", status="cancelled")
    conn.execute("INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(1,'expense',30,'ثلج','supplies',1)")
    conn.commit()
    api = FakeApi([_press(OWNER, tb.BTN_CASHIER, 1), _press(OWNER, tb.BTN_SALES, 2),
                   _press(OWNER, tb.BTN_EXPENSES, 3), _press(OWNER, tb.BTN_SHIFT, 4)])
    bot = _bot(path, api)
    assert bot.poll_once() is True
    texts = [p["text"] for m, p in api.sent if m == "sendMessage"]
    assert "سعيد" in texts[0]
    assert "505 ج.م" in texts[1] and "70 ج.م" in texts[1] and "999" not in texts[1]
    assert "30 ج.م" in texts[2] and "ثلج" in texts[2]
    assert "مفتوحة" in texts[3]
    assert all(p["reply_markup"] == tb.MENU for m, p in api.sent if m == "sendMessage")


def test_sales_shows_expected_drawer_cash(botdb):
    """Batch 17 item 2: the sales message carries the expected drawer cash."""
    path, conn = botdb
    _settings(conn)
    _order(conn, 100, "cash")
    conn.execute(
        "INSERT INTO cash_ledger(day_id,session_id,entry_type,amount_pt,actor_id,created_at) "
        "VALUES(1,1,'SALE_CASH',10000,1,'2026-11-30 10:00:00')")
    conn.commit()
    api = FakeApi([_press(OWNER, tb.BTN_SALES)])
    bot = _bot(path, api)
    assert bot.poll_once() is True
    text = [p["text"] for m, p in api.sent if m == "sendMessage"][0]
    assert "المتوقع في الدرج" in text
    assert "100 ج.م" in text


def test_shift_closed_is_reported(botdb):
    path, conn = botdb
    conn.execute("UPDATE shifts SET is_active=0, closed_at='2026-11-30 23:00:00'")
    conn.commit()
    r = tb.OwnerReports(sqlite3.connect(path))
    assert "مقفولة" in r.shift_status()
    assert "مقفول" in r.current_cashier()


def test_other_ids_are_ignored_not_answered(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([_press(STRANGER, tb.BTN_SALES), {"update_id": 2, "message": {"from": {"id": STRANGER}, "chat": {"id": STRANGER}, "text": "/start"}}])
    bot = _bot(path, api)
    bot.poll_once()
    assert api.sent == [] and bot.denied == 2


def test_owner_text_gets_the_menu(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([{"update_id": 5, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER}, "text": "/start"}}])
    _bot(path, api).poll_once()
    assert api.sent[0][1]["reply_markup"] == tb.MENU


def test_token_change_is_picked_up_without_restart(botdb):
    path, conn = botdb
    _settings(conn, token="A")
    made = []
    bot = tb.OwnerBot(str(path), api_factory=lambda t: made.append(t) or FakeApi([]))
    bot.poll_once()
    _settings(conn, token="B")
    bot.poll_once()
    assert made == ["A", "B"]


# ---- item 9: settings actions (admin only, token write-only) ----------------
@pytest.fixture
def call():
    app = QCoreApplication.instance() or QCoreApplication(["b9-test"])
    DatabaseConnection.reset()
    bridge, db = _build_test_bridge(app)

    def _call(action, payload=None):
        return json.loads(bridge.dispatch(action, json.dumps(payload or {})))

    assert _call("login", {"pin": "1234"})["success"]
    _call.db = db
    yield _call
    DatabaseConnection.reset()


def test_telegram_settings_admin_roundtrip_never_returns_token(call):
    r = call("set_telegram_settings", {"token": "123:SECRET", "allowed_ids": "5032066464, 7"})
    assert r["success"] and r["data"] == {"token_set": True, "allowed_ids": "7, 5032066464", "alert_discount": 0.0, "alert_expense": 0.0}
    assert "SECRET" not in json.dumps(call("get_telegram_settings"))
    assert call.db.fetch_one("SELECT value FROM app_settings WHERE key=?", (tb.TOKEN_KEY,))["value"] == "123:SECRET"
    # blank token keeps the saved one; clear removes it
    call("set_telegram_settings", {"token": "", "allowed_ids": "7"})
    assert call("get_telegram_settings")["data"]["token_set"] is True
    assert call("set_telegram_settings", {"clear_token": True})["data"]["token_set"] is False


def test_telegram_settings_reject_bad_ids_and_non_admin(call):
    assert call("set_telegram_settings", {"allowed_ids": "12x"})["success"] is False
    call("create_user", {"username": "mgr9", "display_name": "m", "role": "manager", "pin": "275913"})
    call("logout")
    assert call("login", {"pin": "275913"})["success"]
    assert call("get_telegram_settings")["success"] is False
    assert call("set_telegram_settings", {"token": "x"})["success"] is False


# ---- item 10: a trip settled from the delivery window gets a history row ----
def test_settle_trip_records_a_trip_history_row():
    from broast_pos.core.models.delivery import DeliveryTrip
    from broast_pos.core.services.delivery_service import DeliveryService

    trip = DeliveryTrip(id=15, driver_id=10, driver_name="فارس", order_ids=[],
                        dispatched_at="2026-11-30T08:00:00", returned_at="2026-11-30T09:00:00")
    repo = MagicMock()
    repo.get_trip_by_id.return_value = trip
    settlement = MagicMock()
    svc = DeliveryService(delivery_repo=repo, order_repo=MagicMock(), audit_repo=MagicMock(),
                          settlement_svc=settlement)
    svc.settle_trip(trip_id=15, settled_by_id=3, settled_by_name="الكاشير")
    settlement.record_trip_settlement.assert_called_once_with(trip, 3, "الكاشير")


def test_record_trip_settlement_writes_trip_kind_row():
    from broast_pos.core.models.delivery import DeliveryTrip
    from broast_pos.core.models.order import (
        Order,
        OrderItem,
        OrderStatus,
        OrderType,
        PaymentMethod,
    )
    from broast_pos.core.services.driver_settlement_service import (
        DriverSettlementService,
    )

    trip = DeliveryTrip(id=15, driver_id=10, driver_name="فارس", order_ids=[1],
                        dispatched_at="x", returned_at="y", is_settled=True, cash_collected=460.0)
    order = Order(id=1, invoice_no=1, order_type=OrderType.DELIVERY, status=OrderStatus.COMPLETED,
                  items=[OrderItem(product_id=1, product_name="p", unit_price=460, quantity=1)],
                  subtotal=440, total=460, delivery_fee=20, payment_method=PaymentMethod.CASH, shift_id=1)
    delivery, orders, settlements = MagicMock(), MagicMock(), MagicMock()
    delivery.get_trip_by_id.return_value = trip
    orders.get_by_id.return_value = order
    svc = DriverSettlementService(delivery_repo=delivery, order_repo=orders, settlement_repo=settlements,
                                  user_repo=MagicMock(), audit_repo=MagicMock())
    svc.record_trip_settlement(trip, 3, "الكاشير")
    row = settlements.create_settlement.call_args[0][0]
    assert row.settlement_kind == "trip" and row.driver_name == "فارس"
    assert row.trip_count == 1 and row.order_count == 1
    assert row.cash_collected == 460.0 and row.total_delivery_fees == 20.0
    assert row.settled_by_name == "الكاشير" and row.notes == "رحلة #15"
    assert row.settlement_date == datetime.now().date().isoformat()

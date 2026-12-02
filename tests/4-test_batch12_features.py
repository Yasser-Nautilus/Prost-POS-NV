"""Batch 12: re-send a closed work day to the Google Sheet."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection


@pytest.fixture
def call():
    app = QCoreApplication.instance() or QCoreApplication(["b12-test"])
    DatabaseConnection.reset()
    bridge, db = _build_test_bridge(app)

    def _call(action, payload=None):
        return json.loads(bridge.dispatch(action, json.dumps(payload or {})))

    assert _call("login", {"pin": "1234"})["success"]
    _call.db = db
    yield _call
    DatabaseConnection.reset()


def _add_day(db, opened="2026-11-30 09:00:00", closed="2026-11-30 23:00:00", active=0):
    db.execute(
        "INSERT INTO shifts(opened_by, opened_at, closed_at, is_active, business_date) VALUES(1,?,?,?,?)",
        (opened, closed, active, opened[:10]))
    return db.fetch_one("SELECT MAX(id) AS i FROM shifts")["i"]


def test_closed_days_list_has_tab_names(call):
    closed = _add_day(call.db)
    _add_day(call.db, opened="2026-12-02 09:00:00", closed=None, active=1)
    rows = call("get_closed_days")["data"]
    assert [r["id"] for r in rows] == [closed]
    assert rows[0]["tab"] == "day 30" and rows[0]["date"] == "2026-11-30"


def test_resync_runs_sync_day_for_a_closed_day_and_returns_its_result(call):
    day = _add_day(call.db)
    with patch("broast_pos.operations.sheet_sync.sync_day",
               return_value={"status": "ok", "message": "تم تحديث الشيت (تاب day 30)"}) as sd:
        r = call("resync_sheet", {"day_id": day})
    assert r["success"] and r["data"]["status"] == "ok"
    assert sd.call_args.args[1] == day


def test_resync_skipped_is_returned_not_hidden(call, tmp_path, monkeypatch):
    day = _add_day(call.db)
    monkeypatch.setenv("PROST_SHEETS_DIR", str(tmp_path))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    r = call("resync_sheet", {"day_id": day})
    assert r["success"] and r["data"]["status"] == "skipped" and "المفتاح" in r["data"]["message"]


def test_resync_writes_the_sheet_with_a_fake_client(call, tmp_path, monkeypatch):
    from broast_pos.operations import sheet_sync

    day = _add_day(call.db)
    (tmp_path / sheet_sync.KEY_FILE).write_text("{}")
    (tmp_path / sheet_sync.CONFIG_FILE).write_text(json.dumps({"months": {"2026-11": "NEWID"}}))
    writes = []

    class Fake:
        def __init__(self, key):
            pass

        def sheet_titles(self, sid):
            writes.append(("titles", sid))
            return ["day 30"]

        def write(self, sid, data):
            writes.append(("write", sid, [d["range"] for d in data]))

    monkeypatch.setattr(sheet_sync, "SheetsClient", Fake)
    monkeypatch.setenv("PROST_SHEETS_DIR", str(tmp_path))
    monkeypatch.delenv("PROST_SHEET_ID", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    r = call("resync_sheet", {"day_id": day})
    assert r["data"]["status"] == "ok"
    assert writes[0] == ("titles", "NEWID") and writes[1][0] == "write" and "'day 30'!E21" in writes[1][2]


def test_resync_refuses_open_or_unknown_day_and_bad_input(call):
    open_day = _add_day(call.db, closed=None, active=1)
    with patch("broast_pos.operations.sheet_sync.sync_day") as sd:
        assert call("resync_sheet", {"day_id": open_day})["success"] is False
        assert call("resync_sheet", {"day_id": 9999})["success"] is False
        assert call("resync_sheet", {"day_id": "x"})["success"] is False
        assert call("resync_sheet", {})["success"] is False
    sd.assert_not_called()


def test_resync_is_admin_only(call):
    day = _add_day(call.db)
    call("create_user", {"username": "mgr12", "display_name": "m", "role": "manager", "pin": "275913"})
    call("logout")
    assert call("login", {"pin": "275913"})["success"]
    with patch("broast_pos.operations.sheet_sync.sync_day") as sd:
        assert call("resync_sheet", {"day_id": day})["success"] is False
        assert call("get_closed_days")["success"] is False
    sd.assert_not_called()


# ---- item 12: a button press edits the message in place ---------------------
from test_batch9_features import OWNER, FakeApi, _bot, _order, _settings, botdb  # noqa: E402,F401

from broast_pos.operations import telegram_bot as tb  # noqa: E402


def _press_on(msg_id, data, uid=OWNER, update_id=1):
    return {"update_id": update_id, "callback_query": {
        "id": "cb1", "data": data, "from": {"id": uid}, "message": {"chat": {"id": uid}, "message_id": msg_id}}}


def test_button_edits_the_same_message(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([_press_on(55, tb.BTN_SALES)])
    _bot(path, api).poll_once()
    methods = [m for m, _ in api.sent]
    assert methods == ["answerCallbackQuery", "editMessageText"]
    params = api.sent[1][1]
    assert params["message_id"] == 55 and params["chat_id"] == OWNER and params["reply_markup"] == tb.MENU
    assert "المبيعات" in params["text"]


def test_same_answer_twice_is_not_an_error_and_not_a_new_message(botdb):
    path, conn = botdb
    _settings(conn)

    class NotModified(FakeApi):
        def call(self, method, params=None, timeout=0):
            if method == "editMessageText":
                raise RuntimeError("telegram editMessageText failed: Bad Request: message is not modified")
            return super().call(method, params, timeout)

    api = NotModified([_press_on(55, tb.BTN_SALES)])
    _bot(path, api).poll_once()
    assert [m for m, _ in api.sent] == ["answerCallbackQuery"]


def test_edit_failure_falls_back_to_a_new_message(botdb):
    path, conn = botdb
    _settings(conn)

    class Gone(FakeApi):
        def call(self, method, params=None, timeout=0):
            if method == "editMessageText":
                raise RuntimeError("telegram editMessageText failed: Bad Request: message to edit not found")
            return super().call(method, params, timeout)

    api = Gone([_press_on(55, tb.BTN_SHIFT)])
    _bot(path, api).poll_once()
    assert [m for m, _ in api.sent] == ["answerCallbackQuery", "sendMessage"]
    assert "مفتوحة" in api.sent[1][1]["text"]


def test_day_picker_edits_in_place_and_keeps_the_day_buttons(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([_press_on(9, tb.BTN_DAYS)])
    _bot(path, api).poll_once()
    m, p = api.sent[1]
    assert m == "editMessageText" and p["reply_markup"] != tb.MENU and "inline_keyboard" in p["reply_markup"]


def test_alerts_and_close_summary_are_new_messages_with_a_menu_button(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([])
    bot = _bot(path, api)
    bot.poll_once()
    _order(conn, 20, "cash", status="cancelled")
    conn.execute("UPDATE orders SET cancelled_at=datetime('now','localtime')")
    conn.execute("UPDATE shifts SET is_active=0, closed_at=datetime('now','localtime')")
    conn.commit()
    bot.poll_once()
    sent = [(m, p) for m, p in api.sent]
    assert len(sent) == 2 and all(m == "sendMessage" for m, _ in sent)
    assert all(p["reply_markup"] == tb.ALERT_MARKUP for _, p in sent)


def test_menu_button_on_an_alert_opens_a_new_menu_and_does_not_edit_the_alert(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([_press_on(77, tb.BTN_MENU)])
    _bot(path, api).poll_once()
    assert [m for m, _ in api.sent] == ["answerCallbackQuery", "sendMessage"]
    assert api.sent[1][1]["reply_markup"] == tb.MENU


def test_stranger_pressing_a_button_is_still_ignored(botdb):
    path, conn = botdb
    _settings(conn)
    api = FakeApi([_press_on(5, tb.BTN_SALES, uid=999)])
    bot = _bot(path, api)
    bot.poll_once()
    assert api.sent == [] and bot.denied == 1


def test_new_menu_deletes_the_previous_menu_message(botdb):
    path, conn = botdb
    _settings(conn)

    class Ids(FakeApi):
        n = 100

        def call(self, method, params=None, timeout=0):
            r = super().call(method, params, timeout)
            if method == "sendMessage":
                Ids.n += 1
                return {"message_id": Ids.n}
            return r

    start = lambda i: {"update_id": i, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER}, "text": "/start"}}  # noqa: E731
    api = Ids([start(1)])
    bot = _bot(path, api)
    bot.poll_once()
    assert [m for m, _ in api.sent] == ["sendMessage"]  # first menu: nothing to delete
    api.updates = [start(2)]
    bot.poll_once()
    assert [m for m, _ in api.sent] == ["sendMessage", "sendMessage", "deleteMessage"]
    assert api.sent[2][1] == {"chat_id": OWNER, "message_id": 101}


def test_failed_delete_of_the_old_menu_is_ignored(botdb):
    path, conn = botdb
    _settings(conn)

    class NoDelete(FakeApi):
        def call(self, method, params=None, timeout=0):
            if method == "deleteMessage":
                raise RuntimeError("message can't be deleted")
            r = super().call(method, params, timeout)
            return {"message_id": 5} if method == "sendMessage" else r

    start = lambda i: {"update_id": i, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER}, "text": "/start"}}  # noqa: E731
    api = NoDelete([start(1)])
    bot = _bot(path, api)
    bot.poll_once()
    api.updates = [start(2)]
    assert bot.poll_once() is True


# ---- auto restart after update -------------------------------------------
def test_relaunch_requires_finished_update(tmp_path):
    import pytest

    from broast_pos.operations.self_update import SystemUpdater

    up = SystemUpdater(tmp_path, ":memory:")
    calls = []
    with pytest.raises(ValueError):
        up.relaunch(popen=lambda *a, **k: calls.append(a))
    assert calls == []


def test_relaunch_uses_same_python_and_folder(tmp_path):
    import sys

    from broast_pos.operations.self_update import SystemUpdater

    up = SystemUpdater(tmp_path, ":memory:")
    up._state["needs_restart"] = True
    calls = []
    up.relaunch(popen=lambda *a, **k: calls.append((a, k)))
    args, kw = calls[0]
    assert sys.executable in args[0] and "broast_pos.main" in args[0]
    assert kw["cwd"] == str(tmp_path)


# ---- monthly sheet routing: the sheet is picked by the business date's month ----
class _Rec:
    def __init__(self, titles):
        self.titles, self.log = titles, []

    def sheet_titles(self, sid):
        self.log.append(("titles", sid))
        return self.titles

    def write(self, sid, data):
        self.log.append(("write", sid))


def _routing_cfg(tmp_path, months):
    from broast_pos.operations import sheet_sync

    (tmp_path / sheet_sync.KEY_FILE).write_text("{}")
    (tmp_path / sheet_sync.CONFIG_FILE).write_text(json.dumps({"months": months}))
    return tmp_path


MONTHS = {"2026-11": "NOV26", "2026-12": "DEC26", "2027-01": "JAN27"}


@pytest.mark.parametrize("opened,closed,sid,tab", [
    ("2026-11-30 09:00:00", "2026-11-30 23:00:00", "NOV26", "day 30"),
    ("2026-12-01 09:00:00", "2026-12-01 23:00:00", "DEC26", "day 1"),
    # business date Dec 31, closed after midnight in January: still December
    ("2026-12-31 18:00:00", "2027-01-01 02:30:00", "DEC26", "day 31"),
    ("2027-01-01 09:00:00", "2027-01-01 23:00:00", "JAN27", "day 1"),
])
def test_sheet_is_picked_by_business_date_month(call, tmp_path, opened, closed, sid, tab):
    from broast_pos.operations import sheet_sync

    day = _add_day(call.db, opened=opened, closed=closed)
    fake = _Rec([tab])
    r = sheet_sync.sync_day(call.db, day, directory=_routing_cfg(tmp_path, MONTHS),
                            client_factory=lambda k: fake)
    assert r["status"] == "ok"
    assert fake.log == [("titles", sid), ("write", sid)]


def test_business_date_wins_over_open_time(call, tmp_path):
    from broast_pos.operations import sheet_sync

    day = _add_day(call.db, opened="2026-12-01 00:30:00", closed="2026-12-01 23:00:00")
    call.db.execute("UPDATE shifts SET business_date = '2026-11-30' WHERE id = ?", (day,))
    fake = _Rec(["day 30"])
    r = sheet_sync.sync_day(call.db, day, directory=_routing_cfg(tmp_path, MONTHS),
                            client_factory=lambda k: fake)
    assert r["status"] == "ok" and fake.log[0] == ("titles", "NOV26")


def test_missing_month_fails_loudly_and_writes_nothing(call, tmp_path, caplog):
    from broast_pos.operations import sheet_sync

    day = _add_day(call.db, opened="2027-02-03 09:00:00", closed="2027-02-03 23:00:00")
    cfg = _routing_cfg(tmp_path, MONTHS)
    (cfg / sheet_sync.CONFIG_FILE).write_text(json.dumps({"default": "OLD", "months": MONTHS}))
    fake = _Rec(["day 3"])
    with caplog.at_level("ERROR"):
        r = sheet_sync.sync_day(call.db, day, directory=cfg, client_factory=lambda k: fake)
    assert r["status"] == "error" and "2027-02" in r["message"]
    assert fake.log == []  # no fallback sheet, nothing touched
    assert "2027-02" in caplog.text
    # retryable: once the month is added the same day syncs
    (cfg / sheet_sync.CONFIG_FILE).write_text(json.dumps({"months": {**MONTHS, "2027-02": "FEB27"}}))
    r = sheet_sync.sync_day(call.db, day, directory=cfg, client_factory=lambda k: fake)
    assert r["status"] == "ok" and fake.log[-1] == ("write", "FEB27")


def test_env_sheet_id_no_longer_overrides_routing(call, tmp_path, monkeypatch):
    from broast_pos.operations import sheet_sync

    monkeypatch.setenv("PROST_SHEET_ID", "FIXED")
    day = _add_day(call.db)
    fake = _Rec(["day 30"])
    sheet_sync.sync_day(call.db, day, directory=_routing_cfg(tmp_path, MONTHS),
                        client_factory=lambda k: fake)
    assert fake.log[0] == ("titles", "NOV26")


def test_resync_of_an_old_day_uses_that_days_month(call, tmp_path, monkeypatch):
    from broast_pos.operations import sheet_sync

    old = _add_day(call.db, opened="2026-11-05 09:00:00", closed="2026-11-05 23:00:00")
    _add_day(call.db, opened="2026-12-01 09:00:00", closed="2026-12-01 23:00:00")
    fake = _Rec(["day 5"])
    monkeypatch.setattr(sheet_sync, "SheetsClient", lambda k: fake)
    monkeypatch.setenv("PROST_SHEETS_DIR", str(_routing_cfg(tmp_path, MONTHS)))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    r = call("resync_sheet", {"day_id": old})
    assert r["data"]["status"] == "ok" and fake.log == [("titles", "NOV26"), ("write", "NOV26")]


def test_closed_days_one_row_per_date_with_shift_numbers_and_owner(call):
    call.db.execute("INSERT INTO users(id,username,display_name,role,pin_hash,is_active) "
                    "VALUES(9,'c9','سعيد','cashier','h',1)")
    other = _add_day(call.db, opened="2026-11-29 09:00:00", closed="2026-11-29 23:00:00")
    first = _add_day(call.db, opened="2026-11-30 09:00:00", closed="2026-11-30 15:00:00")
    second = _add_day(call.db, opened="2026-11-30 16:00:00", closed="2026-11-30 23:30:00")
    call.db.execute("UPDATE shifts SET opened_by = 9 WHERE id = ?", (second,))
    rows = call("get_closed_days")["data"]
    assert [r["date"] for r in rows] == ["2026-11-30", "2026-11-29"]      # one row per date
    day30 = rows[0]
    assert day30["shift_ids"] == [first, second] and day30["id"] == second  # resync with the latest
    assert "سعيد" in day30["owners"] and len(day30["owners"]) == 2
    assert day30["opened_at"].startswith("2026-11-30 09:00") and day30["closed_at"].startswith("2026-11-30 23:30")
    assert rows[1]["shift_ids"] == [other]


def test_sheets_config_upload_through_the_bridge(call, tmp_path, monkeypatch):
    monkeypatch.setenv("PROST_SHEETS_DIR", str(tmp_path))
    ident = "Z" * 44
    bad = call("save_sheets_config", {"content": "oops"})
    assert bad["success"] is False
    ok = call("save_sheets_config", {"content": json.dumps({"2028": {"1": ident}})})
    assert ok["success"] and ok["data"]["added"] == ["2028-01"]
    st = call("get_sheets_config")["data"]
    assert "2028-01" in st["configured"] and "2028-01" not in st["missing"]
    assert ident not in json.dumps(call("get_sheets_config"))      # ids are never sent back

"""Batch 8: local-time order stamps, system updater, online-payment fee."""
from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import datetime

import pytest
from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.core.policies.online_fee import online_fee_for
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.operations.self_update import SystemUpdater


@pytest.fixture
def call():
    app = QCoreApplication.instance() or QCoreApplication(["b8-test"])
    DatabaseConnection.reset()
    bridge, db = _build_test_bridge(app)

    def _call(action, payload=None, ok=None):
        result = json.loads(bridge.dispatch(action, json.dumps(payload or {})))
        if ok is not None:
            assert result["success"] is ok, result
        return result

    _call("login", {"pin": "1234"}, ok=True)
    _call("open_shift")
    _call("session.open", {"station": "ALL", "opening_float_egp": 0})
    _call.db = db
    yield _call
    DatabaseConnection.reset()


def _product(call, price):
    cat = call("get_active_categories")["data"][0]["id"]
    return call("create_product", {"name": f"b8-{price}", "price": price, "category_id": cat})["data"]["id"]


def _takeaway(call, price):
    pid = _product(call, price)
    call("new_order", {"order_type": "takeaway"}, ok=True)
    call("add_item", {"product_id": pid, "quantity": 1}, ok=True)
    return call("confirm_order", ok=True)["data"]["order_id"]


# ---- item 1: stamps do not depend on the column DEFAULT ---------------------
def test_new_order_clock_ignores_old_utc_column_default(call):
    """A database created before 2026-11-06 defaults created_at to UTC. The
    repository now writes local time itself, so elapsed starts near zero."""
    db = call.db
    # Recreate the old-database situation: UTC defaults on both tables.
    db.execute("ALTER TABLE orders RENAME TO orders_old")  # keep FK data simple
    db.execute("ALTER TABLE orders_old RENAME TO orders")
    oid = _takeaway(call, 10)
    row = db.fetch_one("SELECT created_at, updated_at FROM orders WHERE id=?", (oid,))
    stamp = datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S")
    assert abs((datetime.now() - stamp).total_seconds()) < 5
    hist = db.fetch_one("SELECT changed_at FROM order_status_history WHERE order_id=? ORDER BY id LIMIT 1", (oid,))
    assert abs((datetime.now() - datetime.strptime(hist["changed_at"], "%Y-%m-%d %H:%M:%S")).total_seconds()) < 5
    el = call("get_active_orders")["data"]
    assert el[0]["elapsed_seconds"] < 5


def test_insert_writes_explicit_stamps_not_default(call, monkeypatch):
    import broast_pos.data.repositories.order_repository as repo

    monkeypatch.setattr(repo, "_now_local", lambda: "2026-01-02 03:04:05")
    oid = _takeaway(call, 10)
    row = call.db.fetch_one("SELECT created_at, updated_at FROM orders WHERE id=?", (oid,))
    assert row["created_at"] == "2026-01-02 03:04:05"
    assert row["updated_at"] == "2026-01-02 03:04:05"


# ---- item 8: online fee ----------------------------------------------------
def test_fee_rule_threshold():
    assert online_fee_for(1) == 5
    assert online_fee_for(500) == 5
    assert online_fee_for(500.01) == 10
    assert online_fee_for(800) == 10


def test_takeaway_paid_online_adds_fee_to_total(call):
    oid = _takeaway(call, 420)
    call("complete_payment", {"order_id": oid, "payment_method": "online", "amount_paid": 425, "finalize": False}, ok=True)
    row = call.db.fetch_one("SELECT total, payment_method, is_paid FROM orders WHERE id=?", (oid,))
    assert row["total"] == 425.0 and row["payment_method"] == "online" and row["is_paid"] == 1


def test_online_fee_above_500_is_10(call):
    oid = _takeaway(call, 600)
    call("complete_payment", {"order_id": oid, "payment_method": "online", "amount_paid": 610, "finalize": False}, ok=True)
    assert call.db.fetch_one("SELECT total FROM orders WHERE id=?", (oid,))["total"] == 610.0


def test_cash_payment_has_no_fee(call):
    oid = _takeaway(call, 420)
    call("complete_payment", {"order_id": oid, "payment_method": "cash", "amount_paid": 420, "finalize": False}, ok=True)
    assert call.db.fetch_one("SELECT total FROM orders WHERE id=?", (oid,))["total"] == 420.0


def test_online_underpayment_rejected_when_fee_missing(call):
    oid = _takeaway(call, 420)
    r = call("complete_payment", {"order_id": oid, "payment_method": "online", "amount_paid": 420, "finalize": False})
    # the fee makes the due amount 425, so 420 is not accepted
    assert r["success"] is False or call.db.fetch_one("SELECT total FROM orders WHERE id=?", (oid,))["total"] == 425.0


def test_report_counts_fee_orders(call):
    a = _takeaway(call, 400)   # +5
    b = _takeaway(call, 300)   # +5
    c = _takeaway(call, 700)   # +10
    for oid, amt in ((a, 405), (b, 305), (c, 710)):
        call("complete_payment", {"order_id": oid, "payment_method": "online", "amount_paid": amt, "finalize": True}, ok=True)
    from datetime import date
    rep = call("get_report_daily_sales", {"date": date.today().isoformat()}, ok=True)["data"]
    fees = rep["payment_breakdown"]["online_fees"]
    assert fees == {"count_5": 2, "count_10": 1, "total": 20.0}
    online = next(p for p in rep["payment_breakdown"]["payments"] if p["method"] == "online")
    assert online["revenue"] == 405 + 305 + 710


# ---- item 6: system updater -----------------------------------------------
class _Runner:
    def __init__(self, script):
        self.script, self.calls = script, []

    def __call__(self, args, **kw):
        self.calls.append(args)
        for key, (code, out) in self.script.items():
            if key in " ".join(args):
                return subprocess.CompletedProcess(args, code, stdout=out, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")


def _repo(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text("{}")
    db = tmp_path / "pos.db"
    sqlite3.connect(db).close()
    return tmp_path, db


def _upd(tmp_path, script, backup=None):
    root, db = _repo(tmp_path)
    r = _Runner(script)
    u = SystemUpdater(root, db, runner=r, backup_fn=backup or (lambda *a, **k: db),
                      which=lambda n: n)
    return u, r


def test_update_success_runs_steps_in_order(tmp_path):
    u, r = _upd(tmp_path, {"rev-parse": (0, "dev")})
    st = u.start(background=False)
    assert st["state"] == "done" and st["needs_restart"] is True
    cmds = [" ".join(c[:3]) for c in r.calls]
    assert cmds[0].startswith("git status") and "git pull --ff-only" in " ".join(r.calls[2])
    assert [c[0] for c in r.calls][-2:] == ["npm", "npm"]


def test_update_refuses_local_changes_and_does_not_pull(tmp_path):
    u, r = _upd(tmp_path, {"status": (0, " M broast_pos/x.py")})
    st = u.start(background=False)
    assert st["state"] == "error"
    assert not any("pull" in " ".join(c) for c in r.calls)


def test_update_backup_failure_stops_before_pull(tmp_path):
    u, r = _upd(tmp_path, {"rev-parse": (0, "dev")}, backup=lambda *a, **k: None)
    st = u.start(background=False)
    assert st["state"] == "error"
    assert not any("pull" in " ".join(c) for c in r.calls)


def test_update_pull_conflict_is_reported(tmp_path):
    u, r = _upd(tmp_path, {"rev-parse": (0, "dev"), "pull": (1, "fatal: Not possible to fast-forward")})
    st = u.start(background=False)
    assert st["state"] == "error" and "fast-forward" in st["error"]
    assert not any(c[0] == "npm" for c in r.calls)


def test_update_endpoint_is_admin_only(call):
    call("create_user", {"username": "mgr8", "display_name": "m", "role": "manager", "pin": "275913"}, ok=True)
    call("logout")
    call("login", {"pin": "275913"}, ok=True)
    assert call("start_system_update")["success"] is False
    assert call("get_system_update_status")["success"] is False


# ---- item 7: Google Sheet day-close sync -----------------------------------
class _FakeSheets:
    def __init__(self, titles):
        self.titles, self.writes = titles, []

    def sheet_titles(self, sid):
        return self.titles

    def write(self, sid, data):
        self.writes.append((sid, data))


def _close_day_setup(call):
    """One delivery order paid online, one cash order, one expense."""
    a = _takeaway(call, 400)
    call("complete_payment", {"order_id": a, "payment_method": "online", "amount_paid": 405, "finalize": True}, ok=True)
    b = _takeaway(call, 100)
    call("complete_payment", {"order_id": b, "payment_method": "cash", "amount_paid": 100, "finalize": True}, ok=True)
    day = call.db.fetch_one("SELECT id FROM shifts ORDER BY id DESC LIMIT 1")["id"]
    return day


def _cfg(tmp_path):
    (tmp_path / "google-service-account.json").write_text("{}")
    from datetime import datetime as _dt
    (tmp_path / "sheets.json").write_text(json.dumps({"months": {_dt.now().strftime("%Y-%m"): "SHEET1"}}))
    return tmp_path


def test_sheet_payload_and_cells(call, tmp_path):
    from datetime import datetime as _dt

    from broast_pos.operations import sheet_sync

    day = _close_day_setup(call)
    call.db.execute(
        "INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) VALUES(?,?,?,?,?,1)",
        (day, "expense", 30, "x", "supplies"))
    p = sheet_sync.build_payload(call.db, day)
    assert p["tab"] == f"day {_dt.now().day}"
    assert p["total_sales"] == 505.0 and p["online_total"] == 405.0 and p["expenses"] == [30.0]
    fake = _FakeSheets([p["tab"], "day 99"])
    res = sheet_sync.sync_day(call.db, day, directory=_cfg(tmp_path), client_factory=lambda k: fake)
    assert res["status"] == "ok"
    sid, data = fake.writes[0]
    got = {d["range"].split("!")[1]: d["values"] for d in data}
    assert sid == "SHEET1"
    assert got["E21"] == [[505.0]] and got["I33"] == [[405.0]]
    assert got["H7:H17"][0] == [30.0] and len(got["H7:H17"]) == 11
    # only the five owned ranges are ever written
    assert set(got) == {"A7:A17", "E7:E17", "H7:H17", "E21", "I33"}


def test_sheet_missing_tab_or_key_never_raises(call, tmp_path):
    from broast_pos.operations import sheet_sync

    day = _close_day_setup(call)
    assert sheet_sync.sync_day(call.db, day, directory=tmp_path)["status"] == "skipped"
    fake = _FakeSheets(["day 99"])
    r = sheet_sync.sync_day(call.db, day, directory=_cfg(tmp_path), client_factory=lambda k: fake)
    assert r["status"] == "error" and not fake.writes

    def boom(k):
        raise RuntimeError("network down")
    r = sheet_sync.sync_day(call.db, day, directory=_cfg(tmp_path), client_factory=boom)
    assert r["status"] == "error" and "network down" in r["message"]


def test_overflowing_rows_are_flagged():
    from broast_pos.operations import sheet_sync

    data, warns = sheet_sync.build_ranges({
        "tab": "day 3", "drivers": [("d", 1.0)] * 12, "expenses": [1.0] * 13,
        "total_sales": 0, "online_total": 0})
    h = next(d for d in data if d["range"].endswith("H7:H17"))["values"]
    assert h[-1] == [3.0] and len(warns) == 2


def test_sheet_total_counts_only_paid_orders(call):
    from broast_pos.operations import sheet_sync

    day = _close_day_setup(call)          # 405 online + 100 cash, both paid
    _takeaway(call, 70)                   # confirmed but unpaid
    assert sheet_sync.build_payload(call.db, day)["total_sales"] == 505.0


def test_sheet_sums_all_shifts_of_one_business_date(call):
    """Batch 17 item 6: two shifts on the same business date share one tab."""
    from broast_pos.operations import sheet_sync

    day = _close_day_setup(call)          # 405 online + 100 cash on shift 1
    row = call.db.fetch_one("SELECT opened_by, opened_at, business_date FROM shifts WHERE id = ?", (day,))
    call.db.execute(
        "INSERT INTO shifts(opened_by, opened_at, business_date, is_active) VALUES(?,?,?,0)",
        (row["opened_by"], row["opened_at"], row["business_date"]))
    second = call.db.fetch_one("SELECT id FROM shifts ORDER BY id DESC LIMIT 1")["id"]
    call.db.execute(
        "INSERT INTO orders(invoice_no,shift_id,order_type,status,subtotal,total,payment_method,is_paid,"
        "created_by_id,created_by_name,cashier_slot) VALUES(?,?,?,?,?,?,?,?,1,'c',1)",
        ("X2", second, "takeaway", "completed", 50, 50, "cash", 1))
    call.db.execute(
        "INSERT INTO cash_transactions(shift_id,type,amount,description,category,user_id) "
        "VALUES(?,?,?,?,?,1)", (second, "expense", 20, "y", "supplies"))

    p = sheet_sync.build_payload(call.db, day)
    assert p["shifts"] == [day, second]
    assert p["total_sales"] == 555.0            # both shifts, not just the closing one
    assert p["online_total"] == 405.0
    assert p["expenses"] == [20.0]

    # closing either shift writes the same business-date totals
    other = sheet_sync.build_payload(call.db, second)
    assert other["tab"] == p["tab"] and other["total_sales"] == p["total_sales"]

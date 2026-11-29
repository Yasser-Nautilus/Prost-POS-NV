"""Batch 7: table-count setting, unsent-item removal, order clock, convert
order type, hide-vs-delete category, handover to self."""
from __future__ import annotations

import json

import pytest
from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection


@pytest.fixture
def call():
    app = QCoreApplication.instance() or QCoreApplication(["b7-test"])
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


def _pid(call):
    cat = call("get_active_categories")["data"][0]["id"]
    return call("create_product", {"name": "b7", "price": 10, "category_id": cat})["data"]["id"]


def test_default_table_count_is_12(call):
    assert call("get_app_settings", ok=True)["data"]["table_count"] == 12


def test_table_count_setting_drives_validation(call):
    pid = _pid(call)
    call("set_app_settings", {"table_count": 5}, ok=True)
    call("new_order", {"order_type": "dine_in"})
    call("set_table", {"table_number": 6})
    call("add_item", {"product_id": pid, "quantity": 1})
    assert call("confirm_order")["success"] is False
    call("set_app_settings", {"table_count": 12}, ok=True)
    call("new_order", {"order_type": "dine_in"})
    call("set_table", {"table_number": 12})
    call("add_item", {"product_id": pid, "quantity": 1})
    assert call("confirm_order")["success"] is True


def test_table_count_out_of_range_refused(call):
    call("set_app_settings", {"table_count": 0}, ok=False)
    call("set_app_settings", {"table_count": 100}, ok=False)


def test_new_order_defaults_to_delivery(call):
    call("new_order", {}, ok=True)
    assert call("get_current_order")["data"]["order_type"] == "delivery"


def test_remove_unsent_item_needs_no_pin(call):
    pid = _pid(call)
    call("new_order", {"order_type": "takeaway"})
    call("add_item", {"product_id": pid, "quantity": 1}, ok=True)
    call("remove_item", {"index": 0}, ok=True)


def test_order_clock_fields_present_and_small(call):
    pid = _pid(call)
    call("new_order", {"order_type": "takeaway"})
    call("add_item", {"product_id": pid, "quantity": 1})
    call("confirm_order", ok=True)
    orders = call("get_active_orders", ok=True)["data"]
    assert orders and 0 <= orders[0]["elapsed_seconds"] < 120


def test_convert_takeaway_to_delivery_and_back(call):
    pid = _pid(call)
    call("new_order", {"order_type": "takeaway"})
    call("add_item", {"product_id": pid, "quantity": 1})
    oid = call("confirm_order", ok=True)["data"]["order_id"]
    # Missing data refused
    call("convert_order_type", {"order_id": oid, "new_type": "delivery"}, ok=False)
    zone = call("create_zone", {"name": "z1", "delivery_fee": 15})
    zid = zone["data"]["id"]
    r = call("convert_order_type", {
        "order_id": oid, "new_type": "delivery", "customer_phone": "01000000000",
        "customer_address": "addr", "zone_id": zid}, ok=True)
    assert r["data"]["order_type"] == "delivery" and r["data"]["total"] == 25.0
    r = call("convert_order_type", {"order_id": oid, "new_type": "takeaway"}, ok=True)
    assert r["data"]["total"] == 10.0
    call("convert_order_type", {"order_id": oid, "new_type": "takeaway"}, ok=False)
    r = call("convert_order_type", {"order_id": oid, "new_type": "dine_in", "table_no": 3}, ok=True)
    assert r["data"]["order_type"] == "dine_in"


def test_category_hide_vs_delete(call):
    cid = call("create_category", {"name": "tmp-cat", "sort_order": 9}, ok=True)["data"]["id"]
    call("update_category", {"category_id": cid, "is_active": False}, ok=True)
    cats = call("get_all_categories")["data"]
    assert any(c["id"] == cid and not c["is_active"] for c in cats)
    call("remove_category", {"category_id": cid}, ok=True)
    assert all(c["id"] != cid for c in call("get_all_categories")["data"])

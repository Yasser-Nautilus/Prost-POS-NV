"""M2 / L2 (2026-11-26 audit): item quantity and dine-in table number had no
upper bound — quantity 1e9 produced a paid order worth EGP 50 trillion, and
table 999 was accepted although only TABLE_COUNT=10 tables exist."""
from __future__ import annotations

import json

import pytest
from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection


@pytest.fixture
def call():
    app = QCoreApplication.instance() or QCoreApplication(["m2-test"])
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
    yield _call
    DatabaseConnection.reset()


def _product_id(call):
    cat = call("get_active_categories")["data"][0]["id"]
    return call("create_product", {"name": "x", "price": 10, "category_id": cat})["data"]["id"]


@pytest.mark.parametrize("quantity", [100, 1_000_000_000])
def test_quantity_over_cap_is_rejected(call, quantity):
    pid = _product_id(call)
    call("new_order", {"order_type": "takeaway"})
    call("add_item", {"product_id": pid, "quantity": quantity}, ok=False)
    confirm = call("confirm_order")
    assert confirm["success"] is False


def test_quantity_at_cap_is_accepted(call):
    pid = _product_id(call)
    call("new_order", {"order_type": "takeaway"})
    call("add_item", {"product_id": pid, "quantity": 99}, ok=True)
    confirm = call("confirm_order")
    assert confirm["success"] is True


@pytest.mark.parametrize("table_number", [0, 11, 999])
def test_table_number_outside_range_is_rejected_on_confirm(call, table_number):
    pid = _product_id(call)
    call("new_order", {"order_type": "dine_in"})
    call("set_table", {"table_number": table_number})
    call("add_item", {"product_id": pid, "quantity": 1})
    confirm = call("confirm_order")
    assert confirm["success"] is False


def test_table_number_in_range_is_accepted(call):
    pid = _product_id(call)
    call("new_order", {"order_type": "dine_in"})
    call("set_table", {"table_number": 10})
    call("add_item", {"product_id": pid, "quantity": 1})
    confirm = call("confirm_order")
    assert confirm["success"] is True

"""M1 (2026-11-26 audit): exact cash payment must not be rejected by binary
float drift, e.g. 0.10 + 0.20 EGP != 0.30 EGP in raw IEEE-754 floats."""
from __future__ import annotations

import json

from PyQt6.QtCore import QCoreApplication
from test_e2e_user_flows import _build_test_bridge

from broast_pos.data.database.connection import DatabaseConnection


def _call(bridge, action, payload=None):
    return json.loads(bridge.dispatch(action, json.dumps(payload or {})))


def test_exact_cash_payment_with_fractional_items_is_accepted():
    app = QCoreApplication.instance() or QCoreApplication(["m1-test"])
    DatabaseConnection.reset()
    bridge, db = _build_test_bridge(app)
    assert _call(bridge, "login", {"pin": "1234"})["success"]
    _call(bridge, "open_shift")
    _call(bridge, "session.open", {"station": "ALL", "opening_float_egp": 0})
    cat = _call(bridge, "get_active_categories")["data"][0]["id"]
    p1 = _call(bridge, "create_product", {"name": "a10", "price": 0.1, "category_id": cat})["data"]
    p2 = _call(bridge, "create_product", {"name": "a20", "price": 0.2, "category_id": cat})["data"]
    _call(bridge, "new_order", {"order_type": "takeaway"})
    _call(bridge, "add_item", {"product_id": p1["id"], "quantity": 1})
    _call(bridge, "add_item", {"product_id": p2["id"], "quantity": 1})
    confirm = _call(bridge, "confirm_order")
    assert confirm["success"], confirm
    order_id = confirm["data"]["order_id"]
    total = _call(bridge, "load_order", {"order_id": order_id})["data"]["total"]
    assert total == 0.3
    pay = _call(bridge, "complete_payment", {
        "order_id": order_id, "payment_method": "cash", "amount_paid": 0.3,
    })
    assert pay["success"], pay
    DatabaseConnection.reset()

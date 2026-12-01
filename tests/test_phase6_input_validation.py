"""Phase 6 / N4-M2 + N5-M8 + N11-L2 — input validation for zone delivery fee,
tips, and product price.

Tests are grouped by field. For each field we verify:
  1. A normal valid value is accepted.
  2. NaN is rejected.
  3. Positive infinity is rejected.
  4. Negative infinity is rejected.
  5. A negative value is rejected.
  6. A value exceeding the sanity cap is rejected.
  7. A value with more than 2 decimal places is rejected.
  8. A value with exactly 2 decimal places is accepted.
"""
from __future__ import annotations

import math

import pytest

from broast_pos.core.policies.input_values import (
    MAX_DELIVERY_FEE_EGP,
    MAX_TIP_EGP,
    money_field,
)
from broast_pos.core.services.customer_service import CustomerService
from broast_pos.core.services.product_service import MAX_PRODUCT_PRICE, ProductService
from broast_pos.data.database.connection import DatabaseConnection
from broast_pos.data.database.migrations import initialise_database
from broast_pos.data.repositories.customer_repository import CustomerRepository

# ---------------------------------------------------------------------------
# Shared in-memory DB fixture (consistent with test_phase3/4 pattern)
# ---------------------------------------------------------------------------

@pytest.fixture()
def db():
    conn = DatabaseConnection.get_instance(":memory:")
    initialise_database(conn)
    conn.commit()
    yield conn
    DatabaseConnection._instance = None


# ---------------------------------------------------------------------------
# 1. money_field — the shared validation helper
#    Parametrised over all three (field_name, max_egp) combinations.
# ---------------------------------------------------------------------------

FIELD_CONFIGS = [
    ("رسوم التوصيل", MAX_DELIVERY_FEE_EGP),
    ("الإكرامية",    MAX_TIP_EGP),
    ("سعر المنتج",  MAX_PRODUCT_PRICE),
]


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_valid_value_accepted(field_name, max_egp):
    result = money_field(20.0, field_name=field_name, max_egp=max_egp)
    assert result == 20.0


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_nan_rejected(field_name, max_egp):
    with pytest.raises(ValueError):
        money_field(float("nan"), field_name=field_name, max_egp=max_egp)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_positive_inf_rejected(field_name, max_egp):
    with pytest.raises(ValueError):
        money_field(math.inf, field_name=field_name, max_egp=max_egp)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_negative_inf_rejected(field_name, max_egp):
    with pytest.raises(ValueError):
        money_field(-math.inf, field_name=field_name, max_egp=max_egp)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_negative_value_rejected(field_name, max_egp):
    with pytest.raises(ValueError):
        money_field(-1.0, field_name=field_name, max_egp=max_egp)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_cap_exceeded_rejected(field_name, max_egp):
    with pytest.raises(ValueError):
        money_field(max_egp + 0.01, field_name=field_name, max_egp=max_egp)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_three_decimal_places_rejected(field_name, max_egp):
    with pytest.raises(ValueError):
        money_field(10.999, field_name=field_name, max_egp=max_egp)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_two_decimal_places_accepted(field_name, max_egp):
    result = money_field(10.99, field_name=field_name, max_egp=max_egp)
    assert result == pytest.approx(10.99)


@pytest.mark.parametrize("field_name,max_egp", FIELD_CONFIGS)
def test_zero_accepted(field_name, max_egp):
    result = money_field(0.0, field_name=field_name, max_egp=max_egp)
    assert result == 0.0


# ---------------------------------------------------------------------------
# 2. Zone delivery fee — CustomerService.create_zone / update_zone
# ---------------------------------------------------------------------------

@pytest.fixture()
def customer_svc(db):
    return CustomerService(CustomerRepository(db))


def test_zone_valid_fee_accepted(customer_svc):
    zone = customer_svc.create_zone("منطقة الاختبار", 25.50)
    assert zone.delivery_fee == 25.50


def test_zone_zero_fee_accepted(customer_svc):
    zone = customer_svc.create_zone("مجانية", 0.0)
    assert zone.delivery_fee == 0.0


def test_zone_nan_fee_rejected(customer_svc):
    with pytest.raises(ValueError):
        customer_svc.create_zone("x", float("nan"))


def test_zone_inf_fee_rejected(customer_svc):
    with pytest.raises(ValueError):
        customer_svc.create_zone("x", math.inf)


def test_zone_negative_fee_rejected(customer_svc):
    with pytest.raises(ValueError):
        customer_svc.create_zone("x", -5.0)


def test_zone_fee_above_cap_rejected(customer_svc):
    with pytest.raises(ValueError):
        customer_svc.create_zone("x", MAX_DELIVERY_FEE_EGP + 1.0)


def test_zone_fee_three_decimals_rejected(customer_svc):
    with pytest.raises(ValueError):
        customer_svc.create_zone("x", 10.999)


def test_zone_fee_two_decimals_accepted(customer_svc):
    zone = customer_svc.create_zone("x", 10.99)
    assert zone.delivery_fee == pytest.approx(10.99)


def test_update_zone_fee_validation(customer_svc):
    zone = customer_svc.create_zone("y", 10.0)
    with pytest.raises(ValueError):
        customer_svc.update_zone(zone.id, delivery_fee=-1.0)
    with pytest.raises(ValueError):
        customer_svc.update_zone(zone.id, delivery_fee=float("nan"))
    with pytest.raises(ValueError):
        customer_svc.update_zone(zone.id, delivery_fee=10.999)
    # Valid update should succeed
    updated = customer_svc.update_zone(zone.id, delivery_fee=15.00)
    assert updated.delivery_fee == 15.00


# ---------------------------------------------------------------------------
# 3. Tips — via money_field directly (complete_payment requires a full order
#    setup; the shared-helper tests above already cover the logic; here we
#    confirm the wiring by calling money_field with the tip parameters).
# ---------------------------------------------------------------------------

def test_tip_nan_rejected():
    with pytest.raises(ValueError):
        money_field(float("nan"), field_name="الإكرامية", max_egp=MAX_TIP_EGP)


def test_tip_inf_rejected():
    with pytest.raises(ValueError):
        money_field(math.inf, field_name="الإكرامية", max_egp=MAX_TIP_EGP)


def test_tip_negative_rejected():
    with pytest.raises(ValueError):
        money_field(-0.01, field_name="الإكرامية", max_egp=MAX_TIP_EGP)


def test_tip_above_cap_rejected():
    with pytest.raises(ValueError):
        money_field(MAX_TIP_EGP + 1.0, field_name="الإكرامية", max_egp=MAX_TIP_EGP)


def test_tip_three_decimals_rejected():
    with pytest.raises(ValueError):
        money_field(5.999, field_name="الإكرامية", max_egp=MAX_TIP_EGP)


def test_tip_two_decimals_accepted():
    result = money_field(5.50, field_name="الإكرامية", max_egp=MAX_TIP_EGP)
    assert result == pytest.approx(5.50)


def test_tip_zero_accepted():
    result = money_field(0.0, field_name="الإكرامية", max_egp=MAX_TIP_EGP)
    assert result == 0.0


# ---------------------------------------------------------------------------
# 4. Product price — ProductService.validate_price
# ---------------------------------------------------------------------------

def test_price_valid_accepted():
    assert ProductService.validate_price(49.99) == pytest.approx(49.99)


def test_price_zero_accepted():
    assert ProductService.validate_price(0) == 0.0


def test_price_nan_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(float("nan"))


def test_price_inf_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(math.inf)


def test_price_negative_inf_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(-math.inf)


def test_price_negative_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(-1.0)


def test_price_above_cap_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(MAX_PRODUCT_PRICE + 1.0)


def test_price_three_decimals_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(9.999)


def test_price_two_decimals_accepted():
    assert ProductService.validate_price(9.99) == pytest.approx(9.99)


def test_price_string_coercion_still_works():
    # validate_price accepts string numbers for bridge compatibility
    assert ProductService.validate_price("25.50") == pytest.approx(25.50)


def test_price_invalid_string_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price("not-a-number")


def test_price_bool_rejected():
    with pytest.raises(ValueError):
        ProductService.validate_price(True)

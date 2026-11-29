"""Online-payment fee (batch 8, item 8).

Any order paid online carries a fee on the customer's bill:
+5 EGP when the bill (items - discount + service + delivery) is 500 or less,
+10 EGP when it is above 500. The fee is part of ``order.total``.
It is not stored separately: it is always ``total`` minus the pre-fee bill.
"""
from __future__ import annotations

ONLINE_FEE_THRESHOLD = 500.0
ONLINE_FEE_LOW = 5.0
ONLINE_FEE_HIGH = 10.0


def online_fee_for(base_total: float) -> float:
    """Fee for a bill of ``base_total`` EGP (before the fee)."""
    return ONLINE_FEE_LOW if round(base_total, 2) <= ONLINE_FEE_THRESHOLD else ONLINE_FEE_HIGH

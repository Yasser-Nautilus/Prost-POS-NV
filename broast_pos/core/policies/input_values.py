"""Boundary checks for unit counts and physical cash, never truthiness defaults."""
from __future__ import annotations

import math

# Sanity caps for user-entered money fields (guards against typos such as an
# extra zero). These are PLACEHOLDER values pending confirmation of the actual
# business rules by the project owner — they are intentionally loose enough not
# to constrain legitimate use while still catching obvious mistakes.
MAX_DELIVERY_FEE_EGP = 500.0    # placeholder — real zone fees are typically ≤100 EGP
MAX_TIP_EGP = 5_000.0           # placeholder — real tips are typically far smaller


def unit_count(value: object, *, positive: bool = True) -> int:
    if type(value) is not int or (positive and value <= 0):
        raise ValueError("الكمية يجب أن تكون عدداً صحيحاً موجباً")
    return value


def cash_amount(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("المبلغ يجب أن يكون رقماً صالحاً غير سالب")
    return value


def cash_piasters(value: object) -> int:
    if isinstance(value, (int, float)) and value < 0:
        raise ValueError("المبلغ لا يمكن أن يكون سالباً")
    if type(value) is not int:
        raise ValueError("المبلغ المعدود يجب أن يكون عدداً صحيحاً غير سالب من القروش")
    return value


def money_field(value: object, *, field_name: str, max_egp: float) -> float:
    """Validate a user-entered money amount: finite, non-negative, ≤2 decimal
    places, and within the specified sanity cap.

    Raises ValueError with an Arabic message on any violation.
    Returns the validated float.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} يجب أن يكون رقماً صالحاً")
    amount = float(value)
    if not math.isfinite(amount):
        raise ValueError(f"{field_name} يجب أن يكون رقماً صالحاً")
    if amount < 0:
        raise ValueError(f"{field_name} لا يمكن أن يكون سالباً")
    if amount > max_egp:
        raise ValueError(f"{field_name} يتجاوز الحد الأقصى ({max_egp:,.0f} ج.م)")
    if abs(round(amount, 2) - amount) > 1e-9:
        raise ValueError(f"{field_name} لا يقبل أكثر من منزلتين عشريتين")
    return amount

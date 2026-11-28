"""
Payment coordinator — handles payment flow logic.

Encapsulates the rules for which payment methods are valid
per order type and calculates change. Keeps OrderController
focused on orchestration.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from broast_pos.core.models.order import OrderType, PaymentMethod
from broast_pos.core.policies.input_values import cash_amount

logger = logging.getLogger(__name__)


@dataclass
class PaymentResult:
    """Result of a payment calculation."""

    method: PaymentMethod
    total: float
    amount_paid: float
    change_given: float
    is_valid: bool
    error: str = ""


class PaymentCoordinator:
    """Validates payment methods and computes change."""

    # Payment methods allowed per order type
    ALLOWED_METHODS = {
        OrderType.DINE_IN: [PaymentMethod.CASH, PaymentMethod.VISA, PaymentMethod.ONLINE],
        OrderType.TAKEAWAY: [PaymentMethod.CASH, PaymentMethod.VISA, PaymentMethod.ONLINE],
        OrderType.DELIVERY: [PaymentMethod.CASH, PaymentMethod.ONLINE],  # No Visa
        OrderType.PICKUP: [PaymentMethod.CASH, PaymentMethod.VISA, PaymentMethod.ONLINE],
    }

    def get_allowed_methods(self, order_type: OrderType) -> list[PaymentMethod]:
        """Return valid payment methods for an order type."""
        return self.ALLOWED_METHODS.get(order_type, list(PaymentMethod))

    def is_method_allowed(
        self, order_type: OrderType, method: PaymentMethod
    ) -> bool:
        """Check if a payment method is valid for the order type."""
        allowed = self.get_allowed_methods(order_type)
        return method in allowed

    def calculate(
        self,
        total: float,
        method: PaymentMethod,
        amount_paid: float,
        order_type: OrderType,
    ) -> PaymentResult:
        """Validate and calculate payment.

        Args:
            total: Order grand total.
            method: Selected payment method.
            amount_paid: Amount received from customer.
            order_type: Order type for method validation.

        Returns:
            PaymentResult with change calculation or error.
        """
        try:
            cash_amount(total)
            cash_amount(amount_paid)
        except ValueError as exc:
            return PaymentResult(method=method, total=total, amount_paid=0,
                                 change_given=0, is_valid=False, error=str(exc))
        # Validate method
        if not self.is_method_allowed(order_type, method):
            return PaymentResult(
                method=method,
                total=total,
                amount_paid=0,
                change_given=0,
                is_valid=False,
                error="طريقة الدفع غير مسموح بها لهذا النوع من الطلبات",
            )

        # For non-cash, paid = total
        if method in (PaymentMethod.VISA, PaymentMethod.ONLINE):
            return PaymentResult(
                method=method,
                total=total,
                amount_paid=total,
                change_given=0,
                is_valid=True,
            )

        # Cash — validate received amount. Compare in whole piasters: binary
        # floats can turn an exact cash amount (e.g. 0.10 + 0.20 EGP) into a
        # value a cent below the total, which would wrongly reject it here.
        total_pt = round(total * 100)
        paid_pt = round(amount_paid * 100)
        if paid_pt < total_pt:
            return PaymentResult(
                method=method,
                total=total,
                amount_paid=amount_paid,
                change_given=0,
                is_valid=False,
                error="المبلغ المدفوع أقل من الإجمالي",
            )

        change = round((paid_pt - total_pt) / 100, 2)
        return PaymentResult(
            method=method,
            total=total,
            amount_paid=amount_paid,
            change_given=change,
            is_valid=True,
        )

    def get_quick_cash_amounts(self, total: float) -> list[float]:
        """Generate quick-cash button values.

        Returns amounts like: exact, round up to nearest 10, 50, 100.
        """
        amounts = [total]
        for step in [10, 20, 50, 100, 200, 500]:
            rounded = ((total // step) + 1) * step
            if rounded > total and rounded not in amounts:
                amounts.append(rounded)
        # Deduplicate and sort, max 6 buttons
        return sorted(set(amounts))[:6]

"""
Order models — Order, OrderItem, OrderType, OrderStatus, PaymentMethod.

Pure dataclasses with computed financial properties. No DB / UI imports.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class OrderType(Enum):
    """نوع الطلب — determines required fields and UI flow."""
    DINE_IN = "dine_in"       # صالة — requires table_no
    TAKEAWAY = "takeaway"     # تيك اواي — no extras
    DELIVERY = "delivery"     # دليفري — requires phone, address, zone
    PICKUP = "pickup"         # استلام محل — requires phone


class OrderStatus(Enum):
    """
    Order lifecycle — strict forward progression.

    جديد → قيد التحضير → جاهز → خارج للتوصيل → تم التوصيل → مكتمل / ملغي
    """
    NEW = "new"                         # جديد
    PREPARING = "preparing"             # قيد التحضير
    READY = "ready"                     # جاهز
    OUT_FOR_DELIVERY = "out_for_delivery"  # خارج للتوصيل (delivery only)
    DELIVERED = "delivered"             # تم التوصيل (delivery only)
    COMPLETED = "completed"            # مكتمل
    CANCELLED = "cancelled"            # ملغي


class PaymentMethod(Enum):
    """
    Three payment methods only.

    Note: Visa is NOT available for delivery orders — only at the counter.
    """
    CASH = "cash"       # كاش
    VISA = "visa"       # فيزا (counter only — not for delivery)
    ONLINE = "online"   # اونلاين (prepaid — driver collects nothing)

    @property
    def is_prepaid(self) -> bool:
        """Online orders are prepaid — driver doesn't collect cash."""
        return self == PaymentMethod.ONLINE


# ---------------------------------------------------------------------------
# OrderItem
# ---------------------------------------------------------------------------

@dataclass
class OrderItem:
    """
    A single line item in an order.

    No modifiers — product name itself contains the variation
    (e.g. "تشيكن فرايز حار"). Notes are per-item free text for
    special instructions (e.g. "3 pieces cold").
    """
    product_id: int
    product_name: str
    quantity: int               # always int — no fractional quantities
    unit_price: float
    notes: str = ""
    id: int | None = None    # set after DB insert

    @property
    def total_price(self) -> float:
        """quantity × unit_price, rounded to 2 decimals."""
        return round(self.quantity * self.unit_price, 2)


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------

@dataclass
class Order:
    """
    Full order with financial breakdown and lifecycle tracking.

    Financial formula:
        subtotal  = Σ(item.total_price)
        total     = subtotal - discount_amount + service_amount + delivery_fee

    Restaurant revenue (for shift reports):
        restaurant_revenue = total - delivery_fee
    """
    # Identity
    id: int | None = None
    invoice_no: int | None = None
    shift_id: int | None = None

    # Type & status
    order_type: OrderType = OrderType.DINE_IN
    status: OrderStatus = OrderStatus.NEW
    table_no: int | None = None

    # Items
    items: list[OrderItem] = field(default_factory=list)

    # Customer (denormalized for receipt/history)
    customer_id: int | None = None
    customer_name: str | None = None
    customer_phone: str | None = None
    customer_address: str | None = None
    customer_zone: str | None = None
    delivery_fee: float = 0.0

    # Driver (delivery only)
    driver_id: int | None = None
    driver_name: str | None = None

    # Financial breakdown (stored in DB)
    subtotal: float = 0.0
    discount_amount: float = 0.0
    discount_type: str | None = None    # "flat" | "percent"
    service_amount: float = 0.0
    total: float = 0.0

    # M8: gratuity — deliberately NOT part of `total`/`compute_total()` and
    # never counted in a revenue report; it is cash the customer handed over
    # on top of the bill, tracked on its own.
    tip_amount: float = 0.0

    # Payment
    payment_method: PaymentMethod | None = None
    amount_paid: float = 0.0
    change_given: float = 0.0
    is_paid: bool = False
    paid_at: str | None = None

    # Creator
    created_by_id: int | None = None
    created_by_name: str = ""
    cashier_slot: int = 1

    # Cancellation
    cancelled_by_id: int | None = None
    cancelled_by_name: str | None = None
    cancel_reason: str | None = None
    cancelled_at: str | None = None

    # Refund (N9/N14)
    is_refunded: bool = False
    refunded_at: str | None = None

    # Timestamps
    created_at: str | None = None
    updated_at: str | None = None

    # ------------------------------------------------------------------
    # Computed properties
    # ------------------------------------------------------------------

    def compute_subtotal(self) -> float:
        """Sum of all item totals."""
        return round(sum(item.total_price for item in self.items), 2)

    def compute_base_total(self) -> float:
        """subtotal - discount + service + delivery_fee (before any online fee)."""
        return round(
            self.subtotal
            - self.discount_amount
            + self.service_amount
            + self.delivery_fee,
            2,
        )

    def compute_total(self) -> float:
        """Base total plus the online-payment fee when paid online (item 8)."""
        from broast_pos.core.policies.online_fee import online_fee_for

        base = self.compute_base_total()
        if self.payment_method == PaymentMethod.ONLINE:
            return round(base + online_fee_for(base), 2)
        return base

    @property
    def online_fee(self) -> float:
        """The online-payment fee inside ``total`` (0 for any other method)."""
        if self.payment_method != PaymentMethod.ONLINE:
            return 0.0
        return max(0.0, round(self.total - self.compute_base_total(), 2))

    @property
    def cash_due_on_delivery(self) -> float:
        """Cash still owed by the customer, not money already paid at the till.

        Settlement marks COD orders paid too, so historical trip summaries
        must use their saved cash-handover snapshot after settlement.
        """
        if self.status == OrderStatus.CANCELLED or self.is_paid:
            return 0.0
        return self.total if self.payment_method == PaymentMethod.CASH else 0.0

    @property
    def restaurant_revenue(self) -> float:
        """Total minus delivery_fee — the actual restaurant income.

        Critical for shift reports and driver settlement calculations.
        """
        return round(self.total - self.delivery_fee, 2)

    # ------------------------------------------------------------------
    # Helper methods
    # ------------------------------------------------------------------

    def is_delivery(self) -> bool:
        """True if this is a delivery order."""
        return self.order_type == OrderType.DELIVERY

    def can_be_cancelled(self) -> bool:
        """An order can be cancelled unless it's already completed or cancelled."""
        return self.status not in (OrderStatus.COMPLETED, OrderStatus.CANCELLED)

    def recalculate(self) -> None:
        """Recompute subtotal and total from items. Call after adding/removing items."""
        from broast_pos.core.policies.discount import rescale_discount

        old_subtotal = self.subtotal
        self.subtotal = self.compute_subtotal()
        if self.discount_amount and self.subtotal != old_subtotal:
            self.discount_amount = rescale_discount(
                self.discount_amount, self.discount_type, old_subtotal, self.subtotal,
            )
            if self.discount_amount <= 0:
                self.discount_type = None
        self.total = self.compute_total()

"""
Order lifecycle controller — orchestrates the full order flow.

Connects the UI layer to services + printing infrastructure.
This is the **single entry point** that views call for all order
operations. Views NEVER call services directly.

Flow: UI → OrderController → OrderService + PrintTriggers + FinancialService
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

from broast_pos.config import MAX_ITEM_QUANTITY
from broast_pos.core.models.audit import AuditEventType
from broast_pos.core.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    OrderType,
    PaymentMethod,
)
from broast_pos.core.policies.discount import compute_discount
from broast_pos.core.policies.input_values import unit_count
from broast_pos.core.services.auth_service import AuthService
from broast_pos.core.services.customer_service import CustomerService
from broast_pos.core.services.financial_service import FinancialService
from broast_pos.core.services.order_service import OrderService
from broast_pos.core.services.product_service import ProductService
from broast_pos.data.repositories.parked_draft_repository import ParkedDraftRepository
from broast_pos.features.order_lifecycle.amendment_tracker import AmendmentTracker
from broast_pos.infrastructure.printing.print_triggers import PrintTriggers

logger = logging.getLogger(__name__)

# Stable messages the bridge maps to machine-readable codes for the UI.
MANAGER_PIN_REQUIRED_MSG = "يجب إدخال PIN المدير لحذف عنصر"
REMOVAL_REASON_REQUIRED_MSG = "يجب إدخال سبب الحذف"


@dataclass
class ConfirmResult:
    """Result of confirm_order() — typed instead of string-encoded."""

    invoice_no: int
    needs_immediate_payment: bool = False
    order_id: int | None = None
    print_ok: bool = True
    # Kitchen printer slow or down: the queue keeps retrying in the background.
    print_pending: bool = False


class OrderController:
    """Orchestrates the full order lifecycle.

    Manages in-memory order state, parked orders, validation,
    and coordinates save → print → payment flows.
    """

    def __init__(
        self,
        order_service: OrderService,
        financial_service: FinancialService,
        auth_service: AuthService,
        print_triggers: PrintTriggers,
        cashier_slot: int = 1,
        product_service: ProductService | None = None,
        customer_service: CustomerService | None = None,
        draft_repository: ParkedDraftRepository | None = None,
        draft_user_id: int | None = None,
    ) -> None:
        self._order_svc = order_service
        self._financial_svc = financial_service
        self._auth_svc = auth_service
        self._print = print_triggers
        self._cashier_slot = cashier_slot
        # H19: resolve product price/name and zone delivery fee here, never
        # trust the client's numbers.
        self._products = product_service
        self._customers = customer_service

        # In-memory state
        self._current_order: Order | None = None
        self._parked_orders: list[Order] = []
        self._drafts = draft_repository
        self._draft_user_id = draft_user_id
        self._parked_ids: list[int] = []
        self._active_draft_id: int | None = None
        self._loaded_baseline: str | None = None
        if self._drafts is not None:
            if draft_user_id is None:
                raise ValueError("Durable parking requires an authenticated user")
            rows = self._drafts.list_for_user(self._draft_user_id)
            self._parked_ids = [row[0] for row in rows]
            self._parked_orders = [row[1] for row in rows]
        self._occupied_tables: dict[int, str] = {}  # table_no → order_ref
        self._amendment_tracker = AmendmentTracker()

        # Callbacks for UI updates
        self._on_order_changed: Callable | None = None
        self._on_parked_changed: Callable | None = None
        self._on_table_state_changed: Callable | None = None

    # ------------------------------------------------------------------
    # Callback registration (UI binds to these)
    # ------------------------------------------------------------------

    def on_order_changed(self, callback: Callable) -> None:
        """Register callback when current order changes."""
        self._on_order_changed = callback

    def on_parked_changed(self, callback: Callable) -> None:
        """Register callback when parked orders list changes."""
        self._on_parked_changed = callback

    def on_table_state_changed(self, callback: Callable) -> None:
        """Register callback when table occupancy changes."""
        self._on_table_state_changed = callback

    # ------------------------------------------------------------------
    # 1. Create Order (In-Memory)
    # ------------------------------------------------------------------

    def new_order(self, order_type: str = "dine_in") -> Order:
        """Start a new empty order in memory.

        Args:
            order_type: One of 'dine_in', 'takeaway', 'delivery', 'pickup'.

        Returns:
            The new Order object.
        """
        order = Order(
            order_type=OrderType(order_type),
            status=OrderStatus.NEW,
            cashier_slot=self._cashier_slot,
        )
        # Starting a new order clears the workspace: the old cart is discarded.
        self._discard_active_draft()
        self._loaded_baseline = None
        self._current_order = order
        self._notify_order_changed()
        logger.info("New %s order created in memory", order_type)
        return order

    def add_item(
        self,
        product_id: int,
        product_name: str = "",
        unit_price: float = 0.0,
        quantity: int = 1,
        notes: str = "",
    ) -> None:
        """Add an item to the current in-memory order.

        If the product already exists, increment quantity.

        H19: product_name/unit_price are accepted for backward-compatible
        call shapes but are ALWAYS ignored — the name and price come from
        the product catalogue by product_id, never from the caller. This
        closes the bridge-boundary gap where a client could set its own
        price for an active product.

        Raises:
            ValueError: if product_service isn't wired, or the product
                        doesn't exist / isn't active.
        """
        quantity = unit_count(quantity)
        if self._current_order is None:
            return
        # H03: a paid order's total must never change — even just on screen —
        # once payment has been recorded. Raise (rather than silently no-op)
        # so the caller sees a clear error instead of a false "success".
        if self._current_order.is_paid:
            raise ValueError("لا يمكن إضافة عناصر إلى طلب مدفوع")

        if self._products is None:
            raise ValueError("خدمة المنتجات غير مهيأة")
        product = self._products.get_product(product_id)
        if product is None or not product.is_active:
            raise ValueError("المنتج غير موجود أو غير متاح")

        # Check if already in order
        for item in self._current_order.items:
            if item.product_id == product_id and item.notes == notes:
                new_quantity = item.quantity + quantity
                if new_quantity > MAX_ITEM_QUANTITY:
                    raise ValueError(
                        f"الكمية لا يمكن أن تتجاوز {MAX_ITEM_QUANTITY} للصنف الواحد"
                    )
                item.quantity = new_quantity
                self._recalc_totals()
                self._notify_order_changed()
                return

        if quantity > MAX_ITEM_QUANTITY:
            raise ValueError(
                f"الكمية لا يمكن أن تتجاوز {MAX_ITEM_QUANTITY} للصنف الواحد"
            )
        item = OrderItem(
            product_id=product_id,
            product_name=product.name,
            unit_price=product.price,
            quantity=quantity,
            notes=notes,
        )
        self._current_order.items.append(item)
        self._recalc_totals()
        self._notify_order_changed()

    def change_quantity(self, index: int, delta: int) -> None:
        """Change item quantity by delta (+/-)."""
        delta = unit_count(delta, positive=False)
        if self._current_order is None:
            return
        # H03: reject item quantity changes on a paid active order — raise
        # (rather than silently no-op) so the caller sees a clear error
        # instead of the bridge reporting a false "success".
        if self._current_order.is_paid:
            raise ValueError("لا يمكن تعديل كمية عناصر طلب مدفوع")
        if 0 <= index < len(self._current_order.items):
            new_quantity = self._current_order.items[index].quantity + delta
            if new_quantity > MAX_ITEM_QUANTITY:
                raise ValueError(
                    f"الكمية لا يمكن أن تتجاوز {MAX_ITEM_QUANTITY} للصنف الواحد"
                )
            self._current_order.items[index].quantity = new_quantity
            if self._current_order.items[index].quantity <= 0:
                self._current_order.items.pop(index)
            self._recalc_totals()
            self._notify_order_changed()

    def remove_item(self, index: int, manager_pin: str | None = None) -> tuple[bool, str]:
        """Remove item from order.

        If the item is already saved (sent to the kitchen), requires manager PIN.

        Returns:
            (success, message)
        """
        if self._current_order is None:
            return False, "لا يوجد طلب حالي"

        # H03: reject item removals on a paid active order
        if self._current_order.is_paid:
            return False, "لا يمكن حذف عنصر من طلب مدفوع"

        if 0 <= index < len(self._current_order.items):
            # Batch 7 (item 12): only items already SAVED (sent to the
            # kitchen, so they have a DB id) need manager approval. An item
            # added in this unsaved cart or amendment can be removed freely.
            if self._current_order.id is not None and self._current_order.items[index].id is not None:
                if not manager_pin:
                    current_user = self._auth_svc.get_current_user()
                    if not (current_user and current_user.is_manager_or_above()):
                        return False, "يتطلب صلاحية مدير"
                else:
                    manager = self._auth_svc.verify_pin(manager_pin)
                    if manager is None:
                        return False, "رمز PIN غير صحيح"

            self._current_order.items.pop(index)
            self._recalc_totals()
            self._notify_order_changed()
            return True, "تم الحذف"
        return False, "عنصر غير موجود"

    def set_item_note(self, index: int, note: str) -> None:
        """Set special instructions for an item."""
        if self._current_order and 0 <= index < len(self._current_order.items):
            self._current_order.items[index].notes = note
            # CHANGED: notify so the cart UI reflects the note immediately
            # (the mock bridge already does this; the real backend did not).
            self._notify_order_changed()

    def set_table(self, table_number: int) -> None:
        """Set table number for dine-in orders."""
        if self._current_order:
            self._current_order.table_no = table_number
            self._autosave_draft()

    def change_table(self, new_table_number: int) -> tuple[bool, str]:
        """Move the current order to a different table.

        For a brand-new (unsaved) order the table only lives in memory, so this
        just assigns it. For an already-saved order it persists the move via the
        service, frees the old table and marks the new one occupied.
        """
        if self._current_order is None:
            return False, "لا يوجد طلب حالي"

        old_table = self._current_order.table_no

        # Unsaved order — nothing persisted yet, assign in memory.
        if self._current_order.id is None:
            self._current_order.table_no = new_table_number
            self._notify_order_changed()
            return True, "تم تعيين الطاولة"

        try:
            saved = self._order_svc.change_table(
                self._current_order.id, new_table_number
            )
        except ValueError as exc:
            return False, str(exc)

        self._current_order = saved
        if old_table and old_table != new_table_number:
            self._occupied_tables.pop(old_table, None)
        self._occupied_tables[new_table_number] = f"#{saved.invoice_no}"
        self._notify_order_changed()
        self._notify_table_changed()
        return True, "تم نقل الطاولة"

    def set_customer_info(
        self,
        customer_id: int | None = None,
        phone: str = "",
        name: str = "",
        address: str = "",
        zone: str = "",
        delivery_fee: float = 0.0,
        address_id: int | None = None,
        payment_method: str | None = None,
    ) -> None:
        """Set customer info for delivery/pickup orders.

        Args:
            address_id: The customer's saved address id. When given, the
                        zone name and delivery fee are resolved from it on
                        the backend (H19) — the zone/delivery_fee
                        parameters below are then ignored. When omitted
                        (e.g. a payment-method-only re-send, or a pickup
                        order), the order's existing zone/fee are kept
                        as-is rather than trusting the client's numbers.
            payment_method: For delivery, either 'cash' (driver collects) or
                            'online' (pre-paid). Defaults to 'cash' if omitted.
        """
        if self._current_order and self._current_order.is_paid:
            # H03: delivery_fee feeds directly into total and payment_method
            # drives reconciliation — neither may change once an order is
            # paid. Raise so the caller sees a clear error. Other fields
            # (name/phone/address/zone/customer_id) are not total-affecting
            # and remain editable.
            if delivery_fee or address_id is not None:
                raise ValueError("لا يمكن تغيير رسوم التوصيل على طلب مدفوع")
            if payment_method is not None:
                raise ValueError("لا يمكن تغيير طريقة الدفع على طلب مدفوع")
        if self._current_order:
            resolved_zone = self._current_order.customer_zone
            resolved_fee = self._current_order.delivery_fee
            if address_id is not None:
                if self._customers is None:
                    raise ValueError("خدمة العملاء غير مهيأة")
                saved_address = self._customers.get_address(address_id)
                if saved_address is None or saved_address.customer_id != customer_id:
                    raise ValueError("عنوان العميل غير موجود")
                resolved_zone = saved_address.zone_name
                resolved_fee = saved_address.delivery_fee
            elif self._current_order.customer_id is None:
                # No address resolved yet (first call, e.g. pickup): never
                # trust the client's delivery_fee — default to zero.
                resolved_zone = ""
                resolved_fee = 0.0

            self._current_order.customer_id = customer_id
            self._current_order.customer_phone = phone
            self._current_order.customer_name = name
            self._current_order.customer_address = address
            self._current_order.customer_zone = resolved_zone
            self._current_order.delivery_fee = resolved_fee

            # B-02: delivery payment method defaults to CASH
            if payment_method is not None:
                try:
                    self._current_order.payment_method = PaymentMethod(payment_method)
                except ValueError:
                    self._current_order.payment_method = PaymentMethod.CASH
            elif self._current_order.order_type == OrderType.DELIVERY:
                # Ensure delivery always has a payment method — never NULL
                if self._current_order.payment_method is None:
                    self._current_order.payment_method = PaymentMethod.CASH

            self._recalc_totals()
            self._notify_order_changed()

    # ------------------------------------------------------------------
    # 2. Parked Orders
    # ------------------------------------------------------------------

    def park_current(self) -> bool:
        """Park the current order and clear the workspace."""
        if self._current_order is None or not self._current_order.items:
            return False

        if getattr(self, "_drafts", None) is not None:
            with self._drafts.transaction():
                draft_id = self._drafts.save(self._draft_user_id, self._current_order, self._active_draft_id, self._loaded_baseline)
            self._parked_ids.append(draft_id)
        # Track table for in-memory occupancy
        if (self._current_order.order_type == OrderType.DINE_IN
                and self._current_order.table_no):
            self._occupied_tables[self._current_order.table_no] = "parked"

        self._parked_orders.append(self._current_order)
        self._active_draft_id = None
        self._current_order = None
        self._notify_parked_changed()
        self._notify_order_changed()
        self._notify_table_changed()
        return True

    def resume_parked(self, index: int) -> bool:
        """Resume a parked order, parking the current one first if needed."""
        if index < 0 or index >= len(self._parked_orders):
            return False

        selected = self._parked_orders[index]
        selected_id = self._parked_ids[index] if self._drafts is not None else None
        baseline = self._drafts.baseline(self._draft_user_id, selected_id) if self._drafts else None
        if selected.id is not None:
            # Never overwrite an intervening payment, amendment or cancellation.
            fresh = self._order_svc.get_order_by_id(selected.id)
            if fresh is None or (baseline is not None and self._drafts.encode(fresh) != baseline):
                raise ValueError("تم تغيير الطلب المحفوظ؛ افتحه من قائمة الطلبات لمراجعة حالته")
            self._amendment_tracker.snapshot(fresh.items)
        if self._current_order and self._current_order.items:
            self.park_current()
        self._parked_orders.pop(index)
        if getattr(self, "_drafts", None) is not None:
            self._parked_ids.pop(index)
        self._active_draft_id = selected_id
        self._loaded_baseline = baseline
        self._current_order = selected

        # Remove from occupied tables tracking
        if (self._current_order.order_type == OrderType.DINE_IN
                and self._current_order.table_no
                and self._current_order.table_no in self._occupied_tables):
            del self._occupied_tables[self._current_order.table_no]

        self._notify_parked_changed()
        self._notify_order_changed()
        self._notify_table_changed()
        return True

    def get_parked_orders(self) -> list[Order]:
        """Return list of parked orders (for tab bar display)."""
        return list(self._parked_orders)

    # ------------------------------------------------------------------
    # 3. Validate & Save ("Confirm" button)
    # ------------------------------------------------------------------

    def confirm_order(
        self,
        cashier_id: int,
        cashier_name: str = "",
    ) -> tuple[bool, Any]:
        """Validate, save, and print kitchen ticket.

        Args:
            cashier_id: ID of the logged-in cashier.
            cashier_name: Display name of the cashier.

        Returns:
            (success, ConfirmResult or error message)
        """
        if self._current_order is None:
            return False, "لا يوجد طلب حالي"

        if not self._current_order.items:
            return False, "يجب إضافة منتج واحد على الأقل"

        # Validate by type
        order = self._current_order
        if order.order_type == OrderType.DINE_IN and not order.table_no:
            return False, "يجب اختيار رقم الطاولة"
        if order.order_type == OrderType.DELIVERY:
            if not order.customer_phone:
                return False, "يجب إدخال رقم الهاتف"
            if not order.customer_address:
                return False, "يجب إدخال العنوان"
        if order.order_type == OrderType.PICKUP:
            if not order.customer_phone:
                return False, "يجب إدخال رقم الهاتف"

        if order.id is not None:
            return False, "الطلب محفوظ بالفعل؛ استخدم حفظ التعديل أو الدفع"
        self._recalc_totals()

        # Save via service (service handles invoice assignment internally)
        from copy import deepcopy
        draft_state = deepcopy(order.__dict__)
        try:
            if getattr(self, "_drafts", None) is not None:
                with self._drafts.transaction():
                    if self._active_draft_id is not None:
                        self._drafts.delete(self._draft_user_id, self._active_draft_id)
                    saved = self._order_svc.create_order(order, cashier_id, cashier_name)
            else:
                saved = self._order_svc.create_order(order, cashier_id, cashier_name)
        except Exception as exc:
            order.__dict__.clear()
            order.__dict__.update(draft_state)
            logger.error("Order save failed: %s", exc)
            return False, f"فشل في حفظ الطلب: {exc}"

        # Print kitchen ticket (silent — never blocks)
        order_dict = self._order_to_dict(saved)
        kitchen_ok = bool(self._print.on_order_created(order_dict))
        kitchen_pending = getattr(self._print, "last_kitchen_status", None) == "pending"

        # B-02: ONLINE delivery orders are already marked is_paid=True by
        # create_order (atomically). No secondary complete_order() call needed.
        # (The old code here caused F-03 TypeError + state machine violation.)

        # Mark table as DB-occupied
        if saved.order_type == OrderType.DINE_IN and saved.table_no:
            self._occupied_tables[saved.table_no] = f"#{saved.invoice_no}"
            self._notify_table_changed()

        # Clear current order after the draft and confirmed order commit together.
        self._active_draft_id = None
        self._current_order = None
        self._notify_order_changed()

        logger.info("Order #%d confirmed and saved", saved.invoice_no)

        return True, ConfirmResult(
            invoice_no=saved.invoice_no,
            # CHANGED: pickup now confirms WITHOUT collecting payment. The
            # customer pays on handover ("تسليم") from the tracking view, same
            # as dine-in is settled there. Only takeaway still pays immediately
            # at confirm time.
            needs_immediate_payment=(
                saved.order_type == OrderType.TAKEAWAY
            ),
            order_id=saved.id,
            print_ok=kitchen_ok,
            print_pending=not kitchen_ok and kitchen_pending,
        )

    # ------------------------------------------------------------------
    # 4. Payment Flow
    # ------------------------------------------------------------------

    def complete_payment(
        self,
        order_id: int,
        payment_method: str,
        amount_paid: float,
        finalize: bool = True,
        tip_amount: float = 0.0,
    ) -> tuple[bool, str]:
        """Process payment and print receipt.

        Args:
            order_id: The saved order ID.
            payment_method: 'cash', 'visa', or 'online'.
            amount_paid: Amount received from customer.
            finalize: When False the order is paid but stays active (takeaway —
                it is auto-closed once its pickup window elapses).
            tip_amount: M8 — gratuity on top of the bill, tracked separately
                from `total` and never counted as revenue.

        Returns:
            (success, message)
        """
        try:
            method = PaymentMethod(payment_method)
            # Resolve the authenticated cashier for the ledger entry.
            auth_svc = getattr(self, "_auth_svc", None)
            actor = auth_svc.get_current_user() if auth_svc else None
            actor_id = actor.id if actor else None
            actor_name = (actor.display_name or actor.username or "نظام") if actor else "نظام"
            completed = self._order_svc.complete_order(
                order_id, method, amount_paid,
                actor_id=actor_id,
                actor_name=actor_name,
                finalize=finalize,
                tip_amount=tip_amount,
            )
        except Exception as exc:
            return False, f"فشل في الدفع: {exc}", True

        # Print customer receipt (never blocks payment — only informs)
        order_dict = self._order_to_dict(completed)
        order_dict["amount_paid"] = amount_paid
        order_dict["change_given"] = max(0, amount_paid - completed.total - completed.tip_amount)
        receipt_ok = bool(self._print.on_order_completed(order_dict, self._cashier_slot))

        # Free table if dine-in
        if completed.order_type == OrderType.DINE_IN and completed.table_no:
            self._occupied_tables.pop(completed.table_no, None)
            self._notify_table_changed()

        # Clear current order if finalized and currently loaded
        if finalize:
            if self._current_order and self._current_order.id == order_id:
                self._current_order = None
                self._notify_order_changed()

        logger.info("Payment completed for order #%s", completed.invoice_no)
        return True, "تم الدفع بنجاح", receipt_ok

    def complete_payment_split(
        self,
        order_id: int,
        parts: list[dict],
        cash_received: float | None = None,
        finalize: bool = True,
    ) -> tuple[bool, str, bool]:
        """Pay one order with several methods and print the receipt."""
        try:
            auth_svc = getattr(self, "_auth_svc", None)
            actor = auth_svc.get_current_user() if auth_svc else None
            actor_id = actor.id if actor else None
            actor_name = (actor.display_name or actor.username or "نظام") if actor else "نظام"
            completed = self._order_svc.complete_order_split(
                order_id, parts, cash_received,
                actor_id=actor_id, actor_name=actor_name, finalize=finalize,
            )
        except Exception as exc:
            return False, f"فشل في الدفع: {exc}", True

        labels = {"cash": "Cash", "visa": "Visa", "online": "Online"}
        order_dict = self._order_to_dict(completed)
        order_dict["payment_method"] = " + ".join(
            f"{labels.get(p['method'], p['method'])} {p['amount']:.2f}"
            for p in self._order_svc.get_payment_parts(order_id))
        order_dict["amount_paid"] = completed.amount_paid
        order_dict["change_given"] = completed.change_given
        receipt_ok = bool(self._print.on_order_completed(order_dict, self._cashier_slot))

        if completed.order_type == OrderType.DINE_IN and completed.table_no:
            self._occupied_tables.pop(completed.table_no, None)
            self._notify_table_changed()
        if finalize and self._current_order and self._current_order.id == order_id:
            self._current_order = None
            self._notify_order_changed()
        return True, "تم الدفع بنجاح", receipt_ok

    # ------------------------------------------------------------------
    # 5. Edit Saved Order (Amendment)
    # ------------------------------------------------------------------

    def load_order(self, order_id: int) -> Order | None:
        """Load a saved order for editing/payment.

        Also takes a snapshot for amendment tracking.
        """
        order = self._order_svc.get_order_by_id(order_id)
        if order:
            self._shelve_active_draft()
            self._loaded_baseline = ParkedDraftRepository.encode(order)
            self._current_order = order
            self._amendment_tracker.snapshot(order.items)
            self._notify_order_changed()
        return order

    def load_order_by_table(self, table_number: int) -> Order | None:
        """Load an active dine-in order by table number.

        Also takes a snapshot for amendment tracking.
        """
        order = self._order_svc.get_order_by_table(table_number)
        if order:
            self._shelve_active_draft()
            self._loaded_baseline = ParkedDraftRepository.encode(order)
            self._current_order = order
            self._amendment_tracker.snapshot(order.items)
            self._notify_order_changed()
        return order

    def save_amendment(
        self, manager_pin: str | None = None, reason: str | None = None
    ) -> tuple[bool, str]:
        """Save amendments to an existing order and print amendment ticket.

        Uses the AmendmentTracker to detect added/removed items.
        Removing items requires manager PIN.

        Returns:
            (success, message, print_ok)
        """
        if self._current_order is None or self._current_order.id is None:
            return False, "لا يوجد طلب محفوظ للتعديل", False

        # Compute diff from snapshot — each change now carries product_id and notes.
        changes = self._amendment_tracker.diff(self._current_order.items)
        if not changes:
            return True, "لا توجد تغييرات", True

        # Build add/remove lists directly from the stable diff identity fields.
        # Look up unit_price for additions from the current in-memory order.
        current_by_key: dict = {
            (item.product_id, item.notes or ""): item
            for item in self._current_order.items
        }

        added_items: list[OrderItem] = []
        removed_items: list[OrderItem] = []
        for change in changes:
            pid = change["product_id"]
            notes = change["notes"]
            qty = int(change["quantity"])

            if change["action"] == "added":
                real_item = current_by_key.get((pid, notes))
                added_items.append(OrderItem(
                    product_id=pid,
                    product_name=change["product_name"],
                    unit_price=real_item.unit_price if real_item else 0.0,
                    quantity=qty,
                    notes=notes,
                ))
            elif change["action"] == "removed":
                removed_items.append(OrderItem(
                    product_id=pid,
                    product_name=change["product_name"],
                    unit_price=0,
                    quantity=qty,
                    notes=notes,
                ))

        if removed_items:
            # Removing anything from a saved order needs a manager PIN and a
            # reason, so reports can show who removed what and why.
            if not manager_pin:
                return False, MANAGER_PIN_REQUIRED_MSG, True
            if not (reason or "").strip():
                return False, REMOVAL_REASON_REQUIRED_MSG, True

        drafts = getattr(self, "_drafts", None)
        try:
            with drafts.transaction() if drafts else nullcontext():
                if drafts and self._active_draft_id is not None:
                    fresh = self._order_svc.get_order_by_id(self._current_order.id)
                    if fresh is None or drafts.encode(fresh) != self._loaded_baseline:
                        raise ValueError("تم تغيير الطلب المحفوظ؛ راجع حالته أولاً")
                    drafts.delete(self._draft_user_id, self._active_draft_id)
                saved = self._order_svc.amend_order(
                    self._current_order.id,
                    added_items,
                    removed_items,
                    manager_pin,
                    reason,
                )
        except PermissionError as exc:
            return False, str(exc), True
        except Exception as exc:
            return False, f"فشل في حفظ التعديل: {exc}", True

        # Reload from service so controller state matches what was persisted.
        self._current_order = saved
        self._loaded_baseline = ParkedDraftRepository.encode(saved)
        self._active_draft_id = None

        # Print amendment kitchen ticket (never blocks save — only informs)
        order_dict = self._order_to_dict(self._current_order)
        amendment_ok = bool(self._print.on_order_amended(order_dict, changes))

        # Clear tracker
        self._amendment_tracker.clear()

        logger.info("Amendment saved for order #%s", self._current_order.invoice_no)
        return True, "تم حفظ التعديل", amendment_ok

    # ------------------------------------------------------------------
    # 6. Cancel Order
    # ------------------------------------------------------------------

    def refund_order(
        self,
        order_id: int,
        manager_pin: str | None = None,
    ) -> tuple[bool, str]:
        """Refund a fully paid, completed order (requires manager PIN).

        Returns:
            (success, message)
        """
        try:
            current = self._auth_svc.get_current_user() if self._auth_svc else None
            user_id = current.id if current else None
            self._order_svc.refund_order(order_id, manager_pin, user_id=user_id)
        except Exception as exc:
            return False, str(exc)
        return True, "تم استرداد الطلب"

    def cancel_order(
        self,
        order_id: int,
        manager_pin: str | None = None,
        reason: str = "",
    ) -> tuple[bool, str]:
        """Cancel an order (requires manager PIN).

        Returns:
            (success, message)
        """
        try:
            cancelled = self._order_svc.cancel_order(
                order_id, manager_pin, reason
            )
        except Exception as exc:
            return False, str(exc)

        # Free table if dine-in
        if cancelled.order_type == OrderType.DINE_IN and cancelled.table_no:
            self._occupied_tables.pop(cancelled.table_no, None)
            self._notify_table_changed()

        # Clear current if it was this order
        if self._current_order and self._current_order.id == order_id:
            self._current_order = None
            self._notify_order_changed()

        return True, "تم إلغاء الطلب"

    # ------------------------------------------------------------------
    # 7. Discount
    # ------------------------------------------------------------------

    def apply_discount(
        self,
        value: float,
        discount_type: str,
        manager_pin: str | None = None,
    ) -> tuple[bool, str]:
        """Apply discount to the current order (requires manager PIN).

        Args:
            value: Discount amount (flat EGP) or percentage (0-100).
            discount_type: "flat" or "percent".
            manager_pin: Manager/admin PIN for authorization.
        """
        if self._current_order is None:
            return False, "لا يوجد طلب نشط"

        # H03: reject discount on paid active order
        if self._current_order.is_paid:
            return False, "لا يمكن تطبيق خصم على طلب مدفوع بالفعل"

        if self._current_order.id is not None:
            try:
                saved = self._order_svc.apply_discount(
                    self._current_order, value, discount_type, manager_pin
                )
                self._current_order = saved
                self._notify_order_changed()
            except (PermissionError, ValueError) as exc:
                return False, str(exc)
        else:
            # In-memory order: verify here (once) — service path not involved yet
            try:
                manager = self._order_svc._verify_manager_pin(manager_pin)
            except PermissionError as exc:
                return False, str(exc)

            before_discount = self._current_order.discount_amount
            before_total = self._current_order.total

            # B-05: single validated policy — no silent capping, no negatives
            try:
                self._current_order.discount_amount = compute_discount(
                    subtotal=self._current_order.subtotal,
                    value=value,
                    kind=discount_type,
                )
            except ValueError as exc:
                return False, str(exc)
            self._current_order.discount_type = discount_type
            self._recalc_totals()
            self._notify_order_changed()

            # B-03: audit every money-touching operation, even before first save
            self._order_svc.audit_svc.log(
                event_type=AuditEventType.DISCOUNT_APPLIED,
                user_id=manager.id,
                user_name=manager.display_name or manager.username or "",
                order_id=self._current_order.id,
                entity_type="order",
                entity_id=self._current_order.id,
                action=f"تطبيق خصم {discount_type}: {value}",
                before={"discount_amount": before_discount, "total": before_total},
                after={
                    "discount_amount": self._current_order.discount_amount,
                    "total": self._current_order.total,
                },
                details={
                    "discount_type": discount_type,
                    "value": value,
                    "discount_amount": self._current_order.discount_amount,
                },
            )

        label = f"{value}%" if discount_type == "percent" else f"{value} ج.م"
        return True, f"تم تطبيق خصم {label}"

    # ------------------------------------------------------------------
    # 8. Table State
    # ------------------------------------------------------------------

    def get_table_state(self) -> dict[int, str]:
        """Return occupied tables map: {table_no: order_ref}.

        Merges in-memory parked orders with DB-active orders.
        """
        # Recovered private drafts preserve the same parked-table indicator.
        state = dict(self._occupied_tables)
        for parked in self._parked_orders:
            if parked.order_type == OrderType.DINE_IN and parked.table_no:
                state[parked.table_no] = "parked"

        # Add from DB (active dine-in with tables)
        try:
            active = self._order_svc.get_active_by_type(OrderType.DINE_IN)
            for order in active:
                if order.table_no:
                    state[order.table_no] = f"#{order.invoice_no}"
        except Exception:
            # Checkup-Fix: fall back to the in-memory state, but log why the DB read failed.
            logger.warning("Loading active dine-in table state from DB failed", exc_info=True)

        return state

    def is_table_occupied(self, table_number: int) -> bool:
        """Check if a table is occupied (in-memory or DB)."""
        return table_number in self.get_table_state()

    # ------------------------------------------------------------------
    # Queries (for tracking view)
    # ------------------------------------------------------------------

    def get_active_orders(self) -> list[Order]:
        """Return all active orders.

        Opportunistically closes takeaway orders whose pickup window elapsed so
        the live board self-cleans on every refresh (no background job needed).
        """
        try:
            self._order_svc.auto_complete_expired_takeaways()
        except Exception as exc:
            logger.error("Auto-close takeaways failed: %s", exc)
        return self._order_svc.get_active_orders()

    def get_active_by_type(self, order_type: str) -> list[Order]:
        """Return active orders filtered by type."""
        return self._order_svc.get_active_by_type(OrderType(order_type))

    def get_order_history(self, date_str: str | None = None) -> list[Order]:
        """Finished orders (completed + cancelled) for today — the archive."""
        return self._order_svc.get_order_history(date_str)

    @property
    def current_order(self) -> Order | None:
        """The currently active order (may be unsaved)."""
        return self._current_order

    # ------------------------------------------------------------------
    # Reprint
    # ------------------------------------------------------------------

    def reprint_receipt(self, order_id: int) -> bool:
        """Print a marked copy of any saved order without changing its state."""
        if type(order_id) is not int or order_id <= 0:
            raise ValueError("رقم الطلب غير صحيح")
        actor = self._auth_svc.get_current_user()
        if actor is None:
            raise ValueError("يجب تسجيل الدخول أولاً")
        order = self._order_svc.get_order_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")
        order_dict = self._order_to_dict(order)
        order_dict.update(is_copy=True, is_paid=order.is_paid,
                          status=order.status.value, created_at=order.created_at)
        printed = False
        try:
            printed = bool(self._print.reprint_receipt(order_dict, self._cashier_slot))
        except Exception:
            logger.exception("Receipt reprint failed for order %s", order_id)
        finally:
            self._order_svc.audit_svc.log(
                event_type=AuditEventType.RECEIPT_REPRINTED,
                user_id=actor.id, user_name=actor.display_name or actor.username,
                order_id=order.id, entity_type="order", entity_id=order.id,
                action="إعادة طباعة نسخة" if printed else "فشل إعادة طباعة نسخة",
                details={"printed": printed, "cashier_slot": self._cashier_slot,
                         "invoice_no": order.invoice_no, "is_copy": True},
            )
        return printed

    def reprint_kitchen_ticket(self, order_id: int) -> bool:
        """Send a saved order to the kitchen printer again, marked as a reprint.

        Recovery path when the kitchen ticket failed at confirm time: the order
        is saved, so the cashier must be able to resend it once the printer is back.
        """
        if type(order_id) is not int or order_id <= 0:
            raise ValueError("رقم الطلب غير صحيح")
        actor = self._auth_svc.get_current_user()
        if actor is None:
            raise ValueError("يجب تسجيل الدخول أولاً")
        order = self._order_svc.get_order_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")
        if order.status == OrderStatus.CANCELLED:
            raise ValueError("لا يمكن إرسال طلب ملغي إلى المطبخ")
        order_dict = self._order_to_dict(order)
        order_dict["is_reprint"] = True
        printed = pending = False
        try:
            resend = getattr(self._print, "resend_kitchen_ticket", None)
            if resend is None:
                printed = bool(self._print.on_order_created(order_dict))
            else:
                status = resend(order_dict)
                printed = status == "printed"
                pending = status == "pending"
        except RuntimeError as exc:
            if str(exc) == "busy":
                raise ValueError("تذكرة هذا الطلب قيد الطباعة الآن — انتظر لحظة ثم تحقق من المطبخ") from exc
            logger.exception("Kitchen ticket reprint failed for order %s", order_id)
        except Exception:
            logger.exception("Kitchen ticket reprint failed for order %s", order_id)
        finally:
            self._order_svc.audit_svc.log(
                event_type=AuditEventType.KITCHEN_TICKET_REPRINTED,
                user_id=actor.id, user_name=actor.display_name or actor.username,
                order_id=order.id, entity_type="order", entity_id=order.id,
                action="إعادة طباعة تذكرة المطبخ" if printed else "فشل إعادة طباعة تذكرة المطبخ",
                details={"printed": printed, "pending": pending, "invoice_no": order.invoice_no},
            )
        if pending:
            raise ValueError("طابعة المطبخ بطيئة — التذكرة قيد الإرسال، تحقق من المطبخ بعد لحظات")
        return printed

    def print_trip_slips(self, order_ids: list[int]) -> list[int]:
        """Print each order's delivery receipt for the driver (trip sent out).

        Read-only: nothing is marked paid and no money or order state
        changes; cash is still handed in at trip settlement. The slip is a
        normal receipt (no COPY / UNPAID label). Each print is audited, and
        a printer failure on one order never stops the others. Returns the
        order ids whose slip could not be printed.
        """
        actor = self._auth_svc.get_current_user()
        failed: list[int] = []
        for oid in order_ids:
            order = None
            printed = False
            try:
                order = self._order_svc.get_order_by_id(oid)
                if order is None:
                    raise ValueError("الطلب غير موجود")
                printed = bool(self._print.on_order_completed(
                    {**self._order_to_dict(order), "driver_slip": True}, self._cashier_slot))
            except Exception:
                logger.exception("Trip slip failed for order %s", oid)
            if not printed:
                failed.append(oid)
            if order is not None and actor is not None:
                try:
                    self._order_svc.audit_svc.log(
                        event_type=AuditEventType.RECEIPT_REPRINTED,
                        user_id=actor.id, user_name=actor.display_name or actor.username,
                        order_id=order.id, entity_type="order", entity_id=order.id,
                        action="طباعة ورقة السائق" if printed else "فشل طباعة ورقة السائق",
                        details={"printed": printed, "trip_slip": True,
                                 "invoice_no": order.invoice_no},
                    )
                except Exception:
                    logger.exception("Trip slip audit failed for order %s", oid)
        return failed

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _recalc_totals(self) -> None:
        """Recalculate current order subtotal and total."""
        if self._current_order is None:
            return
        self._current_order.recalculate()

    def _order_to_dict(self, order: Order) -> dict[str, Any]:
        """Convert Order to dict for printing templates."""
        return {
            "id": order.id,
            "invoice_no": order.invoice_no,
            "order_type": order.order_type.value if order.order_type else "dine_in",
            "table_no": order.table_no or "",
            "cashier_name": order.created_by_name or "",
            "cashier_slot": order.cashier_slot or self._cashier_slot,
            "customer_name": order.customer_name or "",
            "customer_phone": order.customer_phone or "",
            "customer_address": order.customer_address or "",
            "customer_zone": order.customer_zone or "",
            "driver_name": getattr(order, "driver_name", ""),
            "delivery_fee": order.delivery_fee or 0,
            "service_amount": getattr(order, "service_amount", 0),
            "subtotal": order.subtotal or 0,
            "discount_amount": order.discount_amount or 0,
            "total": order.total or 0,
            "online_fee": order.online_fee or 0,
            "tip_amount": order.tip_amount or 0,
            "created_at": order.created_at,
            "payment_method": order.payment_method.value if order.payment_method else "",
            "amount_paid": order.amount_paid or 0,
            "change_given": order.change_given or 0,
            "items": [
                {
                    "product_name": item.product_name,
                    "quantity": item.quantity,
                    "unit_price": item.unit_price,
                    "total_price": item.unit_price * item.quantity,
                    "notes": item.notes or "",
                }
                for item in order.items
            ],
        }

    def _notify_order_changed(self) -> None:
        self._autosave_draft()
        if self._on_order_changed:
            self._on_order_changed()

    def _autosave_draft(self) -> None:
        """Keep the cart on disk so a crash or power cut never loses it (N13).

        A new, unconfirmed cart gets its own durable draft as soon as it has an
        item; every later change updates that draft. After a restart the cart is
        in the cashier's parked list. ``confirm_order`` deletes the draft in the
        same transaction that creates the order, so a recovered cart can never
        be confirmed twice. A saved order that is only being viewed or paid is
        not drafted; its edits are drafted once it was parked and resumed.
        """
        order = self._current_order
        if self._drafts is None or order is None:
            return
        db = getattr(self._drafts, "_db", None)
        # A busy database must not hold the cashier: wait at most 0.3 s, the
        # next change of the cart saves it again.
        wait = db.busy_timeout(300) if hasattr(db, "busy_timeout") else nullcontext()
        try:
            with wait:
                self._write_draft(order)
        except Exception:
            # The cart stays usable in memory; only its crash copy is behind.
            logger.exception("Autosaving the cart draft failed")

    def _write_draft(self, order: Order) -> None:
        if self._active_draft_id is not None:
            with self._drafts.transaction():
                if order.id is None and not order.items:
                    # An emptied cart is nothing to recover.
                    self._drafts.delete(self._draft_user_id, self._active_draft_id)
                    self._active_draft_id = None
                else:
                    self._drafts.save(self._draft_user_id, order, self._active_draft_id, self._loaded_baseline)
        elif order.id is None and order.items:
            with self._drafts.transaction():
                self._active_draft_id = self._drafts.save(self._draft_user_id, order, None, None)

    def _shelve_active_draft(self) -> None:
        """Move a drafted cart to the parked list before another order replaces it.

        Its draft is already on disk; listing it keeps it visible instead of
        silently replacing the cart the cashier was building.
        """
        if self._drafts is None or self._active_draft_id is None or self._current_order is None:
            self._active_draft_id = None
            return
        self._autosave_draft()
        if self._active_draft_id is not None:
            self._parked_ids.append(self._active_draft_id)
            self._parked_orders.append(self._current_order)
            self._notify_parked_changed()
        self._active_draft_id = None

    def _discard_active_draft(self) -> None:
        """Drop the draft of a cart the cashier cleared on purpose."""
        if self._drafts is None or self._active_draft_id is None:
            return
        try:
            with self._drafts.transaction():
                self._drafts.delete(self._draft_user_id, self._active_draft_id)
        except Exception:
            logger.exception("Deleting the discarded cart draft failed")
        self._active_draft_id = None

    def _notify_parked_changed(self) -> None:
        if self._on_parked_changed:
            self._on_parked_changed()

    def _notify_table_changed(self) -> None:
        if self._on_table_state_changed:
            self._on_table_state_changed()

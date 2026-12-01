"""
Order service — full order lifecycle management.

create → validate → save → amend → complete → cancel
All business rules enforced here. Never in repositories or UI.

Status transitions are centralized through change_order_status() which
atomically updates the order AND inserts an OrderStatusHistory record.
"""

from __future__ import annotations

import datetime
import logging
from typing import TYPE_CHECKING

from broast_pos.config import MAX_ITEM_QUANTITY
from broast_pos.core.models.audit import AuditEventType
from broast_pos.core.models.order import (
    Order,
    OrderItem,
    OrderStatus,
    OrderType,
    PaymentMethod,
)
from broast_pos.core.policies.discount import compute_discount, rescale_discount
from broast_pos.core.policies.input_values import MAX_TIP_EGP, money_field, unit_count
from broast_pos.core.services.audit_service import AuditService
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.order_repository import OrderRepository
from broast_pos.data.repositories.order_status_history_repository import (
    OrderStatusHistoryRepository,
)

if TYPE_CHECKING:
    from broast_pos.core.services.auth_service import AuthService
    from broast_pos.core.services.cashier_session_service import CashierSessionService
    from broast_pos.core.services.financial_service import FinancialService
    from broast_pos.data.repositories.product_repository import ProductRepository

logger = logging.getLogger(__name__)

# Lazy imports to avoid circular deps — loaded only when ledger is wired in.
_LEDGER_IMPORTS_DONE = False

# ---------------------------------------------------------------------------
# Valid status transitions — the only allowed forward progressions.
# ---------------------------------------------------------------------------
# Common transitions valid for ALL order types
_ALLOWED_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.NEW:              {OrderStatus.PREPARING, OrderStatus.CANCELLED},
    OrderStatus.PREPARING:        {OrderStatus.READY, OrderStatus.CANCELLED},
    OrderStatus.READY:            {OrderStatus.COMPLETED, OrderStatus.CANCELLED},
    OrderStatus.OUT_FOR_DELIVERY: {OrderStatus.DELIVERED},
    OrderStatus.DELIVERED:        {OrderStatus.COMPLETED},
    OrderStatus.COMPLETED:        set(),
    OrderStatus.CANCELLED:        set(),
}

# Extra transitions allowed ONLY for delivery orders (B-06).
# A delivery order can go to OUT_FOR_DELIVERY from any pre-dispatch state.
_DELIVERY_EXTRA: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.NEW:      {OrderStatus.OUT_FOR_DELIVERY},
    OrderStatus.PREPARING:{OrderStatus.OUT_FOR_DELIVERY},
    OrderStatus.READY:    {OrderStatus.OUT_FOR_DELIVERY},
}


def _allowed_targets(order: Order) -> set[OrderStatus]:
    """Return the set of valid target statuses for this order's current state."""
    base = set(_ALLOWED_TRANSITIONS.get(order.status, set()))
    if order.order_type == OrderType.DELIVERY:
        base |= _DELIVERY_EXTRA.get(order.status, set())
    return base


class OrderService:
    """Business logic for the full order lifecycle."""

    def __init__(
        self,
        order_repo: OrderRepository | None = None,
        audit_repo: AuditRepository | None = None,
        auth_service: AuthService | None = None,
        financial_service: FinancialService | None = None,
        payment_coordinator: object | None = None,
        status_history_repo: OrderStatusHistoryRepository | None = None,
        audit_service: AuditService | None = None,
        session_service: CashierSessionService | None = None,
        ledger_repo=None,           # CashLedgerRepository (Phase 3)
        cashier_session_repo=None,  # CashierSessionRepository (Phase 3)
        delivery_repo=None,         # DeliveryRepository (C4)
        product_repo: ProductRepository | None = None,
    ) -> None:
        self._orders = order_repo or OrderRepository()
        # bearbeitet: dieselbe DB-Verbindung wie die Repos, um Order+Ledger atomar zu kapseln
        self._db = self._orders._db
        self._audit = audit_repo or AuditRepository()
        self._auth = auth_service
        self._financial = financial_service
        self._session_svc = session_service   # FR-SES-3: station routing
        self._status_history = status_history_repo or OrderStatusHistoryRepository()
        # B-03: _audit_svc is ALWAYS an AuditService — never None, never bypassed.
        self._audit_svc: AuditService = audit_service or AuditService(self._audit)
        if payment_coordinator is None:
            from broast_pos.features.order_lifecycle.payment_coordinator import (
                PaymentCoordinator,
            )
            payment_coordinator = PaymentCoordinator()
        self._payments = payment_coordinator
        # Phase 3: cash ledger wiring (optional — skipped if not injected)
        self._ledger = ledger_repo      # CashLedgerRepository | None
        self._cashier_sessions = cashier_session_repo  # CashierSessionRepository | None
        self._delivery_repo = delivery_repo
        self._products = product_repo   # ProductRepository | None

    # ------------------------------------------------------------------
    # Accessors
    # ------------------------------------------------------------------

    @property
    def audit_svc(self) -> AuditService:
        """Public accessor for the audit service (used by controllers)."""
        return self._audit_svc

    def can_transition(self, order: Order, new_status: OrderStatus) -> bool:
        """Read-only check: would new_status be a legal transition for order?

        Lets a caller validate a whole batch of orders before writing
        anything (H13), without going through change_order_status's
        side effects.
        """
        return new_status in _allowed_targets(order)

    # ------------------------------------------------------------------
    # Create order
    # ------------------------------------------------------------------

    def create_order(
        self,
        order: Order,
        cashier_id: int,
        cashier_name: str,
    ) -> Order:
        """Validate → assign invoice → save → record initial status history → return.

        Caller must check shift is active before calling.
        Returns:
            Saved order with id and invoice_no set.
        Raises:
            ValueError: if validation fails or no active shift.
        """
        # Guard: shift must be active
        if self._financial is None:
            raise ValueError("Financial service not configured")
        shift = self._financial.ensure_shift_active()

        # FR-SES-3: station routing (service layer, not UI)
        # Only enforced when CashierSessionService is wired in.
        if self._session_svc is not None:
            self._enforce_station_routing(
                order=order,
                day_id=shift.id,
                cashier_id=cashier_id,
            )

        # Validate business rules
        self._validate_order(order)

        # Counter and order are one unit. Restore the retryable draft on failure,
        # including ids assigned before a later item or commit failure.
        from copy import deepcopy

        draft_state = deepcopy(order.__dict__)
        try:
            with self._db.transaction():
                # Assign shift + invoice + cashier info
                order.shift_id = shift.id
                order.invoice_no = self._financial.get_next_invoice_number()
                order.created_by_id = cashier_id
                order.created_by_name = cashier_name
                order.status = OrderStatus.NEW

                # Compute totals
                order.subtotal = sum(item.total_price for item in order.items)
                self._compute_total(order)

                # B-02: Delivery orders MUST have a payment_method — default to CASH.
                # This closes the bug where NULL payment_method caused settle_trip
                # to always report cash_collected = 0.
                if order.order_type == OrderType.DELIVERY:
                    if order.payment_method is None:
                        order.payment_method = PaymentMethod.CASH
                    if order.payment_method == PaymentMethod.ONLINE:
                        # Pre-paid online: mark as paid atomically inside this save.
                        # No secondary complete_order() call is required or allowed.
                        order.is_paid = True
                        order.amount_paid = order.total
                        order.paid_at = datetime.datetime.now().isoformat()

                # Persist
                saved = self._orders.save(order)

                # Record initial status history
                try:
                    with self._db.transaction():
                        self._status_history.record_transition(
                            order_id=saved.id,
                            old_status=None,
                            new_status=OrderStatus.NEW.value,
                            changed_by_id=cashier_id,
                            changed_by_name=cashier_name,
                        )
                except Exception:
                    # Checkup-Fix: History failure must not block order creation, but log it.
                    logger.warning("Status-history record failed for new order %s", saved.id, exc_info=True)

                return saved
        except BaseException:
            order.__dict__.clear()
            order.__dict__.update(draft_state)
            raise

    # ------------------------------------------------------------------
    # Centralized status transition (THE authoritative status change path)
    # ------------------------------------------------------------------

    def change_order_status(
        self,
        order_id: int,
        new_status: OrderStatus,
        changed_by_id: int | None = None,
        changed_by_name: str | None = None,
        reason: str | None = None,
        allow_unpaid_complete: bool = False,
    ) -> Order:
        """Validate, apply, and record a status transition.

        This is the ONLY correct way to change an order's status after creation.
        It guarantees that every transition is:
          1. Validated against the allowed transition map (order-type-aware).
          2. Persisted to the orders table.
          3. Recorded in order_status_history.

        Args:
            order_id: Target order.
            new_status: Desired status.
            changed_by_id: Actor's user ID (optional).
            changed_by_name: Actor's display name (optional).
            reason: Optional explanation (required for CANCELLED).

        Raises:
            ValueError: if order not found or transition is invalid.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError(f"الطلب #{order_id} غير موجود")

        old_status = order.status
        # B-06: use order-type-aware transition check
        allowed = _allowed_targets(order)
        if new_status not in allowed:
            raise ValueError(
                f"لا يمكن الانتقال من '{old_status.value}' إلى '{new_status.value}'"
                f" (نوع الطلب: {order.order_type.value})"
            )

        order.status = new_status
        # bearbeitet (Checkup-Fix): Abschluss einer noch unbezahlten Order fail-closed.
        # Früher wurde hier still is_paid=True + amount_paid=total gesetzt, OHNE
        # Ledger-Eintrag -> Umsatz ohne Kassendeckung. Jetzt entscheidet die Policy.
        if new_status == OrderStatus.COMPLETED and not order.is_paid:
            self._apply_unpaid_completion_policy(order, allow_unpaid_complete)

        saved = self._orders.save(order)

        # Record history — log on failure, never silently ignore
        try:
            self._status_history.record_transition(
                order_id=order_id,
                old_status=old_status.value,
                new_status=new_status.value,
                changed_by_id=changed_by_id,
                changed_by_name=changed_by_name,
                reason=reason,
            )
        except Exception as exc:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "Failed to record status history for order #%s: %s", order_id, exc
            )

        return saved

    def _apply_unpaid_completion_policy(
        self, order: Order, allow_unpaid_complete: bool
    ) -> None:
        """Decide what happens when an order reaches COMPLETED while unpaid.

        Context:
          - This runs INSIDE change_order_status, the authoritative status path.
          - The cash of a legitimate unpaid completion (delivery trip settlement)
            is booked separately at the trip level via remit_trip_cash — NOT as a
            per-order SALE_CASH entry here. So this method must never create a
            ledger entry; it only reconciles the order's own paid-state fields.
          - `allow_unpaid_complete` is True only for callers that have already
            guaranteed the cash side (delivery settlement). For everyone else it
            is False, meaning "this order has no cash backing".

        Args:
            order: The order being transitioned to COMPLETED (not yet saved).
            allow_unpaid_complete: Whether the caller authorized unpaid completion.

        Raises:
            ValueError: when completion is not authorized (fail-closed).
        """
        # bearbeitet (Checkup-Fix): fail-closed, kein Ledger-Schreibzugriff.
        if not allow_unpaid_complete:
            raise ValueError("لا يمكن إكمال طلب غير مدفوع")
        order.is_paid = True
        if not order.amount_paid:
            order.amount_paid = order.total
        if not order.paid_at:
            order.paid_at = datetime.datetime.now().isoformat()

    # ------------------------------------------------------------------
    # Amend order (edit saved order)
    # ------------------------------------------------------------------

    def amend_order(
        self,
        order_id: int,
        added_items: list[OrderItem],
        removed_items: list[OrderItem],
        manager_pin: str | None = None,
        reason: str | None = None,
    ) -> Order:
        """Edit a saved order — add or remove items.

        Adding items: free.
        Removing items: requires manager PIN and (when called from the UI)
        a reason; the approving manager and the reason are written to the
        audit log for every removed item.

        Returns:
            Updated order.
        Raises:
            ValueError: if order not found or not editable.
            PermissionError: if removing items without valid manager PIN.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")

        if order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED, OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED):
            raise ValueError("لا يمكن تعديل طلب في هذه الحالة (مكتمل، ملغي، أو خارج للتوصيل)")

        # H03: a paid order must never change total after payment — a
        # takeaway order stays ACTIVE (not COMPLETED) while already paid,
        # so the status check above does not catch this on its own.
        if order.is_paid:
            raise ValueError("لا يمكن تعديل طلب مدفوع بالفعل")

        # Removing items requires manager override
        for item in removed_items:
            unit_count(item.quantity)
        self._check_items_available(added_items)
        if removed_items:
            if not manager_pin:
                raise PermissionError("يجب إدخال PIN المدير لحذف عنصر")
            manager = self._verify_manager_pin(manager_pin)
            reason_text = (reason or "").strip()
            # B-03: Audit each removal through AuditService (correct path)
            for item in removed_items:
                self._audit_svc.log_from_user(
                    event_type=AuditEventType.ITEM_REMOVED,
                    actor=manager,
                    order_id=order_id,
                    entity_type="order",
                    entity_id=order_id,
                    action=f"حذف عنصر: {item.product_name} ×{item.quantity}",
                    details={
                        "product_id": item.product_id,
                        "product_name": item.product_name,
                        "quantity": item.quantity,
                        "unit_price": item.unit_price,
                        "reason": reason_text,
                        "approved_by_id": manager.id,
                        "approved_by_name": manager.display_name or manager.username,
                    },
                )

        # Apply removals as quantity deltas, keyed on (product_id, notes) so that
        # lines with the same product but different notes are addressed independently.
        if removed_items:
            remove_deltas: dict[tuple[int, str], int] = {}
            for removed in removed_items:
                key = (removed.product_id, removed.notes or "")
                remove_deltas[key] = remove_deltas.get(key, 0) + removed.quantity
            new_items: list[OrderItem] = []
            for item in order.items:
                key = (item.product_id, item.notes or "")
                delta = min(item.quantity, remove_deltas.get(key, 0))
                remove_deltas[key] = remove_deltas.get(key, 0) - delta
                if delta:
                    new_qty = item.quantity - delta
                    if new_qty > 0:
                        # Partial reduction — keep the line with the lower qty.
                        new_items.append(OrderItem(
                            id=item.id,
                            product_id=item.product_id,
                            product_name=item.product_name,
                            unit_price=item.unit_price,
                            quantity=new_qty,
                            notes=item.notes,
                        ))
                    # else: fully removed — do not add to new_items
                else:
                    new_items.append(item)
            order.items = new_items

        # Add new items (prices locked at this moment) — check availability first
        self._check_items_available(added_items)
        order.items.extend(added_items)

        # Recalculate totals. An existing discount is re-validated against the
        # new subtotal so removing items can never push the total below zero.
        old_subtotal = order.subtotal
        order.subtotal = sum(item.total_price for item in order.items)
        if order.discount_amount:
            order.discount_amount = rescale_discount(
                order.discount_amount, order.discount_type, old_subtotal, order.subtotal,
            )
            if order.discount_amount <= 0:
                order.discount_type = None
        self._compute_total(order)

        # Persist
        return self._orders.save(order)

    # ------------------------------------------------------------------
    # Complete order (payment)
    # ------------------------------------------------------------------

    def complete_order(
        self,
        order_id: int,
        payment_method: PaymentMethod,
        amount_received: float = 0.0,
        actor_id: int | None = None,
        actor_name: str = "نظام",
        finalize: bool = True,
        tip_amount: float = 0.0,
    ) -> Order:
        """Record payment and (optionally) mark order as completed.

        Args:
            actor_id, actor_name: The cashier (or system) that triggered completion.
                Defaults to "نظام" for backward-compat, but callers should pass real actor.
            finalize: When True (default) the order is closed (status COMPLETED).
                When False the payment is recorded but the order stays active —
                used for takeaway, which is paid up front yet kept on the live
                board until the pickup window elapses (then auto-closed).
            tip_amount: M8 — gratuity handed over on top of the bill. Counted
                towards the cash tendered/change calculation, but never added
                to `order.total`, so it never appears in a revenue report. A
                cash tip is recorded as its own TIP_CASH ledger entry.
        Raises:
            ValueError: if order not found, already completed, or invalid payment.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")

        if order.status == OrderStatus.COMPLETED:
            raise ValueError("الطلب مكتمل بالفعل")

        if order.status == OrderStatus.CANCELLED:
            raise ValueError("لا يمكن دفع طلب ملغي")

        # Guard (H08): reject payment on a closed shift/day
        if self._financial is not None and order.shift_id:
            shift = None
            if hasattr(self._financial, "get_shift_by_id"):
                shift = self._financial.get_shift_by_id(order.shift_id)
            else:
                fin_repo = getattr(self._financial, "_financial", self._financial)
                if hasattr(fin_repo, "get_by_id"):
                    shift = fin_repo.get_by_id(order.shift_id)
            if shift is not None and not shift.is_active:
                raise ValueError("لا يمكن الدفع على وردية مغلقة")

        # H03: guard against unsupported re-payment on a paid active order
        # (e.g. a takeaway paid with finalize=False). Only an exact retry
        # (same method + same amount) is idempotent — a network retry or
        # double-click should not error the cashier. Any other re-payment
        # attempt is rejected; no reconciliation workflow exists yet.
        if order.is_paid:
            same_method = (order.payment_method == payment_method)
            same_amount = (abs((order.amount_paid or 0) - amount_received) < 0.001)
            if same_method and same_amount:
                return order  # exact retry — nothing to do
            if not same_method:
                raise ValueError(
                    "لا يمكن تغيير طريقة الدفع لطلب مدفوع — لا توجد عملية تسوية"
                )
            raise ValueError(
                "الطلب مدفوع بالفعل — لا يمكن إعادة المعالجة بمبلغ مختلف"
            )

        tip_amount = money_field(tip_amount, field_name="الإكرامية", max_egp=MAX_TIP_EGP)

        # Item 8: the online-payment fee depends on the method chosen now, so
        # fix the method first and recompute the bill (fee goes into total).
        order.payment_method = payment_method
        self._compute_total(order)

        payment = self._payments.calculate(
            total=order.total + tip_amount,
            method=payment_method,
            amount_paid=amount_received,
            order_type=order.order_type,
        )
        if not payment.is_valid:
            raise ValueError(payment.error)

        order.payment_method = payment.method
        order.amount_paid = payment.amount_paid
        order.change_given = payment.change_given
        order.tip_amount = tip_amount
        order.is_paid = True
        order.paid_at = datetime.datetime.now().isoformat()

        old_status = order.status
        if finalize:
            order.status = OrderStatus.COMPLETED

        # bearbeitet: Order-Speicherung + Kassen-Ledger-Eintrag atomar kapseln,
        # damit eine bezahlte Order niemals ohne passenden SALE_CASH-Eintrag committet wird.
        with self._db.transaction():
            saved = self._orders.save(order)

            # Phase 3: Create SALE_CASH ledger entry for cash payments (ADR-1).
            # Non-cash (visa/online) do NOT enter the physical drawer (FR-CASH-4).
            # The money arrives now regardless of finalize, so the entry is always
            # recorded at payment time.
            if self._ledger is not None and payment_method == PaymentMethod.CASH:
                self._create_sale_cash_entry(
                    order=saved,
                    actor_id=actor_id,
                    shift_id=saved.shift_id,
                    cashier_id=actor_id,
                )
                if tip_amount > 0:
                    self._create_tip_cash_entry(
                        order=saved,
                        actor_id=actor_id,
                        shift_id=saved.shift_id,
                        cashier_id=actor_id,
                        amount_egp=tip_amount,
                    )

        # Record status history only when the order is actually closed here.
        # Non-critical → kept outside the money transaction (best-effort).
        if finalize:
            try:
                self._status_history.record_transition(
                    order_id=order_id,
                    old_status=old_status.value,
                    new_status=OrderStatus.COMPLETED.value,
                    changed_by_id=actor_id,
                    changed_by_name=actor_name,
                )
            except Exception:
                # Checkup-Fix: non-fatal status-history write, but log it.
                logger.warning("Status-history record failed on completion", exc_info=True)

        return saved

    def complete_order_split(
        self,
        order_id: int,
        parts: list[dict],
        cash_received: float | None = None,
        actor_id: int | None = None,
        actor_name: str = "نظام",
        finalize: bool = True,
    ) -> Order:
        """Pay one order with several methods (mixed payment / split bill).

        ``parts`` is a list of ``{"method": "cash"|"visa"|"online", "amount": EGP}``.
        The amounts must add up to the order total exactly. ``cash_received``
        is the cash handed over for the cash parts (defaults to exactly the
        cash share); anything above the cash share is returned as change.
        Only the cash share enters the cash drawer ledger.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")
        if order.status == OrderStatus.COMPLETED:
            raise ValueError("الطلب مكتمل بالفعل")
        if order.status == OrderStatus.CANCELLED:
            raise ValueError("لا يمكن دفع طلب ملغي")
        if order.is_paid:
            raise ValueError("الطلب مدفوع بالفعل")
        if order.order_type == OrderType.DELIVERY:
            raise ValueError("الدفع المختلط غير متاح لطلبات التوصيل")
        if self._financial is not None and order.shift_id:
            shift = None
            if hasattr(self._financial, "get_shift_by_id"):
                shift = self._financial.get_shift_by_id(order.shift_id)
            else:
                fin_repo = getattr(self._financial, "_financial", self._financial)
                if hasattr(fin_repo, "get_by_id"):
                    shift = fin_repo.get_by_id(order.shift_id)
            if shift is not None and not shift.is_active:
                raise ValueError("لا يمكن الدفع على وردية مغلقة")

        if not parts or len(parts) > 10:
            raise ValueError("يجب تحديد من 1 إلى 10 دفعات")
        by_method: dict[PaymentMethod, int] = {}
        for part in parts:
            try:
                method = PaymentMethod(part.get("method"))
                amount_pt = round(float(part.get("amount")) * 100)
            except (ValueError, TypeError) as exc:
                raise ValueError("بيانات الدفع غير صحيحة") from exc
            if amount_pt <= 0:
                raise ValueError("كل دفعة يجب أن تكون أكبر من صفر")
            if not self._payments.is_method_allowed(order.order_type, method):
                raise ValueError("طريقة الدفع غير مسموح بها لهذا النوع من الطلبات")
            by_method[method] = by_method.get(method, 0) + amount_pt
        total_pt = round(order.total * 100)
        if sum(by_method.values()) != total_pt:
            raise ValueError("مجموع الدفعات لا يساوي إجمالي الطلب")

        cash_pt = by_method.get(PaymentMethod.CASH, 0)
        received_pt = cash_pt if cash_received is None else round(float(cash_received) * 100)
        if received_pt < cash_pt:
            raise ValueError("النقد المستلم أقل من حصة النقد")
        if received_pt > cash_pt and cash_pt == 0:
            raise ValueError("لا يوجد جزء نقدي لإرجاع باقي له")
        change_pt = received_pt - cash_pt

        # Order.payment_method keeps the dominant method (cash wins ties) so
        # code that only reads that column still behaves sensibly.
        dominant = max(by_method, key=lambda m: (by_method[m], m == PaymentMethod.CASH))
        order.payment_method = dominant
        order.amount_paid = round((total_pt - cash_pt + received_pt) / 100, 2)
        order.change_given = round(change_pt / 100, 2)
        order.is_paid = True
        order.paid_at = datetime.datetime.now().isoformat()
        old_status = order.status
        if finalize:
            order.status = OrderStatus.COMPLETED

        with self._db.transaction():
            saved = self._orders.save(order)
            for method, amount_pt in by_method.items():
                self._db.execute(
                    "INSERT INTO order_payments (order_id, method, amount) VALUES (?, ?, ?)",
                    (saved.id, method.value, round(amount_pt / 100, 2)),
                )
            if self._ledger is not None and cash_pt > 0:
                self._create_sale_cash_entry(
                    order=saved, actor_id=actor_id, shift_id=saved.shift_id,
                    cashier_id=actor_id, amount_egp=cash_pt / 100,
                )
        if finalize:
            try:
                self._status_history.record_transition(
                    order_id=order_id, old_status=old_status.value,
                    new_status=OrderStatus.COMPLETED.value,
                    changed_by_id=actor_id, changed_by_name=actor_name,
                )
            except Exception:
                logger.warning("Status-history record failed on completion", exc_info=True)
        return saved

    def get_payment_parts(self, order_id: int) -> list[dict]:
        """Parts of a mixed payment ([] for a single-method order)."""
        rows = self._db.fetch_all(
            "SELECT method, amount FROM order_payments WHERE order_id = ? ORDER BY id",
            (order_id,),
        )
        return [{"method": r["method"], "amount": r["amount"]} for r in rows]

    # ------------------------------------------------------------------
    # Cancel order
    # ------------------------------------------------------------------

    def cancel_order(
        self,
        order_id: int,
        manager_pin: str | None = None,
        reason: str = "",
    ) -> Order:
        """Cancel an order — requires manager PIN + reason.

        M8: a COMPLETED order can also be cancelled through this same
        manager-gated path — it is then a post-completion refund/void
        rather than an in-flight cancellation. It still goes through the
        same PIN check, reason requirement, and (for a paid order) the
        same reversing ledger entry as any other cancellation; nothing
        about a completed order is exempt from those checks.

        Raises:
            ValueError: if order not found or not cancellable.
            PermissionError: if PIN is invalid.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")

        if order.status == OrderStatus.CANCELLED:
            raise ValueError("الطلب ملغي بالفعل")

        # Block cancellation of delivery in transit
        if order.status == OrderStatus.OUT_FOR_DELIVERY:
            raise ValueError("الطلب خارج للتوصيل - لا يمكن إلغاؤه")

        if not (reason or "").strip():
            raise ValueError("يجب إدخال سبب الإلغاء")

        manager = self._verify_manager_pin(manager_pin)

        old_status = order.status
        order.status = OrderStatus.CANCELLED
        order.cancelled_by_id = manager.id
        order.cancelled_by_name = manager.display_name
        order.cancel_reason = reason
        order.cancelled_at = datetime.datetime.now().isoformat()

        # bearbeitet: Stornierung + Kassen-Reversal atomar kapseln, damit eine
        # stornierte bezahlte Order niemals ohne passenden REVERSAL-Eintrag committet.
        with self._db.transaction():
            saved = self._orders.save(order)

            # C6: Write REVERSAL entry if cancelling a paid order with cash in drawer
            if order.is_paid and self._ledger is not None:
                self._create_cancel_reversal_entry(order, manager.id, reason)

        # C4: If order was assigned to an unsettled delivery trip, remove it
        if self._delivery_repo is not None:
            try:
                trip = self._delivery_repo.get_trip_for_order(order_id)
                if trip and not trip.is_settled:
                    self._delivery_repo.remove_order_from_trip(trip.id, order_id)
            except Exception:
                # Checkup-Fix: detaching the cancelled order from its trip is best-effort.
                logger.warning("Removing cancelled order %s from trip failed", order_id, exc_info=True)

        # Record status history
        try:
            self._status_history.record_transition(
                order_id=order_id,
                old_status=old_status.value,
                new_status=OrderStatus.CANCELLED.value,
                changed_by_id=manager.id,
                changed_by_name=manager.display_name,
                reason=reason,
            )
        except Exception:
            # Checkup-Fix: non-fatal status-history write on cancel, but log it.
            logger.warning("Status-history record failed on cancellation of order %s", order_id, exc_info=True)

        # M8: a cancellation of an already-COMPLETED order is a post-completion
        # refund/void, not an in-flight cancel — flagged in the audit details
        # so the audit log can tell the two apart without a new event type.
        was_completed = old_status == OrderStatus.COMPLETED
        # B-03: Audit trail — always via AuditService (never direct repo)
        self._audit_svc.log(
            event_type=AuditEventType.ORDER_CANCELLED,
            user_id=manager.id,
            user_name=manager.display_name or manager.username or "",
            order_id=order_id,
            entity_type="order",
            entity_id=order_id,
            action="استرجاع طلب مكتمل" if was_completed else "إلغاء الطلب",
            reason=reason,
            before={"status": old_status.value, "total": order.total},
            after={"status": OrderStatus.CANCELLED.value},
            details={"reason": reason, "was_completed": was_completed},
        )

        return saved

    # ------------------------------------------------------------------
    # Refund order (N9/N14)
    # ------------------------------------------------------------------

    def refund_order(
        self,
        order_id: int,
        manager_pin: str | None = None,
        user_id: int | None = None,
    ) -> Order:
        """Full-order refund — requires manager/admin PIN.

        Only a fully paid, completed, not-yet-refunded order can be refunded.
        Reverses the cash-ledger effect (SALE_CASH + TIP_CASH entries, if any),
        marks the order is_refunded=True, and writes an ORDER_REFUNDED audit entry.
        For non-cash orders (VISA/ONLINE) no ledger entries are created since
        those payment methods never entered the physical cash drawer.

        All changes are atomic: a failure rolls back everything.

        Raises:
            ValueError: order not found, not paid, not completed, or already refunded.
            PermissionError: invalid or missing manager PIN.
        """
        import datetime as _dt

        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
        )

        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError(f"الطلب #{order_id} غير موجود")

        if not order.is_paid:
            raise ValueError("لا يمكن استرداد طلب غير مدفوع — فقط الطلبات المدفوعة قابلة للاسترداد")

        if order.status != OrderStatus.COMPLETED:
            raise ValueError(
                f"لا يمكن استرداد طلب بحالة '{order.status.value}' — يجب أن يكون الطلب مكتملاً"
            )

        if order.is_refunded:
            raise ValueError(f"الطلب #{order.invoice_no} مُسترد بالفعل في {order.refunded_at}")

        manager = self._verify_manager_pin(manager_pin)

        now = _dt.datetime.now().isoformat()
        order.is_refunded = True
        order.refunded_at = now

        with self._db.transaction():
            saved = self._orders.save(order)

            # Reverse cash-ledger entries only for cash payments.
            # VISA/ONLINE payments never enter the physical drawer (FR-CASH-4).
            if self._ledger is not None and order.payment_method == PaymentMethod.CASH:
                sale_entry = self._ledger.get_entry_by_order(order.id, LedgerEntryType.SALE_CASH)
                if sale_entry is not None:
                    target_session_id = self._resolve_refund_session_id(sale_entry)
                    if target_session_id is None:
                        raise ValueError(
                            f"لا يمكن استرداد الطلب #{order.invoice_no} — لا توجد وردية "
                            "صندوق مفتوحة لتسجيل المبلغ المرتجع"
                        )
                    self._ledger.append(CashLedgerEntry(
                        id=None,
                        day_id=sale_entry.day_id,
                        session_id=target_session_id,
                        entry_type=LedgerEntryType.REFUND,
                        amount_pt=-abs(sale_entry.amount_pt),
                        order_id=order.id,
                        reverses_entry_id=sale_entry.id,
                        actor_id=manager.id,
                        approved_by=manager.id,
                        reason=f"استرداد طلب #{order.invoice_no}",
                        created_at=now,
                    ))

                tip_entry = self._ledger.get_entry_by_order(order.id, LedgerEntryType.TIP_CASH)
                if tip_entry is not None:
                    target_session_id = self._resolve_refund_session_id(tip_entry)
                    if target_session_id is None:
                        raise ValueError(
                            f"لا يمكن استرداد إكرامية الطلب #{order.invoice_no} — لا توجد وردية "
                            "صندوق مفتوحة"
                        )
                    self._ledger.append(CashLedgerEntry(
                        id=None,
                        day_id=tip_entry.day_id,
                        session_id=target_session_id,
                        entry_type=LedgerEntryType.REFUND,
                        amount_pt=-abs(tip_entry.amount_pt),
                        order_id=order.id,
                        reverses_entry_id=tip_entry.id,
                        actor_id=manager.id,
                        approved_by=manager.id,
                        reason=f"استرداد إكرامية طلب #{order.invoice_no}",
                        created_at=now,
                    ))

            self._audit_svc.log(
                event_type=AuditEventType.ORDER_REFUNDED,
                user_id=manager.id,
                user_name=manager.display_name or manager.username or "",
                order_id=order_id,
                entity_type="order",
                entity_id=order_id,
                action="استرداد طلب مكتمل",
                details={
                    "invoice_no": order.invoice_no,
                    "total": order.total,
                    "tip_amount": order.tip_amount,
                    "payment_method": order.payment_method.value if order.payment_method else None,
                    "approved_by_id": manager.id,
                    "approved_by_name": manager.display_name or manager.username,
                    "cashier_id": user_id,
                    "refunded_at": now,
                },
            )

        return saved

    # ------------------------------------------------------------------
    # Apply discount
    # ------------------------------------------------------------------

    def apply_discount(
        self,
        order: Order,
        value: float,
        discount_type: str,
        manager_pin: str | None = None,
    ) -> Order:
        """Apply discount to order — requires manager PIN.

        Args:
            value: discount amount (flat EGP) or percentage (0-100).
            discount_type: "flat" or "percent".

        Raises:
            PermissionError: if PIN is invalid.
            ValueError: if discount_type is invalid, value ≤ 0, flat > subtotal,
                        or percent > 100.
        """
        if order.is_paid:
            raise ValueError("لا يمكن تطبيق خصم على طلب مدفوع بالفعل")

        manager = self._verify_manager_pin(manager_pin)

        before_total = order.total
        before_discount = order.discount_amount

        # B-05: single validated policy — no more silent capping, no negatives
        order.discount_amount = compute_discount(
            subtotal=order.subtotal,
            value=value,
            kind=discount_type,
        )
        order.discount_type = discount_type
        self._compute_total(order)

        saved = self._orders.save(order)

        # B-03: Audit trail — always via AuditService
        self._audit_svc.log(
            event_type=AuditEventType.DISCOUNT_APPLIED,
            user_id=manager.id,
            user_name=manager.display_name or manager.username or "",
            order_id=order.id,
            entity_type="order",
            entity_id=order.id,
            action=f"تطبيق خصم {discount_type}: {value}",
            before={"discount_amount": before_discount, "total": before_total},
            after={"discount_amount": order.discount_amount, "total": order.total},
            details={
                "discount_type": discount_type,
                "value": value,
                "discount_amount": order.discount_amount,
            },
        )

        return saved

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    def get_order_by_id(self, order_id: int) -> Order | None:
        """Fetch a single order."""
        return self._orders.get_by_id(order_id)

    def get_order_by_table(self, table_number: int) -> Order | None:
        """Load the active dine-in order for a table."""
        return self._orders.get_by_table(table_number)

    def change_table(self, order_id: int, new_table_number: int) -> Order:
        """Move a saved dine-in order to a different (free) table.

        Returns:
            Updated order.
        Raises:
            ValueError: if the order is missing/not dine-in/closed, or the
                        target table is already taken by another open order.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")
        if order.order_type != OrderType.DINE_IN:
            raise ValueError("نقل الطاولة متاح لطلبات الصالة فقط")
        if order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED):
            raise ValueError("لا يمكن نقل طاولة طلب مكتمل أو ملغي")
        if new_table_number == order.table_no:
            return order
        table_limit = self._table_count()
        if not 1 <= new_table_number <= table_limit:
            raise ValueError(f"رقم الطاولة يجب أن يكون بين 1 و {table_limit}")

        # Reject if the target table is held by a different open order
        existing = self._orders.get_by_table(new_table_number)
        if existing is not None and existing.id != order_id:
            raise ValueError("الطاولة مشغولة بطلب آخر")

        order.table_no = new_table_number
        return self._orders.save(order)

    def convert_order_type(
        self,
        order_id: int,
        new_type: str,
        actor,
        table_no: int | None = None,
        customer_phone: str | None = None,
        customer_name: str | None = None,
        customer_address: str | None = None,
        zone_id: int | None = None,
    ) -> Order:
        """Batch 7 (item 8): change an open order to another type.

        Any type to any type. The data the new type needs must be supplied
        (dine-in: table, delivery: phone + address + zone, pickup: phone).
        The delivery fee always comes from the zone row, never from the client.
        Refused for paid, closed, dispatched or trip-assigned orders.
        """
        try:
            target = OrderType(new_type)
        except ValueError:
            raise ValueError("نوع الطلب غير صالح")
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")
        if order.order_type == target:
            raise ValueError("الطلب من نفس النوع بالفعل")
        if order.status in (OrderStatus.COMPLETED, OrderStatus.CANCELLED,
                            OrderStatus.OUT_FOR_DELIVERY, OrderStatus.DELIVERED):
            raise ValueError("لا يمكن تغيير نوع طلب مكتمل أو ملغي أو خارج للتوصيل")
        if order.is_paid:
            raise ValueError("لا يمكن تغيير نوع طلب مدفوع بالفعل")
        on_trip = self._db.fetch_one(
            "SELECT 1 FROM delivery_trip_orders WHERE order_id = ? LIMIT 1", (order_id,)
        )
        if on_trip is not None:
            raise ValueError("الطلب مسند لسائق، افصله من الرحلة أولاً")

        before = {
            "order_type": order.order_type.value, "table_no": order.table_no,
            "delivery_fee": order.delivery_fee, "total": order.total,
        }
        phone = (customer_phone or order.customer_phone or "").strip()
        address = (customer_address or order.customer_address or "").strip()
        if target == OrderType.DINE_IN:
            limit = self._table_count()
            if not table_no or not 1 <= int(table_no) <= limit:
                raise ValueError(f"رقم الطاولة يجب أن يكون بين 1 و {limit}")
            existing = self._orders.get_by_table(int(table_no))
            if existing is not None and existing.id != order_id:
                raise ValueError("الطاولة مشغولة بطلب آخر")
            order.table_no = int(table_no)
        else:
            order.table_no = None
        if target == OrderType.DELIVERY:
            if not phone:
                raise ValueError("يجب إدخال رقم الهاتف للتوصيل")
            if not address:
                raise ValueError("يجب إدخال العنوان للتوصيل")
            zone = self._db.fetch_one(
                "SELECT name, delivery_fee FROM zones WHERE id = ? AND is_active = 1", (zone_id,)
            ) if zone_id else None
            if zone is None:
                raise ValueError("يجب اختيار منطقة التوصيل")
            order.customer_zone = zone["name"]
            order.delivery_fee = float(zone["delivery_fee"])
            if order.payment_method is None:
                order.payment_method = PaymentMethod.CASH
        else:
            order.delivery_fee = 0.0
            order.customer_zone = None
            if target == OrderType.PICKUP and not phone:
                raise ValueError("يجب إدخال رقم الهاتف للاستلام")
        if target in (OrderType.DELIVERY, OrderType.PICKUP):
            order.customer_phone = phone
            order.customer_address = address if target == OrderType.DELIVERY else order.customer_address
            if customer_name is not None:
                order.customer_name = customer_name
        order.order_type = target
        self._compute_total(order)
        saved = self._orders.save(order)
        self._audit_svc.log_from_user(
            event_type=AuditEventType.ORDER_TYPE_CONVERTED,
            actor=actor,
            order_id=order_id,
            entity_type="order",
            entity_id=order_id,
            action=f"تحويل نوع الطلب إلى {target.value}",
            before=before,
            after={"order_type": target.value, "table_no": saved.table_no,
                   "delivery_fee": saved.delivery_fee, "total": saved.total},
        )
        return saved

    def get_active_orders(self) -> list[Order]:
        """All non-completed, non-cancelled orders."""
        return self._orders.get_active_orders()

    def get_active_by_type(self, order_type: OrderType) -> list[Order]:
        """Active orders filtered by type."""
        return self._orders.get_active_by_type(order_type)

    # Takeaway stays visible on the live board for this long after payment,
    # then auto-closes into history. Kept as a constant for easy tuning.
    TAKEAWAY_AUTO_CLOSE_MINUTES = 30

    def auto_complete_expired_takeaways(
        self, minutes: int | None = None
    ) -> list[int]:
        """Close paid takeaway orders whose pickup window has elapsed.

        Takeaway is paid up front but kept on the live board while the customer
        waits (~20-30 min). Once the window passes the order is treated as handed
        over and moved to history (status COMPLETED). The money was already
        recorded at payment time, so this only closes the order.

        Returns:
            The IDs of the orders that were closed.
        """
        if minutes is None:
            minutes = self.TAKEAWAY_AUTO_CLOSE_MINUTES
        cutoff = datetime.datetime.now() - datetime.timedelta(minutes=minutes)
        closed: list[int] = []
        for order in self._orders.get_active_by_type(OrderType.TAKEAWAY):
            # C1: NEVER auto-complete unpaid takeaway orders
            if not order.is_paid:
                continue
            ref = order.paid_at or order.created_at
            if not ref:
                continue
            try:
                ts = datetime.datetime.fromisoformat(ref)
            except (ValueError, TypeError):
                continue
            if ts > cutoff:
                continue
            old_status = order.status
            order.status = OrderStatus.COMPLETED
            self._orders.save(order)
            try:
                self._status_history.record_transition(
                    order_id=order.id,
                    old_status=old_status.value,
                    new_status=OrderStatus.COMPLETED.value,
                    changed_by_id=None,
                    changed_by_name="النظام (تلقائي)",
                )
            except Exception:
                # Checkup-Fix: non-fatal auto-complete status-history write, but log it.
                logger.warning("Status-history record failed on auto-complete", exc_info=True)
            closed.append(order.id)
        return closed

    def get_order_history(self, date_str: str | None = None) -> list[Order]:
        """Finished orders (completed + cancelled) for a date, newest first.

        Defaults to today. Powers the order archive ("سجل الأوردرات").
        """
        if date_str is None:
            date_str = datetime.date.today().isoformat()
        return self._orders.get_finished_for_date(date_str)

    def get_unassigned_deliveries(self) -> list[Order]:
        """Delivery orders not yet assigned to a driver."""
        return self._orders.get_unassigned_deliveries()

    def get_order_status_history(self, order_id: int) -> list:
        """Return the complete status timeline for an order."""
        return self._status_history.get_for_order(order_id)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _check_items_available(self, items: list[OrderItem]) -> None:
        """Validate unit counts even in legacy wiring without a catalogue."""
        for item in items:
            unit_count(item.quantity)
            if item.quantity > MAX_ITEM_QUANTITY:
                raise ValueError(
                    f"الكمية لا يمكن أن تتجاوز {MAX_ITEM_QUANTITY} للصنف الواحد"
                )
        if self._products is None:
            return
        for item in items:
            product = self._products.get_by_id(item.product_id)
            if product is None:
                raise ValueError(f"المنتج #{item.product_id} غير موجود")
            if not product.is_active:
                raise ValueError(f"المنتج '{product.name}' غير متاح حالياً")

    def _table_count(self) -> int:
        """Admin-configured table count (app_settings), default config.TABLE_COUNT."""
        from broast_pos.data.repositories.settings_repository import SettingsRepository

        return SettingsRepository(self._db).get_table_count()

    def _validate_order(self, order: Order) -> None:
        """Enforce business rules before saving."""
        if not order.items:
            raise ValueError("يجب إضافة عنصر واحد على الأقل")

        if order.order_type == OrderType.DINE_IN:
            if not order.table_no:
                raise ValueError("يجب اختيار رقم الطاولة")
            table_limit = self._table_count()
            if not 1 <= order.table_no <= table_limit:
                raise ValueError(f"رقم الطاولة يجب أن يكون بين 1 و {table_limit}")

        if order.order_type == OrderType.DELIVERY:
            if not order.customer_phone:
                raise ValueError("يجب إدخال رقم الهاتف للتوصيل")
            if not order.customer_address:
                raise ValueError("يجب إدخال العنوان للتوصيل")

        if order.order_type == OrderType.PICKUP:
            if not order.customer_phone:
                raise ValueError("يجب إدخال رقم الهاتف للاستلام")

        self._check_items_available(order.items)

    def _compute_total(self, order: Order) -> None:
        """total = subtotal + service - discount + delivery_fee

        Rounded to piasters (2 decimals) right away: leaving the raw float
        sum around lets binary rounding drift (e.g. 0.10 + 0.20) reject an
        exact cash payment later in PaymentCoordinator.calculate().
        """
        order.total = order.compute_total()

    def _verify_manager_pin(self, pin: str | None):
        """Hash PIN and verify against a manager/admin user.

        Returns the manager User object.
        Raises PermissionError if invalid.
        """
        if self._auth is None:
            raise PermissionError("Auth service not configured")
        if not pin:
            current_user = self._auth.get_current_user()
            if current_user and current_user.is_manager_or_above():
                return current_user
            raise PermissionError("يجب إدخال رمز PIN للمدير")
        manager = self._auth.verify_pin(pin)
        if manager is None:
            raise PermissionError("PIN غير صحيح أو ليس لديك صلاحية")
        return manager

    # ------------------------------------------------------------------
    # FR-SES-3: Station routing (service-layer enforcement, ADR-4)
    # ------------------------------------------------------------------

    def _enforce_station_routing(
        self,
        order: Order,
        day_id: int,
        cashier_id: int,
    ) -> None:
        """
        Require the creating user's own open cashier drawer, then enforce
        station routing rules (FR-SES-3):
          COUNTER  → dine_in, takeaway, pickup only
          DELIVERY → delivery only
          ALL      → any order type

        An order with no open drawer behind it can still be created and sent
        to the kitchen, but payment is later refused with no cash session to
        post to — so it is rejected here instead. This is only reached when
        ``CashierSessionService`` is wired in (every production composition);
        a caller running the service without one (legacy/unit-test wiring)
        never calls this method at all.
        """
        from broast_pos.core.models.cashier_session import Station

        all_sessions = self._session_svc.get_active_sessions(day_id)
        cashier_session = next(
            (s for s in all_sessions if s.user_id == cashier_id), None
        )

        if cashier_session is None:
            raise ValueError("يجب فتح درج الكاشير الخاص بك قبل إنشاء طلب")

        station = cashier_session.station
        order_type = order.order_type

        if station == Station.ALL:
            return  # ALL station: any order type allowed

        if station == Station.COUNTER:
            if order_type == OrderType.DELIVERY:
                raise ValueError(
                    "محطة الكاونتر لا يمكنها إنشاء طلبات ديليفري. "
                    "استخدم محطة الديليفري أو تواصل مع المدير."
                )

        if station == Station.DELIVERY:
            if order_type in (OrderType.DINE_IN, OrderType.TAKEAWAY, OrderType.PICKUP):
                raise ValueError(
                    f"محطة الديليفري لا يمكنها إنشاء طلبات {order_type.value}. "
                    "استخدم محطة الكاونتر أو 'كل الطلبات'."
                )

    # ------------------------------------------------------------------
    # Phase 3: Cash ledger helpers
    # ------------------------------------------------------------------

    def _create_cancel_reversal_entry(
        self, order: Order, actor_id: int, reason: str
    ) -> None:
        """C6/H10: Create a REVERSAL entry when a paid cash order is cancelled.

        Routes the outflow to the currently authorized (open) till, not the
        original sale's session blindly — that session may have closed and
        been counted since the sale, and a sealed historical count must
        never be rewritten. The entry still links back to the original sale
        via reverses_entry_id for the audit trail.
        """
        import datetime as _dt

        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
        )

        sale_entry = self._ledger.get_entry_by_order(order.id, LedgerEntryType.SALE_CASH)
        if sale_entry is None:
            return

        target_session_id = self._resolve_refund_session_id(sale_entry)
        if target_session_id is None:
            # H10: no open till to absorb the outflow — the cancellation
            # must fail outright (the caller wraps this in a transaction),
            # not silently cancel the order without ever posting a refund.
            raise ValueError(
                f"لا يمكن إلغاء الطلب #{order.invoice_no} — لا توجد وردية "
                "صندوق مفتوحة لتسجيل المبلغ المرتجع"
            )

        reversal_amount_pt = -abs(sale_entry.amount_pt)
        self._ledger.append(CashLedgerEntry(
            id=None,
            day_id=sale_entry.day_id,
            session_id=target_session_id,
            entry_type=LedgerEntryType.REVERSAL,
            amount_pt=reversal_amount_pt,
            order_id=order.id,
            reverses_entry_id=sale_entry.id,
            actor_id=actor_id,
            approved_by=actor_id,
            reason=f"الغاء طلب #{order.invoice_no}: {reason}",
            created_at=_dt.datetime.now().isoformat(),
        ))

    def _resolve_refund_session_id(self, sale_entry) -> int | None:
        """Pick the till that must absorb a cancellation refund outflow.

        Prefers the still-open session the original sale was recorded
        against. If that session has since closed, falls back to any
        currently open session on the same business day — same station
        first — so the sealed historical count is never touched.
        """
        if self._cashier_sessions is None:
            # Legacy mode (no session repo wired) — keep prior behaviour.
            return sale_entry.session_id

        original = self._cashier_sessions.get_by_id(sale_entry.session_id)
        if original is not None and original.is_open:
            return original.id

        open_sessions = self._cashier_sessions.get_open_sessions_for_day(sale_entry.day_id)
        if not open_sessions:
            return None

        if original is not None:
            same_station = next(
                (s for s in open_sessions if s.station == original.station), None
            )
            if same_station is not None:
                return same_station.id

        return open_sessions[0].id

    def _create_sale_cash_entry(
        self,
        order,
        actor_id: int | None,
        shift_id: int,
        cashier_id: int | None,
        amount_egp: float | None = None,
    ) -> None:
        """
        Append a SALE_CASH entry to the active cashier session's ledger.

        When CashierSessionRepository is wired (session mode), both a valid
        actor_id and an open session for that cashier are required — missing
        either raises ValueError and the caller's transaction rolls back.
        When the repo is not wired (legacy mode), the entry is skipped.

        Amount is in PIASTERS = round(total * 100).
        Called only for CASH payments from complete_order().
        """
        import datetime as _dt

        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
        )

        # Resolve session_id
        session_id: int | None = None
        if self._cashier_sessions is not None:
            # Session mode is active — actor_id is required.
            if cashier_id is None:
                raise ValueError(
                    "actor_id مطلوب لتسجيل دفع النقد في وضع الجلسة"
                )
            open_sessions = self._cashier_sessions.get_open_sessions_for_day(
                day_id=shift_id
            )
            cashier_session = next(
                (s for s in open_sessions if s.user_id == cashier_id), None
            )
            if cashier_session is None:
                raise ValueError(
                    f"لا توجد جلسة مفتوحة للكاشير #{cashier_id} — لا يمكن تسجيل الدفع"
                )
            session_id = cashier_session.id

        if session_id is None:
            # Legacy mode (no session repo wired) — skip ledger entry.
            return

        amount_pt = round((order.total if amount_egp is None else amount_egp) * 100)
        self._ledger.append(CashLedgerEntry(
            id=None,
            day_id=shift_id,
            session_id=session_id,
            entry_type=LedgerEntryType.SALE_CASH,
            amount_pt=amount_pt,
            order_id=order.id,
            actor_id=actor_id or cashier_id or 0,
            created_at=_dt.datetime.now().isoformat(),
        ))

    def _create_tip_cash_entry(
        self,
        order,
        actor_id: int | None,
        shift_id: int,
        cashier_id: int | None,
        amount_egp: float,
    ) -> None:
        """M8: append a TIP_CASH entry — the cash gratuity physically sits in
        the same drawer as the sale, but is a distinct entry_type so revenue
        queries (which filter on SALE_CASH) never include it.

        Mirrors `_create_sale_cash_entry`'s session resolution; see there for
        the session-mode/legacy-mode rules.
        """
        import datetime as _dt

        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
        )

        session_id: int | None = None
        if self._cashier_sessions is not None:
            if cashier_id is None:
                raise ValueError(
                    "actor_id مطلوب لتسجيل دفع النقد في وضع الجلسة"
                )
            open_sessions = self._cashier_sessions.get_open_sessions_for_day(
                day_id=shift_id
            )
            cashier_session = next(
                (s for s in open_sessions if s.user_id == cashier_id), None
            )
            if cashier_session is None:
                raise ValueError(
                    f"لا توجد جلسة مفتوحة للكاشير #{cashier_id} — لا يمكن تسجيل الدفع"
                )
            session_id = cashier_session.id

        if session_id is None:
            return

        self._ledger.append(CashLedgerEntry(
            id=None,
            day_id=shift_id,
            session_id=session_id,
            entry_type=LedgerEntryType.TIP_CASH,
            amount_pt=round(amount_egp * 100),
            order_id=order.id,
            actor_id=actor_id or cashier_id or 0,
            created_at=_dt.datetime.now().isoformat(),
        ))

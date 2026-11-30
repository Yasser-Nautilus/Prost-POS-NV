"""
Delivery service — driver lifecycle, trip management, and settlement.

Drivers: check-in → available → dispatched → returned → settled.
Orders can be reassigned between drivers mid-transit.
Settlement = cashier confirms cash handover after driver returns.

Status changes now route through OrderService.change_order_status() so that
every transition is recorded in order_status_history.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from broast_pos.core.clock import restaurant_today
from broast_pos.core.models.audit import AuditEventType
from broast_pos.core.models.delivery import (
    DeliveryTrip,
    DriverAttendance,
    DriverStatus,
)
from broast_pos.core.models.order import OrderStatus, OrderType
from broast_pos.core.models.user import User
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.delivery_repository import DeliveryRepository
from broast_pos.data.repositories.order_repository import OrderRepository
from broast_pos.data.repositories.user_repository import UserRepository

logger = logging.getLogger(__name__)  # FIX: war undefiniert im reassign except-Block


class DeliveryService:
    """Business logic for driver management and delivery trips."""

    def __init__(
        self,
        delivery_repo: DeliveryRepository | None = None,
        order_repo: OrderRepository | None = None,
        user_repo: UserRepository | None = None,
        audit_repo: AuditRepository | None = None,
        order_service=None,    # Optional[OrderService] — avoids circular import
        settlement_svc=None,   # Optional[DriverSettlementService] — B-07
    ) -> None:
        self._delivery = delivery_repo or DeliveryRepository()
        self._orders = order_repo or OrderRepository()
        self._users = user_repo or UserRepository()
        self._audit = audit_repo or AuditRepository()
        self._order_svc = order_service    # Used for status transitions + history
        self._settlement_svc = settlement_svc  # B-07: creates driver_settlements record

    def set_order_service(self, order_service) -> None:
        """Inject OrderService after construction to break circular dependency.

        Called from main.py instead of direct private attribute assignment.
        """
        self._order_svc = order_service

    # ------------------------------------------------------------------
    # Internal helper: change order status (with history recording)
    # ------------------------------------------------------------------

    def _change_order_status(
        self,
        order_id: int,
        new_status: OrderStatus,
        changed_by_name: str = "نظام",
        reason: str | None = None,
    ) -> None:
        """Route status changes through OrderService (the authoritative path).

        B-06: No silent fallback. If OrderService is not injected or raises,
        the error propagates so the caller knows the transition failed.
        """
        if self._order_svc is None:
            raise RuntimeError(
                "OrderService not injected into DeliveryService — "
                "cannot change order status without it"
            )
        # bearbeitet (Checkup-Fix): Trip-Settlement bucht Bargeld separat über
        # remit_trip_cash, daher darf eine noch unbezahlte Order hier abgeschlossen
        # werden — explizit autorisiert statt still im OrderService.
        self._order_svc.change_order_status(
            order_id=order_id,
            new_status=new_status,
            changed_by_id=None,
            changed_by_name=changed_by_name,
            reason=reason,
            allow_unpaid_complete=(new_status == OrderStatus.COMPLETED),
        )

    # ------------------------------------------------------------------
    # Driver lifecycle
    # ------------------------------------------------------------------

    def is_driver_day_settled(self, driver_id: int) -> bool:
        """Batch 7 (item 11): True once the driver's end-of-day settlement for
        the CURRENT working day is done. A settled driver cannot be checked in
        again or get new orders that day: his day total is already paid out, and
        anything added afterwards would never be settled."""
        db = self._delivery._db
        shift = db.fetch_one(
            "SELECT id, COALESCE(business_date, substr(opened_at,1,10)) AS bdate "
            "FROM shifts WHERE is_active = 1 AND closed_at IS NULL ORDER BY id DESC LIMIT 1"
        )
        if shift is None:
            return False
        row = db.fetch_one(
            "SELECT 1 FROM driver_business_day_closures WHERE driver_id = ? AND day_id = ? "
            "UNION ALL "
            "SELECT 1 FROM driver_day_closures d JOIN cash_transactions c ON c.id = d.expense_id "
            "WHERE d.driver_id = ? AND c.shift_id = ? LIMIT 1",
            (driver_id, shift["id"], driver_id, shift["id"]),
        )
        return row is not None

    def check_in_driver(self, driver_id: int) -> DriverAttendance:
        """Mark a driver as available for today's shift.

        Creates an attendance record with check_in_at = now.
        """
        if self.is_driver_day_settled(driver_id):
            raise ValueError("تمت تسوية هذا السائق لنهاية اليوم، لا يمكن تسجيل حضوره مرة أخرى اليوم")
        return self._delivery.check_in(driver_id)

    def check_out_driver(self, driver_id: int) -> None:
        """Mark a driver as off-duty.

        Sets check_out_at on the open attendance record.
        Raises:
            ValueError: if driver is out on a trip that has not returned yet,
                or has unsettled trips.
        """
        if self.is_driver_out(driver_id):
            raise ValueError(
                "لا يمكن تسجيل خروج السائق — هو في رحلة توصيل ولم يرجع بعد"
            )
        unsettled = self.get_unsettled_trips(driver_id)
        if unsettled:
            raise ValueError(
                "لا يمكن تسجيل خروج السائق — يوجد رحلات غير محسوبة"
            )
        self._delivery.check_out_driver(driver_id)

    def check_out_all_drivers(self) -> int:
        """Automatic check-out of every driver at day close.

        Close-day guards already guarantee no driver is in transit and no
        returned trip is unsettled, so nobody is left mid-trip.
        """
        return self._delivery.check_out_all_drivers()

    def get_active_drivers(self) -> list[User]:
        """Return only checked-in (available) drivers for the dispatch list."""
        return self._delivery.get_active_drivers()

    def get_all_drivers(self) -> list[User]:
        """Return all registered active drivers (cashier_slot is None)."""
        return self._users.get_drivers()

    # ------------------------------------------------------------------
    # Trip management
    # ------------------------------------------------------------------

    def get_trip(self, trip_id: int) -> DeliveryTrip | None:
        """Get a delivery trip by its ID."""
        return self._delivery.get_by_id(trip_id)

    def get_driver_status(self, driver_id: int) -> DriverStatus:
        """Return the authoritative driver status from the repository.

        Public wrapper so controllers/bridge do not need to reach into
        private ``_delivery`` attribute directly.
        """
        return self._delivery.get_driver_status(driver_id)

    def create_trip(
        self,
        driver_id: int,
        order_ids: list[int],
    ) -> DeliveryTrip:
        """Create a new delivery trip with selected orders.

        Backend is the authoritative enforcer of these rules — the
        frontend filter in DeliveryView.tsx is UX sugar only.

        Raises:
            ValueError: if no orders provided, driver is unavailable,
                        or any order is already on an unsettled trip.
        """
        if not order_ids:
            raise ValueError("يجب اختيار طلب واحد على الأقل")

        # ── Guard 0 (batch 7, item 11): end-of-day settlement already done ──
        if self.is_driver_day_settled(driver_id):
            raise ValueError("تمت تسوية هذا السائق لنهاية اليوم، لا يمكن إسناد طلبات جديدة له")

        # ── Guard 1: driver must be available ────────────────────────────
        status = self._delivery.get_driver_status(driver_id)
        if status == DriverStatus.OUT:
            raise ValueError(
                "السائق في رحلة توصيل حالياً — لا يمكن تعيينه لرحلة أخرى"
            )
        if status == DriverStatus.CHECKED_OUT:
            raise ValueError(
                "السائق غير مسجل حضور — يجب تسجيل الحضور أولاً"
            )

        if len(set(order_ids)) != len(order_ids):
            raise ValueError("لا يمكن تكرار الطلب داخل الرحلة")

        # A created-but-undispatched trip still reserves its driver.
        if any(t.driver_id == driver_id for t in self._delivery.get_created_trips()):
            raise ValueError("السائق لديه رحلة قيد التجهيز بالفعل")

        driver = self._users.get_by_id(driver_id)
        if driver is None or not driver.is_active:
            raise ValueError("السائق غير موجود أو غير مفعل")

        # ── Guard 2: validate all orders exist and are unassigned ─────────
        for oid in order_ids:
            order = self._orders.get_by_id(oid)
            if order is None:
                raise ValueError(f"الطلب #{oid} غير موجود")
            if order.order_type != OrderType.DELIVERY:
                raise ValueError(f"الطلب #{oid} ليس طلب توصيل")
            if order.status in (OrderStatus.CANCELLED, OrderStatus.COMPLETED):
                raise ValueError(f"الطلب #{oid} غير صالح للتوصيل")
            existing_trip = self._delivery.get_trip_for_order(oid)
            if existing_trip is not None:
                raise ValueError(
                    f"الطلب #{oid} مسند بالفعل لرحلة أخرى غير مسواة"
                )

        # Get driver display name
        driver_name = driver.display_name if driver else f"سائق #{driver_id}"

        trip = self._delivery.create_trip(driver_id, order_ids, driver_name)

        # Audit event
        try:
            self._audit.log(
                event_type=AuditEventType.TRIP_CREATED,
                user_id=driver_id,
                user_name=driver_name,
                details={
                    "trip_id": trip.id,
                    "order_ids": order_ids,
                    "order_count": len(order_ids),
                },
                entity_type="trip",
                entity_id=trip.id,
            )
        except Exception:
            # Checkup-Fix: audit write is best-effort, but log the failure.
            logger.debug("Audit log for new trip %s failed", trip.id, exc_info=True)

        return trip

    def _resolve_transitionable_orders(
        self, trip: DeliveryTrip, from_statuses: set[OrderStatus], new_status: OrderStatus,
    ) -> list[int]:
        """H13: Pre-validate every order on the trip before anything is written.

        Orders not currently in from_statuses are left alone (unchanged
        legacy behaviour — e.g. an order already past this stage). Any
        order that IS in from_statuses but whose transition to new_status
        is not legal raises immediately, before the trip timestamp or any
        other order has been touched.
        """
        if self._order_svc is None:
            raise RuntimeError(
                "OrderService not injected into DeliveryService — "
                "cannot change order status without it"
            )
        to_transition: list[int] = []
        for oid in trip.order_ids:
            order = self._orders.get_by_id(oid)
            if order is None or order.status not in from_statuses:
                continue
            if not self._order_svc.can_transition(order, new_status):
                raise ValueError(
                    f"لا يمكن الانتقال من '{order.status.value}' إلى "
                    f"'{new_status.value}' للطلب #{oid} — تم إلغاء العملية بالكامل"
                )
            to_transition.append(oid)
        return to_transition

    def mark_dispatched(self, trip_id: int) -> DeliveryTrip:
        """Record that the driver has left with the orders.

        Updates all orders on the trip to OUT_FOR_DELIVERY status.
        B-06: Accepts orders in NEW, PREPARING, or READY state
              (not just NEW) so KDS workflows don’t block dispatch.

        H13: Every order's transition is validated up front, then the trip
        timestamp and all order transitions are written in one database
        transaction — a failure on any order rolls back everything,
        including the trip timestamp and any earlier order in the batch.

        Raises:
            ValueError: if trip not found, already dispatched, or any
                        status transition is invalid.
        """
        trip = self._delivery.get_trip_by_id(trip_id)
        if trip is None:
            raise ValueError("الرحلة غير موجودة")
        if trip.is_dispatched:
            raise ValueError("الرحلة تم إرسالها بالفعل")

        _dispatchable = {OrderStatus.NEW, OrderStatus.PREPARING, OrderStatus.READY}
        to_dispatch = self._resolve_transitionable_orders(
            trip, _dispatchable, OrderStatus.OUT_FOR_DELIVERY,
        )

        with self._delivery._db.transaction():
            self._delivery.mark_dispatched(trip_id)
            for oid in to_dispatch:
                self._change_order_status(
                    order_id=oid,
                    new_status=OrderStatus.OUT_FOR_DELIVERY,
                    changed_by_name=trip.driver_name or "سائق",
                )

        # Audit event
        try:
            self._audit.log(
                event_type=AuditEventType.TRIP_DISPATCHED,
                user_id=trip.driver_id or 0,
                user_name=trip.driver_name or "",
                details={"trip_id": trip_id, "order_count": len(trip.order_ids)},
                entity_type="trip",
                entity_id=trip_id,
            )
        except Exception:
            # Checkup-Fix: audit write is best-effort, but log the failure.
            logger.debug("Audit log for trip %s failed (dispatch)", trip_id, exc_info=True)

        updated_trip = self._delivery.get_trip_by_id(trip_id)
        return updated_trip or trip

    def mark_returned(self, trip_id: int) -> DeliveryTrip:
        """Record that the driver has returned from the trip.

        Updates all orders on the trip to DELIVERED status.

        H13: Every order's transition is validated up front, then the trip
        timestamp and all order transitions are written in one database
        transaction — a failure on any order rolls back everything,
        including the trip timestamp and any earlier order in the batch.

        Raises:
            ValueError: if trip not found or not dispatched.
        """
        trip = self._delivery.get_trip_by_id(trip_id)
        if trip is None:
            raise ValueError("الرحلة غير موجودة")
        if not trip.is_dispatched:
            raise ValueError("لا يمكن تسجيل العودة — الرحلة لم ترسل بعد")
        if trip.is_returned:
            raise ValueError("الرحلة مسجلة عودة بالفعل")

        to_deliver = self._resolve_transitionable_orders(
            trip, {OrderStatus.OUT_FOR_DELIVERY}, OrderStatus.DELIVERED,
        )

        with self._delivery._db.transaction():
            self._delivery.mark_returned(trip_id)
            for oid in to_deliver:
                self._change_order_status(
                    order_id=oid,
                    new_status=OrderStatus.DELIVERED,
                    changed_by_name=trip.driver_name or "سائق",
                )

        # Audit event
        try:
            self._audit.log(
                event_type=AuditEventType.TRIP_RETURNED,
                user_id=trip.driver_id or 0,
                user_name=trip.driver_name or "",
                details={"trip_id": trip_id},
                entity_type="trip",
                entity_id=trip_id,
            )
        except Exception:
            # Checkup-Fix: audit write is best-effort, but log the failure.
            logger.debug("Audit log for trip %s failed", trip_id, exc_info=True)

        updated_trip = self._delivery.get_trip_by_id(trip_id)
        return updated_trip or trip

    # ------------------------------------------------------------------
    # Order reassignment (transfer between drivers)
    # ------------------------------------------------------------------

    def reassign_order(
        self,
        order_id: int,
        new_driver_id: int,
        new_driver_name: str,
    ) -> DeliveryTrip:
        """Transfer an order from one driver to another.

        - Removes order from old trip
        - Creates new trip for new driver
        - If old trip becomes empty, marks it cancelled

        Raises:
            ValueError: if order not found, not in a trip, or already settled.
        """
        order = self._orders.get_by_id(order_id)
        if order is None:
            raise ValueError("الطلب غير موجود")

        # Find the trip that currently contains this order
        old_trip = self._delivery.get_trip_for_order(order_id)
        if old_trip is None:
            raise ValueError("الطلب غير مسند لأي رحلة")
        if old_trip.is_settled:
            raise ValueError("لا يمكن نقل طلب من رحلة تم تسويتها")
        # H4: Block reassigning order if old trip is currently out in transit
        if old_trip.dispatched_at is not None and old_trip.returned_at is None:
            raise ValueError("لا يمكن نقل طلب من رحلة في الطريق حالياً — يجب انتظار عودة السائق")

        # Remove order from old trip
        old_trip.order_ids = [
            oid for oid in old_trip.order_ids if oid != order_id
        ]

        # If old trip is now empty, nullify it
        if not old_trip.order_ids:
            old_trip.returned_at = old_trip.returned_at or datetime.now().isoformat()
            old_trip.is_settled = True
            old_trip.cash_collected = 0.0
            old_trip.total_delivery_fees = 0.0
            self._delivery.mark_settled(old_trip.id, 0.0, 0.0)
        else:
            self._delivery._db.execute(
                "DELETE FROM delivery_trip_orders WHERE trip_id = ? AND order_id = ?",
                (old_trip.id, order_id)
            )
            self._delivery._db.commit()

        # Create a new trip for the new driver
        new_trip = self._delivery.create_trip(new_driver_id, [order_id], new_driver_name)

        # Update order's driver info
        order.driver_id = new_driver_id
        order.driver_name = new_driver_name
        self._orders.save(order)

        # H4 & H6: Audit reassign event
        try:
            self._audit.log(
                event_type="order_reassigned",
                user_id=new_driver_id,
                user_name=new_driver_name,
                order_id=order_id,
                entity_type="order",
                entity_id=order_id,
                action=f"نقل الطلب من السائق {old_trip.driver_name} الى {new_driver_name}",
                details={
                    "old_driver_id": old_trip.driver_id,
                    "old_driver_name": old_trip.driver_name,
                    "new_driver_id": new_driver_id,
                    "new_driver_name": new_driver_name,
                    "old_trip_id": old_trip.id,
                    "new_trip_id": new_trip.id,
                },
            )
        except Exception as exc:
            logger.warning("Failed to log order_reassigned audit: %s", exc)

        return new_trip

    # ------------------------------------------------------------------
    # Settlement
    # ------------------------------------------------------------------

    def _record_trip_history(self, trip, settled_by_id: int, settled_by_name: str) -> None:
        """Batch 9 item 10: a per-trip settlement also gets a history row."""
        svc = self._settlement_svc
        if svc is not None and hasattr(svc, "record_trip_settlement"):
            svc.record_trip_settlement(trip, settled_by_id, settled_by_name)

    def settle_trip(
        self,
        trip_id: int,
        settled_by_id: int = 0,
        settled_by_name: str = "نظام تسوية",
    ) -> DeliveryTrip:
        """Cashier confirms the per-trip cash handover after the driver returns.

        This settles ONLY this one trip (the running, per-trip handover):
          - Marks this trip as settled.
          - Completes this trip's orders (DELIVERED → COMPLETED).
          - Books this trip's cash into the ledger (when settlement_svc is wired).

        The end-of-day whole-day driver settlement is a separate path
        (DriverSettlementService.settle_driver), which only summarizes the day.

        Raises:
            ValueError: if trip not found, not returned, or already settled.
        """
        trip = self._delivery.get_trip_by_id(trip_id)
        if trip is None:
            raise ValueError("الرحلة غير موجودة")
        if not trip.is_returned:
            raise ValueError("لا يمكن التسوية — السائق لم يعد بعد")
        if trip.is_settled:
            raise ValueError("الرحلة تم تسويتها بالفعل")

        # Calculate financial snapshot for this trip only
        cash_total = 0.0
        fees_total = 0.0
        for oid in trip.order_ids:
            order = self._orders.get_by_id(oid)
            if not order or order.status == OrderStatus.CANCELLED:
                continue
            cash_total += order.cash_due_on_delivery
            fees_total += order.delivery_fee or 0.0

        # C3: Atomic execution - if remit_trip_cash or status change fails, do not mark settled
        db = getattr(self._delivery, "_db", None)
        if db is not None and hasattr(db, "transaction"):
            with db.transaction():
                if self._settlement_svc is not None:
                    self._settlement_svc.remit_trip_cash(trip, cash_total, settled_by_id)
                self._delivery.mark_settled(trip_id, cash_total, fees_total)
                self._record_trip_history(trip, settled_by_id, settled_by_name)
                for oid in trip.order_ids:
                    order = self._orders.get_by_id(oid)
                    if order and order.status == OrderStatus.DELIVERED:
                        self._change_order_status(
                            order_id=oid,
                            new_status=OrderStatus.COMPLETED,
                            changed_by_name="تسوية",
                        )
        else:
            if self._settlement_svc is not None:
                self._settlement_svc.remit_trip_cash(trip, cash_total, settled_by_id)
            self._delivery.mark_settled(trip_id, cash_total, fees_total)
            self._record_trip_history(trip, settled_by_id, settled_by_name)
            for oid in trip.order_ids:
                order = self._orders.get_by_id(oid)
                if order and order.status == OrderStatus.DELIVERED:
                    self._change_order_status(
                        order_id=oid,
                        new_status=OrderStatus.COMPLETED,
                        changed_by_name="تسوية",
                    )

        # Audit event
        try:
            self._audit.log(
                event_type=AuditEventType.TRIP_SETTLED,
                user_id=trip.driver_id or 0,
                user_name=trip.driver_name or "",
                details={
                    "trip_id": trip_id,
                    "cash_collected": cash_total,
                    "delivery_fees": fees_total,
                },
                entity_type="trip",
                entity_id=trip_id,
                after={"cash_collected": cash_total, "fees": fees_total},
            )
        except Exception:
            # Checkup-Fix: audit write is best-effort, but log the failure.
            logger.debug("Audit log for trip %s settlement failed", trip_id, exc_info=True)

        updated_trip = self._delivery.get_trip_by_id(trip_id)
        return updated_trip or trip

    def get_unsettled_trips(self, driver_id: int | None = None) -> list[DeliveryTrip]:
        """Returned trips awaiting settlement, optionally for one driver."""
        return self._delivery.get_unsettled_trips(driver_id)

    def get_active_trips(self) -> list[DeliveryTrip]:
        """All trips currently in transit (dispatched but not returned)."""
        return self._delivery.get_active_trips()

    def is_driver_out(self, driver_id: int) -> bool:
        """Return True if driver has an in-transit trip."""
        active = self._delivery.get_active_trips()
        return any(t.driver_id == driver_id for t in active)

    def get_trip_details(self, trip_id: int) -> dict | None:
        """Full trip details for settlement dialog.

        Returns dict with:
            trip_id, driver_name, dispatched_at, returned_at,
            orders: list of {invoice_no, customer_name, customer_address,
                             customer_zone, total, delivery_fee},
            total_order_value, total_delivery_fees
        """
        trip = self._delivery.get_trip_by_id(trip_id)
        if not trip:
            return None

        orders_data = []
        total_order = 0.0
        total_fees = 0.0
        cash_collected = 0.0

        for oid in trip.order_ids:
            order = self._orders.get_by_id(oid)
            if not order:
                continue
            fee = order.delivery_fee or 0.0
            total = order.total or 0.0
            total_order += total
            total_fees += fee
            collected = order.cash_due_on_delivery
            cash_collected += collected
            orders_data.append({
                "order_id": oid,
                "invoice_no": order.invoice_no,
                "customer_name": order.customer_name or "—",
                "customer_phone": order.customer_phone or "",
                "customer_address": order.customer_address or "—",
                "customer_zone": order.customer_zone or "",
                "total": total,
                "delivery_fee": fee,
                "payment_method": order.payment_method.value if order.payment_method else "cash",
                "collected": collected,
            })

        # Paid flags change at settlement; preserve the actual handover total.
        if trip.is_settled and trip.cash_collected is not None:
            cash_collected = trip.cash_collected

        return {
            "trip_id": trip.id,
            "driver_id": trip.driver_id,
            "driver_name": trip.driver_name or "—",
            "dispatched_at": str(trip.dispatched_at) if trip.dispatched_at else None,
            "returned_at": str(trip.returned_at) if trip.returned_at else None,
            "is_settled": trip.is_settled,
            "orders": orders_data,
            "total_order_value": total_order,
            "total_delivery_fees": total_fees,
            "cash_collected": cash_collected,
            "amount_to_hand_over": cash_collected,
        }

    def get_driver_attendance_today(self) -> list[dict]:
        """All attendance records for today — for the attendance panel."""
        try:
            records = self._delivery.get_attendance_for_date(restaurant_today().isoformat())
        except Exception:
            records = []
        result = []
        for rec in records:
            result.append({
                "driver_id": rec.driver_id,
                "check_in_at": str(rec.check_in_at) if rec.check_in_at else None,
                "check_out_at": str(rec.check_out_at) if rec.check_out_at else None,
            })
        return result

    # ------------------------------------------------------------------
    # End-of-day summaries
    # ------------------------------------------------------------------

    def get_all_drivers_daily_summary(
        self, target_date: date | None = None,
    ) -> list[dict]:
        """All drivers with trip count, order count, fees earned for a day.

        Returns:
            List of dicts: {driver_id, driver_name, trip_count,
                            order_count, total_fees}
        """
        target = target_date or date.today()
        return self._delivery.get_daily_summary(target.isoformat())

    def get_driver_stats(
        self, period: str = "day", on: date | None = None,
    ) -> list[dict]:
        """Deliveries and average trip minutes per driver for a day or month."""
        if period not in ("day", "month"):
            raise ValueError("الفترة غير صحيحة")
        d = on or date.today()
        if period == "day":
            start, end = d, d + timedelta(days=1)
        else:
            start = d.replace(day=1)
            end = (start.replace(year=start.year + 1, month=1) if start.month == 12
                   else start.replace(month=start.month + 1))
        return self._delivery.get_driver_stats(start.isoformat(), end.isoformat())

    def get_driver_daily_summary(
        self, driver_id: int, target_date: date | None = None,
    ) -> dict:
        """Single driver detail for a specific day.

        Returns:
            Dict: {driver_id, driver_name, trips, total_fees, total_cash}
        """
        target = target_date or date.today()
        trips = self._delivery.get_driver_trips_for_date(
            driver_id, target.isoformat()
        )

        total_fees = sum(t.total_delivery_fees or 0.0 for t in trips)
        total_cash = sum(t.cash_collected or 0.0 for t in trips)

        return {
            "driver_id": driver_id,
            "trip_count": len(trips),
            "order_count": sum(len(t.order_ids) for t in trips),
            "total_fees": total_fees,
            "total_cash": total_cash,
            "trips": trips,
        }

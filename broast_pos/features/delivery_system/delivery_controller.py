"""
Delivery system controller — orchestrates driver lifecycle and trip management.

Connects the Delivery View to DeliveryService + OrderService + PrintTriggers.
Handles: driver check-in/out, trip creation, dispatch, return, settlement,
and end-of-day driver summary.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from broast_pos.core.services.delivery_service import DeliveryService
from broast_pos.core.services.order_service import OrderService
from broast_pos.infrastructure.printing.print_triggers import PrintTriggers

logger = logging.getLogger(__name__)


class DeliveryController:
    """Orchestrates driver lifecycle and trip management.

    This is the single entry point for the Delivery View.
    """

    def __init__(
        self,
        delivery_service: DeliveryService,
        order_service: OrderService,
        print_triggers: PrintTriggers,
        cashier_slot: int = 1,
        settlement_service=None,  # Optional[DriverSettlementService]
    ) -> None:
        self._delivery_svc = delivery_service
        self._order_svc = order_service
        self._print = print_triggers
        self._cashier_slot = cashier_slot
        self._settlement_svc = settlement_service  # injected from main.py

        # B-07: inject order_svc into settlement_svc so it can complete orders
        if settlement_service is not None and order_service is not None:
            if not getattr(settlement_service, "_order_svc", None):
                settlement_service._order_svc = order_service

        # B-07: inject settlement_svc into delivery_svc so settle_trip() can
        # create a driver_settlements record (unifying both settlement paths)
        if settlement_service is not None:
            delivery_service._settlement_svc = settlement_service

        # UI callbacks
        self._on_drivers_changed: Callable | None = None
        self._on_trips_changed: Callable | None = None

    # ------------------------------------------------------------------
    # Callback registration
    # ------------------------------------------------------------------

    def on_drivers_changed(self, callback: Callable) -> None:
        self._on_drivers_changed = callback

    def on_trips_changed(self, callback: Callable) -> None:
        self._on_trips_changed = callback

    # ------------------------------------------------------------------
    # 1. Driver Management
    # ------------------------------------------------------------------

    def check_in_driver(self, driver_id: int) -> tuple[bool, str]:
        """Activate driver for current shift."""
        try:
            self._delivery_svc.check_in_driver(driver_id)
            self._notify_drivers()
            return True, "تم تسجيل حضور السائق"
        except Exception as exc:
            return False, str(exc)

    def check_out_driver(self, driver_id: int) -> tuple[bool, str]:
        """Deactivate driver at end of shift."""
        try:
            self._delivery_svc.check_out_driver(driver_id)
            self._notify_drivers()
            return True, "تم تسجيل انصراف السائق"
        except Exception as exc:
            return False, str(exc)

    def get_available_drivers(self) -> list[dict[str, Any]]:
        """Return all active drivers with their check-in status."""
        try:
            all_drivers = self._delivery_svc.get_all_drivers()
            checked_in_users = self._delivery_svc.get_active_drivers()
            checked_in_ids = {d.id for d in checked_in_users}
            return [
                {
                    "id": d.id,
                    "username": d.username,
                    "display_name": d.display_name or d.username,
                    "role": d.role.value,
                    "cashier_slot": d.cashier_slot,
                    "is_active": d.is_active,
                    "is_checked_in": d.id in checked_in_ids,
                    "day_settled": self._delivery_svc.is_driver_day_settled(d.id),
                    "status": self._get_driver_status(d.id),
                }
                for d in all_drivers
            ]
        except Exception:
            return []

    def get_active_drivers(self) -> list[dict[str, Any]]:
        """Return list of checked-in drivers for the dispatch list."""
        return self.get_available_drivers()

    def _get_driver_status(self, driver_id: int) -> str:
        """Determine driver display status using the repo's authoritative logic."""
        try:
            status = self._delivery_svc._delivery.get_driver_status(driver_id)
            from broast_pos.core.models.delivery import DriverStatus
            if status == DriverStatus.OUT:
                return "out"
            elif status == DriverStatus.AVAILABLE:
                return "available"
            else:  # CHECKED_OUT
                return "off_duty"
        except Exception:
            return "available"

    # ------------------------------------------------------------------
    # 2. Unassigned Orders
    # ------------------------------------------------------------------

    def get_unassigned_deliveries(self) -> list[dict[str, Any]]:
        """Return delivery orders not yet assigned to a driver."""
        try:
            orders = self._order_svc.get_unassigned_deliveries()
            return [
                {
                    "id": o.id,
                    "invoice_no": o.invoice_no,
                    "customer_name": o.customer_name or "",
                    "customer_phone": o.customer_phone or "",
                    "customer_address": o.customer_address or "",
                    "customer_zone": o.customer_zone or "",
                    "total": o.total or 0,
                    "delivery_fee": o.delivery_fee or 0,
                    "payment_method": o.payment_method.value if o.payment_method else "cash",
                }
                for o in orders
            ]
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 3. Create & Dispatch Trip
    # ------------------------------------------------------------------

    def create_trip(
        self,
        driver_id: int,
        order_ids: list[int],
    ) -> tuple[bool, Any]:
        """Create a delivery trip with selected orders.

        The backend (DeliveryService.create_trip) is the authoritative
        enforcer of driver availability and order uniqueness since batch 1.2.
        The frontend filter in DeliveryView is UX sugar only — do not rely
        on it for correctness.
        """
        if not order_ids:
            return False, "يجب اختيار طلب واحد على الأقل"

        try:
            trip = self._delivery_svc.create_trip(driver_id, order_ids)
            self._notify_trips()
            self._notify_drivers()
            return True, trip
        except Exception as exc:
            return False, str(exc)

    def dispatch_trip(self, trip_id: int) -> tuple[bool, str]:
        """Mark trip as dispatched (driver physically left)."""
        try:
            self._delivery_svc.mark_dispatched(trip_id)
            self._notify_trips()
            self._notify_drivers()
            return True, "تم تسجيل خروج الرحلة"
        except Exception as exc:
            return False, str(exc)

    # ------------------------------------------------------------------
    # 4. Mark Returned
    # ------------------------------------------------------------------

    def mark_returned(self, trip_id: int) -> tuple[bool, str]:
        """Mark trip as returned (driver back at restaurant)."""
        try:
            self._delivery_svc.mark_returned(trip_id)
            self._notify_trips()
            self._notify_drivers()
            return True, "تم تسجيل عودة السائق"
        except Exception as exc:
            return False, str(exc)

    def return_trip(self, trip_id: int) -> tuple[bool, str]:
        """Alias for mark_returned to align with bridge naming."""
        return self.mark_returned(trip_id)

    # ------------------------------------------------------------------
    # 5. Settlement
    # ------------------------------------------------------------------

    def get_settlement_details(self, trip_id: int) -> dict[str, Any] | None:
        """Return the canonical service settlement payload."""
        return self.get_trip_details(trip_id)

    def settle_trip(
        self,
        trip_id: int,
        print_receipt: bool = False,
        settled_by_id: int = 0,
        settled_by_name: str = "نظام تسوية",
    ) -> tuple[bool, str]:
        """Confirm settlement — driver hands over cash.

        Args:
            trip_id: The trip to settle.
            print_receipt: Whether to print a settlement receipt.

        Returns:
            (success, message)
        """
        # Capture details BEFORE settling — data may be stale after
        settlement_details = None
        if print_receipt:
            settlement_details = self.get_settlement_details(trip_id)

        try:
            self._delivery_svc.settle_trip(trip_id, settled_by_id, settled_by_name)
        except Exception as exc:
            return False, str(exc)

        # Print settlement receipt if requested
        if print_receipt and settlement_details:
            self._print.on_driver_settled(settlement_details, self._cashier_slot)

        self._notify_trips()
        return True, "تم تسوية الرحلة"

    def get_unsettled_trips(self, driver_id: int | None = None) -> list[dict[str, Any]]:
        """Get all returned but unsettled trips."""
        try:
            trips = self._delivery_svc.get_unsettled_trips(driver_id)

            return [
                {
                    "id": t.id,
                    "driver_name": t.driver_name,
                    "order_count": len(t.order_ids) if t.order_ids else 0,
                    "dispatched_at": str(t.dispatched_at) if t.dispatched_at else "",
                    "returned_at": str(t.returned_at) if t.returned_at else "",
                    "is_settled": t.is_settled,
                }
                for t in trips
            ]
        except Exception:
            return []

    # ------------------------------------------------------------------
    # 7. End-of-Day Driver Summary
    # ------------------------------------------------------------------

    def get_trip_details(self, trip_id: int) -> dict[str, Any] | None:
        """Public passthrough to DeliveryService.get_trip_details.

        Provides the full per-order breakdown for the settlement dialog.
        Bridge must call this method instead of reaching into
        self._delivery_svc directly (ARCH-001 fix).
        """
        try:
            return self._delivery_svc.get_trip_details(trip_id)
        except Exception:
            return None

    def get_driver_attendance_today(self) -> list[dict[str, Any]]:
        """Public passthrough to DeliveryService.get_driver_attendance_today.

        Bridge must call this method instead of reaching into
        self._delivery_svc directly (ARCH-001 fix).
        """
        try:
            return self._delivery_svc.get_driver_attendance_today()
        except Exception:
            return []

    def get_all_drivers_daily_summary(self) -> list[dict[str, Any]]:
        """Public passthrough to DeliveryService.get_all_drivers_daily_summary.

        Bridge must call this method instead of reaching into
        self._delivery_svc directly (ARCH-001 fix).
        """
        try:
            return self._delivery_svc.get_all_drivers_daily_summary()
        except Exception:
            return []

    def get_driver_stats(self, period: str = "day", on_date: str | None = None) -> list[dict[str, Any]]:
        """Driver statistics for a day or a month. Raises ValueError on bad input."""
        from datetime import date as _date
        try:
            on = _date.fromisoformat(on_date) if on_date else None
        except (TypeError, ValueError) as exc:
            raise ValueError("التاريخ غير صحيح") from exc
        return self._delivery_svc.get_driver_stats(period, on)

    def get_daily_summary(self) -> list[dict[str, Any]]:
        """Get end-of-day summary for all drivers.

        Returns:
            List of driver summaries with trips, orders, and fees.
        """
        try:
            return self._delivery_svc.get_all_drivers_daily_summary()
        except Exception:
            return []

    def get_driver_summary(self, driver_id: int) -> dict[str, Any] | None:
        """Get daily summary for a specific driver."""
        try:
            return self._delivery_svc.get_driver_daily_summary(driver_id)
        except Exception:
            return None

    def print_daily_summary(self) -> bool:
        """Print the end-of-day driver summary."""
        try:
            summary = self.get_daily_summary()
            if summary:
                self._print.on_driver_summary(summary, self._cashier_slot)
                return True
            return False
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Active Trips (for Delivery View display)
    # ------------------------------------------------------------------

    def get_active_trips(self) -> list[dict[str, Any]]:
        """Return all live trips: in-transit + returned-but-unsettled.

        Uses the repo directly because DeliveryService.get_unsettled_trips()
        only returns already-returned trips, not in-transit ones.
        """
        try:
            repo = self._delivery_svc._delivery
            # In-transit: dispatched but driver hasn't returned yet
            in_transit = repo.get_active_trips()
            # Returned but not yet settled (cash handover pending)
            unsettled = repo.get_unsettled_trips()

            all_trips: list[dict[str, Any]] = []

            def _serialize(t: Any, status: str) -> dict[str, Any]:
                return {
                    "id": t.id,
                    "driver_id": t.driver_id,
                    "driver_name": getattr(t, "driver_name", ""),
                    "order_ids": t.order_ids or [],
                    "order_count": len(t.order_ids) if t.order_ids else 0,
                    "status": status,
                    "dispatched_at": str(t.dispatched_at) if t.dispatched_at else None,
                    "returned_at": str(t.returned_at) if t.returned_at else None,
                    "settled_at": str(t.settled_at) if getattr(t, "settled_at", None) else None,
                    "is_settled": bool(getattr(t, "is_settled", False)),
                    "cash_collected": float(getattr(t, "cash_collected", 0) or 0),
                    "total_delivery_fees": float(getattr(t, "total_delivery_fees", 0) or 0),
                }

            seen_ids: set = set()
            for t in in_transit:
                all_trips.append(_serialize(t, "dispatched"))
                seen_ids.add(t.id)
            for t in unsettled:
                if t.id not in seen_ids:
                    all_trips.append(_serialize(t, "returned"))
                    seen_ids.add(t.id)

            return all_trips
        except Exception as exc:
            logger.error("get_active_trips error: %s", exc)
            return []

    # ------------------------------------------------------------------
    # 9. Order Reassignment (transfer between drivers)
    # ------------------------------------------------------------------

    def reassign_order(
        self,
        order_id: int,
        new_driver_id: int,
        new_driver_name: str,
    ) -> tuple[bool, Any]:
        """Transfer an order from one driver to another.

        Returns:
            (True, new_trip_dict) on success.
            (False, error_message_str) on failure.
        """
        try:
            new_trip = self._delivery_svc.reassign_order(
                order_id=order_id,
                new_driver_id=new_driver_id,
                new_driver_name=new_driver_name,
            )
            self._notify_trips()
            self._notify_drivers()
            return True, {
                "trip_id": new_trip.id,
                "driver_id": new_trip.driver_id,
                "driver_name": new_trip.driver_name,
                "order_ids": new_trip.order_ids or [],
            }
        except ValueError as exc:
            return False, str(exc)
        except Exception as exc:
            logger.error("reassign_order error: %s", exc)
            return False, str(exc)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _notify_drivers(self) -> None:
        if self._on_drivers_changed:
            self._on_drivers_changed()

    def _notify_trips(self) -> None:
        if self._on_trips_changed:
            self._on_trips_changed()

    # ------------------------------------------------------------------
    # 8. Driver Settlement
    # ------------------------------------------------------------------

    def get_driver_settlement_preview(
        self,
        driver_id: int,
        settlement_date: str | None = None,
        trip_id: int | None = None,
        expected_day_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Return settlement preview without committing.

        Raises ValueError if driver not found or no eligible trips.
        """
        if self._settlement_svc is None:
            return None
        return self._settlement_svc.get_driver_settlement_preview(
            driver_id=driver_id,
            settlement_date=settlement_date,
            trip_id=trip_id,
            expected_day_id=expected_day_id,
        )

    def settle_driver(
        self,
        driver_id: int,
        settled_by_id: int,
        settled_by_name: str,
        settlement_date: str | None = None,
        notes: str | None = None,
        trip_id: int | None = None,
        expected_day_id: int | None = None,
        trip_ids: list[int] | None = None,
    ) -> tuple[bool, Any]:
        """Atomically settle the eligible trips for a driver on a date.

        ``trip_ids`` settles exactly the ticked trips as one settlement record
        (batch 17 item 5); ``trip_id`` settles a single trip; neither settles
        the whole day.

        Returns:
            (True, DriverSettlement) on success.
            (False, error_message_str) on failure.
        """
        if self._settlement_svc is None:
            return False, "خدمة التسوية غير مهيأة"
        try:
            settlement = self._settlement_svc.settle_driver(
                driver_id=driver_id,
                settled_by_id=settled_by_id,
                settled_by_name=settled_by_name,
                settlement_date=settlement_date,
                notes=notes,
                trip_id=trip_id,
                expected_day_id=expected_day_id,
                trip_ids=trip_ids,
            )
            # Batch 7 (item 11): the end-of-day settlement closes the driver's
            # day. He is checked out automatically (leaves the assign-driver
            # list) so no new order can be sent to him by mistake. A batch of
            # ticked trips (item 5) is not the end of the day, so no check-out.
            if trip_id is None and not trip_ids:
                try:
                    self._delivery_svc.check_out_driver(driver_id)
                except Exception as exc:  # settlement is already saved; never undo it
                    logger.warning("Auto check-out after day settlement failed for driver %s: %s", driver_id, exc)
            self._notify_drivers()
            return True, settlement
        except sqlite3.IntegrityError as exc:
            logger.exception("settle_driver rejected by the database: %s", exc)
            return False, ("تعذر حفظ التسوية بسبب قيد في قاعدة البيانات. "
                           "لم يتم حفظ شيء؛ أعد تشغيل البرنامج لتحديث قاعدة البيانات ثم حاول مرة أخرى "
                           f"({exc})")
        except Exception as exc:
            return False, str(exc)

    def print_trip_sheet(
        self,
        driver_id: int,
        trip_id: int | None = None,
        settlement_date: str | None = None,
        expected_day_id: int | None = None,
    ) -> tuple[bool, Any]:
        """Print one trip's handover sheet without settling anything.

        Same numbers the settlement would use (order number, customer, cash due
        per order, online marked as already paid, total at the bottom), so the
        cashier can hand a paper to the driver before confirming.
        """
        if self._settlement_svc is None:
            return False, "خدمة التسوية غير مهيأة"
        try:
            preview = dict(self._settlement_svc.get_driver_settlement_preview(
                driver_id=driver_id, settlement_date=settlement_date,
                trip_id=trip_id, expected_day_id=expected_day_id,
            ))
        except Exception as exc:
            return False, str(exc)

        trips = preview.get("trips") or []
        if not trips:
            return False, "لا توجد رحلة للطباعة"
        trip = trips[0]
        orders = []
        for o in trip.get("orders", []):
            method = o.get("payment_method") or "cash"
            orders.append({
                "invoice_no": o.get("invoice_no"),
                "customer_name": o.get("customer_name", ""),
                "total": o.get("total", 0),
                "payment_method": method,
                "collected": o.get("cash_due", 0) if method == "cash" else 0,
            })
        sheet = {
            "driver_name": preview.get("driver_name", ""),
            "date": preview.get("settlement_date", ""),
            "trip_number": trip.get("trip_id"),
            "orders": orders,
            "cash_collected": trip.get("cash", 0),
            "delivery_fees": trip.get("fees", 0),
        }
        printed = bool(self._print.on_driver_settled(sheet, self._cashier_slot))
        return True, {"printed": printed, "order_count": len(orders), "sheet": sheet}

    def print_trips_sheet(
        self,
        driver_id: int,
        trip_ids: list[int],
        settlement_date: str | None = None,
        expected_day_id: int | None = None,
    ) -> tuple[bool, Any]:
        """Print ONE handover receipt covering the ticked trips (batch 17 item 5).

        Same numbers the batch settlement uses, read server-side from the
        preview — never from the client.
        """
        if self._settlement_svc is None:
            return False, "خدمة التسوية غير مهيأة"
        if not trip_ids:
            return False, "مفيش رحلات محددة للطباعة"
        try:
            preview = dict(self._settlement_svc.get_driver_settlement_preview(
                driver_id=driver_id, settlement_date=settlement_date,
                expected_day_id=expected_day_id,
            ))
        except Exception as exc:
            return False, str(exc)

        wanted = {int(t) for t in trip_ids}
        trips = [t for t in (preview.get("trips") or []) if t.get("trip_id") in wanted]
        if not trips:
            return False, "مفيش رحلات محددة للطباعة"
        blocks = []
        for trip in trips:
            orders = []
            for o in trip.get("orders", []):
                method = o.get("payment_method") or "cash"
                orders.append({
                    "invoice_no": o.get("invoice_no"),
                    "customer_name": o.get("customer_name", ""),
                    "total": o.get("total", 0),
                    "payment_method": method,
                    "collected": o.get("cash_due", 0) if method == "cash" else 0,
                })
            blocks.append({
                "trip_number": trip.get("trip_id"),
                "orders": orders,
                "cash": trip.get("cash", 0),
                "fees": trip.get("fees", 0),
            })
        sheet = {
            "driver_name": preview.get("driver_name", ""),
            "date": preview.get("settlement_date", ""),
            "trips": blocks,
            "trip_count": len(blocks),
            "cash_collected": round(sum(b["cash"] for b in blocks), 2),
            "delivery_fees": round(sum(b["fees"] for b in blocks), 2),
        }
        printed = bool(self._print.on_driver_settled(sheet, self._cashier_slot))
        return True, {"printed": printed, "trip_count": len(blocks), "sheet": sheet}

    def print_driver_day_sheet(
        self,
        driver_id: int,
        settlement_date: str | None = None,
        expected_day_id: int | None = None,
    ) -> tuple[bool, Any]:
        """Print the end-of-day settlement sheet (order count per delivery fee).

        Works before or after the settlement is confirmed: it reads the same
        server-side calculation, never client-supplied numbers.
        """
        if self._settlement_svc is None:
            return False, "خدمة التسوية غير مهيأة"
        try:
            sheet = dict(self._settlement_svc.get_driver_settlement_preview(
                driver_id=driver_id, settlement_date=settlement_date,
                expected_day_id=expected_day_id,
            ))
            driver = self._delivery_svc._users.get_by_id(driver_id)
            sheet["driver_phone"] = getattr(driver, "phone", None) or ""
            sheet.pop("trips", None)
        except Exception as exc:
            return False, str(exc)
        printed = bool(self._print.on_driver_day_sheet(sheet, self._cashier_slot))
        return True, {"printed": printed, "sheet": sheet}

    def get_driver_settlements(
        self,
        driver_id: int | None = None,
        date_str: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return settlement history records."""
        if self._settlement_svc is None:
            return []
        try:
            if driver_id is not None:
                settlements = self._settlement_svc.get_settlements_for_driver(driver_id)
                if date_str:
                    # Driver and date together: that driver's settlements on that day
                    settlements = [
                        s for s in settlements
                        if str(s.settlement_date or "")[:10] == date_str[:10]
                    ]
            elif date_str:
                settlements = self._settlement_svc.get_settlements_for_date(date_str)
            else:
                return []

            return [
                {
                    "id": s.id,
                    "driver_id": s.driver_id,
                    "driver_name": s.driver_name,
                    "settlement_date": s.settlement_date,
                    "trip_count": s.trip_count,
                    "order_count": s.order_count,
                    "total_order_value": s.total_order_value,
                    "cash_collected": s.cash_collected,
                    "online_paid": s.online_paid,
                    "total_delivery_fees": s.total_delivery_fees,
                    "settled_by_name": s.settled_by_name,
                    "notes": s.notes,
                    "settlement_kind": getattr(s, "settlement_kind", "trip"),
                    "settled_at": s.settled_at,
                }
                for s in settlements
            ]
        except Exception:
            return []

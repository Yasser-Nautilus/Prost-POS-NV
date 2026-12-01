"""
Driver settlement service — atomic, transaction-safe end-of-day settlement.

This service is responsible for:
  - Calculating the financial summary for a driver on a given date.
  - Validating that all selected trips are eligible for settlement.
  - Atomically creating the settlement record and marking trips settled.
  - Logging the audit event.

Rule: NEVER trust the frontend to provide financial totals.
All numbers are calculated server-side from actual order records.
"""

from __future__ import annotations

import json
import logging
from datetime import date
from typing import TYPE_CHECKING

from broast_pos.core.models.audit import AuditEventType
from broast_pos.core.models.driver_settlement import DriverSettlement
from broast_pos.core.models.order import OrderStatus, PaymentMethod
from broast_pos.data.repositories.audit_repository import AuditRepository
from broast_pos.data.repositories.delivery_repository import DeliveryRepository
from broast_pos.data.repositories.driver_settlement_repository import (
    DriverSettlementRepository,
)
from broast_pos.data.repositories.order_repository import OrderRepository
from broast_pos.data.repositories.user_repository import UserRepository

if TYPE_CHECKING:
    from broast_pos.core.services.order_service import OrderService

logger = logging.getLogger(__name__)


class DriverSettlementService:
    """End-of-day driver settlement — atomic and financially authoritative."""

    def __init__(
        self,
        settlement_repo: DriverSettlementRepository | None = None,
        delivery_repo: DeliveryRepository | None = None,
        order_repo: OrderRepository | None = None,
        user_repo: UserRepository | None = None,
        audit_repo: AuditRepository | None = None,
        order_svc: OrderService | None = None,
        ledger_repo=None,           # CashLedgerRepository (Phase 3)
        cashier_session_repo=None,  # CashierSessionRepository (Phase 3)
    ) -> None:
        self._settlements = settlement_repo or DriverSettlementRepository()
        self._delivery = delivery_repo or DeliveryRepository()
        self._orders = order_repo or OrderRepository()
        self._users = user_repo or UserRepository()
        self._audit = audit_repo or AuditRepository()
        # B-07: injected so settle_driver can complete orders after settlement
        self._order_svc = order_svc
        # Phase 3: cash ledger wiring (optional)
        self._ledger = ledger_repo
        self._cashier_sessions = cashier_session_repo
        # Optional FinancialService, injected by main.py: books the driver's
        # delivery fees as an expense when the end-of-day settlement is made.
        self._expense_recorder = None

    def _scope(self, settlement_date=None, *, payment=False):
        if self._expense_recorder is not None and (payment or settlement_date is None):
            shift = self._expense_recorder.get_active_shift()
            if shift is None:
                raise ValueError("افتح يوم العمل أولاً لعرض وتسوية رحلات السائق")
            row = self._delivery._db.fetch_one(
                "SELECT COALESCE(business_date,substr(opened_at,1,10)) AS date FROM shifts WHERE id=?", (shift.id,),
            )
            if settlement_date is not None and settlement_date != row["date"]:
                raise ValueError("لا يمكن دفع رسوم يوم سابق من يوم العمل الحالي")
            return row["date"], shift.id
        return settlement_date or date.today().isoformat(), None

    def _scoped_trips(self, driver_id, target_date, day_id):
        if day_id is not None:
            trips = self._delivery.get_driver_trips_for_day(driver_id, day_id)
            for trip in trips:
                self._validate_trip_day(trip, day_id)
            return trips
        return self._delivery.get_driver_trips_for_date(driver_id, target_date)

    def _validate_trip_day(self, trip, day_id):
        orders = [self._orders.get_by_id(oid) for oid in trip.order_ids]
        if not orders or any(order is None or order.shift_id != day_id for order in orders):
            raise ValueError("الرحلة لا تنتمي ليوم العمل الحالي، تحتاج مراجعة المدير")

    # ------------------------------------------------------------------
    # Preview — read-only calculation, no DB writes
    # ------------------------------------------------------------------

    def get_driver_settlement_preview(
        self,
        driver_id: int,
        settlement_date: str | None = None,
        trip_id: int | None = None,
        expected_day_id: int | None = None,
    ) -> dict:
        """Calculate what a settlement would look like, without committing.

        Returns a summary dict the frontend can display for manager review.
        If settlement_date is None, uses the active business day.
        If trip_id is provided, only that specific trip is previewed.

        Returns:
            Dict with driver info, trip/order counts, and financial breakdown.
        Raises:
            ValueError: if driver not found or no eligible trips exist.
        """
        target_date, day_id = self._scope(settlement_date)
        if expected_day_id is not None and day_id != expected_day_id:
            raise ValueError("تغير يوم العمل، افتح شاشة التسوية من جديد")

        driver = self._users.get_by_id(driver_id)
        if driver is None:
            raise ValueError(f"السائق #{driver_id} غير موجود")

        all_day_trips = [
            t for t in self._scoped_trips(driver_id, target_date, day_id)
            if t.returned_at is not None
        ]

        if trip_id is not None:
            # Single-trip preview: only the requested trip
            eligible_trips = [t for t in all_day_trips if t.id == trip_id]
            if not eligible_trips:
                raise ValueError(
                    f"الرحلة #{trip_id} غير موجودة او لم تعد بعد"
                )
        else:
            # Full-day view: ALL returned trips (settled + unsettled) for display
            # The frontend marks settled ones as locked and unsettled ones as actionable.
            eligible_trips = all_day_trips

        if not eligible_trips:
            raise ValueError(
                f"لا توجد رحلات مؤهلة للتسوية ليوم {target_date}"
            )

        summary = self._calculate_summary(
            driver_id=driver_id,
            driver_name=driver.display_name or driver.username,
            settlement_date=target_date,
            eligible_trips=eligible_trips,
        )
        summary["day_id"] = day_id
        summary["day_settlement"] = self._day_payment_state(driver_id, target_date, all_day_trips, day_id)
        return summary

    def _day_payment_state(self, driver_id, target_date, trips, day_id=None):
        db = self._delivery._db
        if day_id is None:
            row = db.fetch_one(
                "SELECT paid_amount, expense_id FROM driver_day_closures WHERE driver_id=? AND settlement_date=?",
                (driver_id, target_date),
            )
        else:
            row = db.fetch_one(
                "SELECT paid_amount, expense_id FROM driver_business_day_closures WHERE driver_id=? AND day_id=?",
                (driver_id, day_id),
            )
            if not row:
                # Preserve #103 markers and recognize them only in the day that
                # owns their actual expense, never by date alone.
                row = db.fetch_one(
                    "SELECT d.paid_amount,d.expense_id FROM driver_day_closures d "
                    "JOIN cash_transactions c ON c.id=d.expense_id "
                    "WHERE d.driver_id=? AND c.shift_id=?", (driver_id, day_id),
                )
        if row:
            return {"completed": True, "paid_amount": row["paid_amount"], "expense_id": row["expense_id"]}
        # Old single-trip rows are not proof of fee payment. Reconcile only
        # when every trip has a fee payout and one matching expense exists.
        fees = sum((self._orders.get_by_id(oid).delivery_fee or 0)
                   for t in trips for oid in t.order_ids
                   if self._orders.get_by_id(oid) and self._orders.get_by_id(oid).status != OrderStatus.CANCELLED)
        paid = db.fetch_all(
            "SELECT trip_id, -amount_pt / 100.0 AS amount FROM cash_ledger WHERE entry_type='DRIVER_FEE_PAYOUT' "
            "AND trip_id IN (SELECT id FROM delivery_trips WHERE driver_id=?)", (driver_id,),
        )
        trip_ids = {t.id for t in trips}
        paid_total = sum(r["amount"] for r in paid if r["trip_id"] in trip_ids)
        driver = self._users.get_by_id(driver_id)
        expenses = db.fetch_all(
            "SELECT c.id,c.amount FROM cash_transactions c JOIN shifts s ON s.id=c.shift_id "
            "WHERE c.category='delivery_fees' AND c.type='expense' AND c.description=? "
            + ("AND c.shift_id=?" if day_id is not None else "AND COALESCE(s.business_date,substr(s.opened_at,1,10))=?"),
            (driver.display_name or driver.username, day_id if day_id is not None else target_date),
        )
        if paid_total > 0 or expenses:
            if abs(paid_total-fees) < .005 and len(expenses) == 1 and abs(expenses[0]["amount"]-fees) < .005:
                return {"completed": True, "paid_amount": fees, "expense_id": expenses[0]["id"]}
            return {"completed": False, "needs_review": True, "paid_amount": paid_total}
        return {"completed": False, "paid_amount": 0}

    # ------------------------------------------------------------------
    # Settle — atomic: validate → calculate → commit
    # ------------------------------------------------------------------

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
    ) -> DriverSettlement:
        """Settle one specific trip (if trip_id given) or all unsettled trips for a driver.

        If trip_id is provided, only that single trip is settled and the others remain pending.
        If trip_ids is provided, exactly those trips are settled together as ONE
        settlement record with one total (batch 17 item 5, the checkbox flow).
        If both are None, all returned unsettled trips for the date are settled together.

        Steps (all in one transaction):
          1. Validate driver exists.
          2. Load the target trip(s).
          3. Validate there is at least one eligible trip.
          4. Calculate financial totals from actual order records.
          5. BEGIN TRANSACTION
          6. Create driver_settlements record.
          7. Mark the eligible trip(s) as settled.
          8. Log audit event.
          9. COMMIT (or ROLLBACK on error).

        Args:
            driver_id: The driver being settled.
            settled_by_id: Manager/cashier performing the settlement.
            settled_by_name: Manager/cashier display name (for the record).
            settlement_date: historical date filter; payments require the active day.
            notes: Optional notes from the manager.
            trip_id: If provided, settle only this specific trip.

        Returns:
            The saved DriverSettlement record.

        Raises:
            ValueError: if driver not found, trip not found, or already settled.
        """
        target_date, day_id = self._scope(settlement_date, payment=True)
        if expected_day_id is not None and day_id != expected_day_id:
            raise ValueError("تغير يوم العمل، افتح شاشة التسوية من جديد")

        # ── Step 1: Validate driver ───────────────────────────────────────
        driver = self._users.get_by_id(driver_id)
        if driver is None:
            raise ValueError(f"السائق #{driver_id} غير موجود")

        driver_name = driver.display_name or driver.username

        # ── Step 2: Load the target trip(s) ──────────────────────────────
        all_day_trips = [
            t for t in self._scoped_trips(driver_id, target_date, day_id)
            if t.returned_at is not None
        ]

        if trip_id is not None:
            # Single-trip settlement: only settle the requested trip
            day_trips = [t for t in all_day_trips if t.id == trip_id]
            if not day_trips:
                raise ValueError(
                    f"الرحلة #{trip_id} غير موجودة او لم تعد بعد"
                )
            if day_trips[0].is_settled:
                raise ValueError(
                    f"الرحلة #{trip_id} تمت تسويتها بالفعل"
                )
        elif trip_ids:
            # Batch 17 item 5: settle exactly the ticked trips, as one settlement.
            wanted = [int(t) for t in trip_ids]
            by_id = {t.id: t for t in all_day_trips}
            missing = [i for i in wanted if i not in by_id]
            if missing:
                raise ValueError(
                    "الرحلات دي مش جاهزة للتسوية (مش موجودة أو السائق لسه ما رجعش): "
                    + "، ".join(f"#{i}" for i in missing))
            already = [i for i in wanted if by_id[i].is_settled]
            if already:
                raise ValueError(
                    "الرحلات دي متسوية بالفعل: " + "، ".join(f"#{i}" for i in already))
            day_trips = [by_id[i] for i in wanted]
        else:
            # Full-day settlement: all returned trips for the day (summarizes the full day)
            day_trips = all_day_trips

        # H3: Block settlement if driver has any trip currently in transit
        all_driver_trips = self._scoped_trips(driver_id, target_date, day_id)
        in_transit = [t for t in all_driver_trips if t.dispatched_at is not None and t.returned_at is None]
        if in_transit:
            raise ValueError(
                f"لا يمكن تسوية السائق {driver_name} — توجد رحلة قيد التوصيل في الطريق لم تعد بعد"
            )

        # ── Step 3: Must have at least one eligible trip ──────────────────
        if not day_trips:
            raise ValueError(
                f"لا توجد رحلات مؤهلة للتسوية — السائق {driver_name} ليوم {target_date}"
            )

        # Guard (full-day only): don't create a second day record for already-closed day.
        partial = trip_id is not None or bool(trip_ids)
        if not partial:
            state = self._day_payment_state(driver_id, target_date, day_trips, day_id)
            if state["completed"]:
                raise ValueError(f"تمت تسوية السائق {driver_name} ليوم {target_date} بالفعل")
            if state.get("needs_review"):
                raise ValueError("توجد رسوم أو مصروفات سابقة تحتاج مراجعة المدير قبل الدفع لتجنب التكرار")

        # ── Step 4: Calculate financials server-side ──────────────────────
        summary = self._calculate_summary(
            driver_id=driver_id,
            driver_name=driver_name,
            settlement_date=target_date,
            eligible_trips=day_trips,
        )

        # Build settlement object
        settlement = DriverSettlement(
            driver_id=driver_id,
            driver_name=driver_name,
            settlement_date=target_date,
            trip_count=summary["trip_count"],
            order_count=summary["order_count"],
            total_order_value=summary["total_order_value"],
            cash_collected=summary["cash_collected"],
            online_paid=summary["online_paid"],
            total_delivery_fees=summary["total_delivery_fees"],
            settled_by_id=settled_by_id,
            settled_by_name=settled_by_name,
            notes=notes,
            settlement_kind=("trip" if trip_id is not None
                             else ("selected" if trip_ids else "day")),
        )

        # ── Steps 5-9: Atomic transaction (B-06/B-07: use db.transaction()) ──
        db = self._delivery._db
        try:
            with db.transaction():
                if day_id is not None and self._scope(payment=True)[1] != day_id:
                    raise ValueError("تغير يوم العمل، افتح شاشة التسوية من جديد")
                # 6. Create settlement record
                self._settlements.create_settlement(settlement)

                # 7. Settle the day's trips. Trips already settled per-trip
                #    keep their handover (cash + completion done earlier) and
                #    are only summarized above — skip their side effects here.
                for trip in day_trips:
                    if trip.is_settled:
                        continue
                    trip_cash = 0.0
                    trip_fees = 0.0
                    for oid in trip.order_ids:
                        order = self._orders.get_by_id(oid)
                        if not order or order.status == OrderStatus.CANCELLED:
                            continue
                        trip_cash += order.cash_due_on_delivery
                        trip_fees += order.delivery_fee or 0.0

                    db.execute(
                        """UPDATE delivery_trips
                           SET is_settled = 1, settled_at = datetime('now', 'localtime'),
                               cash_collected = ?, total_delivery_fees = ?
                           WHERE id = ?""",
                        (trip_cash, trip_fees, trip.id),
                    )

                    # Phase 3: DRIVER_REMITTANCE ledger entry (ADR-1)
                    # day_id = shift_id from the trip's first order (the business day)
                    if self._ledger is not None and trip_cash > 0:
                        _trip_day_id: int | None = None
                        for _oid in trip.order_ids:
                            _o = self._orders.get_by_id(_oid)
                            if _o and _o.shift_id:
                                _trip_day_id = _o.shift_id
                                break
                        if _trip_day_id is not None:
                            self._create_driver_remittance_entry(
                                trip_id=trip.id,
                                day_id=_trip_day_id,
                                trip_cash=trip_cash,
                                actor_id=settled_by_id,
                            )

                    # B-07: complete orders still in DELIVERED status
                    if self._order_svc is not None:
                        for oid in trip.order_ids:
                            order = self._orders.get_by_id(oid)
                            if order and order.status == OrderStatus.DELIVERED:
                                try:
                                    # bearbeitet (Checkup-Fix): Tagesabschluss-Settlement
                                    # bucht Cash separat -> unbezahlten Abschluss autorisieren.
                                    self._order_svc.change_order_status(
                                        order_id=oid,
                                        new_status=OrderStatus.COMPLETED,
                                        changed_by_id=settled_by_id,
                                        changed_by_name=settled_by_name,
                                        allow_unpaid_complete=True,
                                    )
                                except Exception as exc:
                                    logger.warning(
                                        "Could not complete order #%d during settlement: %s",
                                        oid, exc,
                                    )

                # 7b. Day settlement: the driver's total delivery fees become an
                #     expense in his name (category "رسوم توصيل") and a drawer
                #     payout. Per-trip settlements do not book the fee.
                if not partial:
                    expense_id = self._record_delivery_fee_expense(
                        driver_name=driver_name,
                        day_trips=day_trips,
                        total_fees=summary["total_delivery_fees"],
                        actor_id=settled_by_id,
                    )
                    if day_id is None:
                        db.execute(
                            "INSERT INTO driver_day_closures (driver_id,settlement_date,settlement_id,expense_id,paid_amount) VALUES (?,?,?,?,?)",
                            (driver_id, target_date, settlement.id, expense_id, summary["total_delivery_fees"]),
                        )
                    else:
                        db.execute(
                            "INSERT INTO driver_business_day_closures (driver_id,day_id,settlement_id,expense_id,paid_amount) VALUES (?,?,?,?,?)",
                            (driver_id, day_id, settlement.id, expense_id, summary["total_delivery_fees"]),
                        )

                # 8. Audit event (inside transaction — all-or-nothing)
                db.execute(
                    """INSERT INTO audit_log
                           (event_type, user_id, user_name, details,
                            entity_type, entity_id, after_data)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        AuditEventType.DRIVER_SETTLEMENT_COMPLETED,
                        settled_by_id,
                        settled_by_name,
                        json.dumps({
                            "driver_id": driver_id,
                            "driver_name": driver_name,
                            "date": target_date,
                            "trip_count": summary["trip_count"],
                            "order_count": summary["order_count"],
                            "cash_collected": summary["cash_collected"],
                            "online_paid": summary["online_paid"],
                            "delivery_fees": summary["total_delivery_fees"],
                        }, ensure_ascii=False),
                        "driver",
                        driver_id,
                        json.dumps({"settlement_id": settlement.id}, ensure_ascii=False),
                    ),
                )
                # db.transaction() commits on clean exit — no explicit commit needed

        except Exception as exc:
            logger.exception("Driver settlement failed for driver %d — rolled back", driver_id)
            raise ValueError(f"فشل في تسجيل التسوية: {exc}") from exc

        return settlement

    # ------------------------------------------------------------------
    # Query methods
    # ------------------------------------------------------------------

    def get_settlements_for_driver(self, driver_id: int) -> list[DriverSettlement]:
        """All settlement records for a driver (newest first)."""
        return self._settlements.get_by_driver(driver_id)

    def get_settlements_for_date(self, date_str: str) -> list[DriverSettlement]:
        """All settlement records for a specific date."""
        return self._settlements.get_for_date(date_str)

    def get_settlement_by_driver_date(
        self, driver_id: int, date_str: str
    ) -> DriverSettlement | None:
        """Find a specific settlement record."""
        return self._settlements.get_by_driver_date(driver_id, date_str)

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _calculate_summary(
        self,
        driver_id: int,
        driver_name: str,
        settlement_date: str,
        eligible_trips,
    ) -> dict:
        """Calculate financial summary from actual order data.

        Unsettled trips use current unpaid cash orders, never client totals.
        Already-settled trips retain their saved handover amount: their COD
        orders have since been marked paid and must not disappear from history.
        """
        total_order_value = 0.0
        cash_collected = 0.0
        online_paid = 0.0
        total_delivery_fees = 0.0
        order_count = 0

        per_trip_details = []
        fee_counts: dict[float, int] = {}

        for trip in eligible_trips:
            trip_orders = []
            trip_cash = 0.0
            trip_online = 0.0
            trip_fees = 0.0

            for oid in trip.order_ids:
                order = self._orders.get_by_id(oid)
                if not order or order.status == OrderStatus.CANCELLED:
                    continue

                order_total = order.total or 0.0
                delivery_fee = order.delivery_fee or 0.0
                is_cash = order.payment_method == PaymentMethod.CASH
                is_online = order.payment_method == PaymentMethod.ONLINE

                total_order_value += order_total
                total_delivery_fees += delivery_fee
                order_count += 1
                fee_counts[round(delivery_fee, 2)] = fee_counts.get(round(delivery_fee, 2), 0) + 1

                if is_cash:
                    trip_cash += order.cash_due_on_delivery
                elif is_online:
                    trip_online += order_total
                    online_paid += order_total

                trip_fees += delivery_fee

                trip_orders.append({
                    "order_id": oid,
                    "invoice_no": order.invoice_no,
                    "customer_name": order.customer_name or "—",
                    "customer_address": order.customer_address or "—",
                    "customer_zone": order.customer_zone or "",
                    "total": order_total,
                    "delivery_fee": delivery_fee,
                    "cash_due": order.cash_due_on_delivery,
                    "online_paid": is_online,
                    "payment_method": order.payment_method.value if order.payment_method else "cash",
                    "status": order.status.value,
                })

            # Completion sets COD orders is_paid=True. A settled trip is an
            # immutable handover snapshot, not another collection request.
            if trip.is_settled and trip.cash_collected is not None:
                trip_cash = trip.cash_collected
            cash_collected += trip_cash

            per_trip_details.append({
                "trip_id": trip.id,
                "dispatched_at": str(trip.dispatched_at) if trip.dispatched_at else None,
                "returned_at": str(trip.returned_at) if trip.returned_at else None,
                "is_settled": trip.is_settled,
                "order_count": len(trip_orders),
                "cash": trip_cash,
                "online": trip_online,
                "fees": trip_fees,
                "orders": trip_orders,
            })

        return {
            "driver_id": driver_id,
            "driver_name": driver_name,
            "settlement_date": settlement_date,
            "trip_count": len(eligible_trips),
            "order_count": order_count,
            "total_order_value": round(total_order_value, 2),
            "cash_collected": round(cash_collected, 2),
            "online_paid": round(online_paid, 2),
            "total_delivery_fees": round(total_delivery_fees, 2),
            # End-of-day sheet: how many orders at each delivery fee
            # (e.g. 12 orders x 20, 5 x 10, 4 x 15), highest fee first.
            "fee_breakdown": [
                {"fee": fee, "order_count": n, "subtotal": round(fee * n, 2)}
                for fee, n in sorted(fee_counts.items(), reverse=True)
            ],
            "trips": per_trip_details,
        }

    # ------------------------------------------------------------------
    # Per-trip cash handover (used by DeliveryService.settle_trip)
    # ------------------------------------------------------------------

    def remit_trip_cash(self, trip, trip_cash: float, actor_id: int) -> None:
        """Book one trip's cash into the ledger (per-trip handover).

        Idempotent per trip_id (uq_ledger_remit), so the end-of-day driver
        settlement never double-books a trip already settled per-trip.
        C3: Fails loudly if session or actor_id is invalid.
        """
        if self._expense_recorder is not None:
            _, active_day_id = self._scope(payment=True)
            self._validate_trip_day(trip, active_day_id)
        if self._ledger is None or trip_cash <= 0:
            return
        if not actor_id:
            raise ValueError("لا يمكن توريد نقدية الرحلة بدون مستخدم مسؤول (actor_id)")
        day_id: int | None = None
        for oid in trip.order_ids:
            order = self._orders.get_by_id(oid)
            if order and order.shift_id:
                day_id = order.shift_id
                break
        if day_id is None:
            raise ValueError("لا توجد وردية مفتوحة لتوريد نقدية هذه الرحلة")
        self._create_driver_remittance_entry(
            trip_id=trip.id,
            day_id=day_id,
            trip_cash=trip_cash,
            actor_id=actor_id,
        )

    def record_trip_settlement(self, trip, settled_by_id: int, settled_by_name: str) -> None:
        """History row for a trip settled from the delivery window (batch 9, item 10).

        ``DeliveryService.settle_trip`` only stamped the trip itself, so the
        trip never showed in "سجل التسويات السابقة". Call this AFTER the trip is
        marked settled (its saved handover amount is then used) and inside the
        same transaction. Day-end settlement rows are unaffected.
        """
        fresh = self._delivery.get_trip_by_id(trip.id) or trip
        target_date = self._scope(payment=self._expense_recorder is not None)[0] \
            if self._expense_recorder is not None else date.today().isoformat()
        summary = self._calculate_summary(
            driver_id=fresh.driver_id,
            driver_name=fresh.driver_name,
            settlement_date=target_date,
            eligible_trips=[fresh],
        )
        self._settlements.create_settlement(DriverSettlement(
            driver_id=fresh.driver_id,
            driver_name=fresh.driver_name,
            settlement_date=target_date,
            trip_count=summary["trip_count"],
            order_count=summary["order_count"],
            total_order_value=summary["total_order_value"],
            cash_collected=summary["cash_collected"],
            online_paid=summary["online_paid"],
            total_delivery_fees=summary["total_delivery_fees"],
            settled_by_id=settled_by_id or 0,
            settled_by_name=settled_by_name or "",
            notes=f"رحلة #{fresh.id}",
            settlement_kind="trip",
        ))

    # ------------------------------------------------------------------
    # Delivery fee expense (booked on the end-of-day driver settlement)
    # ------------------------------------------------------------------

    def _record_delivery_fee_expense(
        self,
        driver_name: str,
        day_trips,
        total_fees: float,
        actor_id: int,
    ) -> int | None:
        """Record the driver's delivery-fee total as an expense in his name.

        - Expense row (category delivery_fees, description = driver name):
          shows in the shift expenses list and the shift summary.
        - DRIVER_FEE_PAYOUT ledger entry per trip (cash leaves the drawer).
          The business-day-close batch skips trips already paid out here, so
          the fee is never deducted twice.
        """
        if total_fees <= 0:
            return None
        if self._expense_recorder is None:
            # Legacy service-only integrations have no expense subsystem.
            return None
        shift = self._expense_recorder.get_active_shift()
        if shift is None:
            raise ValueError("لا توجد وردية مفتوحة لتسجيل رسوم السائق")
        expense = self._expense_recorder.add_expense(
            shift_id=shift.id,
            amount=round(total_fees, 2),
            description=driver_name,
            category="delivery_fees",
            user_id=actor_id,
            record_ledger=False,
        )
        for trip in day_trips:
            fee = 0.0
            for oid in trip.order_ids:
                order = self._orders.get_by_id(oid)
                if order and order.status != OrderStatus.CANCELLED:
                    fee += order.delivery_fee or 0.0
            self._create_driver_fee_payout_entry(trip.id, shift.id, fee, actor_id)
        return expense.id

    def _create_driver_fee_payout_entry(
        self, trip_id: int, day_id: int, fee: float, actor_id: int,
    ) -> None:
        """Append a DRIVER_FEE_PAYOUT (negative) entry for one trip, once."""
        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
            Station,
        )

        if self._ledger is None or self._cashier_sessions is None or fee <= 0:
            return
        if self._ledger.get_entry_by_trip(trip_id, LedgerEntryType.DRIVER_FEE_PAYOUT):
            return
        open_sessions = self._cashier_sessions.get_open_sessions_for_day(day_id)
        session = (
            next((s for s in open_sessions if s.station == Station.DELIVERY), None)
            or next((s for s in open_sessions if s.station == Station.ALL), None)
            or (open_sessions[0] if open_sessions else None)
        )
        if session is None:
            raise ValueError("يجب فتح درج الكاشير قبل دفع رسوم السائق")
        import datetime as _dt
        self._ledger.append(CashLedgerEntry(
            id=None,
            day_id=day_id,
            session_id=session.id,
            entry_type=LedgerEntryType.DRIVER_FEE_PAYOUT,
            amount_pt=-round(fee * 100),
            trip_id=trip_id,
            actor_id=actor_id,
            reason="رسوم توصيل السائق عند التسوية",
            created_at=_dt.datetime.now().isoformat(),
        ))

    # ------------------------------------------------------------------
    # Phase 3: Ledger helper
    # ------------------------------------------------------------------

    def _create_driver_remittance_entry(
        self,
        trip_id: int,
        day_id: int,
        trip_cash: float,
        actor_id: int,
    ) -> None:
        """
        Append a DRIVER_REMITTANCE entry to the active DELIVERY or ALL session.

        Strategy:
          - Look up the active session on day_id for DELIVERY or ALL station.
          - If none found, skip silently (legacy / no-session mode).
          - Amount = round(trip_cash * 100) piasters (positive: cash into drawer).
          - Idempotency guaranteed by DB's uq_ledger_remit unique index on trip_id.
        """
        import datetime as _dt
        import sqlite3

        from broast_pos.core.models.cashier_session import (
            CashLedgerEntry,
            LedgerEntryType,
            Station,
        )

        if self._cashier_sessions is None:
            return

        open_sessions = self._cashier_sessions.get_open_sessions_for_day(day_id)
        # CHANGED: prefer DELIVERY, then ALL, then any other open session
        # (e.g. COUNTER at night) so trip cash can be deposited into whatever
        # drawer is open.
        session = (
            next((s for s in open_sessions if s.station == Station.DELIVERY), None)
            or next((s for s in open_sessions if s.station == Station.ALL), None)
            or (open_sessions[0] if open_sessions else None)
        )

        # CHANGED: when NO cashier session is open at all, don't block the trip
        # settlement — skip the ledger booking (legacy / no-session mode) and log.
        if session is None:
            logger.warning(
                "No open cashier session for day %d — settling trip %d "
                "without a ledger remittance entry.",
                day_id,
                trip_id,
            )
            return

        amount_pt = round(trip_cash * 100)
        try:
            self._ledger.append(CashLedgerEntry(
                id=None,
                day_id=day_id,
                session_id=session.id,
                entry_type=LedgerEntryType.DRIVER_REMITTANCE,
                amount_pt=amount_pt,
                trip_id=trip_id,
                actor_id=actor_id,
                created_at=_dt.datetime.now().isoformat(),
            ))
        except sqlite3.IntegrityError as exc:
            # H12: only uq_ledger_remit (duplicate trip_id) is a safe idempotent
            # retry — and only once the existing row is confirmed to match the
            # intended entry. Any other integrity error, or a mismatching
            # existing row, is a real problem and must not be swallowed.
            existing = self._ledger.get_entry_by_trip(trip_id, LedgerEntryType.DRIVER_REMITTANCE)
            if existing is None:
                raise
            if (
                existing.amount_pt != amount_pt
                or existing.day_id != day_id
                or existing.session_id != session.id
            ):
                raise ValueError(
                    f"DRIVER_REMITTANCE conflict for trip {trip_id}: existing entry "
                    f"(amount={existing.amount_pt}, day={existing.day_id}, "
                    f"session={existing.session_id}) does not match the intended "
                    f"entry (amount={amount_pt}, day={day_id}, session={session.id})"
                ) from exc
            logger.info(
                "DRIVER_REMITTANCE for trip %d already recorded identically — "
                "treating as idempotent retry", trip_id,
            )

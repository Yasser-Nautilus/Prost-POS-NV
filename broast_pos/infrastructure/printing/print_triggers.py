"""
Silent printing flow — zero-dialog, event-driven print triggers.

Connects service-layer events to :class:`PrinterManager` print jobs.
**No Qt print dialog ever.** If a printer is unavailable, the failure
is logged and the cashier continues working.

Usage:
    At app startup, create a ``PrintTriggers`` instance with references
    to the ``PrinterManager`` and services, then call the appropriate
    method after each service action.

Trigger points:
    create_order   → kitchen ticket
    amend_order    → amendment kitchen ticket (تابع)
    complete_order → customer receipt
    transfer_shift → shift transfer report
    close_shift    → end-of-day sales report
    settle_driver  → driver settlement receipt
    end_of_day     → driver summary
"""

from __future__ import annotations

import logging
from typing import Any

from broast_pos.infrastructure.printing.printer_manager import PrinterManager

logger = logging.getLogger(__name__)


class PrintTriggers:
    """Event-driven print trigger layer.

    Each method corresponds to a service action and silently fires
    the appropriate print job.  Failures are logged, never raised.
    """

    def __init__(self, printer_manager: PrinterManager, kitchen_queue=None) -> None:
        self._pm = printer_manager
        # Optional durable kitchen queue (wired by main.py): prints off the UI
        # thread and retries automatically. Without it kitchen tickets print inline.
        self.kitchen_queue = kitchen_queue
        self.last_kitchen_status: str | None = None

    # ------------------------------------------------------------------
    # Order lifecycle triggers
    # ------------------------------------------------------------------

    def on_order_created(
        self,
        order: dict[str, Any],
    ) -> bool:
        """Triggered after ``order_service.create_order()``.

        Prints a kitchen ticket to the shared kitchen printer.
        """
        logger.info("Print trigger: kitchen ticket for order #%s", order.get("invoice_no"))
        if self.kitchen_queue is not None:
            self.last_kitchen_status = self.kitchen_queue.submit(order, "new")
            return self.last_kitchen_status == "printed"
        ok = self._pm.print_kitchen_ticket_job(order)
        self.last_kitchen_status = "printed" if ok else "failed"
        return ok

    def resend_kitchen_ticket(self, order: dict[str, Any]) -> str:
        """Manual kitchen resend: ``printed``, ``failed`` or ``pending``.

        Raises ``RuntimeError("busy")`` while the queue is printing a ticket of
        this order, so a resend never crosses an automatic retry.
        """
        if self.kitchen_queue is not None:
            return self.kitchen_queue.resend(order)
        return "printed" if self._pm.print_kitchen_ticket_job({**order, "is_reprint": True}) else "failed"

    def kitchen_status(self, order_ids: list[int]) -> dict[int, str]:
        """Open kitchen-ticket problems per order (``pending`` / ``failed``)."""
        return self.kitchen_queue.open_status(order_ids) if self.kitchen_queue is not None else {}

    def on_order_amended(
        self,
        order: dict[str, Any],
        changes: list[dict[str, Any]],
    ) -> bool:
        """Triggered after ``order_service.amend_order()``.

        Prints an amendment kitchen ticket (تابع) showing only the changes.
        """
        if not changes:
            logger.debug("No changes to print for order #%s", order.get("invoice_no"))
            return True

        logger.info("Print trigger: amendment ticket for order #%s", order.get("invoice_no"))
        if self.kitchen_queue is not None:
            self.last_kitchen_status = self.kitchen_queue.submit(order, "amend", changes=changes)
            return self.last_kitchen_status == "printed"
        return self._pm.print_amendment_ticket_job(order, changes)

    def on_order_completed(
        self,
        order: dict[str, Any],
        cashier_slot: int = 1,
    ) -> bool:
        """Triggered after ``order_service.complete_order()``.

        Prints a customer receipt to the cashier's printer.
        """
        logger.info("Print trigger: receipt for order #%s → slot %d", order.get("invoice_no"), cashier_slot)
        return self._pm.print_receipt(order, cashier_slot)

    # ------------------------------------------------------------------
    # Shift lifecycle triggers
    # ------------------------------------------------------------------

    def on_shift_transfer(
        self,
        transfer: dict[str, Any],
        cashier_slot: int = 1,
    ) -> bool:
        """Triggered after ``financial_service.transfer_shift()``.

        Prints the shift transfer report to the cashier's printer.
        """
        logger.info("Print trigger: shift transfer report → slot %d", cashier_slot)
        return self._pm.print_shift_transfer(transfer, cashier_slot)

    def on_shift_close(
        self,
        report: dict[str, Any],
        cashier_slot: int = 1,
        shift_period: dict[str, str] | None = None,
    ) -> bool:
        """Triggered on shift close / daily summary print.

        Prints the end-of-day sales report to the cashier's printer.
        Must be called at least once before shift close is allowed.
        """
        logger.info("Print trigger: daily sales report → slot %d", cashier_slot)
        return self._pm.print_shift_summary(report, cashier_slot, shift_period)

    # ------------------------------------------------------------------
    # Driver triggers
    # ------------------------------------------------------------------

    def on_driver_settled(
        self,
        settlement: dict[str, Any],
        cashier_slot: int = 1,
    ) -> bool:
        """Triggered after ``delivery_service.settle_trip()``.

        Prints the driver settlement receipt.
        """
        logger.info(
            "Print trigger: driver settlement (%s) → slot %d",
            settlement.get("driver_name"),
            cashier_slot,
        )
        return self._pm.print_driver_settlement_job(settlement, cashier_slot)

    def on_driver_day_sheet(
        self,
        sheet: dict[str, Any],
        cashier_slot: int = 1,
    ) -> bool:
        """Print the driver's end-of-day settlement sheet (orders per fee)."""
        logger.info(
            "Print trigger: driver day sheet (%s) → slot %d",
            sheet.get("driver_name"),
            cashier_slot,
        )
        return self._pm.print_driver_day_sheet_job(sheet, cashier_slot)

    def on_end_of_day_drivers(
        self,
        summary: dict[str, Any],
        cashier_slot: int = 1,
    ) -> bool:
        """Triggered at end of day to print driver summary.

        Shows all drivers with trip/order/fee totals.
        """
        logger.info("Print trigger: driver summary → slot %d", cashier_slot)
        return self._pm.print_driver_summary_job(summary, cashier_slot)

    # ------------------------------------------------------------------
    # Manual reprint (from Reports View)
    # ------------------------------------------------------------------

    def reprint_receipt(
        self,
        order: dict[str, Any],
        cashier_slot: int = 1,
    ) -> bool:
        """Manual reprint of a customer receipt from Reports View."""
        logger.info("Print trigger: reprint receipt for order #%s → slot %d", order.get("invoice_no"), cashier_slot)
        is_busy = getattr(self._pm, "is_busy", None)
        role = {1: "cashier_1", 2: "cashier_2"}.get(cashier_slot, "cashier_1")
        if is_busy is not None and is_busy(role):
            # A late receipt is still on its way out: a copy now could print twice.
            logger.warning("Receipt reprint refused: printer %s is still busy", role)
            return False
        return self._pm.print_receipt({**order, "is_copy": True}, cashier_slot)

# Printing Infrastructure — Progress

> **Last Updated:** 2026-11-26
> **Source of Truth:** `printer_manager.py`, `print_triggers.py`, `escpos_printer.py`, `receipt_templates.py`, `printer_config.py`

---

## Overview

The printing infrastructure provides ESC/POS thermal receipt and kitchen printing with event-driven silent triggers. It is composed of 5 files handling configuration, hardware interface, receipt formatting, print routing, and event-driven trigger logic.

---

## Components

### PrinterManager (`printer_manager.py` — 223 lines)

**Status:** Implemented

- Central routing hub for all print operations.
- **3 printer roles:**
  - `Cashier` — Customer receipts and payment confirmations.
  - `Kitchen` — Order tickets for the kitchen.
  - `Report` — Printed report output.
- **Thread-safe kitchen lock:** Uses a threading lock to prevent concurrent kitchen print jobs from interleaving output.
- **Role-based routing:** Dispatches print jobs to the correct physical printer based on the configured role mapping.
- **Graceful degradation:** Handles printer unavailability without crashing the application.

### PrintTriggers (`print_triggers.py` — 159 lines)

**Status:** Implemented

Event-driven silent printing — print jobs are triggered automatically by business events without requiring user interaction.

**7 trigger points:**

| # | Event | Output | Printer Role |
|---|---|---|---|
| 1 | Order created | Kitchen ticket | Kitchen |
| 2 | Order items modified | Updated kitchen ticket | Kitchen |
| 3 | Order completed | Customer receipt | Cashier |
| 4 | Order status changed | Conditional kitchen update | Kitchen |
| 5 | Shift closed | Shift summary report | Report |
| 6 | Expense recorded | Expense receipt | Cashier |
| 7 | Report generated | Report printout | Report |

### ESCPOSPrinter (`escpos_printer.py`)

**Status:** Implemented

Low-level ESC/POS hardware interface using the `python-escpos` library.

- USB and network printer support.
- Text formatting commands (bold, underline, alignment, font size).
- Barcode and QR code generation.
- Paper cut commands.

### ReceiptTemplates (`receipt_templates.py`)

**Status:** Implemented

Arabic/English bilingual receipt formatting.

- Restaurant header with name, address, phone.
- Order details with item names (English + Arabic), quantities, prices.
- Subtotal, discount, tax, and total.
- Payment method and change.
- Footer with thank-you message.
- Kitchen ticket format (simplified, kitchen-relevant items only).

### PrinterConfig (`printer_config.py`)

**Status:** Implemented

Loads printer configuration from `printers.json`.

- Maps printer roles to hardware device identifiers.
- Supports USB vendor/product IDs and network host/port.
- Fallback behavior when configuration is missing.

---

## Integration

| Integration Point | Status | Details |
|---|---|---|
| OrderService → PrintTriggers | Implemented | Kitchen tickets on create/modify, receipts on complete |
| FinancialService → PrintTriggers | Implemented | Shift summary on close, expense receipts |
| ReportsController → PrinterManager | Implemented | Print reports from frontend |
| Bridge → print actions | Implemented | Reprint and manual print commands |
| Main.py → PrinterManager | Implemented | Instantiated during startup |

---

## Hardware Validation

> [!WARNING]
> **Status: Needs Verification**
>
> The printing code is fully implemented and integrated with the application, but has **not been validated on physical thermal printer hardware**. The following must be tested on the target printer models before production deployment:
>
> - ESC/POS command compatibility with specific printer models.
> - Arabic text rendering and right-to-left support.
> - Paper width handling (58mm vs 80mm).
> - USB and/or network connectivity.
> - Barcode and QR code output quality.
> - Kitchen ticket readability.
> - Concurrent print job handling under load.

---

## Summary

| Component | File | Lines | Status |
|---|---|---|---|
| PrinterManager | `printer_manager.py` | 223 | Implemented |
| PrintTriggers | `print_triggers.py` | 159 | Implemented |
| ESCPOSPrinter | `escpos_printer.py` | — | Implemented |
| ReceiptTemplates | `receipt_templates.py` | — | Implemented |
| PrinterConfig | `printer_config.py` | — | Implemented |
| Hardware validation | — | — | Needs Verification |

---

## Updates since 2026-11-20 (PRs #59 to #110)

> Added 2026-11-26.

- `printer_manager.py`: `initialise()` runs at startup, `shutdown()` on app exit, `get_status()` exposes readiness (bridge action `get_printer_status`) [#78, #84].
- `escpos_printer.py`, `print_triggers.py`: print success reflects real low-level results; errors surface to the operator and can be retried [#84, #98].
- Simulated printer mode (`PROST_PRINTER_SIMULATE=1`): jobs return `True` and write timestamped JSON to `printouts/` [#69].
- `receipt_templates.py`: marked COPY receipts (unpaid/cancelled copies carry warnings and the original date); driver slips for trips [#106, #107].
- `printer_config.py`: updated printer settings [#84].

---

## Update 2026-11-28 (M7: receipt content, fix/expense-own-drawer branch, PR #114)

- `receipt_templates.py`: all four customer receipt templates (dine-in, delivery, takeaway, pickup) now print the date/time on a normal first print, not only on a reprinted copy, and a Subtotal/Discount breakdown line (shown only when non-zero) above the final total. New shared helpers: `_format_invoice_number()` (combines the order's date with the per-day counter into a daily-unique number, e.g. `20261126-0007`, falling back to the bare counter without a usable date), `_print_order_number_and_time()`, `_print_totals_breakdown()`. `print_kitchen_ticket` is intentionally unchanged — it's an internal prep slip, not a customer receipt.
- New `tests/test_regression_m7_receipt_content.py` (27 cases): invoice-number formatting/padding/fallback, date/time on every customer receipt variant (including a missing timestamp), subtotal/discount lines present only when non-zero, and the kitchen ticket's unaffected behaviour.
- Full suite: 1,141 passed, 3 skipped on `dev` @ `00ae73d`. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, finding M7.

---

## Update 2026-11-28 (M8: tip receipt line, fix/expense-own-drawer branch, PR #114)

- `receipt_templates.py`: new `_print_tip_line()` prints "Tip: <amount>" right after Payment/Paid/Change, only when `order["tip_amount"]` is non-zero — deliberately not folded into `_print_totals_breakdown` (Subtotal/Discount), since a tip is not part of the bill. Wired into all four customer receipt templates.
- Full suite: 1,160 passed, 3 skipped. Ruff (`F,E9,I`) clean. Source: [[qa-audit-2026-11-26]] project memory, finding M8.

---

## Update 2026-11-30 (batch 15: Arabic printing on 80 mm, shared USB device)

- New `arabic_raster.py`: a line that contains Arabic is shaped (arabic-reshaper), put in visual order (python-bidi), drawn with the repo font `assets/fonts/NotoNaskhArabic-Regular.ttf` and sent as a 1-bit image exactly paper-wide. Alignment is the x position, double width/height scale the font, bold is a 1 px stroke, leading spaces keep the 12-dot text columns, long lines wrap. ASCII-only lines stay normal text. Pillow's BASIC layout is forced so the result does not depend on libraqm.
- `escpos_printer.py`: `print_text` routes Arabic lines to the image path. If the libraries are missing it returns False and prints nothing (never garbage), so the UI shows the print failure. The real ImportError of python-escpos is now logged.
- `printer_config.py`: `paper_dots` per printer in `printers.json` (default 576 for 80 mm; 384 for 58 mm; multiple of 8, 192 to 832, invalid falls back with an error log).
- Roles that point at the same physical device (same USB vendor/product, same network host/port, same serial device) share one `PrinterDevice`: one open handle, one lock, one whole-ticket lock. Fixes `[Errno 16] Resource busy` when kitchen and cashier_1 use the same USB printer. After a write error the stale handle is closed before reconnecting.
- `printer_manager.py`: builds the shared devices in `initialise()`, every print job holds the device's job lock so a kitchen ticket and a receipt never interleave. New `refresh_status()` retries printers that are not connected.
- Needs `pip install -r requirements.txt` once on each machine (arabic-reshaper, python-bidi, Pillow). The in-app updater does not install Python packages.
- Tests: `tests/test_batch15_arabic_printing.py`.

---

## Update 2026-11-30 (Batch 16, compact tickets and slot fallback)

- Every printout now uses one compact layout: one font size, one row per line, thin single rules instead of stacked `====`/`----` lines, Arabic right-to-left on the right, English centred or on the left, and no scissors glyph (it printed as `?`). Covers the 4 customer receipts (driver slip included), kitchen ticket, amendment ticket, sales report, shift transfer, driver settlement, driver summary and driver day sheet.
- `arabic_raster.py`: `render_columns()` (fixed-column or left/centre/right row, shrinks the font instead of wrapping, optional dark bar) and `render_rule()`. Base size 30 px, text direction follows the first letter, so Arabic lines read right-to-left.
- `escpos_printer.py`: `print_columns()` and `print_rule()`. They return False when the rendering libraries are missing, like Arabic lines.
- `receipt_templates.py`: shared `_print_receipt()`; the order number is the first big line of every receipt and driver slip; times are 12-hour AM/PM; kitchen rows are item and quantity (large, bold) one row per item; `CUT_LINE` is plain dashes. The sales report prints Arabic order type names, payments by method and the expenses block.
- `printer_manager.py`: `_cashier_printer()`. A slot whose printer is not in `printers.json` (slot 2 on a one-printer shop) now prints on `cashier_1` and logs a warning. With no cashier printer at all it still fails and logs an error.
- Tests: `tests/test_batch16_ticket_redesign.py`.

---

## Update 2026-12-01 (batch 17: kitchen ticket header)

- `receipt_templates.py`: the kitchen ticket now leads with the order type on one line, English then Arabic (`DINE IN - صالة`, `DELIVERY - دليفري`, `TAKEAWAY - تيك اواي`, `PICKUP - استلام محل`) at scale 1.75, the dine-in table number under it at 1.9, then the big `Order NO`. Cashier and Print On follow, then the rule and the item/quantity rows. Same header on all four order types; only dine-in prints a table line.
- The type line shrinks by itself if a label is too wide for 80 mm, so the longest one (takeaway) still fits with margin.
- Tests: the Batch 17 block in `tests/test_batch16_ticket_redesign.py`.

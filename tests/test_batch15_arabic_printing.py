"""Batch 15: Arabic printing as images on 80 mm paper, print-failure reporting,
printer status refresh. No real hardware: the escpos Dummy transport is used."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from broast_pos.features.printing_flow.printing_controller import PrintingFlowController
from broast_pos.infrastructure.printing import arabic_raster
from broast_pos.infrastructure.printing.escpos_printer import EscPosPrinter
from broast_pos.infrastructure.printing.printer_config import (
    DEFAULT_PAPER_DOTS,
    PrinterEntry,
    _parse_paper_dots,
)
from broast_pos.infrastructure.printing.printer_manager import PrinterManager

RASTER_HEADER = b"\x1dv0"

pytestmark = pytest.mark.skipif(not arabic_raster.RASTER_AVAILABLE, reason="Arabic libs not installed")


def _black_columns(img):
    px = img.load()
    cols = [x for x in range(img.width) if any(px[x, y] == 0 for y in range(img.height))]
    return cols[0], cols[-1]


def _dummy(paper_dots: int = 576) -> EscPosPrinter:
    p = EscPosPrinter(PrinterEntry(key="kitchen", conn_type="dummy", paper_dots=paper_dots))
    assert p.connect()
    return p


def test_has_arabic():
    assert arabic_raster.has_arabic("بروست")
    assert arabic_raster.has_arabic("Qty 2 ملاحظة")
    assert not arabic_raster.has_arabic("Order NO: 1042 ====")


def test_render_is_paper_wide_one_bit_with_ink():
    img = arabic_raster.render_text_image("بروست ٨ قطع", 576)
    assert img.width == 576 and img.mode == "1"
    assert _black_columns(img)[0] >= 0


def test_alignment_moves_ink():
    left = _black_columns(arabic_raster.render_text_image("دليفري", 576, align="left"))
    center = _black_columns(arabic_raster.render_text_image("دليفري", 576, align="center"))
    right = _black_columns(arabic_raster.render_text_image("دليفري", 576, align="right"))
    assert left[0] < 10
    assert 150 < center[0] < 400
    assert right[1] > 560


def test_leading_spaces_indent_like_text_columns():
    plain = _black_columns(arabic_raster.render_text_image("كولا", 576))[0]
    indented = _black_columns(arabic_raster.render_text_image("   كولا", 576))[0]
    assert indented - plain >= 30


def test_double_height_and_wrapping():
    normal = arabic_raster.render_text_image("كولا", 576)
    tall = arabic_raster.render_text_image("كولا", 576, double_height=True)
    assert tall.height > normal.height
    long_line = "وجبة شاورما دجاج بالجبنة والصوص الحار مع بطاطس كبيرة وعصير برتقال طازج"
    wrapped = arabic_raster.render_text_image(long_line, 576)
    assert wrapped.height > normal.height and wrapped.width == 576
    assert _black_columns(wrapped)[1] < 576


def test_wrapped_indented_line_stays_inside_paper():
    line = "     1  |  وجبة شاورما دجاج بالجبنة والصوص الحار مع بطاطس كبيرة"
    img = arabic_raster.render_text_image(line, 576)
    first, last = _black_columns(img)
    assert first >= 0 and last <= 570  # nothing touches the right edge, so nothing is cut


def test_narrow_paper_still_fits():
    img = arabic_raster.render_text_image("وجبة شاورما دجاج بالجبنة والصوص الحار", 384)
    assert img.width == 384


def test_arabic_line_goes_out_as_raster_and_ascii_as_text():
    p = _dummy()
    assert p.print_text("   2  |  بروست") is True
    out = p._printer.output
    assert RASTER_HEADER in out
    p2 = _dummy()
    assert p2.print_text("Order NO: 1042") is True
    assert RASTER_HEADER not in p2._printer.output
    assert b"Order NO: 1042" in p2._printer.output


def test_raster_width_follows_paper_dots():
    p = _dummy(384)
    p.print_text("كولا")
    out = p._printer.output
    i = out.index(RASTER_HEADER)
    # GS v 0 m xL xH yL yH: xL/xH is the width in bytes
    width_bytes = out[i + 4] + out[i + 5] * 256
    assert width_bytes == 384 // 8


def test_missing_libraries_fail_loudly_instead_of_printing_garbage(monkeypatch):
    monkeypatch.setattr(arabic_raster, "RASTER_AVAILABLE", False)
    p = _dummy()
    assert p.print_text("كولا") is False
    assert RASTER_HEADER not in p._printer.output
    assert p.print_text("Cola") is True


def test_paper_dots_validation():
    assert DEFAULT_PAPER_DOTS == 576
    assert _parse_paper_dots("k", None) == 576
    assert _parse_paper_dots("k", 384) == 384
    assert _parse_paper_dots("k", 100) == 576
    assert _parse_paper_dots("k", 577) == 576
    assert _parse_paper_dots("k", "576") == 576
    assert _parse_paper_dots("k", True) == 576


@pytest.mark.parametrize("method,trigger,args", [
    ("print_kitchen_ticket", "on_order_created", ({"invoice_no": 1},)),
    ("print_amendment_ticket", "on_order_amended", ({"invoice_no": 1}, [{"x": 1}])),
    ("print_customer_receipt", "on_order_completed", ({"invoice_no": 1}, 1)),
    ("print_daily_summary", "on_shift_close", ({}, 1)),
    ("print_settlement_receipt", "on_driver_settled", ({}, 1)),
])
def test_controller_reports_false_result_as_failure(method, trigger, args):
    triggers = MagicMock()
    ctrl = PrintingFlowController(printer_manager=MagicMock(), print_triggers=triggers)
    alerts: list[str] = []
    ctrl.on_print_failure(alerts.append)
    getattr(triggers, trigger).return_value = False
    assert getattr(ctrl, method)(*args) is False
    assert ctrl.failure_count == 1 and len(alerts) == 1
    getattr(triggers, trigger).return_value = True
    assert getattr(ctrl, method)(*args) is True
    assert ctrl.failure_count == 1


def test_refresh_status_retries_disconnected_printers():
    pm = PrinterManager()
    down = MagicMock(is_connected=False)
    down.connect.side_effect = lambda: setattr(down, "is_connected", True) or True
    up = MagicMock(is_connected=True)
    pm._printers = {"kitchen": down, "cashier_1": up}
    assert pm.get_status() == {"kitchen": False, "cashier_1": True}
    assert pm.refresh_status() == {"kitchen": True, "cashier_1": True}
    up.connect.assert_not_called()


# ---- one shared connection per physical device ("Resource busy" fix) ----

def test_roles_on_the_same_usb_device_share_one_handle(monkeypatch):
    from broast_pos.infrastructure.printing import escpos_printer as ep
    from broast_pos.infrastructure.printing import printer_manager as pmod

    opened: list[object] = []

    class FakeUsb:
        def __init__(self, vid, pid):
            if opened and not getattr(opened[-1], "closed", False):
                raise OSError(16, "Resource busy")  # a second claim of the interface fails
            self.closed = False
            opened.append(self)

        def close(self):
            self.closed = True

        def set(self, **k): ...
        def text(self, t): ...

    monkeypatch.setattr(ep, "ESCPOS_AVAILABLE", True)
    monkeypatch.setattr(ep, "Usb", FakeUsb, raising=False)
    cfg = {
        "kitchen": PrinterEntry(key="kitchen", conn_type="usb", vendor_id="0x0483", product_id="0x5743"),
        "cashier_1": PrinterEntry(key="cashier_1", conn_type="usb", vendor_id="0x0483", product_id="0x5743"),
        "cashier_2": PrinterEntry(key="cashier_2", conn_type="usb", vendor_id="0x1111", product_id="0x2222"),
    }
    monkeypatch.setattr(pmod, "load_printer_config", lambda: cfg)
    pm = PrinterManager()
    pm.initialise()
    kitchen, cashier = pm._printers["kitchen"], pm._printers["cashier_1"]
    assert kitchen._device is cashier._device
    assert pm._printers["cashier_2"]._device is not kitchen._device
    assert kitchen.print_text("kitchen line") is True
    assert cashier.print_text("receipt line") is True      # used to fail with Resource busy
    assert cashier.is_connected and kitchen.is_connected


def test_error_reconnect_closes_the_stale_handle_first(monkeypatch):
    from broast_pos.infrastructure.printing import escpos_printer as ep

    class FlakyUsb:
        instances: list = []

        def __init__(self, vid, pid):
            if any(not i.closed for i in FlakyUsb.instances):
                raise OSError(16, "Resource busy")
            self.closed = False
            self.fail_once = not FlakyUsb.instances
            FlakyUsb.instances.append(self)

        def close(self):
            self.closed = True

        def set(self, **k):
            if self.fail_once:
                self.fail_once = False
                raise OSError("io error")

        def text(self, t): ...

    monkeypatch.setattr(ep, "ESCPOS_AVAILABLE", True)
    monkeypatch.setattr(ep, "Usb", FlakyUsb, raising=False)
    p = EscPosPrinter(PrinterEntry(key="kitchen", conn_type="usb", vendor_id="0x0483", product_id="0x5743"))
    assert p.connect()
    assert p.print_text("x") is True            # first write fails, stale handle closed, retry works
    assert len(FlakyUsb.instances) == 2 and FlakyUsb.instances[0].closed


def test_device_key_ignores_case_and_never_shares_dummies():
    from broast_pos.infrastructure.printing.escpos_printer import device_key

    a = PrinterEntry(key="a", conn_type="usb", vendor_id="0x0483", product_id="0x5743")
    b = PrinterEntry(key="b", conn_type="usb", vendor_id="0X0483", product_id="0x5743")
    assert device_key(a) == device_key(b)
    assert device_key(PrinterEntry(key="d", conn_type="dummy")) is None

"""A dead, jammed or slow printer must not freeze the cashier screen.

Before: python-escpos waited up to 60 s per socket call, every printed line
was tried twice after a failure, and all of it ran on the UI thread. A kitchen
printer that did not answer froze confirm_order for minutes; a jammed receipt
printer froze a payment for 60 s.

These tests use real TCP sockets on localhost, no hardware.
"""
from __future__ import annotations

import socket
import threading
import time

import pytest

pytest.importorskip("escpos")

from broast_pos.infrastructure.printing import printer_manager as pm_mod  # noqa: E402
from broast_pos.infrastructure.printing.escpos_printer import EscPosPrinter  # noqa: E402
from broast_pos.infrastructure.printing.print_triggers import PrintTriggers  # noqa: E402
from broast_pos.infrastructure.printing.printer_config import PrinterEntry  # noqa: E402

ORDER = {"invoice_no": 11, "order_type": "takeaway", "cashier_slot": 1, "items": [
    {"product_name": "بروستد", "quantity": 2, "unit_price": 100, "total_price": 200, "notes": ""}] * 6,
    "subtotal": 1200, "total": 1200, "payment_method": "cash", "amount_paid": 1200, "change_given": 0}


class Server:
    """Local stand-in for a network printer. mode: ok | stalled | noaccept | status."""

    def __init__(self, mode="ok", status=b"\x12"):
        self.mode, self.status_byte = mode, status
        self.bytes = 0
        self.cuts = 0
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        self.srv.bind(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        self.keep = []
        if mode == "noaccept":
            # Like a powered-off printer on the LAN: connects are never answered.
            self.srv.listen(0)
            for _ in range(4):
                k = socket.socket()
                k.setblocking(False)
                k.connect_ex(("127.0.0.1", self.port))
                self.keep.append(k)
            return
        self.srv.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            self.keep.append(c)
            if self.mode != "stalled":
                threading.Thread(target=self._read, args=(c,), daemon=True).start()

    def _read(self, c):
        buf = b""
        while True:
            try:
                d = c.recv(4096)
            except OSError:
                return
            if not d:
                return
            self.bytes += len(d)
            buf = (buf + d)[-8:]
            if b"\x1dV" in buf:
                self.cuts += 1
                buf = b""
            if self.mode == "status" and b"\x10\x04" in d:
                c.sendall(self.status_byte)


def printer(port, timeout=1.0, confirm=False):
    return EscPosPrinter(PrinterEntry(key="kitchen", conn_type="network", host="127.0.0.1", port=port,
                                      timeout_s=timeout, confirm_status=confirm))


def manager_with(role, prn):
    m = pm_mod.PrinterManager()
    m._printers[role] = prn
    return m


def test_unanswered_printer_fails_a_ticket_after_one_timeout_not_per_line():
    srv = Server("noaccept")
    m = manager_with("kitchen", printer(srv.port, timeout=1.0))
    t = time.perf_counter()
    out = m.kitchen_ticket_outcome(ORDER)
    took = time.perf_counter() - t
    assert out.ok is False and out.reached is False
    # one connect timeout plus one reconnect attempt, then the rest of the ticket is skipped
    assert took < 3.5, took


def test_jammed_printer_cannot_hold_the_payment_screen():
    srv = Server("stalled")
    m = manager_with("cashier_1", printer(srv.port, timeout=1.0))
    pm_mod.UI_WAIT_S, old = 0.5, pm_mod.UI_WAIT_S
    try:
        waits = []
        for _ in range(12):  # enough tickets to fill every socket buffer
            t = time.perf_counter()
            m.print_receipt(ORDER, 1)
            waits.append(time.perf_counter() - t)
        assert max(waits) < 1.0, waits  # never longer than the UI wait
    finally:
        pm_mod.UI_WAIT_S = old
        m.shutdown()


def test_healthy_printer_still_prints_every_receipt_once():
    srv = Server("ok")
    m = manager_with("cashier_1", printer(srv.port))
    try:
        assert all(m.print_receipt(ORDER, 1) for _ in range(3))
        deadline = time.time() + 3
        while srv.cuts < 3 and time.time() < deadline:
            time.sleep(0.05)
        assert srv.cuts == 3
    finally:
        m.shutdown()


def test_receipt_copy_refused_while_the_first_is_still_printing():
    m = pm_mod.PrinterManager()
    release = threading.Event()
    calls = []

    def slow():
        calls.append(1)
        release.wait(5)
        return True

    pm_mod.UI_WAIT_S, old = 0.2, pm_mod.UI_WAIT_S
    try:
        assert m._bounded("cashier_1", slow) is False   # still printing after the UI wait
        assert m.is_busy("cashier_1")
        triggers = PrintTriggers(m)
        m.print_receipt = lambda order, slot=1: calls.append("copy") or True
        assert triggers.reprint_receipt({"invoice_no": 1}, 1) is False  # no second paper behind the late one
        assert "copy" not in calls
        release.set()
        deadline = time.time() + 3
        while m.is_busy("cashier_1") and time.time() < deadline:
            time.sleep(0.02)
        assert triggers.reprint_receipt({"invoice_no": 1}, 1) is True
    finally:
        pm_mod.UI_WAIT_S = old
        release.set()
        m.shutdown()


@pytest.mark.parametrize("status,paper,expect_ok", [
    (b"\x12", b"\x12", True),    # online, paper present
    (b"\x1a", b"\x12", False),   # offline bit (cover open / error)
    (b"\x12", b"\x72", False),   # paper roll end
])
def test_optional_status_check_catches_offline_and_paper_out(status, paper, expect_ok):
    srv = Server("status")
    answers = iter([status, paper])
    srv.status_byte = b""

    def respond(c):
        buf = b""
        while True:
            try:
                d = c.recv(4096)
            except OSError:  # a failed ticket resets its connection on purpose
                return
            if not d:
                return
            buf += d
            while b"\x10\x04" in buf:
                buf = buf.split(b"\x10\x04", 1)[1][1:]
                c.sendall(next(answers))

    srv._read = respond
    m = manager_with("kitchen", printer(srv.port, timeout=1.0, confirm=True))
    out = m.kitchen_ticket_outcome(ORDER)
    assert out.ok is expect_ok, out.error


def test_status_check_without_an_answer_is_not_counted_as_printed():
    srv = Server("stalled")  # takes the bytes, never answers DLE EOT
    m = manager_with("kitchen", printer(srv.port, timeout=0.5, confirm=True))
    out = m.kitchen_ticket_outcome({**ORDER, "items": ORDER["items"][:1]})
    assert out.ok is False and out.reached is True


def test_status_check_is_off_unless_configured():
    from broast_pos.infrastructure.printing.printer_config import _parse_timeout

    assert PrinterEntry(key="k", conn_type="network").confirm_status is False
    assert PrinterEntry(key="k", conn_type="network").timeout_s == 4.0
    assert _parse_timeout("k", 0) == 4.0 and _parse_timeout("k", "5") == 4.0 and _parse_timeout("k", 8) == 8.0


def test_failed_ticket_connection_is_reset_so_its_rest_cannot_print_later():
    srv = Server("stalled")
    prn = printer(srv.port, timeout=0.5, confirm=True)
    m = manager_with("kitchen", prn)
    out = m.kitchen_ticket_outcome({**ORDER, "items": ORDER["items"][:1]})
    assert out.ok is False and out.reached is True
    assert prn._printer is None and prn.is_connected is False  # aborted, a retry opens a fresh connection

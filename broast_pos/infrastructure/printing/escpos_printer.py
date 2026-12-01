"""
ESC/POS adapter — low-level thermal printer communication.

Wraps ``python-escpos`` to provide a unified interface across USB,
Network, Serial, and Dummy printer connections.  Lines that contain
Arabic are drawn as images (the printer cannot shape Arabic itself);
all other lines are sent as normal text.

Auto-reconnect on connection loss; **never raises** — returns False
on failure so the cashier is never blocked.
"""

from __future__ import annotations

import logging
import threading

from broast_pos.config.config import is_production
from broast_pos.infrastructure.printing import arabic_raster
from broast_pos.infrastructure.printing.printer_config import PrinterEntry

logger = logging.getLogger(__name__)

# python-escpos is optional — may not be installed in dev environments
try:
    from escpos.printer import Dummy, Network, Serial, Usb
    ESCPOS_AVAILABLE = True
except ImportError as exc:
    ESCPOS_AVAILABLE = False
    logger.warning("python-escpos unavailable — physical printing disabled (%s)", exc)


class PrinterDevice:
    """One physical printer: its open handle and locks.

    Several roles (kitchen, cashier_1, ...) can point at the same device.
    They must share one ``PrinterDevice``, because a USB interface can only
    be claimed once ("Resource busy" on the second claim).
    """

    def __init__(self) -> None:
        self.handle = None
        self.connected = False
        self.lock = threading.RLock()      # one low-level call at a time
        self.job_lock = threading.RLock()  # one whole ticket at a time
        # Per-ticket bookkeeping (see EscPosPrinter.begin_job / end_job).
        self.job_active = False
        self.job_failed = False
        self.job_sent = 0                  # low-level calls that reached the printer


class JobOutcome:
    """What happened to one ticket: printed, and whether any byte reached the printer."""

    __slots__ = ("ok", "reached", "error")

    def __init__(self, ok: bool, reached: bool, error: str = "") -> None:
        self.ok, self.reached, self.error = ok, reached, error

    def __bool__(self) -> bool:
        return self.ok


# DLE EOT n real-time status requests (ESC/POS).
_DLE_EOT_PRINTER = b"\x10\x04\x01"   # bit 3 set = offline
_DLE_EOT_PAPER = b"\x10\x04\x04"     # bits 5-6 set = paper roll end


def device_key(entry: PrinterEntry) -> tuple | None:
    """Identity of the physical device behind an entry (None = never shared)."""
    if entry.conn_type == "usb" and entry.vendor_id and entry.product_id:
        return ("usb", entry.vendor_id.lower(), entry.product_id.lower())
    if entry.conn_type == "network" and entry.host:
        return ("network", entry.host, entry.port)
    if entry.conn_type == "serial" and entry.device:
        return ("serial", entry.device)
    return None


class EscPosPrinter:
    """Manages one printer role's ESC/POS connection.

    Thread-safe: all operations are guarded by the device lock. Pass the
    same ``device`` to every role that uses the same physical printer.
    """

    def __init__(self, entry: PrinterEntry, device: PrinterDevice | None = None) -> None:
        self._entry = entry
        self._device = device or PrinterDevice()

    @property
    def _printer(self):
        return self._device.handle

    @_printer.setter
    def _printer(self, value) -> None:
        self._device.handle = value

    @property
    def _connected(self) -> bool:
        return self._device.connected

    @_connected.setter
    def _connected(self, value: bool) -> None:
        self._device.connected = value

    @property
    def _lock(self):
        return self._device.lock

    @property
    def job_lock(self):
        """Hold this for a whole ticket so jobs on a shared device never interleave."""
        return self._device.job_lock

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connect(self) -> bool:
        """Establish connection to the printer.

        Returns:
            True if connected successfully, False otherwise.
        """
        with self._lock:
            return self._connect_unsafe()

    def _connect_unsafe(self) -> bool:
        """Internal connect — caller must hold the lock."""
        if self._connected and self._printer is not None:
            return True  # another role on the same device already opened it
        if self._printer is not None:
            # Stale handle after an error: release the interface before reopening.
            try:
                self._printer.close()
            except Exception:
                logger.debug("Closing stale printer handle failed", exc_info=True)
            self._printer = None
        if self._entry.conn_type not in {"usb", "network", "serial", "dummy"}:
            logger.error("[%s] Unknown printer type: %s", self._entry.key, self._entry.conn_type)
            self._connected = False
            return False
        required = {"usb": (self._entry.vendor_id, self._entry.product_id),
                    "network": (self._entry.host,), "serial": (self._entry.device,)}
        if self._entry.conn_type in required and not all(required[self._entry.conn_type]):
            logger.error("[%s] Incomplete physical printer configuration", self._entry.key)
            self._connected = False
            return False
        if self._entry.conn_type == "dummy" and is_production():
            logger.error("[%s] Dummy printers are forbidden in production", self._entry.key)
            self._connected = False
            return False
        if not ESCPOS_AVAILABLE:
            if self._entry.conn_type != "dummy":
                logger.error("[%s] python-escpos required for physical printing", self._entry.key)
                self._connected = False
                return False
            self._printer = _DummyPrinter()
            self._connected = True
            logger.info("[%s] Explicit development dummy printer", self._entry.key)
            return True

        try:
            if self._entry.conn_type == "usb":
                vid = int(self._entry.vendor_id, 16) if self._entry.vendor_id else 0
                pid = int(self._entry.product_id, 16) if self._entry.product_id else 0
                self._printer = Usb(vid, pid)
            elif self._entry.conn_type == "network":
                self._printer = Network(
                    self._entry.host or "127.0.0.1",
                    port=self._entry.port,
                    timeout=self._entry.timeout_s,
                )
            elif self._entry.conn_type == "serial":
                self._printer = Serial(self._entry.device or "/dev/ttyUSB0")
            elif self._entry.conn_type == "dummy":
                self._printer = Dummy()

            self._connected = True
            logger.info("[%s] Connected (%s)", self._entry.key, self._entry.conn_type)
            return True

        except Exception as exc:
            logger.error("[%s] Connection failed: %s", self._entry.key, exc)
            self._connected = False
            self._printer = None
            return False

    def disconnect(self) -> None:
        """Close the printer connection gracefully."""
        with self._lock:
            if self._printer is not None:
                try:
                    self._printer.close()
                except Exception:
                    # Checkup-Fix: closing the printer handle is best-effort, but log it.
                    logger.debug("Closing printer connection failed", exc_info=True)
            self._printer = None
            self._connected = False

    @property
    def is_connected(self) -> bool:
        """Whether the printer is currently connected."""
        return self._connected

    # ------------------------------------------------------------------
    # Printing operations — NEVER raise
    # ------------------------------------------------------------------

    def print_raw(self, data: bytes) -> bool:
        """Send raw bytes to the printer.

        Returns:
            True on success, False on failure.
        """
        with self._lock:
            return self._ensure_and_exec(lambda p: p._raw(data))

    def print_text(
        self,
        text: str,
        *,
        align: str = "left",
        bold: bool = False,
        double_width: bool = False,
        double_height: bool = False,
    ) -> bool:
        """Print formatted text.

        Args:
            text: The text to print. A line with Arabic is printed as an image.
            align: ``"left"`` | ``"center"`` | ``"right"``
            bold: Bold text.
            double_width: Double character width.
            double_height: Double character height.

        Returns:
            True on success.
        """
        if arabic_raster.has_arabic(text):
            return self._print_arabic_line(
                text, align=align, bold=bold,
                double_width=double_width, double_height=double_height,
            )

        def _do(p):
            p.set(
                align=align,
                bold=bold,
                double_width=double_width,
                double_height=double_height,
            )
            p.text(text + "\n")

        with self._lock:
            return self._ensure_and_exec(_do)

    def _print_arabic_line(self, text: str, *, align: str, bold: bool,
                           double_width: bool, double_height: bool) -> bool:
        """Draw the line with Pillow and print it as a raster image."""
        if not arabic_raster.RASTER_AVAILABLE:
            # Never print garbled Arabic: report the failure so the cashier is told.
            logger.error("[%s] Arabic line not printed: rendering libraries unavailable", self._entry.key)
            return False
        try:
            image = arabic_raster.render_text_image(
                text, self._entry.paper_dots, align=align, bold=bold,
                double_width=double_width, double_height=double_height,
            )
        except Exception as exc:
            logger.error("[%s] Arabic line render failed: %s", self._entry.key, exc)
            return False

        def _do(p):
            p.set(align="left")
            p.image(image)

        with self._lock:
            return self._ensure_and_exec(_do)

    def _print_image(self, image) -> bool:
        def _do(p):
            p.set(align="left")
            p.image(image)

        with self._lock:
            return self._ensure_and_exec(_do)

    def print_columns(self, cells, *, bold: bool = False, scale: float = 1.0,
                      invert: bool = False) -> bool:
        """Print one row of ``(text, width_fraction, align)`` cells as an image.

        One font size for every ticket row, Arabic shaped right-to-left, and
        never wrapped (a too-long row shrinks instead).
        """
        if not arabic_raster.RASTER_AVAILABLE:
            logger.error("[%s] Row not printed: rendering libraries unavailable", self._entry.key)
            return False
        try:
            image = arabic_raster.render_columns(
                cells, self._entry.paper_dots, bold=bold, scale=scale, invert=invert,
            )
        except Exception as exc:
            logger.error("[%s] Row render failed: %s", self._entry.key, exc)
            return False
        return self._print_image(image)

    def print_rule(self) -> bool:
        """Print one thin separator line across the paper."""
        if not arabic_raster.RASTER_AVAILABLE:
            return self.print_line("-", 32)
        return self._print_image(arabic_raster.render_rule(self._entry.paper_dots))

    def print_line(self, char: str = "-", width: int = 32) -> bool:
        """Print a separator line."""
        return self.print_text(char * width, align="center")

    def print_double_line(self, width: int = 32) -> bool:
        """Print a double separator line."""
        return self.print_text("=" * width, align="center")

    def feed(self, lines: int = 1) -> bool:
        """Feed paper by N lines."""
        with self._lock:
            return self._ensure_and_exec(lambda p: p.ln(lines))

    def cut(self) -> bool:
        """Cut the paper."""
        with self._lock:
            return self._ensure_and_exec(lambda p: p.cut())

    # ------------------------------------------------------------------
    # Whole-ticket jobs
    # ------------------------------------------------------------------

    def begin_job(self) -> None:
        """Start one ticket. Hold ``job_lock`` from here to ``end_job``.

        Inside a job the first failed call fails the rest at once: a dead
        printer costs one timeout per ticket, not one per printed line.
        """
        d = self._device
        d.job_active, d.job_failed, d.job_sent = True, False, 0

    def end_job(self, ok: bool) -> JobOutcome:
        """Finish the ticket and report whether it printed and whether bytes got out."""
        d = self._device
        ok = bool(ok) and not d.job_failed
        error = ""
        if ok and self._entry.confirm_status:
            status_error = self.check_status()
            if status_error:
                ok, error = False, status_error
        elif not ok:
            error = "print failed"
        outcome = JobOutcome(ok, d.job_sent > 0, error)
        d.job_active = False
        if not ok and outcome.reached:
            self._abort_connection()
        return outcome

    def _abort_connection(self) -> None:
        """Reset the connection of a failed ticket so its unsent bytes are dropped.

        A normal close keeps sending what is still buffered; if the printer
        comes back, that half ticket would print next to the retry.
        """
        with self._lock:
            # escpos keeps the socket in _device; reading .device would open a new one
            sock = getattr(self._printer, "_device", None) if self._entry.conn_type == "network" else None
            if sock is not None and hasattr(sock, "setsockopt"):
                try:
                    import socket
                    import struct

                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    sock.close()
                except Exception:
                    logger.debug("Aborting printer connection failed", exc_info=True)
            self._printer = None
            self._connected = False

    def check_status(self) -> str:
        """Ask the printer whether it is online with paper. "" means yes.

        Used only when ``confirm_status`` is on: a ticket counts as printed
        only once the printer itself answers after receiving it.
        """
        def ask(p, request: bytes) -> int | None:
            p._raw(request)
            data = p._read()
            return data[0] if data else None

        with self._lock:
            if self._printer is None or not self._connected:
                return "printer not connected"
            try:
                printer_status = ask(self._printer, _DLE_EOT_PRINTER)
                if printer_status is None:
                    return "printer did not answer"
                if printer_status & 0x08:
                    return "printer offline (cover open or error)"
                paper = ask(self._printer, _DLE_EOT_PAPER)
                if paper is None:
                    return "printer did not answer"
                if paper & 0x60:
                    return "paper out"
                return ""
            except Exception as exc:
                self._connected = False
                return f"no status answer: {exc}"

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_and_exec(self, action) -> bool:
        """Auto-reconnect if needed, then execute action.

        Must be called with ``self._lock`` held.
        """
        d = self._device
        if d.job_active and d.job_failed:
            return False  # this ticket already failed: do not wait on the printer again
        ok = self._exec_with_reconnect(action)
        if d.job_active:
            if ok:
                d.job_sent += 1
            else:
                d.job_failed = True
        return ok

    def _exec_with_reconnect(self, action) -> bool:
        if self._entry.conn_type == "dummy" and is_production():
            self._connected = False
            return False
        if self._printer is None or not self._connected:
            if not self._connect_unsafe():
                return False
        try:
            action(self._printer)
            return True
        except Exception as exc:
            logger.error("[%s] Print error: %s — attempting reconnect", self._entry.key, exc)
            self._connected = False
            # One retry after reconnect
            if self._connect_unsafe():
                try:
                    action(self._printer)
                    return True
                except Exception as retry_exc:
                    logger.error("[%s] Retry failed: %s", self._entry.key, retry_exc)
            return False


class _DummyPrinter:
    """Minimal stand-in when python-escpos is not installed."""

    def set(self, **kwargs):
        pass

    def text(self, txt: str):
        logger.debug("[DummyPrinter] %s", txt.strip())

    def ln(self, count: int = 1):
        pass

    def image(self, img, **kwargs):
        logger.debug("[DummyPrinter] <image %sx%s>", getattr(img, "width", "?"), getattr(img, "height", "?"))

    def cut(self):
        logger.debug("[DummyPrinter] --- CUT ---")

    def close(self):
        pass

    def _raw(self, data: bytes):
        pass

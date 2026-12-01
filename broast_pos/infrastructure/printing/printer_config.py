"""
Printer configuration — load and parse ``printers.json``.

Provides typed access to printer connection details for kitchen,
cashier_1, and cashier_2.  Loaded once at app startup and cached.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from broast_pos.config.config import PRINTER_CONFIG_PATH, is_production

logger = logging.getLogger(__name__)


@dataclass
class PrinterEntry:
    """A single printer's connection info."""

    key: str                     # "kitchen", "cashier_1", "cashier_2"
    conn_type: str               # "usb", "network", "serial", "dummy"
    # USB
    vendor_id: str | None = None
    product_id: str | None = None
    # Network
    host: str | None = None
    port: int = 9100
    # Serial
    device: str | None = None
    # Printable width in dots: 576 for 80 mm paper, 384 for 58 mm paper.
    paper_dots: int = 576
    # Seconds one network send/connect may wait. python-escpos defaults to 60,
    # which froze the cashier screen for minutes on a dead or jammed printer.
    timeout_s: float = 4.0
    # Ask the printer for its real-time status (DLE EOT) after each ticket and
    # count the ticket as printed only if it answers "online, paper present".
    # Off by default: enable only for a printer model verified to answer.
    confirm_status: bool = False


DEFAULT_PAPER_DOTS = 576

_config_cache: dict[str, PrinterEntry] | None = None


def load_printer_config() -> dict[str, PrinterEntry]:
    """Load ``printers.json`` and return a dict keyed by printer role.

    Returns:
        ``{"kitchen": PrinterEntry, "cashier_1": PrinterEntry, ...}``
    """
    global _config_cache
    if _config_cache is not None:
        return _config_cache

    config_path = Path(PRINTER_CONFIG_PATH)
    if not config_path.exists():
        logger.error("printers.json not found at %s", config_path)
        _config_cache = {} if is_production() else _build_dummy_config()
        return _config_cache

    try:
        with config_path.open(encoding="utf-8") as f:
            raw: dict = json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("Failed to parse printers.json: %s", exc)
        _config_cache = {} if is_production() else _build_dummy_config()
        return _config_cache

    entries: dict[str, PrinterEntry] = {}
    if not isinstance(raw, dict):
        logger.error("Printer configuration must be an object")
        _config_cache = {}
        return _config_cache
    for key, cfg in raw.items():
        if not isinstance(cfg, dict):
            logger.error("Invalid configuration for printer %s", key)
            continue
        entries[key] = PrinterEntry(
            key=key,
            conn_type=cfg.get("type", "invalid" if is_production() else "dummy"),
            vendor_id=cfg.get("vendor_id"),
            product_id=cfg.get("product_id"),
            host=cfg.get("host"),
            port=cfg.get("port", 9100),
            device=cfg.get("device"),
            paper_dots=_parse_paper_dots(key, cfg.get("paper_dots")),
            timeout_s=_parse_timeout(key, cfg.get("timeout_s")),
            confirm_status=cfg.get("confirm_status") is True,
        )

    _config_cache = entries
    logger.info("Loaded printer config: %s", list(entries.keys()))
    return _config_cache


def _parse_paper_dots(key: str, value: object) -> int:
    """Validate ``paper_dots`` (a multiple of 8 between 192 and 832)."""
    if value is None:
        return DEFAULT_PAPER_DOTS
    if isinstance(value, int) and not isinstance(value, bool) and 192 <= value <= 832 and value % 8 == 0:
        return value
    logger.error("[%s] Invalid paper_dots %r — using %d", key, value, DEFAULT_PAPER_DOTS)
    return DEFAULT_PAPER_DOTS


def _parse_timeout(key: str, value: object) -> float:
    """Validate ``timeout_s`` (1 to 30 seconds)."""
    if value is None:
        return 4.0
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 1 <= value <= 30:
        return float(value)
    logger.error("[%s] Invalid timeout_s %r — using 4", key, value)
    return 4.0


def get_printer_entry(key: str) -> PrinterEntry | None:
    """Get a single printer entry by role key."""
    return load_printer_config().get(key)


def _build_dummy_config() -> dict[str, PrinterEntry]:
    """Fallback — all printers set to dummy for dev/testing."""
    return {
        "kitchen": PrinterEntry(key="kitchen", conn_type="dummy"),
        "cashier_1": PrinterEntry(key="cashier_1", conn_type="dummy"),
        "cashier_2": PrinterEntry(key="cashier_2", conn_type="dummy"),
    }


def reload_config() -> dict[str, PrinterEntry]:
    """Force-reload the printer config (e.g. after admin edits)."""
    global _config_cache
    _config_cache = None
    return load_printer_config()

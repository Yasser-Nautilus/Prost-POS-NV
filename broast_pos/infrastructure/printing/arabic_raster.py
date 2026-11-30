"""
Arabic-as-image rendering for ESC/POS thermal printers.

The printer's built-in fonts cannot shape Arabic (no joining forms, no
right-to-left order), so a line that contains Arabic is drawn here with
Pillow (arabic-reshaper + python-bidi + the bundled Noto Naskh font) and
sent to the printer as a raster image.  ASCII-only lines stay normal text.

Pure functions, no printer access: easy to test and to preview as a PNG.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

_ARABIC_RE = re.compile(r"[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")

FONT_PATH = Path(__file__).resolve().parents[3] / "assets" / "fonts" / "NotoNaskhArabic-Regular.ttf"
BASE_FONT_PX = 30        # one size for the whole ticket; Arabic reads a bit larger than before
CHAR_DOTS = 12           # width of one normal text character (font A)
THRESHOLD = 128

try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    from PIL import Image, ImageDraw, ImageFont
    RASTER_AVAILABLE = FONT_PATH.is_file()
    if not RASTER_AVAILABLE:
        logger.error("Arabic font not found at %s — Arabic lines cannot be printed", FONT_PATH)
except ImportError as exc:  # pragma: no cover - depends on the environment
    RASTER_AVAILABLE = False
    logger.error("Arabic printing libraries missing (%s). Run: pip install -r requirements.txt", exc)


def has_arabic(text: str) -> bool:
    """True if the text contains at least one Arabic-script character."""
    return bool(_ARABIC_RE.search(text))


def _base_dir(text: str) -> str:
    """"R" when the first letter is Arabic (the line reads right-to-left)."""
    for ch in text:
        if ch.isalpha():
            return "R" if _ARABIC_RE.match(ch) else "L"
    return "L"


def _visual(text: str) -> str:
    """Logical text -> shaped text in visual (left-to-right drawing) order."""
    return get_display(arabic_reshaper.reshape(text), base_dir=_base_dir(text))


def _wrap(text: str, font, max_width: int, step: int) -> list[str]:
    """Split ``text`` into lines that fit ``max_width`` dots.

    Leading spaces count ``step`` dots each, the same as when drawing.
    """
    def width(s: str) -> float:
        body = s.lstrip(" ")
        return (len(s) - len(body)) * step + font.getlength(_visual(body))

    if width(text) <= max_width:
        return [text]
    indent = text[: len(text) - len(text.lstrip(" "))]
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = word if not current else f"{current} {word}"
        if current and width(indent + candidate) > max_width:
            lines.append(indent + current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(indent + current)
    return lines


def render_text_image(
    text: str,
    paper_dots: int,
    *,
    align: str = "left",
    bold: bool = False,
    double_width: bool = False,
    double_height: bool = False,
):
    """Render one logical line (it wraps if too long) as a 1-bit image.

    The image is exactly ``paper_dots`` wide so alignment is just the x
    position inside it.  Leading spaces are kept as 12-dot steps so the
    qty column lines up with the text lines around it.
    """
    if not RASTER_AVAILABLE:
        raise RuntimeError("Arabic raster rendering is unavailable")

    sx = 2 if double_width else 1
    sy = 2 if double_height else 1
    px = BASE_FONT_PX * sy
    font = ImageFont.truetype(str(FONT_PATH), px, layout_engine=ImageFont.Layout.BASIC)
    stroke = 1 if bold else 0
    # Width budget in unscaled font pixels (a double-width line is stretched later).
    budget = paper_dots * sy // sx

    ascent, descent = font.getmetrics()
    line_h = ascent + descent + 4
    pieces = []
    for logical in _wrap(text, font, budget, CHAR_DOTS * sy):
        stripped = logical.lstrip(" ")
        indent = (len(logical) - len(stripped)) * CHAR_DOTS * sy
        shown = _visual(stripped)
        tw = int(font.getlength(shown)) + 2 * stroke
        canvas = Image.new("L", (paper_dots * sy // sx if sx != sy else paper_dots, line_h), 255)
        cw = canvas.width
        if align == "center":
            x = (cw - tw) // 2
        elif align == "right":
            x = cw - tw
        else:
            x = indent
        ImageDraw.Draw(canvas).text((max(x, 0) + stroke, 2), shown, font=font, fill=0, stroke_width=stroke)
        if cw != paper_dots:
            canvas = canvas.resize((paper_dots, line_h), Image.NEAREST)
        pieces.append(canvas)

    out = Image.new("L", (paper_dots, line_h * len(pieces)), 255)
    for i, piece in enumerate(pieces):
        out.paste(piece, (0, i * line_h))
    return out.point(lambda v: 255 if v > THRESHOLD else 0).convert("1")


# ---------------------------------------------------------------------------
# Compact ticket layout: rows of cells and rules, all in ONE font size
# ---------------------------------------------------------------------------
MIN_FONT_PX = 18         # a cell shrinks down to this before it is cut short
CELL_GAP = 10


def _font(px: int):
    return ImageFont.truetype(str(FONT_PATH), px, layout_engine=ImageFont.Layout.BASIC)


def _row_height(font) -> int:
    ascent, descent = font.getmetrics()
    return int((ascent + descent) * 0.8) + 2


def render_rule(paper_dots: int, *, dashed: bool = True):
    """One thin separator, 7 dots tall (replaces the stacked ==== / ---- lines)."""
    img = Image.new("L", (paper_dots, 7), 255)
    draw = ImageDraw.Draw(img)
    if dashed:
        for x in range(0, paper_dots, 12):
            draw.line([(x, 3), (min(x + 7, paper_dots - 1), 3)], fill=0, width=2)
    else:
        draw.line([(0, 3), (paper_dots - 1, 3)], fill=0, width=2)
    return img.point(lambda v: 255 if v > THRESHOLD else 0).convert("1")


def render_columns(
    cells,
    paper_dots: int,
    *,
    bold: bool = False,
    scale: float = 1.0,
    invert: bool = False,
):
    """Render ONE row of cells; it never wraps.

    ``cells`` is a list of ``(text, width_fraction, align)`` from left to right.
    With every fraction set the row is a fixed-column table.  With
    ``width_fraction=None`` the cells sit at the left / centre / right edge of
    the paper instead.  If a row does not fit, the whole row gets a smaller
    font (down to ``MIN_FONT_PX``) rather than a second line.
    """
    if not RASTER_AVAILABLE:
        raise RuntimeError("Arabic raster rendering is unavailable")
    stroke = 1 if bold else 0
    fixed = all(c[1] is not None for c in cells)
    px = max(round(BASE_FONT_PX * scale), MIN_FONT_PX)
    while True:
        font = _font(px)
        widths = [int(font.getlength(_visual(t))) + 2 * stroke if t else 0 for t, _, _ in cells]
        if fixed:
            slots = [int(f * paper_dots) - CELL_GAP for _, f, _ in cells]
            fits = all(w <= sl for w, sl in zip(widths, slots))
        else:
            fits = sum(widths) + CELL_GAP * (len([w for w in widths if w]) - 1) <= paper_dots
        if fits or px <= MIN_FONT_PX:
            break
        px -= 2
    if not fits:
        logger.warning("Ticket row too wide even at %dpx, it will be cut: %r", px, [c[0] for c in cells])

    line_h = _row_height(font)
    canvas = Image.new("L", (paper_dots, line_h), 0 if invert else 255)
    ink = 255 if invert else 0
    draw = ImageDraw.Draw(canvas)
    x_cursor = 0
    for (text, frac, align), tw in zip(cells, widths):
        if not text:
            if fixed:
                x_cursor += int(frac * paper_dots)
            continue
        if fixed:
            x0, x1 = x_cursor, x_cursor + int(frac * paper_dots) - CELL_GAP
            x_cursor += int(frac * paper_dots)
        else:
            x0, x1 = 0, paper_dots
        if align == "right":
            x = x1 - tw
        elif align == "center":
            x = x0 + (x1 - x0 - tw) // 2
        else:
            x = x0
        x = max(x, x0) + stroke
        if invert:
            x += 6 if align == "left" else (-6 if align == "right" else 0)
        draw.text((x, 1), _visual(text), font=font, fill=ink, stroke_width=stroke)
    return canvas.point(lambda v: 255 if v > THRESHOLD else 0).convert("1")

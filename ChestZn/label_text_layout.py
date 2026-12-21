"""Layout of label text in printer dots, shared by the canvas and raster output."""
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPen, QTextLayout, QTextOption


# Identity comes from the label's code and stock context, never from Excel columns.
IDENTITY_FIELDS = frozenset({"gtin", "shk", "sn", "serial", "name", "name_ru"})


def label_field_values(*, gtin="", sn="", shk="", product_fields=None, defaults=None, now=None):
    defaults = {str(key).lower(): str(value) for key, value in (defaults or {}).items()
                if isinstance(value, (str, int, float))}
    product = {str(key).lower(): str(value) for key, value in (product_fields or {}).items()
               if isinstance(value, (str, int, float))}
    name = next((value.strip() for value in (
        product.get("name_ru", ""), product.get("name", ""), defaults.get("product_name", ""),
        defaults.get("title", ""), defaults.get("name_ru", ""),
    ) if value.strip()), "")
    values = {
        "gtin": gtin, "shk": shk, "sn": sn, "serial": sn, "name": name, "name_ru": name,
        "date": (now or datetime.now()).strftime("%d.%m.%Y"), "qty": "1 " + "\u0448\u0442.",
    }
    for key, value in defaults.items():
        values.setdefault(key, value)
    values.update({key: value for key, value in product.items() if key not in IDENTITY_FIELDS})
    return values


def format_field_text(field, values):
    """Format the same text for preview, raster and native printer commands."""
    name = str(field.get("name") or "").strip().lower()
    caption = str(field.get("label") or "").strip()
    if field.get("static_text"):
        return caption
    value = str(values.get(name) or "").strip()
    if name in ("name", "name_ru"):
        return value or caption
    if value:
        return f"{caption}: {value}" if caption else value
    if "{" in caption and "}" in caption:
        try:
            return caption.format_map(values)
        except (KeyError, IndexError, AttributeError, ValueError, TypeError):
            pass
    return caption


def label_size_dots(width_mm, height_mm, dpi):
    return tuple(max(60, round(mm / 25.4 * dpi)) for mm in (width_mm, height_mm))


def field_frame(text, field, bounds, dpi):
    return layout_text(text, field, int(field.get("x", 16)), int(field.get("y", 16)),
                       bounds, dpi, field.get("width"), field.get("height"))


def text_bounds(width: int, height: int, dpi: int) -> QRect:
    # The printable inset is independent of the editor's ruler/grid overlays.
    margin = max(2, round(dpi / 25.4))
    return QRect(margin, margin, max(1, width - 2 * margin), max(1, height - 2 * margin))


@dataclass
class TextFrame:
    rect: QRect
    font: QFont
    lines: list
    ascent: int
    line_height: int
    fits: bool
    rotation: int = 0


def _wrap(paragraphs, font, width):
    """Qt breaks at word boundaries, then at grapheme boundaries for long tokens."""
    option = QTextOption()
    option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    result = []
    fits_width = True
    for paragraph in paragraphs:
        if not paragraph:
            result.append("")
            continue
        layout = QTextLayout(paragraph, font)
        layout.setTextOption(option)
        # QTextLine indexes UTF-16 code units, not Python Unicode code points.
        data = paragraph.encode("utf-16-le", errors="surrogatepass")
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            start = 2 * line.textStart()
            end = start + 2 * line.textLength()
            result.append(data[start:end].decode("utf-16-le", errors="surrogatepass"))
            fits_width = fits_width and line.naturalTextWidth() <= width + 0.5
        layout.endLayout()
    return result, fits_width


def layout_text(text: str, field: dict, x: int, y: int, bounds: QRect, dpi: int,
                width: Optional[int] = None, height: Optional[int] = None) -> TextFrame:
    angle = int(field.get("rotation") or 0) % 360
    if angle not in (0, 90, 180, 270):
        raise ValueError("Поворот поля должен быть кратен 90°.")
    if angle:
        sideways = angle in (90, 270)
        bw, bh = bounds.width(), bounds.height()
        ax = min(max(0, x - bounds.x()), bw - 1)
        ay = min(max(0, y - bounds.y()), bh - 1)
        box = QRect(0, 0, bh if sideways else bw, bw if sideways else bh)
        local = layout_text(text, dict(field, rotation=0), ay if sideways else ax,
                            ax if sideways else ay, box, dpi, height if sideways else width,
                            width if sideways else height)
        r = local.rect
        local.rect = (QRect(bounds.x() + r.y(), bounds.y() + r.x(), r.height(), r.width())
                      if sideways else r.translated(bounds.topLeft()))
        local.rotation = angle
        return local
    paragraphs = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    right, bottom = bounds.x() + bounds.width(), bounds.y() + bounds.height()
    x, y = max(bounds.x(), x), max(bounds.y(), y)
    width, height = int(width or 0), int(height or 0)
    fixed_w = min(width, bounds.width()) if width > 0 else None
    fixed_h = min(height, bounds.height()) if height > 0 else None
    spacing = float(field.get("line_spacing") or 1.15)
    min_px = max(8, round(6 * dpi / 72))
    px = max(min_px, round(max(6, int(field.get("font_size") or 10)) * dpi / 72))
    while True:
        font = QFont("Arial")
        font.setBold(bool(field.get("bold")))
        font.setItalic(bool(field.get("italic")))
        font.setPixelSize(px)
        metrics = QFontMetrics(font)
        longest = max(metrics.horizontalAdvance(p) for p in paragraphs)
        bw = fixed_w or min(bounds.width(), max(32, right - x), max(8, longest + 8))
        usable = max(1, bw - 6)
        lines, fits_width = _wrap(paragraphs, font, usable)
        line_height = max(1, round(metrics.height() * spacing))
        # Last line needs its ink height, not an extra line interval.
        natural_h = 4 + metrics.height() + (len(lines) - 1) * line_height
        available = fixed_h or min(bounds.height(), max(18, bottom - y))
        if (fits_width and natural_h <= available) or px <= min_px:
            break
        px = max(min_px, px - max(1, (px - min_px) // 4))
    bh = fixed_h or min(bounds.height(), natural_h)
    rect = QRect(min(x, right - bw), min(y, bottom - bh), bw, bh)
    return TextFrame(rect, font, lines, metrics.ascent(), line_height, fits_width and natural_h <= bh)


def draw_text_frame(painter, frame: TextFrame, color: QColor) -> None:
    painter.save()
    try:
        painter.setClipRect(frame.rect, Qt.IntersectClip)
        painter.setFont(frame.font)
        painter.setPen(QPen(color))
        box = frame.rect
        if frame.rotation:
            x, y, w, h = box.x(), box.y(), box.width(), box.height()
            ox, oy = {90: (x+w, y), 180: (x+w, y+h), 270: (x, y+h)}[frame.rotation]
            painter.translate(ox, oy)
            painter.rotate(frame.rotation)
            box = QRect(0, 0, h, w) if frame.rotation in (90, 270) else QRect(0, 0, w, h)
        x = box.x() + 3
        y = box.y() + 2 + frame.ascent
        for line in frame.lines:
            if y - frame.ascent >= box.y() + box.height():
                break
            painter.drawText(x, y, line)
            y += frame.line_height
    finally:
        painter.restore()

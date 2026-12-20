"""Exercise real editor mouse handlers and the production raster builders without I/O."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def exercise(profile):
    assert Path(os.environ["APPDATA"]).resolve() == profile == Path(os.environ["LOCALAPPDATA"]).resolve()
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    sys.path.insert(0, str(ROOT))
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest

    from label_preview import LabelPreviewWidget
    from label_text_layout import layout_text, text_bounds
    from printer import build_wysiwyg_tspl_from_template, build_wysiwyg_zpl_from_template, render_template_section_to_qimage

    app = QApplication.instance() or QApplication([])
    dpi, section = 203, {"w": 58, "h": 40, "dpi": 203}
    w, h = round(58 / 25.4 * dpi), round(40 / 25.4 * dpi)
    bounds = text_bounds(w, h, dpi)
    field = {"name": "static_text", "static_text": True, "label": "Ручной текст", "x": 37, "y": 53, "font_size": 9}
    section["fields"] = [field]
    widget = LabelPreviewWidget()
    widget.show_ruler = widget.show_grid = widget.show_safety_margin = False
    widget.set_template(section)
    widget.resize(w + 36, h + 36)
    widget.show()
    app.processEvents()

    class Editor:
        @staticmethod
        def _update_field_position(tab, row, x, y):
            field.update(x=x, y=y)

        @staticmethod
        def _update_field_dimensions(tab, row, width, height):
            field.update(width=width, height=height)

    widget.parent_admin = Editor()
    key = ("combined", 0)

    def paint():
        app.processEvents()
        widget.grab()
        return widget._text_dot_rects[key]

    def hit(kind):
        paint()
        return next(rect for rect, tab, row, name, k in widget._field_rects if k == kind).center()

    # Select then click a 8-pixel handle. A click must not lock auto sizing.
    origin = paint()
    assert origin.width() > origin.height() * 2, origin
    QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, hit("text"))
    right = hit("handle:mr")
    QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, right)
    assert paint() == origin and "width" not in field
    QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, right)
    assert paint() == origin
    QTest.mouseMove(widget, right + QPoint(1, 0))
    first = paint()
    assert first.topLeft() == origin.topLeft() and first.height() == origin.height()
    assert abs(first.width() - origin.width()) <= round(dpi / 25.4), (origin, first)
    finish = right + QPoint(18, 0)
    QTest.mouseMove(widget, finish)
    sized = paint()
    QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, finish)
    assert paint() == sized and field["width"] == sized.width() and field["height"] == sized.height()

    # Drag each side/corner at a non-integer zoom. Untouched/opposite edges must not snap.
    widget.resize(round(w * 1.37) + 36, round(h * 1.37) + 36)
    widget.snap_to_grid = False
    for name, dx, dy in (("tl", -4, -4), ("tc", 0, -4), ("tr", 4, -4), ("ml", -4, 0),
                         ("mr", 4, 0), ("bl", -4, 4), ("bc", 0, 4), ("br", 4, 4)):
        before = paint()
        p = hit("handle:" + name)
        QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, p)
        assert paint() == before
        end = p + QPoint(dx, dy)
        QTest.mouseMove(widget, end)
        after = paint()
        QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, end)
        assert paint() == after and after != before, (name, before, after)
        if "l" not in name:
            assert before.left() == after.left(), name
        if "r" not in name:
            assert before.right() == after.right(), name
        if "t" not in name:
            assert before.top() == after.top(), name
        if "b" not in name:
            assert before.bottom() == after.bottom(), name

    # Move an auto-wrapped field away from the right edge: never turn into a different shape on drop.
    del field["width"], field["height"]
    field.update(x=325, y=40, label="Мягкая зимняя шуба")
    before = paint()
    p = hit("text")
    QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, p)
    end = p + QPoint(-120, 6)
    QTest.mouseMove(widget, end)
    after = paint()
    assert after.size() == before.size() and after.x() < before.x()
    QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, end)
    assert paint() == after, (before, after, paint())
    p = hit("text")
    QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, p)
    end = p + QPoint(440, 350)
    QTest.mouseMove(widget, end)
    edge = paint()
    QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, end)
    assert edge.size() == after.size() and bounds.contains(edge) and paint() == edge

    # Long tokens and explicit/empty lines in Russian survive a section's JSON round trip.
    field.update(x=34, y=44, width=180, height=210, font_size=8,
                 label="Тёплая шуба 42\n\nСверхдлинноесловобезпробелов")
    section = json.loads(json.dumps(section, ensure_ascii=False))
    field = section["fields"][0]
    widget.set_template(section)
    widget._selected = None
    widget.resize(w + 36, h + 36)
    app.processEvents()
    frame = layout_text(field["label"], field, field["x"], field["y"], bounds, dpi, field["width"], field["height"])
    assert frame.fits and "" in frame.lines and len(frame.lines) >= 4, frame
    assert "".join(frame.lines) == field["label"].replace("\n", "")
    assert paint() == frame.rect
    img = render_template_section_to_qimage("", section, {})
    assert (img.width(), img.height()) == (w, h)
    # Compare actual ink bands in the printed bitmap and in the unselected editor canvas at 1:1.
    canvas = widget.grab().toImage()
    _, ox, oy, _, _ = widget._get_scale_and_offset()
    box = frame.rect

    def ink_rows(image, dx, dy):
        return {y for y in range(box.y(), box.y() + box.height())
                if any(image.pixelColor(x + dx, y + dy).green() < 180
                       for x in range(box.x(), box.x() + box.width()))}

    print_rows, screen_rows = ink_rows(img, 0, 0), ink_rows(canvas, ox, oy)
    assert print_rows and max(print_rows) - min(print_rows) >= frame.line_height * 3
    assert print_rows.issubset({r + d for r in screen_rows for d in (-1, 0, 1)})
    assert screen_rows.issubset({r + d for r in print_rows for d in (-1, 0, 1)})
    assert all(box.contains(x, y) for y in range(h) for x in range(w) if img.pixelColor(x, y).green() < 180)
    assert b"^GFA," in build_wysiwyg_zpl_from_template("", section, {})
    assert b"BITMAP 0,0," in build_wysiwyg_tspl_from_template("", section, {})

    # No silent clipping even if a fixed-size frame cannot hold all text at the minimum font.
    field.update(width=26, height=17)
    try:
        render_template_section_to_qimage("", section, {})
    except ValueError as exc:
        assert "не помещается" in str(exc)
    else:
        raise AssertionError("Expected an explicit overflow error")
    assert not layout_text(field["label"], field, 34, 44, bounds, dpi, 26, 17).fits
    token = "Ш42🔵АБВ" * 4
    unicode_frame = layout_text(token, field, 30, 30, bounds, dpi, 120, 280)
    assert unicode_frame.fits and "".join(unicode_frame.lines) == token and len(unicode_frame.lines) > 1
    # GTIN must not lose digits after dragging its frame below the required size.
    field = {"name": "gtin", "label": "GTIN", "x": 45, "y": 45,
             "width": 400, "height": 50, "font_size": 10}
    section["fields"] = [field]
    widget.set_template(section)
    widget._current_gtin = "04600000000001"
    sample = "GTIN: 04600000000001"
    widget._selected = None
    QTest.mouseClick(widget, Qt.LeftButton, Qt.NoModifier, hit("text"))
    for handle, displacement in (("mr", QPoint(-250, 0)), ("bc", QPoint(0, -45))):
        if handle == "bc":
            field.update(width=400, height=80)
        before = paint()
        start = hit("handle:" + handle)
        QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(widget, start + displacement)
        live = paint()
        QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, start + displacement)
        assert live == paint() and live.topLeft() == before.topLeft()
        assert live.width() <= before.width() and live.height() <= before.height()
        frame = layout_text(sample, field, field["x"], field["y"], bounds, dpi, field["width"], field["height"])
        assert frame.fits and "".join(frame.lines) == sample, (live, frame)
        assert not render_template_section_to_qimage("", section, {"gtin": widget._current_gtin}).isNull()

        if handle == "mr":
            assert 24 < live.width() < before.width()
        else:
            assert 16 < live.height() < before.height()
    assert widget._preview_field_text(dict(field, label="")) == widget._current_gtin
    widget.close()
    print("TEXT_FRAMES_OK")


class TextFrameRegression(unittest.TestCase):
    def test_editor_and_raster(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-text-frames-") as tmp:
            profile = Path(tmp).resolve()
            result = subprocess.run(
                [sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                                   QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
            self.assertIn("TEXT_FRAMES_OK", result.stdout)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

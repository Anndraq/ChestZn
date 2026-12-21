"""Customer layout controls in a disposable profile. No SQL, network, or physical print."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def exercise():
    sys.path.insert(0, str(ROOT))
    assert os.environ["APPDATA"] == os.environ["LOCALAPPDATA"]
    from PySide6.QtCore import QRectF
    from PySide6.QtWidgets import QApplication, QInputDialog
    from admin_window import AdminWindow
    from store import Store
    import db
    import sync
    from printer import render_template_section_to_qimage, _gdi_exact_origin
    assert Path(os.environ["APPDATA"]) in Path(db.DB_FILE).resolve().parents
    app = QApplication([])
    store = Store()
    text = {"name": "static_text", "static_text": True, "label": "ОК", "font_size": 8,
            "x": 168, "y": 24, "width": 105, "height": 42}
    dm = {"name": "dataMatrix", "size": 10, "x": 16, "y": 20}
    assert store.create_template("ui", "Учебный", {"combined":
        {"w": 58, "h": 40, "dpi": 203, "fields": [text, dm]}})["ok"]
    with patch.object(sync, "template_batch_choices", return_value=({}, "Учебный автономный режим")), patch.object(
            AdminWindow, "_get_live_connected_devices", staticmethod(lambda: [])), patch.object(
            AdminWindow, "_refresh_dashboard", lambda self: None):
        w = AdminWindow(store)
        w._dashboard_metrics_timer.stop()
        try:
            w.switch("templates")
            select = w._tpl_tab_widgets["combined"]["fields"].selectRow
            section = lambda: w._collect_all_config()["combined"]
            select(1)
            for index, expected in ((0, 10), (1, 20)):
                w.tpl_dm_preset.activated.emit(index)
                assert section()["fields"][1]["size"] == expected
            with patch.object(QInputDialog, "getDouble", return_value=(13.7, True)):
                w.tpl_dm_preset.activated.emit(2)
            with patch.object(QInputDialog, "getDouble", return_value=(0, False)):
                w.tpl_dm_preset.activated.emit(2)
            assert section()["fields"][1]["size"] == 13.7
            w.tpl_field_angle.activated.emit(1)
            assert section()["fields"][1]["rotation"] == 90
            select(0)
            for index in (1, 2, 3, 0):
                w.tpl_field_angle.activated.emit(index)
                f = section()["fields"][0]
                assert (f["rotation"], f["width"], f["height"]) == (
                    index*90, 42 if index % 2 else 105, 105 if index % 2 else 42)
            orientation = w._tpl_tab_widgets["combined"]["orientation"]
            before = section()
            orientation.activated.emit(1)
            turned = section()
            assert (turned["w"], turned["h"]) == (40, 58)
            code = "010460000000000021TEST000000001"
            from PySide6.QtGui import QTransform
            from PySide6.QtCore import Qt
            from printer import _qimage_to_mono_raster
            # Qt glyph hinting can differ after rotation, but the matrix, including
            # all quiet-zone pixels, must rotate into the same printer-dot box.
            old = render_template_section_to_qimage(code, before, {})
            new = render_template_section_to_qimage(code, turned, {})
            expect = old.transformed(QTransform().rotate(90), Qt.FastTransformation)
            assert new.size() == expect.size()
            f = turned["fields"][1]
            side = round(13.7 * 203 / 25.4)
            assert new.copy(f["x"], f["y"], side, side) == expect.copy(f["x"], f["y"], side, side)
            orientation.activated.emit(0)
            again = section()
            assert [(f["x"], f["y"], f.get("rotation",0)) for f in again["fields"]] == [
                (f["x"], f["y"], f.get("rotation",0)) for f in before["fields"]]
            assert w._tpl_save()
            saved = store.get_template("ui")["config"]["combined"]
            assert saved["fields"][1]["size"] == 13.7
            assert _gdi_exact_origin(saved, {}, QRectF(1,1,56,38)) == (1,1)
            with unittest.TestCase().assertRaisesRegex(ValueError, "не уменьшен"):
                _gdi_exact_origin(saved, {}, QRectF(20,20,10,5))
            # Exercise production QPainter/QPrinter logic, substituting an explicitly
            # file-only device. Neither constructor nor setPrinterName selects hardware.
            from PySide6.QtPrintSupport import QPrinter
            from PySide6.QtPdf import QPdfDocument
            from printer import _print_sections_via_windows_gdi
            output = Path(os.environ["APPDATA"]) / "synthetic-label.pdf"

            class PDFQueue(QPrinter):
                def __init__(self, *args):
                    super().__init__(*args)
                    self.setOutputFormat(QPrinter.PdfFormat)
                    self.setOutputFileName(str(output))

                def setPrinterName(self, name):
                    assert name == "isolated-pdf-test"

            for sw, sh in ((58, 40), (40, 58)):
                page = {"w": sw, "h": sh, "dpi": 203, "fields": [
                    dict(dm, exact_dm_size=True, x=72, y=80)]}
                with patch("PySide6.QtPrintSupport.QPrinter", PDFQueue):
                    result = _print_sections_via_windows_gdi("isolated-pdf-test", code, [page], {})
                assert result["ok"], result
                pdf = QPdfDocument()
                assert pdf.load(str(output)) == QPdfDocument.Error.None_
                size = pdf.pagePointSize(0)
                assert pdf.pageCount() == 1
                # PDF page sizes are rounded to a whole PostScript point by Qt.
                assert abs(size.width()*25.4/72 - sw) < .3 and abs(size.height()*25.4/72 - sh) < .3
                pdf.close()
                del pdf
            tiny = dict(saved, fields=[dict(dm, size=4, exact_dm_size=True)])
            with unittest.TestCase().assertRaisesRegex(ValueError, "слишком мал"):
                render_template_section_to_qimage(code, tiny, {})
            select(1)
            with patch.object(QInputDialog, "getDouble", return_value=(80, True)):
                w.tpl_dm_preset.activated.emit(2)
            assert not w._tpl_save()
            assert store.get_template("ui")["config"]["combined"] == saved
        finally:
            w.close()
            app.processEvents()
            db.close_all_connections()


class CustomerLabelControls(unittest.TestCase):
    def test_template_selection_rotation_persistence_and_exact_bounds(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-print-controls-") as tmp:
            env = dict(os.environ, APPDATA=tmp, LOCALAPPDATA=tmp, QT_QPA_PLATFORM="offscreen",
                       PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
            proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--check"],
                                  cwd=ROOT, env=env, capture_output=True, encoding="utf-8",
                                  errors="replace", timeout=40)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    if "--check" in sys.argv:
        exercise()
    else:
        unittest.main()

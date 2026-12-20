"""Render supplier Excel preview/mapping with the actual application stylesheet, offscreen."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def exercise(folder):
    from types import SimpleNamespace
    from unittest.mock import patch

    sys.path.insert(0, str(ROOT))
    assert Path(os.environ["APPDATA"]).resolve() == folder
    from openpyxl import Workbook
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication, QFileDialog, QFrame, QInputDialog, QMessageBox
    from import_codes_window import ImportCodesWindow
    from styles import get_qss
    from cz_import import parse_cz_code
    from supplier_import import MappingDialog, mapped_rows

    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Код маркировки", "Артикул"])
    # Synthetic source with 91 and 92 inside the serial and a real Excel GS escape.
    prefix = "010460000000000121"
    serial = "5AB91(CD92?EF"
    excel_code = prefix + serial + "_x001D_91TEST_x001D_92FIXTURE"
    sheet.append([excel_code, "SKU-1"])
    path = folder / "test-preview.xlsx"
    workbook.save(path)
    workbook.close()
    original = excel_code.replace("_x001D_", "\x1d")
    rows, rejected = mapped_rows(path, sheet.title, 1, 0, None, {1: "model"})
    assert rejected == 0 and len(rows) == 1
    assert rows[0]["sn"] == serial and rows[0]["code"] == original
    assert parse_cz_code(original)["sn"] == serial
    assert parse_cz_code(excel_code.lower())["sn"] == serial.lower()
    assert parse_cz_code(prefix + serial + "\x1d")["sn"] == serial
    assert parse_cz_code(prefix + "TEST00000000191TEST92FIXTURE")["sn"] == "TEST000000001"
    delimited = parse_cz_code(prefix + serial + "\x1d91A92B\x1d92FIXTURE")
    assert (delimited["sn"], delimited["verify"], delimited["crypto"]) == (serial, "A92B", "FIXTURE")
    old_export = parse_cz_code(prefix + "ABCDEFGHIJKLM91ABCD\x1d92FIXTURE")
    assert (old_export["sn"], old_export["verify"], old_export["crypto"]) == ("ABCDEFGHIJKLM", "ABCD", "FIXTURE")
    app = QApplication([])
    store = SimpleNamespace(points=[{"id": "P1", "name": "Test"}], current_point="P1")
    dialog = ImportCodesWindow(store, to_server=True)

    for theme in ("light", "dark"):
        light = theme == "light"
        app.setStyleSheet(get_qss(theme))
        dialog.show()
        app.processEvents()

        def sampled(widget, x, y, label):
            pic = widget.grab().toImage()
            color = pic.pixelColor(x, y)
            assert (color.lightness() > 145) == light, (theme, label, color.name())

        def text_contrast(widget):
            foreground = widget.palette().color(QPalette.WindowText)
            assert (foreground.lightness() < 145) == light, (theme, foreground.name())

        sampled(dialog, 4, 4, "dialog background")
        for card in dialog.findChildren(QFrame, "card"):
            sampled(card, card.width() - 12, 6, "card")
        text_contrast(dialog.file_input)
        text_contrast(dialog.summary_label)
        dialog.result_log.show()
        app.processEvents()
        sampled(dialog.result_log.viewport(), 5, 5, "results")
        dialog.result_log.hide()
        seen = []

        def inspect_mapping(mapping):
            mapping.show()
            app.processEvents()
            assert mapping.code.currentData() == 0
            assert mapping.preview.rowCount() == 2 and mapping.preview.columnCount() == 2
            horizontal = mapping.preview.horizontalHeader()
            vertical = mapping.preview.verticalHeader()
            assert horizontal.length() + 10 < horizontal.width()
            assert vertical.length() + 10 < vertical.height()
            sampled(horizontal, horizontal.width() - 5, 5, "space to the right of column headings")
            sampled(vertical, 5, vertical.height() - 5, "space below row headings")
            sampled(mapping.preview, 6, 6, "top-left corner")
            mapping._accept_mapping()
            seen.append(True)
            return mapping.result()

        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")), patch.object(
            QInputDialog, "getItem", return_value=("Коды маркировки", True)
        ), patch.object(MappingDialog, "exec", inspect_mapping), patch.object(QMessageBox, "critical") as error:
            dialog.btn_choose.click()
            assert not error.called, error.call_args
        assert seen and dialog.file_input.text() == path.name
        assert dialog.btn_import.isEnabled() and dialog.gtin_table.rowCount() == 1
        assert dialog.gtin_table.item(0, 1).text() == "SKU-1"
        text_contrast(dialog.summary_label)
    dialog.reject()


class ImportThemeTest(unittest.TestCase):
    def test_supplied_excel_preview_and_mapping_follow_both_themes(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-excel-theme-") as tmp:
            profile = Path(tmp).resolve()
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=dict(os.environ, APPDATA=tmp, LOCALAPPDATA=tmp, QT_QPA_PLATFORM="offscreen",
                                   PYTHONIOENCODING="utf-8"), capture_output=True, encoding="utf-8",
                errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and sys.argv[1:2] == ["--exercise"]:
    exercise(Path(sys.argv[2]).resolve())

"""Release regressions for Excel/CSV import and preview-to-print parity."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    import json
    import sqlite3
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    assert Path(os.environ["APPDATA"]).resolve() == Path(os.environ["LOCALAPPDATA"]).resolve() == profile
    sys.path.insert(0, str(ROOT))

    from openpyxl import Workbook
    from PySide6.QtWidgets import QApplication, QDialog
    import db
    from admin_window import AdminWindow
    from label_preview import LabelPreviewWidget
    from label_text_layout import field_frame, label_size_dots, text_bounds
    from printer import _format_field_text, render_template_section_to_qimage, resolve_label_field_values
    from product_catalog import parse_catalog, save_fields
    from supplier_import import MappingDialog, mapped_rows

    app = QApplication([])
    catalog = profile / "catalog.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Catalogue"
    sheet.append(["GTIN", "color", "color", "color_2"])
    sheet.append(["04601234567890", "black", "red", "blue"])
    sheet.append([60123456789, "white", "yellow", "brown"])
    sheet["A3"].number_format = "00000000000000"
    sheet.append([12345678901, "not a formatted GTIN", "", ""])
    book.save(catalog)
    book.close()
    products = parse_catalog(catalog)
    assert products == {
        "04601234567890": {"color": "black", "color_3": "red", "color_2": "blue"},
        "00060123456789": {"color": "white", "color_3": "yellow", "color_2": "brown"},
    }, products

    csv_file = profile / "catalog.csv"
    csv_file.write_text('Products, current, December\nGTIN;Size\n04601234567890;46\n', encoding="utf-8")
    dialog = MappingDialog(None, csv_file, catalog=True)
    dialog.header.setValue(2)
    assert dialog.key.currentData() == 0 and dialog.preview.columnCount() == 2
    dialog._accept_mapping()
    assert dialog.result() == QDialog.Accepted
    assert mapped_rows(csv_file, *dialog.mapping) == (
        [{"external_key": "04601234567890", "label_fields": {"size": "46"}}], 0,
    )

    gtin = "04601234567890"
    prefix = "01" + gtin + "21"
    serial = "5AB91(CD92?EF"
    bare = "12391AB92JKLM"
    marking = profile / "marking.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["Code"])
    for tail in (
        serial + "_x001D_91A92B_x001D_92TAIL",
        "ABCDEFGHIJKLM91ABCD_x001D_92TAIL",
        "ABCDEFGHIJKLM91ABCD92TAIL",
        bare,
        "UNKNOWNLONGSERIAL91ABC92WITHOUTSEPARATORS",
    ):
        sheet.append([prefix + tail])
    book.save(marking)
    book.close()
    records, rejected = mapped_rows(marking, "Sheet", 1, 0, None, {})
    assert rejected == 1
    assert [(r["sn"], r["verify"], r["crypto"]) for r in records] == [
        (serial, "A92B", "TAIL"), ("ABCDEFGHIJKLM", "ABCD", "TAIL"),
        ("ABCDEFGHIJKLM", "ABCD", "TAIL"), (bare, None, None),
    ], records
    headerless = profile / "codes.csv"
    headerless.write_text(prefix + bare + "\n", encoding="utf-8")
    selection = MappingDialog(None, headerless)
    assert selection.header.value() == 0 and selection.code.currentData() == 0
    selection._accept_mapping()
    assert selection.result() == QDialog.Accepted
    rows, rejected = mapped_rows(headerless, *selection.mapping)
    assert len(rows) == 1 and rows[0]["sn"] == bare and rejected == 0

    code = records[0]["code"]
    widget = LabelPreviewWidget()
    widget.set_product_for_preview({
        "code": code, "gtin": gtin, "label_fields": {"name": "Wool coat", "size": "46", "color": "Red"},
    })
    fields_to_check = [
        {"name": "qty", "label": "Quantity"}, {"name": "name_ru", "label": "Name"},
        {"name": "size", "label": ""}, {"name": "sn", "label": "Serial"},
        {"name": "shk", "label": "Barcode"}, {"name": "date", "label": "Date"},
        {"name": "custom", "label": "{name_ru} / {color}"},
    ]
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE pool_codes (code TEXT, label_fields TEXT)")
        conn.execute("CREATE TABLE gtin_map (cz_gtin TEXT, foreign_gtin TEXT)")
        save_fields(conn, gtin, {"size": "48", "color": "Red"})
        conn.execute("INSERT INTO pool_codes VALUES (?, ?)", (code, json.dumps({"name": "Wool coat", "size": "46"})))
        with patch.object(db, "get_conn", return_value=conn):
            real = resolve_label_field_values(code, {"name": "Printer display name"})
    assert real["sn"] == serial and real["shk"] == "" and real["size"] == "46" and real["color"] == "Red"
    for field in fields_to_check:
        assert widget._preview_field_text(field) == _format_field_text(field, real), field

    fields = [dict(fields_to_check[0], width=70, height=18, x=12, y=12, font_size=6)]
    spec = dict(w=58, h=40, dpi=203, fields=fields)
    assert widget.first_text_overflow(spec) == "Quantity"
    checker = SimpleNamespace(label_preview=widget, toast=Mock(), store=Mock(),
                              tpl_name_edit=SimpleNamespace(text=lambda: "Draft"),
                              _current_template=lambda: {"code": "draft"},
                              _collect_all_config=lambda: {"combined": spec})
    checker._tpl_text_fits = lambda section: AdminWindow._tpl_text_fits(checker, section)
    assert not AdminWindow._tpl_save(checker)
    checker.store.update_template.assert_not_called()
    bounds = text_bounds(*label_size_dots(58, 40, 203), 203)
    assert not field_frame(widget._preview_field_text(fields[0]), fields[0], bounds, 203).fits
    try:
        render_template_section_to_qimage(code, spec, real)
    except ValueError:
        pass
    else:
        raise AssertionError("Raster must reject the same geometry")
    fields[0].update(width=240, height=48)
    assert not widget.first_text_overflow(spec)
    assert not render_template_section_to_qimage(code, spec, real).isNull()


class ReleaseTemplateImportRegressions(unittest.TestCase):
    def test_actual_excel_csv_preview_and_raster(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-template-release-") as folder:
            profile = Path(folder).resolve()
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                                   QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _exercise(Path(sys.argv[2]))
    else:
        unittest.main()

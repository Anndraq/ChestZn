"""Exercise single-order spreadsheet import through Qt, SQLite and a fake SQL transport."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def exercise(profile):
    from contextlib import ExitStack
    from unittest.mock import Mock, patch

    from openpyxl import Workbook
    from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

    sys.path.insert(0, str(ROOT))
    assert Path(os.environ["APPDATA"]) == Path(os.environ["LOCALAPPDATA"]) == profile
    import db
    from cz_import import MixedOrdersError, parse_xlsx
    from import_codes_window import ImportCodesWindow
    from mssql import MSSQLManager
    from product_catalog import import_catalog, load_fields, parse_catalog
    from store import Store
    from supplier_import import MappingDialog, mapped_rows

    app = QApplication([])
    windows = []
    assert db.APP_DIR.parent == profile
    # An ephemeral test profile, independent of Windows DPAPI availability.
    with patch.object(db, "get_or_create_key", return_value="0" * 64):
        store = Store()
    point = "TEST"
    store.current_point = point
    store.points = [{"id": point, "name": "Synthetic test point"}]
    gtin = "04601234567890"

    def make_file(name, orders, invalid=()):
        book = Workbook()
        sheet = book.active
        sheet.append(["GTIN", "Код маркировки", "Заказ"])
        for i, order in enumerate(orders):
            code = f"01{gtin}21TEST{name.upper()}{i}" if i not in invalid else "unreadable"
            sheet.append([gtin, code, order])
        path = profile / f"{name}.xlsx"
        book.save(path)
        book.close()
        return str(path)

    single = make_file("single", [None, "  Order A ", "Order A"])
    blank = make_file("blank", ["  ", None])
    mixed = make_file("mixed", ["Order A", None, "Order B"])
    mixed_invalid = make_file("badrow", ["Order A", "Order B"], invalid=(1,))
    direct = parse_xlsx(single)
    mapped, rejected = mapped_rows(single, "Sheet", 1, 1, None, {2: "order"})
    assert len(direct) == len(mapped) == 3 and rejected == 0
    assert direct[0]["order"] is None and mapped[0]["order"] == ""
    for path in (mixed, mixed_invalid):
        for load in (lambda: parse_xlsx(path), lambda: mapped_rows(path, "Sheet", 1, 1, None, {2: "order"})):
            try:
                load()
            except MixedOrdersError as exc:
                assert "Разделите" in str(exc)
            else:
                raise AssertionError("Mixed-order file must be rejected before any write")

    raw_mixed = [dict(row, order=name) for row, name in zip(direct, ["A", "B", None])]
    for result in (
        store.import_codes_from_file(mixed, point),
        store.import_codes_from_file(single, point, parsed_rows=raw_mixed),
    ):
        assert not result["ok"] and "Разделите" in result["info"]
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM pool_codes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0] == 0

    manager = MSSQLManager({})
    with patch.object(manager, "connect", side_effect=AssertionError("No SQL connection for mixed rows")):
        try:
            manager.import_supplier_batch(raw_mixed, title="A", source_name="mixed.xlsx")
        except MixedOrdersError:
            pass
        else:
            raise AssertionError("Server entry point must reject mixed rows")
    for rows, source, title in [(mapped, "single.xlsx", "Order A"), (parse_xlsx(blank), "blank.xlsx", "blank")]:
        connection = Mock()
        cursor = connection.cursor.return_value
        cursor.execute.return_value = cursor
        cursor.fetchone.side_effect = [(0,), None, (41,), (len(rows),)]
        with patch.object(manager, "connect", return_value=connection):
            result = manager.import_supplier_batch(rows, title="placeholder", source_name=source)
        assert result["added"] == len(rows)
        insert = next(call for call in cursor.execute.call_args_list if "OUTPUT INSERTED.id" in call.args[0])
        assert insert.args[2] == title and insert.args[4] == "", insert
        connection.commit.assert_called_once()

    def accept_mapping(mapping):
        assert mapping.code.currentData() == 1
        mapping._accept_mapping()
        return mapping.result()

    chosen = single

    def choose():
        return chosen, ""

    with ExitStack() as stack:
        stack.enter_context(patch.object(QFileDialog, "getOpenFileName", side_effect=lambda *_a, **_k: choose()))
        stack.enter_context(patch.object(QInputDialog, "getItem", return_value=("Коды маркировки", True)))
        stack.enter_context(patch.object(MappingDialog, "exec", accept_mapping))
        errors = stack.enter_context(patch.object(QMessageBox, "warning"))
        confirms = stack.enter_context(patch.object(QMessageBox, "question", return_value=QMessageBox.Yes))
        stack.enter_context(patch.object(QMessageBox, "information"))
        for to_server in (False, True):
            dialog = ImportCodesWindow(store, to_server=to_server)
            windows.append(dialog)
            chosen = single
            dialog.btn_choose.click()
            assert dialog.btn_import.isEnabled() and dialog._order_name == "Order A"
            assert "Заказ: Order A" in dialog.summary_label.text()
            if to_server:
                # No point or scanner/printer assignment exists in a fresh Master profile.
                assert dialog.point_combo is None
                assert "только SQL Server" in dialog.summary_label.text()
                from types import SimpleNamespace
                sql_result = {"batch_id": 10, "added": 3, "skipped": 0}
                with patch("sync.upload_supplier_batch", return_value=sql_result) as upload, patch(
                    "import_codes_window.Thread",
                    side_effect=lambda target, daemon: SimpleNamespace(start=target)
                ), patch.object(store, "import_codes_from_file", side_effect=AssertionError("local write")):
                    dialog.btn_import.click()
                    upload.assert_called_once()
                    assert "point" not in upload.call_args.kwargs
                    assert dialog.result() == 1
                confirms.reset_mock()
            dialog.result_log.setPlainText("Previous file summary")
            chosen = mixed
            dialog.btn_choose.click()
            assert not dialog.btn_import.isEnabled() and not dialog._parsed_rows
            assert dialog._file_path is None and not dialog._order_name and not dialog._rejected_rows
            assert dialog.gtin_table.rowCount() == 0 and not dialog.result_log.toPlainText()
            assert "Разделите" in dialog.summary_label.text()
            dialog._do_import()
            confirms.assert_not_called()
            assert "Разделите" in errors.call_args.args[-1]
            if not to_server:
                chosen = single
                dialog.btn_choose.click()
                dialog.btn_import.click()
                assert "Заказ: Order A" in confirms.call_args.args[2]
                confirms.reset_mock()
    imported = store.import_codes_from_file(blank, point)
    assert imported["ok"] and imported["order"] == "blank"
    with db.get_conn() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT import_batch, COUNT(*) FROM pool_codes GROUP BY import_batch ORDER BY import_batch"
        )] == [("Order A", 3), ("blank", 2)]

    catalog_gtin = "04601234567883"
    catalog = profile / "catalog.xlsx"
    book = Workbook()
    first = book.active
    first.append(["GTIN", "size", "color", "weight"])
    first.append([catalog_gtin, " \t ", "Red", 0])
    second = book.create_sheet("Supplement")
    second.append(["GTIN", "size", "color", "weight"])
    second.append([catalog_gtin, "42", "Green", 5])
    second.append([catalog_gtin, "44", "Blue", 3])
    book.save(catalog)
    book.close()
    expected = {"size": "42", "color": "Red", "weight": "0"}
    assert parse_catalog(catalog) == {catalog_gtin: expected}
    assert import_catalog(catalog) == 1 and load_fields(catalog_gtin) == expected
    from printer import resolve_label_field_values
    from sync import template_batch_products

    # The same GTIN can recur in later orders. Existing codes and their preview
    # must keep the attributes of the order in which they were imported.
    first = parse_xlsx(single)[0]
    later = parse_xlsx(blank)[0]
    for record, order, color in ((first, "Earlier", "Red"), (later, "Later", "Green")):
        record.update(code=record["code"] + "X", order=order, color=color, size="46")
        assert store.import_codes_from_file(single, point, parsed_rows=[record])["ok"]
    assert load_fields(gtin)["color"] == "Green"
    for record, order, color in ((first, "Earlier", "Red"), (later, "Later", "Green")):
        fields = resolve_label_field_values(record["code"])
        assert fields["color"] == color and fields["order"] == order and fields["size"] == "46", fields
        preview, = template_batch_products(store, f"local:{order}")
        assert preview["label_fields"]["color"] == color and preview["label_fields"]["order"] == order, preview

    for dialog in windows:
        dialog.close()
    app.processEvents()
    db.close_all_connections()


class SupplierOrderImport(unittest.TestCase):
    def test_qt_sqlite_server_boundary_and_first_nonempty_catalog_values(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-supplier-order-") as profile:
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", profile],
                cwd=ROOT, env=dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile,
                                   QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        exercise(Path(sys.argv[2]))
    else:
        unittest.main()

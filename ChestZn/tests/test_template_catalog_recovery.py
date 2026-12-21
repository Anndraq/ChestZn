"""Exercise the template editor with synthetic batches in a disposable Qt/SQLite process."""
from contextlib import ExitStack
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _check(profile):
    # Keep QApplication/window wrappers alive through Qt shutdown on Windows.
    global app, win
    assert profile == Path(os.environ["APPDATA"]).resolve() == Path(os.environ["LOCALAPPDATA"]).resolve()
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    sys.path.insert(0, str(ROOT))
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox, QPushButton

    def forbid(*_args, **_kwargs):
        raise AssertionError("Real SQL, network and printer I/O are forbidden")

    with ExitStack() as guards:
        for method in ("connect", "connect_ex", "bind", "sendto"):
            guards.enter_context(patch.object(socket.socket, method, forbid))
        guards.enter_context(patch.object(socket, "getaddrinfo", forbid))
        try:
            import pyodbc
        except ImportError:
            pass
        else:
            guards.enter_context(patch.object(pyodbc, "connect", forbid))
        import db
        import printer
        import sync
        import workstation_engine
        from admin_window import AdminWindow
        from store import Store
        assert profile in Path(db.DB_FILE).resolve().parents
        for name in ("print_code", "print_pallet_label", "_print_sections_via_windows_gdi",
                     "_send_raw_bytes_to_printer"):
            guards.enter_context(patch.object(printer, name, forbid))
        guards.enter_context(patch.object(workstation_engine, "_resolve_config_path",
                                         lambda name="devices_config.json": profile / name))
        for method in ("_refresh_dashboard",):
            guards.enter_context(patch.object(AdminWindow, method, lambda self: None))
        guards.enter_context(patch.object(AdminWindow, "_get_live_connected_devices", staticmethod(lambda: [])))

        def product(gtin, name, article, color, size):
            return {"gtin": gtin, "code": "SYNTHETIC-" + gtin, "sn": "DEMO-SERIAL-XYZ-123",
                    "shk": gtin[1:], "label_fields": {
                        "name_ru": name, "article": article, "color": color, "size": size}}

        a = product("00000000000011", "Пальто", "COAT-TEST", "синий", "40")
        b = product("00000000000022", "Шуба", "FUR-TEST", "белый", "42")
        c = product("00000000000033", "Сапоги", "BOOT-TEST", "серый", "44")
        catalog = {"batches": {"sql:1": "Первая", "sql:2": "Вторая"}, "batch_error": "",
                   "sql:1": [a, b], "sql:2": [c], "product_error": ""}

        def products(_store, key):
            if catalog["product_error"]:
                raise RuntimeError(catalog["product_error"])
            return catalog[key]

        reads = guards.enter_context(patch.object(sync, "template_batch_choices",
            side_effect=lambda _store: ({} if catalog["batch_error"] else dict(catalog["batches"]),
                                        catalog["batch_error"])))
        guards.enter_context(patch.object(sync, "template_batch_products", side_effect=products))
        app = QApplication([])
        store = Store()
        sample = {"print_mode": "combined", "legacy_tab": {"unchanged": [1, 2]},
                  "combined": {"w": 58, "h": 40, "dpi": 203, "layout_flag": True, "fields": [
                      {"name": "static_text", "static_text": True, "label": "Страна: Китай",
                       "width": 200, "height": 58, "x": 11.5, "y": 5, "extra_attr": "keep"},
                      *({"name": key, "label": title, "x": 10, "y": pos * 12}
                        for pos, (key, title) in enumerate(
                            (("color", "Цвет"), ("size", "Размер"), ("article", "Артикул"), ("sn", "Серийный номер")), 1))]}}
        assert store.create_template("sample", "Шуба", sample)["ok"]

        def disk_snapshot():
            with db.get_conn() as conn:
                row = conn.execute("SELECT name,fields_json,config_json FROM label_templates WHERE code='sample'").fetchone()
                return tuple(row)

        win = AdminWindow(store)
        win._dashboard_metrics_timer.stop()

        def wait(condition):
            end = time.monotonic() + 6
            while time.monotonic() < end:
                app.processEvents()
                if condition():
                    return
                time.sleep(.008)
            raise AssertionError("Timed out waiting for template UI operation")

        try:
            win._current_tpl_code = "sample"
            win.switch("templates")
            win.resize(1300, 850)
            win.show()
            wait(lambda: win.tpl_batch_combo.count() == 3)
            batch, combo, preview = win.tpl_batch_combo, win.tpl_product_combo, win.label_preview
            batch.setCurrentIndex(batch.findData("sql:1"))
            wait(lambda: combo.count() == 3 and combo.currentData() == a)
            preview_update = win.tpl_linked_dm_label
            refresh = next(btn for btn in win.stack.currentWidget().findChildren(QPushButton)
                           if btn.text() == "Обновить партии")

            # User opens the popup; typing and Escape never commit a different SKU.
            QTest.mouseClick(combo, Qt.LeftButton)
            wait(lambda: combo.search.isVisible() and combo.search.hasFocus())
            for needle in ("__absent__", "ШуБа", "fur-te", "00022"):
                combo.search.setText(needle)
                rows = combo.results.model().rowCount()
                assert rows == (0 if needle == "__absent__" else 1), (needle, rows)
                assert combo.currentData() == a and preview.product_fields == a["label_fields"]
            QTest.keyClick(combo.search, Qt.Key_Escape)
            assert combo.currentData() == a and not combo.search.isVisible()
            combo.showPopup()
            assert not combo.search.text()
            QTest.keyClicks(combo.search, "fur")
            QTest.keyClick(combo.search, Qt.Key_Return)
            assert combo.currentData() == b and preview.product_fields == b["label_fields"]
            combo.showPopup()
            combo.search.setText("пальТо")
            idx = combo.results.currentIndex()
            QTest.mouseClick(combo.results.viewport(), Qt.LeftButton, pos=combo.results.visualRect(idx).center())
            assert combo.currentData() == a and not combo.search.isVisible()
            print("PASS popup typing, Cyrillic/GTIN/article, click, Enter and Escape")

            win._tpl_insert_field("combined", "static_text", label="Состав: шерсть\nСтрока 2", static_text=True)
            reads_before = reads.call_count
            assert win._tpl_save() and not win._tpl_has_draft()
            assert reads.call_count == reads_before and combo.currentData() == a
            saved = store.get_template("sample")["config"]
            assert saved["legacy_tab"] == sample["legacy_tab"] and saved["combined"]["layout_flag"]
            field0, *rest = saved["combined"]["fields"]
            assert field0["extra_attr"] == "keep" and field0["x"] == 11.5
            assert (field0["label"], field0["width"], field0["height"]) == ("Страна: Китай", 200, 58)
            assert [f["name"] for f in rest] == ["color", "size", "article", "sn", "static_text"]
            assert rest[-1]["label"].endswith("Строка 2") and not any(x in str(saved) for x in ("COAT-TEST", "DEMO-SERIAL"))
            snapshot = disk_snapshot()

            # A same-batch refresh can fail either at the batch list or products.
            catalog["product_error"] = "products offline"
            refresh.click()
            wait(lambda: preview_update.toolTip() == "products offline")
            assert combo.currentData() == a and preview.product_fields == a["label_fields"]
            catalog["batch_error"] = "batches offline"
            refresh.click()
            wait(lambda: preview_update.toolTip() == "batches offline")
            assert batch.currentData() == "sql:1" and combo.count() == 3
            assert combo.currentData() == a and preview._current_sn == a["sn"]
            assert disk_snapshot() == snapshot
            # Switching batches (even unsuccessfully) must not borrow previous samples.
            old_request = win._tpl_catalog_request
            batch.setCurrentIndex(batch.findData("sql:2"))
            wait(lambda: preview_update.toolTip() == "products offline")
            win._on_tpl_catalog_ready(old_request, "products", [a], "")
            assert combo.currentData() is None and not preview.product_fields and not preview._demo_code
            catalog["product_error"] = catalog["batch_error"] = ""
            refresh.click()
            wait(lambda: combo.currentData() == c)
            assert not preview_update.toolTip()
            # A successful empty/deleted row is different from a failed read.
            catalog["sql:2"] = [b]
            refresh.click()
            wait(lambda: "больше нет" in preview_update.text())
            assert combo.currentData() is None and combo.count() == 2 and not preview.product_fields
            combo.setCurrentIndex(1)
            del catalog["batches"]["sql:2"]
            refresh.click()
            wait(lambda: combo.count() == 1)
            assert not batch.currentData() and combo.currentData() is None and not preview.product_fields
            assert disk_snapshot() == snapshot
            print("PASS refresh vs outage, batch/GTIN removal and stale completion")

            batch.setCurrentIndex(batch.findData("sql:1"))
            wait(lambda: combo.currentData() == a)
            gui = threading.get_ident()
            started, release, written = threading.Event(), threading.Event(), []
            errors = []
            def choices():
                assert threading.get_ident() != gui
                started.set()
                if not release.wait(4):
                    raise AssertionError("SQL lookup blocked Qt")
                return [{"id": 1, "title": "Первая"}]
            def bind(party, code):
                assert threading.get_ident() != gui
                written.append((party, code))
                raise RuntimeError("synthetic disconnect")
            from types import SimpleNamespace
            manager = SimpleNamespace(supplier_template_batch_choices=choices, bind_supplier_template=bind)
            guards.enter_context(patch.object(win, "_pool_stock_manager", return_value=manager))
            pick = guards.enter_context(patch.object(win, "_pick_template_binding_order", return_value=("sql", 1)))
            guards.enter_context(patch.object(QMessageBox, "warning", side_effect=lambda _w, _title, text: errors.append(text)))
            click = win.tpl_bind_button.click
            click()
            wait(started.is_set)
            assert not win.tpl_bind_button.isEnabled()
            ticks = []
            QTimer.singleShot(0, lambda: ticks.append(True))
            wait(lambda: bool(ticks))
            release.set()
            wait(lambda: win._tpl_binding is None)
            assert written == [(1, "sample")] and "Не удалось подтвердить" in errors[-1]
            assert disk_snapshot() == snapshot and combo.currentData() == a and preview.product_fields == a["label_fields"]

            # Cancel preserves both the unsaved in-memory draft and the saved JSON.
            win._tpl_insert_field("combined", "static_text", label="Черновик", static_text=True)
            draft = win._collect_all_config()
            assert win._tpl_has_draft()
            win.switch("templates")
            wait(lambda: win.tpl_batch_combo.count() == 2 and win.tpl_product_combo.currentData() == a)
            assert draft == win._collect_all_config() and win._tpl_has_draft()
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel) as ask:
                click()
                wait(lambda: win._tpl_binding is None)
                assert ask.call_count == 1
            assert len(written) == 1 and disk_snapshot() == snapshot and win._collect_all_config() == draft
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Save):
                click()
                wait(lambda: win._tpl_binding is None)
            assert len(written) == 2 and store.get_template("sample")["config"] == draft
            assert not win._tpl_has_draft() and combo.currentData() == a
            # A late picker must not pop up over another page.
            started.clear(); release.clear()
            click()
            wait(started.is_set)
            win.switch("dashboard")
            release.set()
            wait(lambda: win._tpl_binding is None)
            assert pick.call_count == 3 and len(written) == 2
            print("PASS slow/disconnected binding, persisted layout and unsaved changes")
            # A local JSON order can carry an old picture of a deleted layout.
            # Binding and the operator use the same file, never the embedded copy.
            import json
            from mssql import MSSQLManager
            from unittest.mock import Mock, MagicMock
            from types import SimpleNamespace
            label_config = {"print_mode": "combined", "combined": {"w": 58, "h": 40, "dpi": 203,
                "fields": [{"name": "static_text", "static_text": True, "label": "Пальто"}]}}
            assert store.create_template("coat_actual", "Пальто", label_config)["ok"]
            assert store.create_template("electronics_old", "Электроника", label_config)["ok"]
            old = store.get_template("electronics_old")
            assert store.delete_template("electronics_old")["ok"]
            assert not sync.upsert_template_in_db(store, old)
            assert store.get_template("electronics_old") is None

            gtin, barcode = "04612345678901", "4612345678901"
            fixture = {"code": f"01{gtin}21LOCAL01", "gtin": gtin, "sn": "LOCAL01", "shk": barcode}
            path = sync.packages_dir(profile / "sync") / "order_coat.json"
            path.write_text(json.dumps(dict(package_title="Заказ пальто", codes=[fixture],
                                           template_code="electronics_old", template=old)), encoding="utf-8")
            before = path.read_bytes()
            assert not sync.claim_and_import_json_package(store, path, point_id="T-01")["ok"]
            assert path.read_bytes() == before and store.get_template("electronics_old") is None
            store.set_setting("sync_folder", str(profile / "sync"))
            win._current_tpl_code = "coat_actual"
            win.switch("templates")
            win._refresh_templates()
            assert win.tpl_bind_button.text() == "Привязать к заказу"
            try:
                from PySide6.QtWidgets import QDialog, QLineEdit, QTabWidget, QTableWidget
                duplicate_names = {
                    "local": [{"batch_title": "RU 270226", "shk": "04630060638774",
                               "template_code": "electronics_old", "filename": "order_coat.json"}],
                    "sql": [{"id": 2, "title": "RU 270226", "template_code": "coat_actual"}],
                }

                def inspect_order_dialog(dialog):
                    tabs = dialog.findChild(QTabWidget)
                    search = dialog.findChild(QLineEdit)
                    apply = next(button for button in dialog.findChildren(QPushButton)
                                 if button.text() == "Привязать")
                    assert tabs.count() == 2 and tabs.tabText(0) != tabs.tabText(1)
                    local_table = tabs.widget(0).findChild(QTableWidget)
                    server_table = tabs.widget(1).findChild(QTableWidget)
                    assert local_table.rowCount() == server_table.rowCount() == 1
                    assert local_table.item(0, 0).text() == server_table.item(0, 0).text() == "RU 270226"
                    assert local_table.item(0, 2).text() == "Макет недоступен"
                    assert server_table.item(0, 2).text() == "Пальто"
                    assert not apply.isEnabled()
                    local_table.selectRow(0)
                    assert apply.isEnabled()
                    search.setText("не найдено")
                    assert not apply.isEnabled() and local_table.isRowHidden(0)
                    search.setText("ru 270226")
                    assert not local_table.isRowHidden(0) and not apply.isEnabled()
                    tabs.setCurrentIndex(1)
                    assert not apply.isEnabled()
                    server_table.selectRow(0)
                    assert apply.isEnabled()
                    apply.click()
                    return dialog.result()

                with patch.object(QDialog, "exec", inspect_order_dialog):
                    assert type(win)._pick_template_binding_order(win, "Пальто", duplicate_names, "") == ("sql", 2)
                with patch.object(win, "_pick_template_binding_order", side_effect=lambda name, groups, err: (
                    "local", next(row for row in groups["local"] if row["filename"] == path.name)
                )):
                    click()
                    wait(lambda: win._tpl_binding is None)
                assert json.loads(path.read_text(encoding="utf-8"))["template_code"] == "coat_actual"
            finally:
                release.set()
            local = sync.claim_and_import_json_package(store, path, point_id="T-01")
            assert local["ok"] and local["template_name"] == "Пальто" and local["template_code"] == "coat_actual"

            # SQL only needs to update the binding and invalidate live assignments.
            manager = MSSQLManager({})
            cx = MagicMock()
            cursor = cx.cursor.return_value
            cursor.execute.return_value = cursor
            cursor.fetchone.side_effect = [(1,), (1,), (1,), (1,)]
            cursor.description = [("dotmark_rows_affected",)]
            cursor.rowcount = -1
            with patch.object(manager, "connect", return_value=cx):
                manager.bind_supplier_template(7, "coat_actual")
            statements = [call.args for call in cursor.execute.call_args_list]
            assert any("UPDATE dbo.DotmarkImportBatches SET template_code=" in sql[0] and sql[1:] == ("coat_actual", 7)
                       for sql in statements)
            assert any("UPDATE dbo.DotmarkPostOrders SET revision=" in sql[0] and sql[-1] == 7
                       for sql in statements)
            cx.commit.assert_called_once()

            code = dict(fixture, code=f"01{gtin}21SQL01", sn="SQL01")
            order = dict(batch_id=7, revision="new", package_title="Серверный заказ пальто", codes=[code],
                         template=old, bound_template_code="coat_actual")
            snapshot = sync.current_template_for_order(store, order)
            assert snapshot["code"] == "coat_actual" and not snapshot["gtin_templates"]
            assert sync.current_template_for_order(store, dict(order, bound_template_code="")) is None
            store.current_point = "T-01"
            with patch.object(sync, "_http_json_request", return_value={
                "ok": True, "order": order, "template": snapshot, "template_catalog_current": True
            }):
                assert sync.receive_assigned_order(store)
            assert store.get_setting("active_batch_template_code") == "coat_actual"
            engine = SimpleNamespace(store=store, pump_print_queue=Mock())
            with patch.object(sync, "uses_assigned_orders", return_value=True):
                outcome = workstation_engine.WorkstationEngine.submit_scan(
                    engine, barcode, "COM1", {"printer_name": "Test printer"}, operator="Test",
                    event_id="known-template"
                )
            assert outcome["ok"], outcome
            with db.get_conn() as conn:
                job = conn.execute("SELECT print_config FROM scan_events WHERE id='known-template'").fetchone()
            assert json.loads(job[0])["template_code"] == "coat_actual"
            assert store.get_template("electronics_old") is None
            with patch.object(sync, "_http_json_request", return_value={
                "ok": True, "order": order, "template": old  # old Master, snapshot must never be applied
            }), patch.object(sync, "uses_assigned_orders", return_value=True):
                assert sync.receive_assigned_order(store)
                refused = workstation_engine.WorkstationEngine.submit_scan(
                    engine, barcode, "COM1", {"printer_name": "Test printer"}, operator="Test"
                )
            assert refused["error_code"] == "NO_ASSIGNED_TEMPLATE", refused
            assert store.get_template("electronics_old") is None
            print("PASS local order rebinding, server revision and fresh queued layout")
        finally:
            win.close()
            app.processEvents()
            db.close_all_connections()
            logging.shutdown()


class TemplateCatalogRecovery(unittest.TestCase):
    def test_saved_layout_catalog_and_binding(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-catalog-test-") as temp:
            profile = Path(temp).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                                    cwd=ROOT, env=env, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=50)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _check(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

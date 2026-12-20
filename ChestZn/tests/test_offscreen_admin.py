"""Open the admin and operator screens with Qt offscreen and a fresh, isolated app profile.

Run from the app root:
    python -m unittest discover -s tests -p test_offscreen_admin.py -v
"""

from contextlib import ExitStack
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch


APP_ROOT = Path(__file__).resolve().parents[1]
SCREENS = {
    "dashboard": 0,
    "pool": 5,
    "sql": 14,
    "sync": 13,
    "journal": 8,
    "discrepancies": 12,
    "security": 11,
    "logs": 9,
    "backup": 10,
}


def _exercise_screens(profile):
    """Only the test subprocess imports the application and changes its environment."""
    # Keep the Qt wrappers alive until the isolated interpreter shuts down.
    global app, window, operator_window
    if Path(os.environ["APPDATA"]).resolve() != profile:
        raise RuntimeError("Offscreen smoke test requires an isolated APPDATA")
    if Path(os.environ["LOCALAPPDATA"]).resolve() != profile:
        raise RuntimeError("Offscreen smoke test requires an isolated LOCALAPPDATA")
    if os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        raise RuntimeError("Offscreen smoke test requires the Qt offscreen backend")

    def forbid_external_io(*args, **kwargs):
        raise AssertionError("External network, SQL and printer I/O is forbidden")

    sys.path.insert(0, str(APP_ROOT))
    with ExitStack() as guards:
        for method in ("connect", "connect_ex", "bind", "sendto"):
            guards.enter_context(patch.object(socket.socket, method, forbid_external_io))
        guards.enter_context(patch.object(socket, "getaddrinfo", forbid_external_io))

        try:
            import pyodbc
        except ImportError:
            pass
        else:
            guards.enter_context(patch.object(pyodbc, "connect", forbid_external_io))

        import db
        import printer
        import workstation_engine

        guards.enter_context(
            patch.object(workstation_engine, "_resolve_config_path", lambda name="devices_config.json": profile / name)
        )

        for method in ("print_code", "print_pallet_label", "_print_sections_via_windows_gdi", "_send_raw_bytes_to_printer"):
            guards.enter_context(patch.object(printer, method, forbid_external_io))

        if not Path(db.APP_DIR).resolve().is_relative_to(profile):
            raise AssertionError("Test database path escaped the disposable profile")
        from PySide6.QtWidgets import QApplication
        from admin_window import AdminWindow
        from store import Store

        app = QApplication([])
        window = None
        operator_window = None
        results = []
        original_result = AdminWindow._on_dashboard_metrics_ready

        def tracked_result(target, result):
            results.append(result)
            original_result(target, result)

        for name, stub in (
            ("_run_auto_backup_on_startup", lambda self: None),
            ("_get_live_connected_devices", staticmethod(lambda: [])),
            ("_on_dashboard_metrics_ready", tracked_result),
        ):
            guards.enter_context(patch.object(AdminWindow, name, stub))

        try:
            window = AdminWindow(Store())
            window._dashboard_metrics_timer.stop()
            for name, expected_index in SCREENS.items():
                window.switch(name)
                assert window.stack.currentIndex() == expected_index, name
                assert expected_index in window._built_pages, name
                assert window.stack.currentWidget().layout() is not None, name
                print(f"SCREEN_OK {name}")

            _check_post_assignment_refresh(window, profile)
            _check_template_dialog(window)
            _check_template_copy(window)
            _check_manual_text_edit(window)
            _check_template_categories(window)
            _check_template_drafts(window)
            operator_window = _open_operator(Store(), guards)
            _check_worker_batch_picker(operator_window, profile)
            operator_window.resize(1024, 700)
            operator_window.show()
            operator_window._show_status("error", "Сбой печати", "Тестовое сообщение")
            for theme in ("light", "dark"):
                window.apply_theme(theme, refresh_data=False)
                operator_window.apply_theme(theme)
                app.processEvents()
                table = operator_window.posts_table
                assert table.isVisible(), "posts must remain visible"
                assert table.viewport().height() >= table.rowHeight(0) + table.rowHeight(1), theme
                assert operator_window.lbl_status.text() == "Сбой печати", theme
                assert operator_window.lbl_status_sub.text() == "Тестовое сообщение", theme
                assert operator_window.scan_input.isEnabled(), theme  # Badge entry must stay available.
                assert not operator_window.btn_scan.isEnabled(), theme  # Transport is separately blocked.
            print("SCREEN_OK operator")

            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                app.processEvents()
                if results and not window._dashboard_inflight:
                    break
                time.sleep(0.01)
            assert results and not window._dashboard_inflight, "dashboard worker did not finish"
            assert all(not result.get("error") and "counter" in result for result in results), results
        finally:
            if operator_window is not None:
                operator_window.close()
            if window is not None:
                worker = getattr(window, "_dashboard_reader_thread", None)
                window.close()
                if worker is not None:
                    worker.join(timeout=8)
                    if worker.is_alive():
                        raise RuntimeError("dashboard reader did not stop; refusing to close its DB")
            app.processEvents()
            db.close_all_connections()
            logging.shutdown()


def _check_template_dialog(window):
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDialog, QLineEdit, QMessageBox

    original_exec = QDialog.exec

    def submit(title, key, expected, blank_first=False):
        results = []
        warnings = []

        def run_dialog(dialog):
            def press_key():
                field = dialog.findChild(QLineEdit)
                field.setFocus()
                if blank_first:
                    QTest.keyClick(field, key)
                    results.append(dialog.isVisible())
                field.setText(title)
                QTest.keyClick(field, key)
                results.append(dialog.result())
                if dialog.isVisible():
                    dialog.reject()

            QTimer.singleShot(0, press_key)
            return original_exec(dialog)

        with patch.object(QDialog, "exec", run_dialog), patch.object(
            QMessageBox, "warning", side_effect=lambda *args: warnings.append(args[-1])
        ):
            window._tpl_create()

        assert results == ([True, expected] if blank_first else [expected]), (title, results)
        assert len(warnings) == int(blank_first), warnings
        assert any(row["name"] == title for row in window.store.list_templates()) == (
            expected == QDialog.Accepted
        ), title

    window.switch("templates")
    submit("Enter template", Qt.Key_Return, QDialog.Accepted, blank_first=True)
    submit("Numpad template", Qt.Key_Enter, QDialog.Accepted)
    submit("Canceled template", Qt.Key_Escape, QDialog.Rejected)


def _check_template_copy(window):
    from PySide6.QtWidgets import QInputDialog, QPushButton

    store = window.store
    config = {
        "print_mode": "combined",
        "combined": {"w": 50, "h": 30, "dpi": 300, "fields": [
            {"name": "static_text", "static_text": True, "label": "40",
             "font_size": 11, "x": 8, "y": 12},
        ]},
    }
    assert store.create_template("coat_40", "Шуба 40", config, is_default=True)["ok"]
    assert store.create_binding("coat_40", "04612345678901")["ok"]
    window._current_tpl_code = "coat_40"
    window._refresh_templates()
    window.tpl_search.setText("Шуба 40")
    copy_button = next(
        b for b in window.stack.currentWidget().findChildren(QPushButton) if b.text() == "Копировать"
    )

    with patch.object(QInputDialog, "getText", return_value=("", False)):
        copy_button.click()
    assert not any(row["name"] == "Шуба 42" for row in store.list_templates())

    window.tpl_search.setText("Нет такого макета")
    with patch.object(QInputDialog, "getText") as prompt:
        copy_button.click()
        prompt.assert_not_called()

    window.tpl_search.setText("Шуба 40")
    with patch.object(QInputDialog, "getText", return_value=(" Шуба 42 ", True)) as prompt:
        copy_button.click()
        assert prompt.call_args.kwargs["text"] == "Шуба 40 (копия)"

    copied = window._current_template()
    assert copied["name"] == "Шуба 42" and copied["code"] != "coat_40", copied
    assert copied["config"] == config and not copied["is_default"], copied
    assert not window.tpl_search.text()
    assert store.get_default_template()["code"] == "coat_40"
    assert not any(row["template_code"] == copied["code"] for row in store.list_bindings())
    assert any(row["template_code"] == "coat_40" for row in store.list_bindings())

    copied["config"]["combined"]["fields"][0]["label"] = "42"
    assert store.update_template(copied["code"], config=copied["config"])["ok"]
    assert store.get_template("coat_40")["config"] == config


def _check_manual_text_edit(window):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QInputDialog

    tab = "combined"
    table = window._tpl_tab_widgets[tab]["fields"]
    preview = window.label_preview
    button = window.tpl_edit_field_btn
    first = table.rowCount()
    window._tpl_insert_field(tab, "static_text", x=12, y=19, label="Номер: 40", static_text=True)
    window._tpl_insert_field(tab, "static_text", x=20, y=30, label="Размер: 40", static_text=True)
    window._tpl_insert_field(tab, "name_ru", label="Название")
    window._tpl_insert_field(tab, "dataMatrix")

    table.selectRow(first + 1)
    expected = dict(window._collect_fields_from_table(tab)[first + 1], label="Размер: 42")
    assert button.isEnabled()
    with patch.object(QInputDialog, "getMultiLineText", return_value=(" Размер: 42 ", True)) as prompt:
        button.click()
        assert prompt.call_args.kwargs["text"] == "Размер: 40"
    assert window._collect_fields_from_table(tab)[first + 1] == expected
    assert table.item(first, 1).text() == "Номер: 40"

    for reply in (("", False), ("  ", True)):
        with patch.object(QInputDialog, "getMultiLineText", return_value=reply):
            button.click()
        assert table.item(first + 1, 1).text() == "Размер: 42"

    with patch.object(QInputDialog, "getMultiLineText", return_value=("Размер: 44\nСтрока 2", True)):
        QTest.keyClick(preview, Qt.Key_F2)
    assert table.item(first + 1, 1).text() == "Размер: 44\nСтрока 2"
    assert window.store.get_template(window._current_tpl_code)["config"]["combined"]["fields"][0]["label"] == "42"

    for row in (first + 2, first + 3):
        table.selectRow(row)
        window._tpl_refresh_preview_now()
        assert not button.isEnabled(), row
        with patch.object(QInputDialog, "getMultiLineText") as prompt:
            assert not preview.edit_selected_field_label(static_only=True)
            QTest.keyClick(preview, Qt.Key_F2)
            prompt.assert_not_called()
    preview._selected = None
    preview._notify_selection_changed()
    assert not button.isEnabled()

    with patch.object(QInputDialog, "getItem", return_value=("Постоянный текст (ввести вручную)", True)), patch.object(
        QInputDialog, "getMultiLineText", return_value=("Страна\nКитай", True)
    ):
        window._tpl_add_field_active_tab()
    window._tpl_save()
    saved = window.store.get_template(window._current_tpl_code)["config"]["combined"]["fields"]
    assert saved[first + 1]["label"] == "Размер: 44\nСтрока 2"
    assert saved[-1]["label"] == "Страна\nКитай"
    assert table.item(table.rowCount() - 1, 1).text() == "Страна\nКитай"


def _check_template_categories(window):
    from PySide6.QtWidgets import QInputDialog, QPushButton
    from PySide6.QtCore import Qt

    store = window.store
    coat = store.get_template("coat_40")
    assert coat["category"] == ""
    assert store.create_template("boots_40", "Сапоги 40", coat["config"], category="Обувь")["ok"]
    window._current_tpl_code = coat["code"]
    window._refresh_templates()
    category_filter = window.tpl_category_filter
    table = window.tpl_list
    page = window.stack.currentWidget()
    buttons = {button.text(): button for button in page.findChildren(QPushButton)}
    category_editor = window.tpl_category_edit
    assert "Категория…" not in buttons

    def activate(index):
        category_editor.setCurrentIndex(index)
        category_editor.activated.emit(index)

    def visible_codes():
        return [table.item(row, 0).data(Qt.UserRole) for row in range(table.rowCount())
                if not table.isRowHidden(row)]

    category_filter.setCurrentIndex(category_filter.findData(""))
    assert "coat_40" in visible_codes() and "boots_40" not in visible_codes()
    category_filter.setCurrentIndex(category_filter.findData("Обувь"))
    assert visible_codes() == ["boots_40"]
    window.tpl_search.setText("Шуба")
    assert visible_codes() == []
    window.tpl_search.setText("BOOTS")
    assert visible_codes() == ["boots_40"]
    window.tpl_search.clear()

    category_filter.setCurrentIndex(category_filter.findData(""))
    assert category_editor.currentText() == "Без категории"
    new_category = category_editor.count() - 1
    assert category_editor.itemText(new_category) == "+ Новая категория…"
    with patch.object(QInputDialog, "getText", return_value=("", False)):
        activate(new_category)
    assert category_editor.currentText() == "Без категории"
    with patch.object(QInputDialog, "getText", return_value=(" Меховые изделия ", True)):
        activate(new_category)
    assert category_editor.currentText() == "Меховые изделия"
    assert store.get_template("coat_40")["category"] == "Меховые изделия"
    assert category_filter.currentData() == "Меховые изделия"
    assert visible_codes() == ["coat_40"]

    with patch.object(QInputDialog, "getText", return_value=("Шуба 44", True)):
        buttons["Копировать"].click()
    copy_code = window._current_tpl_code
    assert store.get_template(copy_code)["category"] == "Меховые изделия"
    assert set(visible_codes()) == {"coat_40", copy_code}
    assert store.get_template("coat_40")["config"] == coat["config"]
    assert any(row["template_code"] == "coat_40" for row in store.list_bindings())
    assert not any(row["template_code"] == copy_code for row in store.list_bindings())
    window._tpl_save()
    assert store.get_template(copy_code)["category"] == "Меховые изделия"

    assert category_editor.currentText() == "Меховые изделия"
    activate(category_editor.findData(""))
    assert category_editor.currentText() == "Без категории"
    assert store.get_template(copy_code)["category"] == ""
    assert copy_code in visible_codes() and "coat_40" not in visible_codes()
    category_filter.setCurrentIndex(0)
    assert {"coat_40", "boots_40", copy_code}.issubset(visible_codes())


def _check_template_drafts(window):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QInputDialog, QPushButton

    store = window.store
    source_code, other_code = "coat_40", "boots_40"
    source, other = (store.get_template(code) for code in (source_code, other_code))
    table = window.tpl_list
    search = window.tpl_search
    buttons = {b.text(): b for b in window.stack.currentWidget().findChildren(QPushButton)}

    def select(code):
        row = next(r for r in range(table.rowCount()) if table.item(r, 0).data(Qt.UserRole) == code)
        assert not table.isRowHidden(row), code
        table.selectRow(row)
        assert window._current_tpl_code == code

    select(source_code)
    window.tpl_name_edit.setText("Черновик шубы")
    window._tpl_insert_field("combined", "static_text", label="Размер: 42", static_text=True)
    window._tpl_tab_widgets["combined"]["w"].setValue(64)
    draft = window._collect_all_config()

    search.setText("Сапоги")
    select(other_code)
    window.tpl_name_edit.setText("Черновик сапог")
    search.setText("Шуба 40")
    select(source_code)
    assert window.tpl_name_edit.text() == "Черновик шубы"
    assert window._collect_all_config() == draft and window._tpl_has_draft()

    with patch.object(QInputDialog, "getText", return_value=("", False)):
        buttons["Копировать"].click()
    assert search.text() == "Шуба 40" and window._collect_all_config() == draft

    with patch.object(QInputDialog, "getText", return_value=("Шуба 42 из черновика", True)) as prompt:
        buttons["Копировать"].click()
        assert prompt.call_args.kwargs["text"] == "Черновик шубы (копия)"
    copied = window._current_template()
    assert copied["code"] != source_code and copied["config"] == draft
    assert copied["category"] == source["category"] and not window._tpl_has_draft()
    assert store.get_template(source_code) == source and store.get_template(other_code) == other
    assert not any(row["template_code"] == copied["code"] for row in store.list_bindings())

    select(other_code)
    assert window.tpl_name_edit.text() == "Черновик сапог"
    select(source_code)
    assert window.tpl_name_edit.text() == "Черновик шубы"
    assert window._collect_all_config() == draft and window._tpl_has_draft()
    buttons["Сохранить шаблон"].click()
    select(other_code)
    select(source_code)
    assert not window._tpl_has_draft()
    assert store.get_template(source_code)["config"] == draft
    assert store.get_template(copied["code"]) == copied
    print("PASS independent template drafts and copying")


def _check_post_assignment_refresh(window, profile):
    import time
    from types import SimpleNamespace
    from unittest.mock import Mock
    from PySide6.QtWidgets import QInputDialog, QPushButton
    import sync

    folder = profile / "post-refresh"
    worker = "a" * 32
    older = dict(worker_id=worker, node_name="ПК-01", hostname="PC01", ip="192.0.2.5",
                 point_id="ОБУВЬ", role="worker", ts=time.time() - 2)
    current = dict(older, point_id="СКЛАД 1", ts=time.time())
    old_file = sync.heartbeats_dir(folder) / "old.json"
    sync._write_json(old_file, older)

    batch = dict(id=7, free=18, total=18, printed=0, point="T-01", title="Пробная партия",
                 source_name="test.xlsx", imported_at="2026-12-20", template_code="coat")
    fresh = dict(batch, free=10)
    manager = SimpleNamespace(supplier_batch_index=Mock(side_effect=[[batch], [fresh]]))
    with (
        patch.dict(sync._HTTP_HEARTBEATS, {("СКЛАД 1", "пк-01"): current}, clear=True),
        patch.object(sync, "get_sync_folder", return_value=folder),
        patch.object(sync, "get_pc_role", return_value="master"),
        patch.object(window, "_pool_stock_manager", return_value=manager),
        patch.object(window.store, "get_point", return_value={"name": "Стол 1"}),
        patch.object(window.store, "list_templates", return_value=[{"code": "coat", "name": "Пальто"}]),
        patch.object(window.toast, "show_message") as toast,
        patch.object(sync, "assign_supplier_batch", return_value=10) as assign,
    ):
        assert "обувь" not in sync.read_pc_heartbeats(folder)
        assert window._refresh_pool()
        window.switch("pool")
        assert window._selected_pool_batch()["free"] == 10
        manager.supplier_batch_index.side_effect = None
        manager.supplier_batch_index.return_value = [dict(fresh, free=9)]
        refresh = next(button for button in window.stack.currentWidget().findChildren(QPushButton)
                       if button.text() == "Обновить")
        refresh.click()
        assert window._selected_pool_batch()["free"] == 9
        toast.assert_called_with("Партии обновлены. Рабочих ПК на связи: 1.", "ok")

        def pick(parent, title, prompt, choices, **kwargs):
            assert list(choices) == ["ПК-01 · СКЛАД 1 — Стол 1 · aaaaaa"]
            return choices[0], True

        with patch.object(QInputDialog, "getItem", side_effect=pick), patch.object(
            QInputDialog, "getInt", return_value=(3, True)
        ):
            window._assign_batch_to_post()
        assign.assert_called_once_with(window.store, 7, worker, 3, "ПК-01", template_code="coat")


def _check_worker_batch_picker(operator, profile):
    import json
    from PySide6.QtWidgets import QDialog, QTableWidget
    import sync

    folder = profile / "picker-test"
    packages = sync.packages_dir(folder)
    legacy = {"package_title": "Local order", "codes": [{"code": "SYNTHETIC", "gtin": "04600000000059"}]}
    supplier = dict(legacy, batch_id=7, package_title="Other post server order")
    (packages / "local.json").write_text(json.dumps(legacy), encoding="utf-8")
    (packages / "supplier.json").write_text(json.dumps(supplier), encoding="utf-8")

    def inspect_picker(dialog):
        table = dialog.findChild(QTableWidget)
        assert [table.item(row, 0).text() for row in range(table.rowCount())] == ["Local order"]

    with patch.object(sync, "get_sync_folder", return_value=folder):
        all_items = sync.list_available_json_packages(operator.store, auto_query_server=False)
        assert len(all_items) == 2
        with patch.object(QDialog, "exec", inspect_picker), patch.object(sync, "get_pc_role", return_value="master"):
            operator._open_batch_picker()
        with patch.object(sync, "get_pc_role", return_value="worker"), patch.object(
            sync, "get_master_address", return_value=("", 8765)
        ), patch.object(sync, "list_available_json_packages", side_effect=AssertionError("No legacy list on a worker")), patch.object(
            QDialog, "exec", side_effect=AssertionError("No legacy picker on a worker")
        ):
            assert sync.uses_assigned_orders(operator.store)
            operator._restore_or_check_active_batch()
            assert operator.btn_select_batch.isHidden()
            assert "Синхронизация" in operator.lbl_batch_sub.text()
            operator._open_batch_picker()


def _open_operator(store, guards):
    import device_discovery
    import hid_scanners
    import workstation_engine
    from operator_window import OperatorWindow

    engine = SimpleNamespace(
        print_job_finished=SimpleNamespace(connect=lambda slot: None),
        pair_updated=SimpleNamespace(connect=lambda slot: None),
        start_all=lambda: None,
        pairs={
            i: SimpleNamespace(
                name=f"Post {i}",
                scanner_port=f"COM{i}",
                printer_name=f"Printer {i}",
                operator_name=f"Operator {i}",
                prints_count=i,
                last_status="Ready",
            )
            for i in (1, 2)
        },
    )
    engine.printer_routes = lambda: {p.scanner_port: {"printer_name": p.printer_name} for p in engine.pairs.values()}
    engine.printer_route = lambda key: engine.printer_routes().get(key, {})
    engine.print_readiness = lambda key=None: (key or "", engine.printer_route(key), "Тестовый пост не печатает")
    engine.pallet_readiness = lambda _config=None: ""
    for component, name, stub in (
        (workstation_engine, "WorkstationEngine", lambda **kwargs: engine),
        (hid_scanners, "HidScanners", lambda parent: SimpleNamespace(enrolled={}, failed=False)),
        (device_discovery, "detect_local_scanners", lambda **kwargs: []),
        (device_discovery, "detect_local_printers", lambda **kwargs: []),
        (OperatorWindow, "_poll_assigned_order", lambda self: None),
    ):
        guards.enter_context(patch.object(component, name, stub))

    operator = OperatorWindow(store)
    operator._poll_timer.stop()
    assert operator.layout() is not None, "operator page has no layout"
    assert operator.engine is engine, "operator engine stub was not used"
    assert operator.posts_table.rowCount() == 2, "both synthetic scanner/printer pairs must be shown"
    assert operator.scan_input.isEnabled(), "badge and pallet entry must remain accessible"
    assert not operator.btn_scan.isEnabled(), "print must remain disabled without an authorized post"
    return operator


class OffscreenAdminTest(unittest.TestCase):
    def test_admin_and_operator_screens_load(self):
        # The parent removes the profile only after the child's file handles close.
        with tempfile.TemporaryDirectory(prefix="dotmark-offscreen-") as folder:
            profile = Path(folder).resolve()
            env = dict(
                os.environ,
                APPDATA=str(profile),
                LOCALAPPDATA=str(profile),
                PYTHONIOENCODING="utf-8",
                PYTHONDONTWRITEBYTECODE="1",
                QT_QPA_PLATFORM="offscreen",
            )
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=APP_ROOT,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)
            self.assertEqual(
                [line for line in result.stdout.splitlines() if line.startswith("SCREEN_OK ")],
                [f"SCREEN_OK {name}" for name in (*SCREENS, "operator")],
            )


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _exercise_screens(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

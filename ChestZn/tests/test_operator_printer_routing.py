"""Offline Qt regression for fixed scanner routes and the Admin binding dialog."""
from contextlib import ExitStack
import json
import logging
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    global app, operator
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    assert all(Path(os.environ[key]).resolve() == profile for key in ("APPDATA", "LOCALAPPDATA"))
    sys.path.insert(0, str(ROOT))
    import aggregation
    import db
    import device_discovery
    import hid_scanners
    import master_devices_window
    import operator_window
    import printer
    import print_jobs
    import sync
    import workstation_engine as routing
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import (
        QApplication, QComboBox, QDialog, QLineEdit, QMessageBox, QPushButton, QTableWidget, QVBoxLayout,
    )
    from store import Store
    from styles import get_qss

    assert Path(db.APP_DIR).resolve().is_relative_to(profile)
    path = profile / "ChestZn" / "devices_config.json"
    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("No external I/O during an offline UI test")

    def init_pairs(engine):
        engine.register_pair(routing.DevicePairConfig(1, "Пост #1 (USB-HID → Old name)", "usb-hid", "USB-HID", "Device A"))
        engine.register_pair(routing.DevicePairConfig(2, "Desk B (COM4 → Device B)", "usb-com", "COM4", "Device B"))

    inventory = [{"name": "Device A", "online": False}, {"name": "Device B", "online": True}]
    explicit_print = Mock(return_value={"ok": False, "info": "Test scan captured", "error_code": "DB_ERROR"})
    reprints = Mock(return_value=3)

    with ExitStack() as guard:
        for name in ("connect", "connect_ex", "bind", "sendto"):
            guard.enter_context(patch.object(socket.socket, name, forbidden))
        guard.enter_context(patch.object(socket, "getaddrinfo", forbidden))
        try:
            import pyodbc
        except ImportError:
            pass
        else:
            guard.enter_context(patch.object(pyodbc, "connect", forbidden))
        for obj, name, stub in (
            (routing, "_resolve_config_path", lambda *args: path),
            (routing, "install_global_print_router", lambda: None),
            (routing, "PYSIDE_AVAILABLE", False),
            (routing.WorkstationEngine, "_attach_store_and_operator_hooks", lambda self: None),
            (routing.WorkstationEngine, "start_all", init_pairs),
            (routing.WorkstationEngine, "_start_scanner_thread", forbidden),
            (routing, "resolve_and_claim_cz_code", explicit_print),
            (routing.WorkstationEngine, "enqueue_reprints", reprints),
            (operator_window.OperatorWindow, "_poll_assigned_order", lambda self: None),
            (operator_window.OperatorWindow, "_restore_or_check_active_batch", lambda self: None),
            (device_discovery, "detect_local_printers", lambda **kwargs: list(inventory)),
            (device_discovery, "detect_local_scanners", forbidden),
            (hid_scanners, "HidScanners", lambda parent: SimpleNamespace(enrolled={}, failed=False, api=None)),
            (master_devices_window.AssignPrinterDialog, "refresh_inventory", lambda self: None),
            (printer, "print_code", forbidden),
        ):
            guard.enter_context(patch.object(obj, name, stub))

        app = QApplication([])
        store = Store()
        store.local_point = sync.LocalPoint("T-01", "Test point", source="manual")
        store.current_point = store.local_point.point_id
        store.current_operator = "Администратор"
        login_a = routing.add_operator("Иванов И.И.", "1234")
        login_b = routing.add_operator("Петров П.П.", "2345")
        assert login_a["ok"] and login_b["ok"]
        operator = operator_window.OperatorWindow(store)
        operator._poll_timer.stop()
        operator.resize(1120, 820)
        operator.show()
        app.processEvents()
        a, b = operator.engine.pairs.values()
        dialog = None
        try:
            assert [btn.text() for btn in operator.header_card.findChildren(QPushButton)] == ["Операторы постов"]
            table = operator.posts_table
            assert table.item(0, 0).text() == "Пост #1 (USB-HID)" and "Old name" in a.name
            assert table.item(1, 0).text().startswith(b.name), "custom post name must remain unchanged"
            assert table.item(0, 2).text() == "Device A"
            assert "Назначьте оператора" in table.item(0, 4).text()
            assert table.item(1, 2).text() == "Device B"
            assert operator.scan_input.isEnabled() and not operator.btn_scan.isEnabled()
            assert operator.btn_posts_login.isEnabled()
            assert operator.post_operator_banner.isVisible()
            text = operator.lbl_post_operator_warning.text().splitlines()
            assert text[0] == "Назначьте операторов:", text
            assert text[1] == "USB-HID → Device A · Пост #1", text
            assert text[2].startswith("COM4 → Device B"), text
            b.printer_ip, b.printer_port = "192.0.2.17", 9101
            operator._refresh_posts_panel()
            assert "COM4 → Device B (192.0.2.17:9101)" in operator.lbl_post_operator_warning.text()
            b.printer_ip, b.printer_port = "", 9100
            operator._refresh_posts_panel()
            assert operator.btn_post_operator_warning.isVisible()
            with patch.object(QDialog, "exec", return_value=QDialog.Rejected) as assignments:
                operator.btn_post_operator_warning.click()
                assignments.assert_called_once()
            assert "Enter использует привязку USB-HID" in operator.scan_input.toolTip()

            operator.scan_input.setText("11111111")
            QTest.keyClick(operator.scan_input, Qt.Key_Return)
            assert "Назначьте оператора" in operator.lbl_status.text()
            explicit_print.assert_not_called()

            operator.scan_input.setText(login_a["badge_code"])
            operator.do_scan(mode="manual")
            assert not a.operator_id and not b.operator_id and not path.exists()
            assert "Вход по бэйджу" in operator.lbl_status.text()

            pallet_code = "90000000000000000001"
            with patch.object(aggregation, "lookup", return_value={"number": 1, "name": "Тест"}) as lookup, patch.object(
                operator, "_open_pallet_history"
            ) as history:
                operator.scan_input.setText("]C0" + pallet_code)
                operator.do_scan(mode="manual")
                lookup.assert_called_once_with(pallet_code)
                history.assert_called_once_with(pallet_code)
            explicit_print.assert_not_called()

            operator.scan_input.setText("]C0" + login_a["badge_code"])
            QTest.keyClick(operator.scan_input, Qt.Key_Return)
            assert a.operator_id == login_a["id"] and not b.operator_id
            assert "USB-HID" in json.loads(path.read_text(encoding="utf-8"))["bindings_operators"]
            assert operator.btn_scan.isEnabled()
            assert operator.post_operator_banner.isVisible()
            assert operator.lbl_post_operator_warning.text().startswith("Назначьте оператора: COM4 → Device B")
            assert "USB-HID" not in operator.lbl_post_operator_warning.text()
            explicit_print.assert_not_called()
            operator._refresh_posts_panel()
            assert table.item(0, 1).text() == "Иванов И.И."
            assert table.item(0, 4).text() == "Принтер отключён"

            def assert_scan(scanner, printer, assigned):
                event = explicit_print.call_args.kwargs["scan_event"]
                assert event["scanner"] == scanner and event["config"]["printer_name"] == printer
                assert event["operator"] == assigned["full_name"] and event["operator_id"] == assigned["id"]

            operator.scan_input.setText("22222222")
            QTest.keyClick(operator.scan_input, Qt.Key_Return)
            assert_scan("USB-HID", "Device A", login_a)
            operator.scan_input.setText("33333333")
            operator.btn_scan.setFocus()
            assert operator.btn_scan.hasFocus()
            QTest.mouseClick(operator.btn_scan, Qt.LeftButton)
            assert operator.scan_input.hasFocus(), "scan input lost focus after a manual print"
            assert_scan("USB-HID", "Device A", login_a)
            with patch.object(routing, "resolve_and_claim_cz_code", return_value={"ok": True}) as accepted:
                for code in ("55555555", "66666666"):
                    QTest.keyClicks(QApplication.focusWidget(), code)
                    QTest.keyClick(QApplication.focusWidget(), Qt.Key_Return)
                    assert operator.scan_input.hasFocus()
                    assert accepted.call_args.args[0] == code
                assert accepted.call_count == 2

            for modal in (False, True):
                other = QDialog()
                box = QLineEdit(other)
                QVBoxLayout(other).addWidget(box)
                other.setModal(modal)
                other.show()
                other.activateWindow()
                box.setFocus()
                app.processEvents()
                assert box.hasFocus() and QApplication.activeWindow() is other
                operator._on_print_job_finished({"id": "focus-test", "status": "failed"})
                assert QApplication.focusWidget() is box, "a background completion grabbed focus"
                other.close()
                operator.activateWindow()
                app.processEvents()
                other.deleteLater()

            operator.engine.handle_incoming_scan(b.pair_id, login_b["badge_code"])
            assert b.operator_id == login_b["id"] and not operator.btn_scan.isEnabled()
            assert not operator.post_operator_banner.isVisible()
            operator._last_printed_codes = [{"sn": "wrong-point", "point_id": "OTHER"}] + [
                {"sn": str(sn), "point_id": operator.store.current_point} for sn in (59, 58, 57, 56, 55)
            ]
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as confirm:
                operator._reprint_last_n(3)
                reprints.assert_not_called()
                confirm.assert_not_called()
                inventory.append({"name": "Device C", "online": True})
                operator._refresh_header_route()
                assert not operator.btn_scan.isEnabled(), "a free printer is not an assigned post"
                operator.scan_input.setText("44444444")
                QTest.keyClick(operator.scan_input, Qt.Key_Return)
                assert_scan("USB-HID", "Device A", login_a)
                for item in operator._last_printed_codes:
                    item["scanner_id"] = "COM4"
                operator._reprint_last_n(3)
                items, config = reprints.call_args.args
                assert [item["sn"] for item in items] == ["57", "58", "59"]
                assert config["printer_name"] == "Device B" and reprints.call_args.kwargs["scanner_key"] == "COM4"
                reprints.reset_mock()
                def switch_employee(*args):
                    b.operator_id = login_a["id"]
                    return QMessageBox.Yes
                try:
                    with patch.object(QMessageBox, "question", side_effect=switch_employee):
                        operator._reprint_last_n(3)
                    reprints.assert_not_called()
                finally:
                    b.operator_id = login_b["id"]
                original_point = operator.store.current_point
                def change_point(*_, **__):
                    operator.store.current_point = "OTHER"
                    return QMessageBox.Yes
                try:
                    with patch.object(QMessageBox, "question", side_effect=change_point):
                        operator._reprint_last_n(3)
                    reprints.assert_not_called()
                finally:
                    operator.store.current_point = original_point

            verify_retry(operator, b, login_b, print_jobs, QDialog, QMessageBox, QPushButton, QTableWidget)
            verify_pallet(operator, a, b, login_a, login_b, aggregation, QMessageBox)
            verify_post_access(operator, path, a, b, login_a, login_b, QDialog, QComboBox, QLineEdit, QPushButton)
            cfg_before_binding = path.read_bytes()

            dialog = master_devices_window.AssignPrinterDialog(operator, operator.engine)
            dialog.binding_changed.connect(operator._on_printer_binding_changed)
            dialog._show_inventory([{"device": "USB-HID"}, {"device": "COM4"}], inventory, "")
            dialog.cmb_scanner.setCurrentIndex(dialog.cmb_scanner.findData("USB-HID"))
            busy = dialog.cmb_printer.findData("Device B")
            assert busy >= 0 and not dialog.cmb_printer.model().item(busy).isEnabled()
            assert "COM4" in dialog.cmb_printer.itemText(busy)
            dialog.cmb_printer.setCurrentIndex(busy)
            assert not dialog.save_button.isEnabled() and "COM4" in dialog.binding_status.text()
            with patch.object(master_devices_window, "save_scanner_binding", forbidden):
                dialog._save()
            assert path.read_bytes() == cfg_before_binding

            # A pre-existing duplicate cannot be used; the dialog can remove it.
            b.printer_name = " device a "
            table.item(0, 4).setSelected(True)
            operator._refresh_posts_panel()
            colors = []
            for theme in ("light", "dark"):
                app.setStyleSheet(get_qss(theme))
                operator.apply_theme(theme)
                app.processEvents()
                horizontal = table.horizontalScrollBar()
                horizontal.setValue(horizontal.maximum())
                app.processEvents()
                shot = table.viewport().grab()
                image = shot.toImage()
                ratio = shot.devicePixelRatio()
                for row, other in enumerate(("COM4", "USB-HID")):
                    item = table.item(row, 4)
                    assert item.text() == "Принтер занят" and "Печать заблокирована" in item.toolTip()
                    assert other in item.toolTip()
                    assert item.font().bold() and not item.icon().isNull()
                    assert not item.isSelected() and not (item.flags() & Qt.ItemIsSelectable)
                    foreground, background = item.foreground().color(), item.background().color()
                    assert foreground.red() > foreground.green() and background.red() > background.green()

                    def luminance(color):
                        channels = color.getRgbF()[:3]
                        linear = [c / 12.92 if c <= .04045 else ((c + .055) / 1.055) ** 2.4 for c in channels]
                        return sum(c * weight for c, weight in zip(linear, (.2126, .7152, .0722)))

                    lo, hi = sorted((luminance(foreground), luminance(background)))
                    assert (hi + .05) / (lo + .05) >= 4.5, (theme, foreground, background)
                    rect = table.visualItemRect(item)
                    sample = image.pixelColor(int((rect.right() - 6) * ratio), int(rect.center().y() * ratio))
                    assert sample == background, (theme, row, sample.name(), background.name(), rect)
                colors.append((foreground.name(), background.name()))
            assert colors[0] != colors[1]
            dialog._show_inventory([], inventory, "")
            assert "COM4" in dialog.binding_status.text()
            dialog.cmb_printer.setCurrentIndex(0)
            assert dialog.save_button.isEnabled()
            dialog._save()
            assert json.loads(path.read_text(encoding="utf-8"))["bindings"] == {"USB-HID": ""}
            assert a.printer_name == "" and b.printer_name.strip().casefold() == "device a"
            assert operator._print_readiness("USB-HID")[2]
            assert "не назначен принтер" in table.item(0, 4).text()
            a.operator_id = 0
            operator._refresh_posts_panel()
            assert not operator.post_operator_banner.isVisible(), "a missing printer is a different setup issue"
            assert table.item(1, 4).text() == "Принтер отключён"
            for row in (0, 1):
                item = table.item(row, 4)
                assert "Печать заблокирована" not in item.toolTip()
                assert not item.data(Qt.UserRole) and item.icon().isNull() and not item.font().bold()
                assert item.background().style() == Qt.NoBrush and item.foreground().style() == Qt.NoBrush
                assert item.flags() & Qt.ItemIsSelectable

            # A single post uses its exact printer even with a different online printer.
            operator.engine.pairs.pop(a.pair_id)
            assert operator._print_readiness()[1]["printer_name"].strip().casefold() == "device a"
            assert operator._print_readiness("USB-HID")[2]
            operator.engine.pairs.clear()
            assert operator._print_readiness("USB-HID")[2]
            assert operator._print_readiness()[2]
            assert not attempts
        finally:
            if dialog is not None:
                dialog.close()
                dialog.deleteLater()
            operator.close()
            operator.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
            db.close_all_connections()
            logging.shutdown()


def verify_post_access(window, path, a, b, login_a, login_b, QDialog, QComboBox, QLineEdit, QPushButton):
    def inspect(dialog):
        post, = [c for c in dialog.findChildren(QComboBox) if c.findData("USB-HID") != -1]
        post.setCurrentIndex(post.findData("USB-HID"))
        buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
        config = json.loads(path.read_text(encoding="utf-8"))
        assignments = config["bindings_operators"]
        assignments["usb-hid"] = assignments.pop("USB-HID")  # legacy case on disk
        path.write_text(json.dumps(config), encoding="utf-8")

        buttons["🚪 Снять с поста"].click()
        persisted = json.loads(path.read_text(encoding="utf-8"))["bindings_operators"]
        assert not a.operator_id and b.operator_id == login_b["id"]
        assert persisted == {"COM4": assignments["COM4"]}
        assert window._print_readiness("USB-HID")[2]   # no print on that scanner
        assert window.post_operator_banner.isVisible()
        assert window.lbl_post_operator_warning.text().startswith("Назначьте оператора: USB-HID → Device A")
        assert "COM4" not in window.lbl_post_operator_warning.text()
        assert window.btn_scan.isEnabled()             # manual can use the only ready post, COM4

        users, = [c for c in dialog.findChildren(QComboBox) if c.findData(login_a["id"]) != -1]
        users.setCurrentIndex(users.findData(login_a["id"]))
        pin, = [p for p in dialog.findChildren(QLineEdit) if p.placeholderText() == "PIN (мин. 4 символа)"]
        pin.setText("1234")
        buttons["✅ Войти на пост"].click()
        assert a.operator_id == login_a["id"] and b.operator_id == login_b["id"]
        assert not window.btn_scan.isEnabled()  # ambiguous manual route again, both scanners can print
        assert not window.post_operator_banner.isVisible()
        return QDialog.Rejected

    with patch.object(QDialog, "exec", inspect):
        window._open_posts_operators_dialog()


def verify_retry(window, pair, operator, print_jobs, QDialog, QMessageBox, QPushButton, QTableWidget):
    job = {"id": "offline-job", "scanner_id": pair.scanner_port, "printer_id": "windows:device b",
           "batch_name": "Тест", "barcode": "synthetic", "sn": "1", "error": "",
           "status": "uncertain", "print_config": json.dumps({"printer_name": "Device B"})}
    replay = Mock(return_value=True)

    def inspect(dialog):
        grid = dialog.findChild(QTableWidget, "unfinishedJobs")
        buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
        retry = buttons["Повторить выбранное"]
        pair.operator_id = 0
        grid.selectRow(0)
        assert not retry.isEnabled() and buttons["Этикетка уже напечатана"].isEnabled()
        retry.click()
        replay.assert_not_called()

        pair.operator_id = operator["id"]
        grid.clearSelection()
        grid.selectRow(0)
        assert retry.isEnabled()

        def sign_out(*_):
            pair.operator_id = 0
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=sign_out), patch.object(QMessageBox, "warning") as warning:
            retry.click()
            warning.assert_called_once()
            replay.assert_not_called()

        pair.operator_id = operator["id"]
        grid.selectRow(0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            retry.click()
            replay.assert_called_once_with(job["id"], confirmed_not_printed=True)
        return QDialog.Rejected

    with patch.object(QDialog, "exec", inspect), patch.object(print_jobs, "unfinished", return_value=[job]), patch.object(
        print_jobs, "recover_interrupted"
    ), patch.object(print_jobs, "retry", replay), patch.object(window.engine, "pump_print_queue"):
        window._open_print_jobs()


    # Exercise the actual dialog, not just the database helper. Only a known
    # unsent job may be transferred, after an admin and the new route are checked.
    import admin_guard
    prior = dict(job, status="failed", retry_count=4,
                 point_id=window.store.current_point,
                 print_config=json.dumps({"printer_name": "Device B", "_known_unsent": 1}))
    transfer = Mock(return_value=True)
    password = Mock(return_value=False)
    replacement = {"printer_name": "Device C"}

    def inspect_transfer(dialog):
        grid = dialog.findChild(QTableWidget, "unfinishedJobs")
        buttons = {b.text(): b for b in dialog.findChildren(QPushButton)}
        move = buttons["Перенести на новый принтер"]
        grid.selectRow(0)
        assert move.isEnabled()
        move.click()
        password.assert_called_once()
        transfer.assert_not_called()

        password.return_value = True
        def change_target(*_):
            route_check.return_value = ({"printer_name": "Different queue"}, "")
            return QMessageBox.Yes
        with patch.object(QMessageBox, "question", side_effect=change_target), patch.object(
            QMessageBox, "warning"
        ) as warning:
            move.click()
            warning.assert_called_once()
            transfer.assert_not_called()

        route_check.return_value = (replacement, "")
        grid.selectRow(0)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            move.click()
            transfer.assert_called_once_with(prior["id"], prior["printer_id"], 4, replacement)
        return QDialog.Rejected

    with patch.object(QDialog, "exec", inspect_transfer), patch.object(
        print_jobs, "unfinished", return_value=[prior]
    ), patch.object(print_jobs, "recover_interrupted"), patch.object(
        admin_guard, "require_admin", password
    ), patch.object(print_jobs, "reroute_unsent", transfer), patch.object(window.engine, "pump_print_queue"), patch.object(
        window.engine, "replacement_route_for_job", return_value=(replacement, "")
    ) as route_check:
        window._open_print_jobs()


def verify_pallet(window, a, b, login_a, login_b, aggregation, QMessageBox):
    state = {"closed_at": "", "quantity": 1, "capacity": 2, "pending": 0, "pallet_code": "test-pallet",
             "printer_json": json.dumps({"printer_name": "Pallet printer", "dedicated": True})}
    with patch.object(window, "_pallet_batch_key", return_value="test-key"), patch.object(
        aggregation, "batch_state", return_value=state
    ), patch.object(aggregation, "label_profile", return_value=None), patch.object(
        aggregation, "finish_pallet"
    ) as finish, patch.object(window.engine, "pump_print_queue"), patch.object(window, "_refresh_batch_progress"):
        a.operator_id = b.operator_id = 0
        window._refresh_pallet_status(key="test-key", state=state)
        assert not window.btn_finish_pallet.isEnabled() and not window.btn_close_order.isEnabled()
        assert "оператором" in window.pallet_status.text()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as question:
            window._finish_pallet()
            question.assert_not_called()
            finish.assert_not_called()

        a.operator_id = login_a["id"]
        window._refresh_pallet_status(key="test-key", state=state)
        assert window.btn_finish_pallet.isEnabled()

        def sign_out(*_):
            a.operator_id = 0
            return QMessageBox.Yes

        with patch.object(QMessageBox, "question", side_effect=sign_out):
            window.btn_finish_pallet.click()
            finish.assert_not_called()

        a.operator_id = login_a["id"]
        b.operator_id = login_b["id"]
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            window.btn_finish_pallet.click()
            finish.assert_called_once_with("test-key", "T-01", close_batch=False, expected=("test-pallet", 1))


class OperatorPrinterRouting(unittest.TestCase):
    def test_two_posts_and_admin_binding(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-operator-routing-") as folder:
            profile = Path(folder).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8", PYTHONFAULTHANDLER="1")
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

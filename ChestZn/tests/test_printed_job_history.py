"""Offline UI test of the operator's reprint menu on an isolated database."""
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
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    import faulthandler
    faulthandler.dump_traceback_later(20, exit=True)
    global app, window
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    assert all(Path(os.environ[key]).resolve() == profile for key in ("APPDATA", "LOCALAPPDATA"))
    sys.path.insert(0, str(ROOT))
    import db
    import device_discovery
    import hid_scanners
    import operator_window
    import printer
    import print_jobs
    import sync
    import workstation_engine as routing
    from PySide6.QtCore import QCoreApplication, QEvent, Qt, QTimer
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QMenu, QMessageBox, QPushButton, QTableWidget, QTabWidget
    from store import Store

    assert Path(db.APP_DIR).resolve().is_relative_to(profile)
    forbidden_calls = []

    def forbidden(*args, **kwargs):
        forbidden_calls.append(True)
        raise AssertionError("External I/O is forbidden in this test")

    def init_pairs(engine):
        engine.register_pair(routing.DevicePairConfig(1, "Test A", "usb-hid", "USB-HID", "Queue A"))
        engine.register_pair(routing.DevicePairConfig(2, "Test B", "usb-com", "COM4", "Queue B"))

    def seed(job_id, employee, scanner, queue, point, serial, status, *, snapshot=True, copy=False):
        gtin = "04601234567890"
        code = f"01{gtin}21{serial}"
        product = "4612345678901"
        config = {"printer_name": queue, "printer_lang": "windows", "template_code": "original",
                  "shk": product}
        event = {"id": job_id, "scanner": scanner, "operator": employee["full_name"],
                 "operator_id": employee["id"], "batch_name": "Original order", "package_id": "Original package",
                 "config": config}
        frozen = dict(version=1, code=code, gtin=gtin, sn=serial,
                      template=dict(template_code="original", template_name="Original", print_mode="combined",
                                    w=58.0, h=40.0, dpi=203,
                                    fields=[dict(name="dataMatrix", x=16, y=16, size=20.0)]),
                      fields=dict(gtin=gtin, sn=serial, serial=serial, shk=product, product_name="Original product"),
                      language="windows", wysiwyg_bitmap=True)
        with db.get_conn() as conn:
            if not copy:
                conn.execute("INSERT INTO pool_codes(gtin,code,sn,used,assigned_point,label_fields) VALUES(?,?,?,1,?,?)",
                             (gtin, code, serial, point, json.dumps({"product_name": "Edited product"})))
            print_jobs.enqueue(conn, event, dict(code=code, gtin=gtin, sn=serial, barcode=product, point=point), is_copy=copy)
            if snapshot:
                conn.execute("UPDATE scan_events SET print_config=json_set(print_config,'$._label_snapshot',json(?)) WHERE id=?",
                             (json.dumps(frozen), job_id))
        if status != "queued":
            job = print_jobs.take_next(print_jobs.printer_target(config))
            assert job and job["id"] == job_id, job
            if status == "printed":
                print_jobs.finish(job_id, True)
            elif status == "failed":
                print_jobs.finish(job_id, False, "Synthetic error", known_unsent=True)
            elif status == "confirmed":
                print_jobs.mark_uncertain(job_id, "Synthetic unknown result")
                print_jobs.finish(job_id, True, confirmed=True)
            elif status == "uncertain":
                print_jobs.mark_uncertain(job_id, "Synthetic unknown result")
            else:
                raise AssertionError(status)

    def rows(table):
        return {table.item(r, 0).data(Qt.UserRole): r for r in range(table.rowCount())}

    def persisted():
        with db.get_conn() as conn:
            return (
                [dict(x) for x in conn.execute("SELECT * FROM scan_events ORDER BY rowid")],
                [dict(x) for x in conn.execute("SELECT * FROM pool_codes ORDER BY id")],
                dict(conn.execute("SELECT scans,prints,errors FROM counters WHERE id=1").fetchone()),
            )

    inventory = [{"name": "Queue A", "online": True}, {"name": "Queue B", "online": True}]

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
            (routing, "_resolve_config_path", lambda *args: profile / "ChestZn" / "devices_config.json"),
            (routing, "install_global_print_router", lambda: None),
            (routing, "PYSIDE_AVAILABLE", False),
            (routing.WorkstationEngine, "_attach_store_and_operator_hooks", lambda self: None),
            (routing.WorkstationEngine, "start_all", init_pairs),
            (routing.WorkstationEngine, "_start_scanner_thread", forbidden),
            (routing.WorkstationEngine, "pump_print_queue", lambda self: None),
            (operator_window.OperatorWindow, "_poll_assigned_order", lambda self: None),
            (operator_window.OperatorWindow, "_restore_or_check_active_batch", lambda self: None),
            (device_discovery, "detect_local_printers", lambda **kwargs: list(inventory)),
            (device_discovery, "detect_local_scanners", forbidden),
            (hid_scanners, "HidScanners", lambda parent: SimpleNamespace(enrolled={}, failed=False, api=None)),
            (printer, "print_code", forbidden),
        ):
            guard.enter_context(patch.object(obj, name, stub))
        app = QApplication([])
        store = Store()
        store.local_point = sync.LocalPoint("T-01", "Test point", source="manual")
        store.current_point = "T-01"
        first = routing.add_operator("Первый сотрудник", "1234")
        second = routing.add_operator("Второй сотрудник", "2345")
        assert first["ok"] and second["ok"]
        for args in (
            ("first-original", first, "USB-HID", "Queue A", "T-01", "SERIALA01", "printed"),
            ("first-existing-copy", first, "USB-HID", "Queue A", "T-01", "SERIALA01", "printed"),
            ("second-original", second, "COM4", "Queue B", "T-01", "SERIALB02", "confirmed"),
            ("other-point", first, "USB-HID", "Queue A", "T-02", "SERIALC03", "printed"),
            ("legacy", first, "USB-HID", "Queue A", "T-01", "SERIALD04", "printed"),
            ("failed", first, "USB-HID", "Queue A", "T-01", "SERIALE05", "failed"),
            ("queued", second, "COM4", "Queue B", "T-01", "SERIALF06", "queued"),
        ):
            seed(*args, snapshot=args[0] != "legacy", copy=args[0] == "first-existing-copy")
        baseline = persisted()
        window = operator_window.OperatorWindow(store)
        window._poll_timer.stop()
        window.resize(1000, 700)
        window.show()
        app.processEvents()
        a, b = window.engine.pairs.values()
        a.operator_id, b.operator_id = first["id"], second["id"]
        opened = []
        try:
            def inspect(dialog):
                opened.append("history")
                tabs = dialog.findChild(QTabWidget)
                assert tabs is not None and "Напечатанные" in tabs.tabText(tabs.currentIndex()), "history should open first"
                assert tabs.count() >= 2
                combo = dialog.findChild(QComboBox, "historyOperators")
                table = dialog.findChild(QTableWidget, "historyRows")
                copy = dialog.findChild(QPushButton, "historyCopy")
                assert combo and table and copy
                assert set(rows(table)) == {"first-original", "second-original", "legacy"}, rows(table)
                assert table.item(rows(table)["first-original"], 7).text() == "Принято к печати"
                assert "вручную" in table.item(rows(table)["second-original"], 7).text().lower()
                index = next(i for i in range(combo.count()) if second["full_name"] in combo.itemText(i))
                combo.setCurrentIndex(index)
                assert set(rows(table)) == {"second-original"}, rows(table)
                assert not copy.isEnabled(), "changing the filter must clear selection"
                table.selectRow(rows(table)["second-original"])
                assert copy.isEnabled()
                with patch.object(QMessageBox, "question", return_value=QMessageBox.No) as confirmation:
                    copy.click()
                    confirmation.assert_called_once()
                    assert confirmation.call_args.args[-1] == QMessageBox.No, "confirmation must default to No"
                assert persisted() == baseline

                def change_row(*args):
                    table.clearSelection()
                    return QMessageBox.Yes
                with patch.object(QMessageBox, "question", side_effect=change_row), patch.object(QMessageBox, "warning"):
                    copy.click()
                assert persisted() == baseline
                table.selectRow(rows(table)["second-original"])

                # Rebinding the source scanner during confirmation must not silently reroute the copy.
                def change_printer(*args, **kwargs):
                    b.printer_name = "Different printer"
                    return QMessageBox.Yes
                with patch.object(QMessageBox, "question", side_effect=change_printer), patch.object(QMessageBox, "warning") as warning:
                    copy.click()
                    warning.assert_called_once()
                b.printer_name = "Queue B"
                assert persisted() == baseline
                table.clearSelection()
                table.selectRow(rows(table)["second-original"])

                # Even with an accepted confirmation, the previous consent is invalid if the post changes.
                def change_point(*args, **kwargs):
                    store.current_point = "T-02"
                    return QMessageBox.Yes
                with patch.object(QMessageBox, "question", side_effect=change_point), patch.object(QMessageBox, "warning"):
                    copy.click()
                assert table.rowCount() == combo.count() == 0 and not copy.isEnabled()
                store.current_point = "T-01"
                assert persisted() == baseline

                # Reopen after the dialog may have refreshed for the changed point.
                return QDialog.Rejected

            def through_menu(handler):
                errors = []

                def choose():
                    menu = QApplication.activePopupWidget()
                    try:
                        assert isinstance(menu, QMenu), menu
                        actions = {action.text(): action for action in menu.actions()}
                        assert set(actions).issuperset({"🖨 1 последняя этикетка", "🖨 3 последних этикетки",
                                                        "🖨 5 последних этикеток", "Задания печати"})
                        menu.close()
                        actions["Задания печати"].trigger()
                    except BaseException as exc:
                        errors.append(exc)
                    finally:
                        if menu is not None:
                            menu.close()

                def inspect_safely(dialog):
                    try:
                        return handler(dialog)
                    except BaseException as exc:
                        errors.append(exc)
                        return QDialog.Rejected

                with patch.object(QDialog, "exec", inspect_safely):
                    QTimer.singleShot(0, choose)
                    window.btn_reprint.click()
                if errors:
                    raise errors[0]

            through_menu(inspect)
            assert opened == ["history"]

            def finish_dialog(dialog):
                combo = dialog.findChild(QComboBox, "historyOperators")
                table = dialog.findChild(QTableWidget, "historyRows")
                copy_btn = dialog.findChild(QPushButton, "historyCopy")
                table.selectRow(rows(table)["legacy"])
                assert not copy_btn.isEnabled(), "legacy rows have no reproducible snapshot"
                combo.setCurrentIndex(next(i for i in range(combo.count()) if first["full_name"] in combo.itemText(i)))
                assert set(rows(table)) == {"first-original", "legacy"}, rows(table)
                table.selectRow(rows(table)["first-original"])
                assert copy_btn.isEnabled()

                # Original operator identity is historical; actual copy uses the employee on this scanner now.
                a.operator_id = second["id"]
                table.clearSelection()
                table.selectRow(rows(table)["first-original"])
                with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes), patch.object(QMessageBox, "information"):
                    copy_btn.click()
                table.selectRow(rows(table)["first-original"])
                assert not copy_btn.isEnabled(), "another copy of a pending request must be blocked"
                return QDialog.Rejected

            through_menu(finish_dialog)
            after = persisted()
            old_events, old_pool, old_counts = baseline
            events, pool, counts = after
            assert len(events) == len(old_events) + 1, events
            original = next(job for job in old_events if job["id"] == "first-original")
            new = events[-1]
            assert events[:-1] == old_events, "original jobs must be unchanged"
            assert pool == old_pool and counts == old_counts, "copy cannot allocate codes or increase original counters"
            assert new["status"] == "queued" and new["is_copy"] == 1
            for field in ("cz_code", "barcode", "gtin", "sn", "batch_name", "package_id", "point_id", "scanner_id", "printer_id"):
                assert new[field] == original[field], (field, new[field], original[field])
            assert new["operator_id"] == second["id"] and new["operator"] == second["full_name"]
            config = json.loads(new["print_config"])
            assert config["_label_snapshot"] == json.loads(original["print_config"])["_label_snapshot"]
            assert config["_original_job_id"] == original["id"] and config["copies"] == 1
            assert not forbidden_calls
        finally:
            window.close()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
            db.close_all_connections()
            logging.shutdown()
            faulthandler.cancel_dump_traceback_later()


class PrintedJobHistory(unittest.TestCase):
    def test_select_same_label_through_operator_menu(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-printed-history-") as folder:
            profile = Path(folder).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile), QT_QPA_PLATFORM="offscreen",
                       PYTHONIOENCODING="utf-8", PYTHONFAULTHANDLER="1")
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                                    cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

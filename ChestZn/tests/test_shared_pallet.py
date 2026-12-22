"""Shared pallet and its fixed print queue; no production database or printer."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def exercise(profile):
    sys.path.insert(0, str(ROOT))
    import aggregation
    import db
    import print_jobs

    assert str(Path(db.APP_DIR).resolve()).startswith(str(profile) + os.sep)
    db.init_db()
    point = "T-TEST"
    key = aggregation.batch_key(point, "Test order", "pk-test", "4600000000000")
    assert key == aggregation.batch_key(point, "Test order", "pk-test", "4600000000017")
    assert key != aggregation.batch_key(point, "Test order", "pk-other", "4600000000000")
    old = {"printer_name": "Old pallet printer"}
    aggregation.configure(key, "Test order", 10, old)
    aggregation.save_label_profile("OTHER", {"printer_name": "Wrong point"})
    aggregation.save_label_profile(point, {"printer_name": "Pallet A", "label_width_mm": 60, "dedicated": True})

    def product(index, copy=False):
        name = f"Scanner {index}"
        barcode = f"synthetic-{index}"
        event = {"id": barcode, "scanner": name, "operator": f"Worker {index}", "batch_name": "Test order",
                 "package_id": "pk-test", "pallet_batch_key": key, "config": {"printer_name": f"Product {index}"}}
        result = {"point": point, "code": barcode, "gtin": "", "sn": "", "barcode": barcode}
        with db.get_conn() as conn:
            print_jobs.enqueue(conn, event, result, is_copy=copy)
        assert print_jobs.take_next(print_jobs.printer_target(event["config"]))["id"] == barcode
        assert print_jobs.finish(barcode, True)
        assert print_jobs.finish(barcode, True) is None

    try:
        product(99, copy=True)
        assert aggregation.batch_state(key)["quantity"] == 0
        product(0)
        assert aggregation.batch_state(key)["quantity"] == 1
        with ThreadPoolExecutor(max_workers=9) as pool:
            list(pool.map(product, range(1, 10)))
        rows = aggregation.history()
        assert len(rows) == 1 and rows[0]["quantity"] == 10 and rows[0]["number"] == 1
        assert len({entry["operator"] for entry in aggregation.contents(rows[0]["code"])}) == 10

        def pallet_jobs():
            with db.get_conn() as conn:
                return [dict(row) for row in conn.execute(
                    "SELECT id,print_config,status FROM scan_events WHERE id LIKE 'pallet:%' ORDER BY rowid")]

        jobs = pallet_jobs()
        assert len(jobs) == 1
        first = json.loads(jobs[0]["print_config"])
        assert first["printer_name"] == "Pallet A" and first["label_width_mm"] == 60
        assert first["group_label"]["number"] == 1 and first["group_label"]["quantity"] == 10

        product(10)
        aggregation.save_label_profile(point, {"printer_name": "Pallet B", "show_barcode": False})
        assert aggregation.batch_state(key)["quantity"] == 1
        state = aggregation.batch_state(key)
        expected = (state["pallet_code"], 1)
        assert aggregation.finish_pallet(key, point, expected=expected) == 1
        with unittest.TestCase().assertRaises(ValueError):
            aggregation.finish_pallet(key, point, expected=expected)
        jobs = pallet_jobs()
        assert len(jobs) == 2 and first == json.loads(jobs[0]["print_config"])
        second = json.loads(jobs[1]["print_config"])
        assert second["printer_name"] == "Pallet B"
        assert second["group_label"]["quantity"] == 1 and not second["group_label"]["show_barcode"]

        target = print_jobs.printer_target(second)
        job = print_jobs.take_next(target)
        assert job["id"] == jobs[1]["id"]
        print_jobs.finish(job["id"], False, "Test printer unavailable")
        with db.get_conn() as conn:
            assert conn.execute("SELECT errors FROM counters WHERE id=1").fetchone()[0] == 1
        assert print_jobs.retry(job["id"])
        assert print_jobs.take_next(target)["id"] == job["id"]
        assert print_jobs.finish(job["id"], True)
        assert len(pallet_jobs()) == 2
        verify_progress(aggregation, db, print_jobs)
        verify_dialog(aggregation)
        verify_pallet_highwater(aggregation, db, print_jobs)
    finally:
        db.close_all_connections()



def verify_pallet_highwater(aggregation, db, print_jobs):
    from unittest.mock import patch

    local_point = "T-ROLLBACK"
    pallet_printer = {"printer_name": "Rollback label printer"}
    name, package = "Rollback test order", "rollback-test"
    key = aggregation.batch_key(local_point, name, package, "")
    aggregation.configure(key, name, 1, pallet_printer)
    prefix = aggregation.batch_state(key)["prefix"]
    with db.get_conn() as conn:
        meta_key = "pallet_highwater:" + prefix
        # Simulate the metadata merged from a more recent database at staged restore.
        conn.execute("INSERT INTO meta(key,value) VALUES (?,?)", (meta_key, "18"))

    def print_product(n):
        product = f"rollback-product-{n}"
        config = {"printer_name": "Rollback product printer"}
        event = {"id": product, "scanner": "COM17", "operator": "Test",
                 "batch_name": name, "package_id": package, "pallet_batch_key": key, "config": config}
        result = {"point": local_point, "code": product, "gtin": "", "sn": "", "barcode": product}
        with db.get_conn() as conn:
            print_jobs.enqueue(conn, event, result)
        assert print_jobs.take_next(print_jobs.printer_target(config))["id"] == product
        assert print_jobs.finish(product, True)

    print_product(1)
    print_product(2)
    rows = aggregation.history(name)
    assert [r["number"] for r in rows] == [20, 19], rows
    assert [r["code"] for r in rows] == [f"90{prefix}000020", f"90{prefix}000019"], rows
    with db.get_conn() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key=?", (meta_key,)).fetchone()[0] == "20"
        # The newer order itself may be gone after rollback, but its barcode prefix is reserved.
        conn.execute("INSERT INTO meta(key,value) VALUES ('pallet_highwater:000000000011','2')")

    another_key = aggregation.batch_key(local_point, "After rollback", "another-rollback-test", "")
    with patch.object(aggregation, "randbelow", side_effect=[11, 12]):
        aggregation.configure(another_key, "After rollback", 1, pallet_printer)
    assert aggregation.batch_state(another_key)["prefix"] == "000000000012"


def verify_progress(aggregation, db, print_jobs):
    from contextlib import ExitStack
    from unittest.mock import Mock, patch

    from PySide6.QtWidgets import QApplication, QMessageBox
    from store import Store
    from test_offscreen_admin import _open_operator
    import sync
    import workstation_engine
    import printer

    app = QApplication.instance() or QApplication([])
    store = Store()
    point = "T-PROGRESS"
    with db.get_conn() as conn:
        conn.execute("INSERT INTO points (id, name) VALUES (?, ?)", (point, "Test point"))
    store.reload_points()
    store.current_point = point
    package = "progress-test"
    name = "Progress order"
    key = aggregation.batch_key(point, name, package, "")
    for setting, value in (("active_package_id", package), ("active_batch_name", name), ("active_batch_gtin", "")):
        store.set_setting(setting, value)
    cfg = {"printer_name": "Progress pallet printer"}
    aggregation.configure(key, name, 100, cfg)
    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO pool_codes (code,gtin,sn,used,printed,package_id,import_batch) VALUES (?, '', '', ?, ?, ?, ?)",
            [(f"progress-{i}", int(i < 3), int(i < 3), package, name) for i in range(6)],
        )
        for index in range(3):
            code = f"progress-{index}"
            event = {"id": code, "scanner": "COM1", "operator": "Worker", "batch_name": name,
                     "package_id": package, "config": {"printer_name": "Progress product printer"}}
            result = {"point": point, "code": code, "gtin": "", "sn": "", "barcode": code}
            print_jobs.enqueue(conn, event, result)
            conn.execute("UPDATE scan_events SET status='printed' WHERE id=?", (code,))
            row = conn.execute("SELECT * FROM scan_events WHERE id=?", (code,)).fetchone()
            aggregation.add_printed_product(conn, dict(row, pallet_batch_key=key))

    with ExitStack() as guards:
        guards.enter_context(patch.object(sync, "uses_assigned_orders", return_value=False))
        window = _open_operator(store, guards)
        window._active_batch_info = {"title": name}
        window._refresh_batch_progress()
        assert window.lbl_batch_counter.text().startswith("3 / 6")

        # A product code can be reserved before dispatch, independently of the
        # pallet job. With the old progress calculation, the refresh on close
        # showed 4 even though no fourth product label had been accepted.
        with db.get_conn() as conn:
            conn.execute("UPDATE pool_codes SET used=1 WHERE code='progress-3'")
        window._refresh_batch_progress()
        assert window.lbl_batch_counter.text().startswith("3 / 6")

        callback = Mock()
        def pump_label():
            job = print_jobs.take_next(print_jobs.printer_target(cfg))
            assert job["id"].startswith("pallet:") and job["is_copy"] == 1
            with patch.object(workstation_engine, "find_windows_printer", return_value={"online": True}), patch.object(
                printer, "print_pallet_label", return_value={"ok": True, "info": "Test spool"}
            ) as send:
                workstation_engine._PrintJobTask(job, callback).run()
                send.assert_called_once()
                assert send.call_args.args[1]["group_label"]["quantity"] == 3

        window.engine.pump_print_queue = pump_label
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            assert window.btn_finish_pallet.isEnabled()
            window.btn_finish_pallet.click()
        callback.emit.assert_called_once()
        job = callback.emit.call_args.args[0]
        assert job["status"] == "printed"
        window._on_print_job_finished(job)
        assert window.lbl_batch_counter.text().startswith("3 / 6")
        assert aggregation.batch_state(key)["quantity"] == 0
        with db.get_conn() as conn:
            statuses = [tuple(row) for row in conn.execute(
                "SELECT used,printed FROM pool_codes WHERE package_id=? ORDER BY code", (package,))]
        assert statuses == [(1, 1)] * 3 + [(1, 0), (0, 0), (0, 0)]

        # Updating only the printed flag (not free count) must invalidate the view cache.
        with db.get_conn() as conn:
            conn.execute("UPDATE pool_codes SET printed=1 WHERE code='progress-3'")
        window._refresh_batch_progress()
        assert window.lbl_batch_counter.text().startswith("4 / 6")
        from PySide6.QtGui import QColor, QPalette
        from PySide6.QtWidgets import QDialog, QTableWidget
        import styles

        def inspect_history(dialog):
            tables = dialog.findChildren(QTableWidget)
            assert len(tables) == 2
            dialog.show()
            app.processEvents()
            for table in tables:
                header = table.verticalHeader()
                assert header.isVisible()
                pixel = header.grab().toImage().pixelColor(5, header.height() - 10)
                assert pixel.name() == "#f5f7fb", pixel.name()
            dialog.reject()
            return dialog.result()

        palette = app.palette()
        palette.setColor(QPalette.Button, QColor("#393939"))
        app.setPalette(palette)
        app.setStyleSheet(styles.get_qss("light"))
        with patch.object(QDialog, "exec", inspect_history):
            window._open_pallet_history()
        window.close()


def verify_dialog(aggregation):
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QDialogButtonBox, QLabel
    import device_discovery
    from operator_window import OperatorWindow

    app = QApplication.instance() or QApplication([])
    # Call the real Operator entry point with only its dependencies replaced.
    host = SimpleNamespace(
        _pallet_label_point=lambda: "DIALOG-POINT", _pallet_batch_key=lambda: "",
        engine=SimpleNamespace(printer_binding_conflicts=lambda cfg: []), toast=Mock(),
    )

    def exec_preview(dialog):
        assert dialog.windowTitle()
        devices = dialog.findChildren(QComboBox)[0]
        assert devices.count() == 2
        devices.setCurrentIndex(1)
        assert any(not item.pixmap().isNull() for item in dialog.findChildren(QLabel))
        save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.Save)
        assert save.isEnabled()
        save.click()
        return dialog.result()

    # No dialog parent is needed for the offscreen test host.
    create_dialog = QDialog
    with patch("operator_window.QDialog", side_effect=lambda parent: create_dialog()), patch.object(
        QDialog, "exec", exec_preview
    ), patch.object(device_discovery, "detect_local_printers", return_value=[{"name": "Preview-only printer"}]):
        # Keep enum access for the real window method even with its constructor mocked.
        import operator_window
        operator_window.QDialog.Accepted = QDialog.Accepted
        OperatorWindow._configure_pallet_label(host)
    assert aggregation.label_profile("DIALOG-POINT")["printer_name"] == "Preview-only printer"



class SharedPalletTest(unittest.TestCase):
    def test_ten_operators_one_pallet_and_separate_print_queue(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-pallet-") as folder:
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", folder],
                cwd=ROOT, env=dict(os.environ, APPDATA=folder, LOCALAPPDATA=folder,
                                   PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM="offscreen"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=45,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and sys.argv[1:2] == ["--exercise"]:
    exercise(Path(sys.argv[2]).resolve())

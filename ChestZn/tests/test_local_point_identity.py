"""Verify real point names on offline Qt windows and the matching Master display hint."""
import json
import logging
import os
from contextlib import ExitStack
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    global app, windows
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    assert all(Path(os.environ[key]).resolve() == profile for key in ("APPDATA", "LOCALAPPDATA"))
    sys.path.insert(0, str(ROOT))
    from test_offscreen_admin import _open_operator

    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Real network, SQL and printer calls are forbidden")

    with ExitStack() as guards:
        for method in ("connect", "connect_ex", "bind", "sendto"):
            guards.enter_context(patch.object(socket.socket, method, forbidden))
        guards.enter_context(patch.object(socket, "getaddrinfo", forbidden))
        try:
            import pyodbc
        except ImportError:
            pass
        else:
            guards.enter_context(patch.object(pyodbc, "connect", forbidden))
        import db
        import main
        import printer
        import sync
        import workstation_engine
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
        from store import Store

        assert profile in db.DB_FILE.resolve().parents
        for method in ("print_code", "print_pallet_label", "_print_sections_via_windows_gdi",
                       "_send_raw_bytes_to_printer", "autodetect"):
            guards.enter_context(patch.object(printer, method, forbidden))
        for obj, attr, stub in (
            (printer, "load_config", lambda: {"printer_name": "Offline synthetic printer", "current_point": "T-01"}),
            (sync, "start_master_http_server", lambda *_a, **_k: False),
            (workstation_engine, "_resolve_config_path", lambda name="devices_config.json": profile / name),
            (main.MainWindow, "poll_devices_status", lambda self: None),
            (main.MainWindow, "_publish_heartbeat_async", lambda self: None),
            (main, "OperatorWindow", lambda store: _open_operator(store, guards)),
        ):
            guards.enter_context(patch.object(obj, attr, stub))

        app, windows = QApplication([]), []
        config = db.APP_DIR / "config.json"
        config.write_text(json.dumps({"setup_completed": True, "worker_point_id": ""}), encoding="utf-8")
        original = config.read_bytes()
        store = Store()
        assert store.current_point == "" and not store.points
        with db.get_conn() as conn:
            conn.executemany(
                "INSERT INTO points(id, name) VALUES (?, ?)",
                [(point, "Test " + point) for point in ("T-01", "T-02", "T-03")],
            )
        store.reload_points()

        def new_window():
            window = main.MainWindow(store=store)
            windows.append(window)
            window._device_poll_timer.stop()
            window._hb_timer.stop()
            window.show()
            app.processEvents()
            return window

        try:
            # A roster entry, legacy printer metadata and the hostname suffix are not assignments.
            with patch.object(socket, "gethostname", return_value="POST-01"):
                win = new_window()
                assert store.current_point == "" and store.local_point == sync.LocalPoint()
                assert win.operator.lbl_point.text() == "Точка не настроена"
                assert win.point_badge.accessibleName() == "Точка не настроена"
                assert sync.publish_pc_heartbeat(store) is None
                assert sync.receive_assigned_order(store) is False

            # Names in the Admin roster beat display alias and copy-pasted worker settings.
            store.update_point("T-03", name="Упаковка <Б>")
            exact = store.create_computer("T-03", "Рабочий ПК", sync_node="Pack-Desk")
            other = store.create_computer("T-01", "Чужой ПК", sync_node="copied-label")
            assert exact["ok"] and other["ok"]
            assert store.get_computer(exact["id"])["node_id"] == store.get_computer(other["id"])["node_id"]
            store.set_setting("pc_role", "worker")
            store.set_setting("pc_node_name", "copied-label")
            store.set_setting("worker_point_id", "t-01")
            with patch.object(socket, "gethostname", return_value=" PACK-desk "):
                win = new_window()
                assert store.local_point == sync.LocalPoint("T-03", "Упаковка <Б>", exact["id"], "pc")
                assert store.current_point == "T-03"
                assert win.operator.lbl_point.text() == "Упаковка <Б>" and win.point_badge.accessibleName() == "Упаковка <Б>"
                assert win.point_badge.textFormat() == Qt.PlainText and "&lt;Б&gt;" in win.point_badge.toolTip()
                blocked = win.refresh_local_point(manual_point="T-02")
                assert blocked == store.local_point and blocked.point_id == "T-03"
                store.update_point("T-03", name="Упаковка север")
                win.refresh_local_point()
                assert win.operator.lbl_point.text() == "Упаковка север"

                # A matching master's name changes both labels, never the code or route.
                request = {"role": "worker", "point_id": "T-03", "hostname": "pack-desk", "node_name": "test"}
                assert sync._known_heartbeat_point_label(store, request) == {"point_id": "T-03", "name": "Упаковка север"}
                assert sync._known_heartbeat_point_label(store, dict(request, point_id="T-02")) is None
                unknown = dict(request, hostname="someone-else", node_name="someone-else")
                assert sync._known_heartbeat_point_label(store, unknown) is None
                response = {"ok": True, "point_label": {"point_id": "T-03", "name": "Линия <Мастер>"}}
                address = ("master.invalid", 5558)
                with patch.object(sync, "get_master_address", return_value=address), patch.object(
                    sync, "_http_json_request", return_value=response
                ), patch.object(sync, "maybe_auto_flush_pending_report"), patch.object(sync, "send_pending_code_history"):
                    assert sync.send_http_heartbeat(store, request)
                    win.point_display_ready.emit()
                    app.processEvents()
                    assert win.operator.lbl_point.text() == "Линия <Мастер>"
                    assert "&lt;Мастер&gt;" in win.point_badge.toolTip()
                    assert store.current_point == "T-03" and store.local_point.computer_id == exact["id"]
                    assert store.get_point("T-03")["name"] == "Упаковка север"
                    sync._remember_master_point_label(store, "T-02", address, response["point_label"])
                    assert sync.point_display(store)[0] == "Линия <Мастер>"
                # No verification from a newly selected master retains the local name.
                assert sync.point_display(store)[0] == "Упаковка север"

                duplicate = store.create_computer("T-02", "Pack-Desk", sync_node="duplicate")
                assert duplicate["ok"]
                result = win.refresh_local_point()
                assert result.source == "ambiguous" and not result.point_id and not result.computer_id
                assert win.operator.lbl_point.text() == "Точка не настроена"
                assert store.delete_computer(duplicate["id"])["ok"]
                assert win.refresh_local_point().point_id == "T-03"

            # An explicitly set worker point works even on a small local catalog without a matching PC.
            with patch.object(socket, "gethostname", return_value="UNLISTED"):
                store.set_setting("worker_point_id", "T-02")
                resolved = sync.resolve_local_point(store)
                assert resolved.point_id == "T-02" and resolved.source == "worker_settings" and not resolved.computer_id
                store.set_setting("pc_role", "master")
                master = sync.resolve_local_point(store)
                assert master.point_id == "T-01" and master.computer_id == other["id"]
                store.set_setting("pc_node_name", "")
                store.set_setting("worker_point_id", "")
                assert not sync.resolve_local_point(store).point_id
                assert sync.resolve_local_point(store, manual_point="T-02").point_id == "T-02"
            # An intentional target can override the exact Windows hostname on a worker.
            remote = [{"id": "СКЛАД 1", "name": "Стол 1"}]
            address = ("master.invalid", 8765)
            store.set_setting("pc_role", "worker")
            with patch.object(sync, "get_master_address", return_value=address), patch.object(
                sync, "_http_json_request", return_value={"ok": True, "points": remote}
            ) as request, patch.object(socket, "gethostname", return_value="pack-desk"):
                assert sync.download_master_points(address) == remote
                assert request.call_args.args == (*address, "/api/points")
                import time
                with patch.object(main.AdminWindow, "_run_auto_backup_on_startup", lambda self: None), patch.object(
                    sync, "set_pc_role"
                ):
                    win._ensure_admin_tab()
                    win.admin.switch("sync")
                    combo = win.admin.sync_target_point_combo
                    deadline = time.monotonic() + 3
                    while combo.findData("СКЛАД 1") < 0 and time.monotonic() < deadline:
                        app.processEvents()
                        time.sleep(.02)
                    assert win.admin.sync_points_status.text() == "Точек с Мастер-ПК: 1"
                    index = combo.findData("СКЛАД 1")
                    assert index >= 0 and combo.itemText(index) == "СКЛАД 1 — Стол 1"
                    combo.setCurrentIndex(index)
                    win.admin._sync_save_pc_role()
                    assert combo.currentData() == "СКЛАД 1"
                assert win.refresh_local_point() == sync.LocalPoint("СКЛАД 1", "Стол 1", "", "worker_settings")
                assert win.operator.lbl_point.text() == "Стол 1"
                assert store.get_point("СКЛАД 1") is None
            with patch.object(sync, "get_master_address", return_value=("other-master.invalid", 8765)):
                assert sync.master_point_catalog(store) is None
                assert not win.refresh_local_point().point_id
            assert config.read_bytes() == original and not attempts
        finally:
            for window in reversed(windows):
                window.close()
            app.processEvents()
            db.close_all_connections()
            logging.shutdown()


class TestLocalPointIdentity(unittest.TestCase):
    def test_configured_point_and_headers(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-point-test-") as folder:
            profile = Path(folder).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
            )
            self.assertEqual(0, result.returncode, result.stdout + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

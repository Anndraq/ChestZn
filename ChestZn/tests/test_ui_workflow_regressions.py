"""Offline UI/CSV regressions. The child is restricted to a disposable profile."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def exercise(profile):
    import csv
    import logging
    import socket
    from contextlib import ExitStack
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    sys.path.insert(0, str(ROOT))
    assert Path(os.environ["APPDATA"]).resolve() == profile
    assert Path(os.environ["LOCALAPPDATA"]).resolve() == profile

    def forbidden(*_args, **_kwargs):
        raise AssertionError("No external I/O in these tests")

    global app, window, first, second
    with ExitStack() as stubs:
        for attr in ("connect", "connect_ex", "bind", "sendto"):
            stubs.enter_context(patch.object(socket.socket, attr, forbidden))
        stubs.enter_context(patch.object(socket, "getaddrinfo", forbidden))
        import db
        import main
        import startup_check
        from admin_window import AdminWindow
        from device_dialogs import EditScannerDialog
        from PySide6.QtWidgets import QApplication, QMessageBox, QTabWidget, QWidget
        assert profile in db.APP_DIR.resolve().parents
        app = QApplication([])
        try:
            first = EditScannerDialog({"name": "TCP fixture", "connect_type": "tcp", "ip": "scanner.invalid",
                                       "port": 9200, "enabled": False})
            assert first.host_edit.text() == "scanner.invalid" and first.tcp_port.value() == 9200
            first._on_save()
            assert first.result_data["ip"] == "scanner.invalid" and first.result_data["port"] == 9200
            assert not first.result_data["com_port"] and not first.result_data["enabled"]
            second = EditScannerDialog({"name": "TCP fixture", "connect_type": "tcp", "ip": "192.0.2.1:9100"})
            with patch.object(QMessageBox, "warning") as warn:
                second._on_save()
                warn.assert_called_once()
                assert second.result_data is None

            window = QWidget()
            tabs = QTabWidget(window)
            tabs.addTab(QWidget(), "Operator test")
            admin_panel = QWidget()
            tabs.addTab(admin_panel, "Admin test")
            tabs.setCurrentIndex(0)
            host = SimpleNamespace(admin_authenticated=True, store=SimpleNamespace(current_user={"login": "test"}),
                                   admin=admin_panel, tabs=tabs)
            main.MainWindow._expire_admin_session(host)
            assert host.admin is None and not host.admin_authenticated and host.store.current_user is None
            assert tabs.count() == 2 and tabs.widget(1) is not admin_panel and tabs.currentIndex() == 0

            shutdown = SimpleNamespace(begin_shutdown=Mock(), shutdown_ready=Mock(side_effect=(False, True)),
                                       shutdown_warning=Mock(return_value=""))
            main_calls = []
            host = SimpleNamespace(
                operator=SimpleNamespace(engine=shutdown), _closing_started=False,
                _device_poll_timer=Mock(), _hb_timer=Mock(), tabs=Mock(), toast=Mock(), _shutdown_timer=Mock(),
            )
            host._shutdown_timer.isActive.return_value = False
            event = Mock()
            main.MainWindow.closeEvent(host, event)
            event.ignore.assert_called_once()
            shutdown.begin_shutdown.assert_called_once()
            host._shutdown_timer.start.assert_called_once()
            # Final shutdown/draining of concrete COM/TCP threads is verified in
            # the separate engine suite; this fixture checks close-event deferral.

            store = main.Store()
            for i in range(32):
                store.log("test audit export", point="TEST", operator="Synthetic", result=f"row {i}")
            store.log("excluded entry", point="ELSEWHERE", operator="Synthetic", result="should not appear")
            csv_path = profile / "journal.csv"
            count = AdminWindow._write_journal_csv(csv_path, store.iter_audit_for_export({"point": "TEST"}))
            assert count == 32
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.reader(stream, delimiter=";"))
            assert len(rows) == 33 and rows[1][6] == "row 31" and rows[-1][6] == "row 0"
            def bad_rows():
                yield {"time": "08:00", "action": "normal export test"}
                raise OSError("synthetic failure")
            try:
                AdminWindow._write_journal_csv(csv_path, bad_rows())
            except OSError:
                pass
            else:
                raise AssertionError("failed export unexpectedly reported success")
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                assert list(csv.reader(stream, delimiter=";")) == rows
            assert not list(profile.glob(".dotmark-journal-*.tmp"))

            with patch.object(startup_check, "_CACHED_GS_CHECK", None), patch.object(
                startup_check, "find_ghostscript_console", side_effect=(None, str(profile / "gswin64c.exe"))
            ):
                assert startup_check.check_ghostscript()["status"] == "warning"
                assert startup_check.check_ghostscript(force=True)["status"] == "ok"

            class ProtectionUnavailable(RuntimeError):
                pass
            key = profile / "key-fixture"
            key.touch()
            with patch.object(startup_check, "_CACHED_KEY_CHECK", None), patch.object(
                startup_check.crypto, "KEY_FILE", key
            ), patch.object(startup_check.crypto, "DPAPIUnavailableError", ProtectionUnavailable, create=True), patch.object(
                startup_check.crypto, "load_key", side_effect=ProtectionUnavailable
            ):
                check = startup_check.check_encryption_key(force=True)
                assert startup_check.has_critical([check]), check
                assert "Защита Windows" in check["message"], check
        finally:
            db.close_all_connections()
            logging.shutdown()


class UiWorkflowRegressions(unittest.TestCase):
    def test_tcp_editor_admin_expiration_close_and_streaming_csv(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-ui-regression-") as folder:
            profile = Path(folder).resolve()
            child = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, capture_output=True, encoding="utf-8", errors="replace", timeout=35,
                env=dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                         QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1"),
            )
            self.assertEqual(0, child.returncode, child.stdout + child.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

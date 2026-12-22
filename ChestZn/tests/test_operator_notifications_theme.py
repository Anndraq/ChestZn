"""Operator appearance and notification regressions on an isolated, offline Qt window."""

import json
import os
from contextlib import ExitStack
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from time import monotonic
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    # Keep Qt wrappers alive while queued GUI callbacks and cleanup finish.
    global app, window
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    assert all(Path(os.environ[key]).resolve() == profile for key in ("APPDATA", "LOCALAPPDATA"))
    sys.path.insert(0, str(ROOT))
    from test_offscreen_admin import _open_operator

    attempts = []

    def forbidden(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("External I/O or admin authentication during an appearance test")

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
        import styles
        import sync
        import workstation_engine
        from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QPoint, QRect, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication
        from store import Store

        assert Path(db.APP_DIR).resolve().is_relative_to(profile)
        for method in ("print_code", "print_pallet_label", "_print_sections_via_windows_gdi",
                       "_send_raw_bytes_to_printer", "autodetect"):
            guards.enter_context(patch.object(printer, method, forbidden))
        for obj, attr, stub in (
            (printer, "load_config", lambda: {"printer_name": "Test offline"}),
            (sync, "get_pc_role", lambda store: "worker"),
            (sync, "get_master_address", lambda store: ("", 8765)),
            (sync, "start_master_http_server", forbidden),
            (workstation_engine, "_resolve_config_path", lambda name="devices_config.json": profile / name),
            (main.MainWindow, "poll_devices_status", lambda self: None),
            (main.MainWindow, "_publish_heartbeat_async", lambda self: None),
            (main, "OperatorWindow", lambda store: _open_operator(store, guards)),
            (main, "_create_admin_window", forbidden),
            (main, "LoginWindow", forbidden),
        ):
            guards.enter_context(patch.object(obj, attr, stub))

        app = QApplication([])
        store = Store()
        config = Path(db.APP_DIR) / "config.json"
        original = {"current_point": "test-line", "nested": {"preserve": True}}
        config.write_text(json.dumps(original), encoding="utf-8")
        assert styles.get_current_theme(force_reload=True) == "dark"
        app.setStyleSheet(styles.get_qss())
        window = main.MainWindow(store=store)
        assert "admin_window" not in sys.modules
        op = window.operator
        toast = window.toast

        def rect(widget):
            return QRect(widget.mapTo(window, QPoint(0, 0)), widget.size())

        def wait_until(predicate, message):
            deadline = monotonic() + 3
            while not predicate() and monotonic() < deadline:
                QTest.qWait(10)
            assert predicate(), message

        try:
            window.show()
            window.btn_theme.setFocus()
            op.btn_select_batch.show()
            op.btn_clear_batch.show()
            actions = (op.btn_clear_batch, op.btn_select_batch, op.btn_scan, op.btn_reprint,
                       window.btn_theme)
            for width, height in ((1360, 900), (1024, 700), (810, 580)):
                window.resize(width, height)
                app.processEvents()
                before = tuple(map(rect, actions))
                assert before[-1].width() < window.width() // 2, before[-1]
                msg = "Партия загружена"
                op.toast.show_message(msg, "ok", 5000)
                first = toast._notices[0]
                assert first.timer.isActive()
                # The layout assertions should not depend on cloud CPU scheduling.
                # Arm each real Qt expiry only after its visual assertions.
                first.timer.stop()
                app.processEvents()
                assert toast.isVisible() and not op.toast.isVisible()
                assert first.text() == msg and first.property("state") == "ok"
                assert rect(toast).top() > rect(window.tabs).bottom()
                assert not any(rect(toast).intersects(box) for box in before)
                assert rect(toast).right() >= window.width() - 30
                assert tuple(map(rect, actions)) == before, "a notification moved a control"

                long_message = "Сбой: <i>поиск</i> " * 70
                op.toast.show_message(long_message, "warning", 50)
                last = toast._notices[0]
                assert last.timer.isActive() and last.timer.interval() == 50
                last.timer.stop()
                app.processEvents()
                assert last.property("state") == "warn"
                assert last.accessibleDescription() == long_message
                assert "…" in last.text() and "&lt;i&gt;" in last.toolTip()
                assert tuple(map(rect, actions)) == before
                last.timer.start()
                wait_until(lambda: toast._notices == [first], "short notice should expire independently")
                first.timer.start(50)
                wait_until(lambda: not toast.isVisible(), "remaining notice did not expire")
                assert tuple(map(rect, actions)) == before

            op.toast.show_message("First", "ok")
            first = toast._notices[0]
            assert first.timer.interval() == 5000
            wait_until(lambda: first.slide.state() != QAbstractAnimation.Running, "first animation did not finish")
            op.toast.show_message("Second", "warn")
            assert first.slide.state() == QAbstractAnimation.Running
            op.toast.show_message("Third", "err")
            wait_until(lambda: all(card.slide.state() != QAbstractAnimation.Running for card in toast._notices),
                       "stack animation did not finish")
            cards = toast._notices
            assert [card.text() for card in cards] == ["Third", "Second", "First"]
            assert all(cards[i].y() - cards[i + 1].y() == toast._ROW_HEIGHT + toast._GAP for i in (0, 1))
            assert all(cards[i].geometry().right() > cards[i + 1].geometry().right() for i in (0, 1))
            assert all(rect(card).top() > rect(window.tabs).bottom() for card in cards)
            op.toast.show_message("Fourth", "ok")
            assert [card.text() for card in toast._notices] == ["Fourth", "Third", "Second"]
            assert tuple(map(rect, actions)) == before

            op.scan_input.setEnabled(True)  # no print; use the real line edit to check focus.
            op.scan_input.setText("123456")
            op.scan_input.setFocus()
            op._show_status("error", "Сбой печати", "Проверка темы")
            for expected in ("light", "dark"):
                QTest.mouseClick(window.btn_theme, Qt.LeftButton)
                app.processEvents()
                assert styles.get_current_theme(force_reload=True) == expected
                assert json.loads(config.read_text(encoding="utf-8")) == dict(original, app_theme=expected)
                assert op._is_light == (expected == "light") and app.styleSheet() == styles.get_qss()
                assert window.admin is None and not window.admin_authenticated
                assert window.tabs.currentWidget() is op and op.scan_input.hasFocus()
                assert op.scan_input.text() == "123456" and op.lbl_status.text() == "Сбой печати"
                assert toast.isVisible() and toast._notices[0].property("state") == "ok"

            # An unreadable shared config must not be replaced by an appearance-only config.
            corrupt = b'{"current_point":'
            config.write_bytes(corrupt)
            window.btn_theme.click()
            app.processEvents()
            assert config.read_bytes() == corrupt and op._is_light
            assert "только на этот сеанс" in toast._notices[0].accessibleDescription() and toast._notices[0].property("state") == "warn"
            assert not attempts
            print("OK appearance regressions", flush=True)
        finally:
            window.close()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()
            db.close_all_connections()


class OperatorNotificationsThemeTest(unittest.TestCase):
    def test_footer_and_theme_without_admin(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-appearance-") as folder:
            profile = Path(folder).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                       QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1",
                       PYTHONIOENCODING="utf-8")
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

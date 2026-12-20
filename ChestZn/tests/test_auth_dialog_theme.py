"""Exercise authentication dialog entry points under the active application theme."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _exercise():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    sys.path.insert(0, str(ROOT))
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPalette
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLabel, QLineEdit, QWidget
    import styles
    from admin_window import AdminWindow
    from login_window import LoginWindow
    from main import MainWindow
    from recovery_window import RecoveryWindow

    app = QApplication([])
    app.setStyle("Fusion")
    host = QWidget()
    host.store = SimpleNamespace(get_security_question=lambda _: "<b>Test?</b>", has_local_users=lambda: True)
    host.admin_authenticated = False
    host._set_blur = Mock()
    host._return_to_operator = Mock()

    for theme, canvas, field, text, error in (
        ("dark", "#0b1120", "#0e1727", "#eef4ff", "#ff97a3"),
        ("light", "#f1f4f9", "#ffffff", "#13213b", "#b1283b"),
    ):
        app.setStyleSheet(styles.get_qss(theme))
        seen = set()

        def inspect(dialog):
            assert type(dialog).__name__ not in seen
            dialog.show()
            app.processEvents()
            assert dialog.grab().toImage().pixelColor(3, 3).name() == canvas
            fields = dialog.findChildren(QLineEdit) + dialog.findChildren(QComboBox)
            for w in fields:
                if w.isVisible():
                    image = w.grab().toImage()
                    assert image.pixelColor(image.width() // 2, 4).name() == field, (theme, w.objectName())
                    role = QPalette.Text if isinstance(w, QLineEdit) else QPalette.ButtonText
                    assert w.palette().color(role).name() == text, w.objectName()
                    assert dialog.rect().contains(w.geometry())
            assert dialog.error_label.palette().color(QPalette.WindowText).name() == error
            if isinstance(dialog, LoginWindow):
                assert dialog.password_input.echoMode() == QLineEdit.Password
                dialog.btn_recovery.click()
            if isinstance(dialog, RecoveryWindow):
                assert any(w.text() == "<b>Test?</b>" and w.textFormat() == Qt.PlainText
                           for w in dialog.findChildren(QLabel))
            seen.add(type(dialog).__name__)
            dialog.reject()
            return QDialog.Rejected

        with patch.object(QDialog, "exec", inspect):
            MainWindow._on_tab_changed(host, 1)
            AdminWindow._on_change_security(host)
            AdminWindow._on_change_password(host)
        assert seen == {"LoginWindow", "RecoveryWindow", "SecurityQuestionWindow", "ChangePasswordWindow"}

    artificial = "fixture-password"
    first_store = SimpleNamespace(
        has_local_users=lambda: False, create_initial_admin=Mock(return_value={"ok": True}),
        check_login=Mock(return_value={"role": "Администратор", "fio": "Test"}),
        log=Mock(),
    )
    first = LoginWindow(first_store, host)
    first.password_input.setText(artificial)
    first.confirm_input.setText("incorrect")
    first.try_login()
    first_store.create_initial_admin.assert_not_called()
    first.confirm_input.setText(artificial)
    first.try_login()
    first_store.create_initial_admin.assert_called_once_with(artificial)
    assert first.result() == QDialog.Accepted


class AuthDialogTheme(unittest.TestCase):
    def test_real_dialogs_follow_app_in_light_and_dark(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-auth-theme-") as folder:
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise"], cwd=ROOT,
                env=dict(os.environ, QT_QPA_PLATFORM="offscreen", APPDATA=folder, LOCALAPPDATA=folder,
                         PYTHONIOENCODING="utf-8"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and sys.argv[1:] == ["--exercise"]:
    _exercise()

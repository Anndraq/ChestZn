"""
Окно входа администратора ChestZn.
Оператор работает без пароля — окно нужно только для доступа в админку.

Логин: admin (подставляется автоматически).
Пароль: проверяется через store.check_login.
"""
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QLabel, QLineEdit, QPushButton, QHBoxLayout
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QShortcut, QKeySequence

from styles import set_state


ADMIN_LOGIN = "admin"     # логин подставляется автоматически


class LoginWindow(QDialog):
    """
    Модальное окно входа администратора.
    accept() — если пароль верный.
    reject() — если отменили (Escape, «Отмена», крестик).
    """

    def __init__(self, store, parent=None):
        super().__init__(parent)
        self.store = store
        self.user = None          # сюда сохранится админ после успешного входа

        self._setup_error = False
        try:
            self._first_admin = not self.store.has_local_users()
        except Exception:
            self._first_admin = False
            self._setup_error = True
        self.setWindowTitle("Dotmark · Первый администратор" if self._first_admin else "Dotmark · Вход администратора")
        self.setModal(True)
        self.setFixedSize(400, 322) if self._first_admin else self.setFixedSize(380, 260)
        self.setObjectName("loginWindow")

        root = QVBoxLayout(self)
        root.setContentsMargins(36, 28, 36, 28)
        root.setSpacing(14)

        # ---------- Заголовок ----------
        title = QLabel("ПЕРВЫЙ АДМИНИСТРАТОР" if self._first_admin else "ВХОД ДЛЯ АДМИНИСТРАТОРА")
        title.setAlignment(Qt.AlignCenter)
        title.setObjectName("sectionTitle")
        root.addWidget(title)

        subtitle = QLabel("Задайте пароль для учётной записи admin (не менее 10 символов)."
                          if self._first_admin else "Введите пароль администратора")
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setWordWrap(True)
        subtitle.setObjectName("subtitle")
        root.addWidget(subtitle)

        root.addSpacing(6)

        # ---------- Поле пароля ----------
        self.password_input = QLineEdit()
        self.password_input.setPlaceholderText("Пароль")
        self.password_input.setEchoMode(QLineEdit.Password)
        self.password_input.setMinimumHeight(38)
        self.password_input.setObjectName("loginInput")
        root.addWidget(self.password_input)
        if self._first_admin:
            self.confirm_input = QLineEdit()
            self.confirm_input.setPlaceholderText("Повторите пароль")
            self.confirm_input.setEchoMode(QLineEdit.Password)
            self.confirm_input.setMinimumHeight(38)
            self.confirm_input.returnPressed.connect(self.try_login)
            root.addWidget(self.confirm_input)

        # ---------- Ошибка ----------
        self.error_label = QLabel("")
        self.error_label.setAlignment(Qt.AlignCenter)
        self.error_label.setObjectName("integrationStatus")
        self.error_label.setProperty("state", "error")
        self.error_label.setMinimumHeight(18)
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.PlainText)
        if self._setup_error:
            self.error_label.setText("Не удалось проверить наличие учётных записей.")
        root.addWidget(self.error_label)

        # ---------- Кнопки ----------
        buttons = QHBoxLayout()
        buttons.setSpacing(10)

        self.btn_cancel = QPushButton("Отмена")
        self.btn_cancel.setObjectName("cancelButton")
        self.btn_cancel.setMinimumHeight(38)
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_login = QPushButton("Создать и войти" if self._first_admin else "Войти")
        self.btn_login.setEnabled(not self._setup_error)
        self.btn_login.setObjectName("loginButton")
        self.btn_login.setProperty("primary", True)
        self.btn_login.setMinimumHeight(38)
        self.btn_login.setDefault(True)
        self.btn_login.setAutoDefault(True)
        self.btn_login.clicked.connect(self.try_login)

        buttons.addWidget(self.btn_cancel, stretch=1)
        buttons.addWidget(self.btn_login, stretch=2)

        root.addLayout(buttons)

        # ---------- Ссылка «Забыли пароль?» ----------
        self.btn_recovery = QPushButton("Забыли пароль?")
        self.btn_recovery.setObjectName("recoveryLink")
        self.btn_recovery.setFlat(True)
        self.btn_recovery.setCursor(Qt.PointingHandCursor)
        self.btn_recovery.clicked.connect(self.open_recovery)
        root.addWidget(self.btn_recovery)
        self.btn_recovery.setVisible(not self._first_admin and not self._setup_error)

        root.addStretch(1)

        # ---------- Горячие клавиши ----------
        self.password_input.returnPressed.connect(self.confirm_input.setFocus if self._first_admin else self.try_login)
        QShortcut(QKeySequence("Escape"), self, self.reject)

        # ---------- Фокус на поле пароля ----------
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self.password_input.setFocus)

    # ------------------------------------------------------------------
    def try_login(self):
        set_state(self.error_label, "error")
        password = self.password_input.text()

        if not password:
            self.error_label.setText("Введите пароль")
            self.password_input.setFocus()
            return

        if self._setup_error:
            return
        if self._first_admin:
            if len(password) < 10 or not password.strip():
                self.error_label.setText("Введите пароль из 10 или более символов.")
                return
            if password != self.confirm_input.text():
                self.error_label.setText("Пароли не совпадают.")
                self.confirm_input.setFocus()
                return
            result = self.store.create_initial_admin(password)
            if not result.get("ok"):
                self.error_label.setText(result.get("info") or "Не удалось создать администратора.")
                return
            self.confirm_input.clear()
            self._first_admin = False
        user = self.store.check_login(ADMIN_LOGIN, password)

        if user is None:
            self.error_label.setText("Неверный пароль")
            self.password_input.clear()
            self.password_input.setFocus()
            self.store.log("Неудачный вход в админку",
                           operator=ADMIN_LOGIN, result="отказ")
            return

        # Проверяем, что это действительно админ
        if user.get("role") != "Администратор":
            self.error_label.setText("Нет прав администратора")
            self.password_input.clear()
            self.password_input.setFocus()
            return

        # Успех
        self.user = user
        self.store.current_user = user
        self.store.log("Вход в админку",
                       operator=user.get("fio"), result="успех")
        self.accept()

    def open_recovery(self):
        """Открыть окно восстановления пароля."""
        from recovery_window import RecoveryWindow

        rec = RecoveryWindow(self.store, ADMIN_LOGIN, self)
        result = rec.exec()

        if result == RecoveryWindow.Accepted and rec.new_password_set:
            # Пароль изменён — показываем подсказку
            set_state(self.error_label, "ok")
            self.error_label.setText("Пароль изменён. Войдите с новым паролем.")
            self.password_input.clear()
            self.password_input.setFocus()
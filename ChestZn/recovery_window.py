"""
Окно восстановления доступа администратора.
Показывает секретный вопрос, проверяет ответ,
позволяет задать новый пароль.
"""
from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel,
    QLineEdit, QPushButton
)
from PySide6.QtCore import Qt
from PySide6.QtGui import QShortcut, QKeySequence

from auth import MIN_ADMIN_PASSWORD_LENGTH, NEW_ADMIN_PASSWORD_HINT, validate_new_admin_password


class RecoveryWindow(QDialog):
    """
    Окно восстановления пароля.
    accept() — если ответ верный и пароль изменён.
    reject() — если отменили.
    """

    def __init__(self, store, login: str = "admin", parent=None):
        super().__init__(parent)
        self.store = store
        self.login = login
        self.new_password_set = False

        self.setWindowTitle("ChestZn · Восстановление доступа")
        self.setModal(True)
        self.setFixedSize(460, 480)
        self.setObjectName("recoveryWindow")

        root = QVBoxLayout(self)
        root.setContentsMargins(36, 28, 36, 28)
        root.setSpacing(12)

        # ---------- Заголовок ----------
        title = QLabel("ВОССТАНОВЛЕНИЕ ДОСТУПА")
        title.setAlignment(Qt.AlignCenter)
        title.setObjectName("sectionTitle")
        root.addWidget(title)

        subtitle = QLabel("Ответьте на секретный вопрос\nи задайте новый пароль")
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setObjectName("subtitle")
        root.addWidget(subtitle)

        root.addSpacing(6)

        # ---------- Вопрос ----------
        question = store.get_security_question(login)
        if not question:
            question = "(вопрос не настроен)"

        label_q = QLabel(question)
        label_q.setAlignment(Qt.AlignCenter)
        label_q.setWordWrap(True)
        label_q.setObjectName("sectionTitle")
        label_q.setTextFormat(Qt.PlainText)
        root.addWidget(label_q)

        # ---------- Ответ ----------
        label_a = QLabel("Ответ:")
        root.addWidget(label_a)

        self.answer_input = QLineEdit()
        self.answer_input.setObjectName("recoveryInput")
        self.answer_input.setPlaceholderText("Ваш ответ (учитывается регистр)")
        self.answer_input.setMinimumHeight(38)
        root.addWidget(self.answer_input)

        # ---------- Новый пароль ----------
        label_p1 = QLabel("Новый пароль:")
        root.addWidget(label_p1)

        self.password_input = QLineEdit()
        self.password_input.setObjectName("recoveryInput")
        self.password_input.setEchoMode(QLineEdit.Password)
        self.password_input.setPlaceholderText(f"Минимум {MIN_ADMIN_PASSWORD_LENGTH} символов")
        self.password_input.setMinimumHeight(38)
        root.addWidget(self.password_input)

        # ---------- Повтор пароля ----------
        label_p2 = QLabel("Повторите пароль:")
        root.addWidget(label_p2)

        self.password_repeat_input = QLineEdit()
        self.password_repeat_input.setObjectName("recoveryInput")
        self.password_repeat_input.setEchoMode(QLineEdit.Password)
        self.password_repeat_input.setPlaceholderText("Повторите новый пароль")
        self.password_repeat_input.setMinimumHeight(38)
        root.addWidget(self.password_repeat_input)

        # ---------- Ошибка ----------
        self.error_label = QLabel("")
        self.error_label.setAlignment(Qt.AlignCenter)
        self.error_label.setObjectName("integrationStatus")
        self.error_label.setProperty("state", "error")
        self.error_label.setMinimumHeight(18)
        root.addWidget(self.error_label)

        # ---------- Кнопки ----------
        buttons = QHBoxLayout()
        buttons.setSpacing(10)

        self.btn_cancel = QPushButton("Отмена")
        self.btn_cancel.setObjectName("cancelButton")
        self.btn_cancel.setMinimumHeight(40)
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_reset = QPushButton("Сбросить пароль")
        self.btn_reset.setObjectName("resetButton")
        self.btn_reset.setProperty("primary", True)
        self.btn_reset.setMinimumHeight(40)
        self.btn_reset.setDefault(True)
        self.btn_reset.clicked.connect(self.try_reset)

        buttons.addWidget(self.btn_cancel, stretch=1)
        buttons.addWidget(self.btn_reset, stretch=2)
        root.addLayout(buttons)

        root.addStretch(1)

        # ---------- Горячие клавиши ----------
        self.answer_input.returnPressed.connect(self._focus_password)
        self.password_input.returnPressed.connect(self._focus_repeat)
        self.password_repeat_input.returnPressed.connect(self.try_reset)
        QShortcut(QKeySequence("Escape"), self, self.reject)

        # ---------- Фокус ----------
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0, self.answer_input.setFocus)

    # ------------------------------------------------------------------
    def _focus_password(self):
        self.password_input.setFocus()

    def _focus_repeat(self):
        self.password_repeat_input.setFocus()

    # ------------------------------------------------------------------
    def try_reset(self):
        answer = self.answer_input.text()
        new_password = self.password_input.text()
        repeat_password = self.password_repeat_input.text()

        # 1. Проверка ответа
        if not answer.strip():
            self.error_label.setText("Введите ответ на секретный вопрос")
            self.answer_input.setFocus()
            return

        if not validate_new_admin_password(new_password):
            self.error_label.setText(NEW_ADMIN_PASSWORD_HINT)
            self.password_input.setFocus()
            return

        if new_password != repeat_password:
            self.error_label.setText("Пароли не совпадают")
            self.password_repeat_input.clear()
            self.password_repeat_input.setFocus()
            return

        # 3. Сбрасываем пароль
        ok, message = self.store.recover_password(self.login, answer, new_password)
        if not ok:
            self.error_label.setText(message)
            self.answer_input.clear()
            self.answer_input.setFocus()
            self.store.log("Неудачная попытка восстановления", operator=self.login, result="отказ")
            return
        self.store.log("Восстановление пароля",
                       operator=self.login, result="успех")

        self.new_password_set = True
        print(f"[ChestZn] Пароль для {self.login!r} изменён через восстановление")
        self.accept()
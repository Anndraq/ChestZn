"""Настройки подключения Dotmark к SQL Server и проверка состояния."""

from datetime import datetime
import re
from threading import Thread
from time import monotonic
from typing import Dict, Any, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QDialog, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLabel, QLineEdit, QPushButton, QComboBox, QGroupBox, QSpinBox, QFrame
)

from mssql import MSSQLManager, load_mssql_config, save_mssql_config


def _plain_label(value=""):
    label = QLabel(value)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


def _status_label(label, state, text):
    label.setProperty("state", state)
    label.setText(text)
    label.style().unpolish(label)
    label.style().polish(label)


def _connection_hint(message):
    # Do not show raw ODBC errors: some drivers echo connection attributes.
    codes = set(re.findall(r"\[([A-Z0-9]{5})\]", str(message)))
    lower = str(message).casefold()
    if "IM002" in codes or "IM003" in codes or "pyodbc" in lower:
        return "Проверьте, что установлен выбранный драйвер Microsoft ODBC."
    if "28000" in codes or "login failed" in lower:
        return "Проверьте режим входа, учётные данные и доступ к базе."
    if "certificate" in lower or "сертификат" in lower:
        return "Проверьте сертификат SQL Server и совпадение имени сервера."
    if "tls" in lower or "протокол" in lower or "handshake" in lower:
        return "Проверьте поддержку TLS 1.2 сервером и драйвером, обновления Windows и сертификат SQL Server."
    if any(code.startswith("08") or code in {"HYT00", "HYT01"} for code in codes):
        return "Проверьте адрес и экземпляр SQL Server, сеть и брандмауэр."
    return "Проверьте адрес, доступ к базе и выбранный драйвер ODBC."


def _probe_sql(config, callback):
    """Run the existing read-only probe without blocking the Qt GUI."""
    def run():
        started = monotonic()
        manager = None
        try:
            manager = MSSQLManager(config)
            ok, message = manager.test_connection()
            result = (ok, message if ok else _connection_hint(message))
        except Exception as exc:
            result = (False, _connection_hint(exc))
        finally:
            conn = getattr(manager, "_conn", None)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        try:
            callback(result[0], result[1], round((monotonic() - started) * 1000))
        except RuntimeError:
            # The settings dialog may have been closed while the probe ran.
            pass

    Thread(target=run, daemon=True).start()


class SQLServerConfigDialog(QDialog):
    """
    Модальное окно настройки подключения к SQL Server.
    """
    settings_saved = Signal(dict)
    connection_tested = Signal(bool, str, int)

    def __init__(self, current_config: Optional[Dict[str, Any]] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройка интеграции с Microsoft SQL Server")
        self.setMinimumWidth(560)
        self.config_store = None
        self.config = current_config or load_mssql_config()

        self._init_ui()
        self._load_config_to_ui()
        self.connection_tested.connect(self._show_connection_test)

    def _init_ui(self):
        main_layout = QVBoxLayout(self)

        self.tab_conn = QWidget()
        self._setup_connection_tab()
        main_layout.addWidget(self.tab_conn)
        btn_layout = QHBoxLayout()

        btn_layout.addStretch()

        self.btn_save = QPushButton("Сохранить настройки")
        self.btn_save.setProperty("primary", True)
        self.btn_save.clicked.connect(self._on_save_clicked)
        btn_layout.addWidget(self.btn_save)

        self.btn_cancel = QPushButton("Отмена")
        self.btn_cancel.clicked.connect(self.reject)
        btn_layout.addWidget(self.btn_cancel)

        main_layout.addLayout(btn_layout)

    def _setup_connection_tab(self):
        layout = QVBoxLayout(self.tab_conn)

        form_box = QGroupBox("Параметры сервера MS SQL")
        form_layout = QFormLayout(form_box)

        self.txt_server = QLineEdit()
        self.txt_server.setPlaceholderText("например: 192.168.1.100 или SRV-SQL\\SQLEXPRESS")
        form_layout.addRow("Сервер (Host / Instance):", self.txt_server)

        self.txt_database = QLineEdit()
        self.txt_database.setPlaceholderText("например: ChestnyZnakDB")
        form_layout.addRow("База данных:", self.txt_database)

        self.cmb_driver = QComboBox()
        self._installed_drivers = MSSQLManager.get_available_drivers()
        self.cmb_driver.addItems(self._installed_drivers)
        self.cmb_driver.setPlaceholderText("Выберите установленный драйвер")
        self.cmb_driver.setCurrentIndex(-1)
        self.cmb_driver.setEnabled(bool(self._installed_drivers))
        form_layout.addRow("Драйвер ODBC:", self.cmb_driver)
        self.lbl_driver_hint = _plain_label()
        self.lbl_driver_hint.setObjectName("integrationStatus")
        form_layout.addRow(self.lbl_driver_hint)
        self.cmb_driver.currentIndexChanged.connect(self._update_driver_state)

        self.cmb_auth = QComboBox()
        self.cmb_auth.addItem("Windows Authentication (Trusted_Connection)", "windows")
        self.cmb_auth.addItem("SQL Server Authentication (Логин и пароль)", "sql")
        self.cmb_auth.currentIndexChanged.connect(self._on_auth_type_changed)
        form_layout.addRow("Тип аутентификации:", self.cmb_auth)

        self.txt_user = QLineEdit()
        self.txt_user.setPlaceholderText("sa или имя пользователя SQL")
        form_layout.addRow("Логин SQL:", self.txt_user)

        self.txt_password = QLineEdit()
        self.txt_password.setEchoMode(QLineEdit.Password)
        self.txt_password.setPlaceholderText("Пароль (шифруется через Windows DPAPI)")
        form_layout.addRow("Пароль SQL:", self.txt_password)

        self.cmb_encrypt = QComboBox()
        self.cmb_encrypt.addItem("Шифрование с проверкой сертификата (рекомендуется)", "strict")
        self.cmb_encrypt.addItem("Совместимость: шифрование без проверки сертификата", "optional")
        self.cmb_encrypt.addItem("Совместимость: без требования шифрования", "no")
        form_layout.addRow("Режим шифрования TLS:", self.cmb_encrypt)

        self.spn_timeout = QSpinBox()
        self.spn_timeout.setRange(2, 60)
        self.spn_timeout.setValue(10)
        self.spn_timeout.setSuffix(" сек.")
        form_layout.addRow("Таймаут подключения:", self.spn_timeout)

        layout.addWidget(form_box)

        self.btn_test_conn = QPushButton("Проверить подключение")
        self.btn_test_conn.clicked.connect(self._on_test_connection)
        layout.addWidget(self.btn_test_conn, alignment=Qt.AlignLeft)
        self.lbl_test_result = _plain_label("Статус подключения: не проверялось")
        self.lbl_test_result.setObjectName("integrationStatus")
        _status_label(self.lbl_test_result, "neutral", self.lbl_test_result.text())
        layout.addWidget(self.lbl_test_result)
        layout.addStretch()

    def _on_auth_type_changed(self):
        is_sql = (self.cmb_auth.currentData() == "sql")
        self.txt_user.setEnabled(is_sql)
        self.txt_password.setEnabled(is_sql)

    def _collect_config_from_ui(self) -> Dict[str, Any]:
        cfg = dict(self.config)
        cfg.pop("mock_mode", None)
        cfg["server"] = self.txt_server.text().strip()
        cfg["database"] = self.txt_database.text().strip() or "ChestnyZnakDB"
        cfg["driver"] = self.cmb_driver.currentText()
        cfg["auth_type"] = self.cmb_auth.currentData()
        cfg["user"] = self.txt_user.text().strip()
        if cfg["auth_type"] == "windows":
            cfg["password_encrypted"] = ""
        elif self.txt_password.text():
            cfg["password_encrypted"] = MSSQLManager._encrypt_password(self.txt_password.text())
        elif str(cfg.get("password_encrypted") or "") and not cfg["password_encrypted"].startswith("dpapi:"):
            raise ValueError("Введите пароль SQL Server заново: ранее сохранённый пароль не защищён Windows.")
        cfg["encryption"] = self.cmb_encrypt.currentData()
        cfg["allow_legacy_encryption"] = cfg["encryption"] in ("no", "optional")
        cfg["timeout"] = self.spn_timeout.value()

        return cfg

    def _load_config_to_ui(self):
        cfg = self.config
        srv_str = str(cfg.get("server") or "").strip()
        if srv_str.upper() in ("MOCK", "DEMO"):
            srv_str = ""
        self.txt_server.setText(srv_str)
        self.txt_database.setText(cfg.get("database", "ChestnyZnakDB"))

        saved_driver = str(cfg.get("driver") or "").strip()
        idx = next((i for i, driver in enumerate(self._installed_drivers)
                    if driver.casefold() == saved_driver.casefold()), -1)
        self.cmb_driver.setCurrentIndex(idx)
        self._update_driver_state()

        auth_val = cfg.get("auth_type", "windows")
        idx_auth = self.cmb_auth.findData(auth_val)
        if idx_auth >= 0:
            self.cmb_auth.setCurrentIndex(idx_auth)

        self.txt_user.setText(cfg.get("user", ""))
        self.spn_timeout.setValue(int(cfg.get("timeout", 10)))

        enc_val = cfg.get("encryption", "strict")
        idx_enc = self.cmb_encrypt.findData(enc_val)
        if idx_enc >= 0:
            self.cmb_encrypt.setCurrentIndex(idx_enc)

        self._on_auth_type_changed()

    def _update_driver_state(self):
        selected = self.cmb_driver.currentText()
        saved = str(self.config.get("driver") or "").strip()
        driver_error = MSSQLManager.driver_configuration_error(selected or saved, self._installed_drivers)
        if not selected and saved:
            driver_error = f"Ранее выбран: {saved}. {driver_error}"
        self.lbl_driver_hint.setVisible(bool(driver_error))
        _status_label(self.lbl_driver_hint, "warning", driver_error)
        enabled = bool(selected and not driver_error)
        self.btn_save.setEnabled(enabled)
        self.btn_test_conn.setEnabled(enabled and not getattr(self, "_probe_pending", False))

    def _on_test_connection(self):
        if not self.btn_test_conn.isEnabled():
            return
        try:
            cfg = self._collect_config_from_ui()
        except (RuntimeError, ValueError) as exc:
            _status_label(self.lbl_test_result, "error", str(exc))
            return
        if not cfg.get("server"):
            _status_label(self.lbl_test_result, "warning", "Введите адрес сервера.")
            return
        self._probe_pending = True
        self.btn_test_conn.setEnabled(False)
        _status_label(self.lbl_test_result, "neutral", "Проверка подключения…")
        _probe_sql(cfg, self.connection_tested.emit)

    def _show_connection_test(self, ok, message, elapsed_ms):
        self._probe_pending = False
        self._update_driver_state()
        if ok:
            _status_label(self.lbl_test_result, "ok", f"Тестовый SQL-запрос выполнен · {elapsed_ms} мс · {message}")
        else:
            _status_label(self.lbl_test_result, "error", message)

    def _on_save_clicked(self):
        if not self.btn_save.isEnabled():
            return
        try:
            cfg = self._collect_config_from_ui()
            save_mssql_config(self.config_store, cfg)
        except (RuntimeError, ValueError, OSError) as exc:
            _status_label(self.lbl_test_result, "error", str(exc))
            return
        self.settings_saved.emit(cfg)
        self.accept()


class SQLServerAdminPage(QWidget):
    connection_checked = Signal(object, bool, str, int)

    def __init__(self, config_store=None, parent=None):
        super().__init__(parent)
        self.store = config_store
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)
        header = QHBoxLayout()
        title = _plain_label("SQL Server")
        title.setObjectName("integrationHeading")
        header.addWidget(title, stretch=1)
        settings = QPushButton("Параметры подключения")
        settings.clicked.connect(self._open_settings_dialog)
        header.addWidget(settings)
        layout.addLayout(header)
        subtitle = _plain_label("Параметры сервера и диагностика подключения с этого ПК.")
        subtitle.setObjectName("integrationHelp")
        layout.addWidget(subtitle)

        connection = QFrame()
        connection.setObjectName("card")
        form = QFormLayout(connection)
        form.setContentsMargins(16, 14, 16, 14)
        form.setHorizontalSpacing(20)
        form.setVerticalSpacing(8)
        fields = (
            ("Сервер", "lbl_cur_server"),
            ("База данных", "lbl_cur_db"),
            ("Драйвер ODBC", "lbl_cur_driver"),
            ("Вход", "lbl_cur_auth"),
            ("Шифрование", "lbl_cur_tls"),
        )
        for caption, attr in fields:
            value = _plain_label()
            value.setTextInteractionFlags(Qt.TextSelectableByMouse)
            setattr(self, attr, value)
            form.addRow(caption, value)
        layout.addWidget(connection)
        diagnostics = QFrame()
        diagnostics.setObjectName("card")
        status = QVBoxLayout(diagnostics)
        status.setContentsMargins(16, 14, 16, 14)
        status.setSpacing(8)
        self.lbl_conn_status = _plain_label()
        self.lbl_conn_status.setObjectName("integrationStatus")
        status.addWidget(self.lbl_conn_status)
        self.lbl_last_check = _plain_label()
        self.lbl_last_check.setObjectName("integrationHelp")
        status.addWidget(self.lbl_last_check)
        caption = _plain_label("Тест выполняет пробный SQL-запрос. Он не проверяет права на запись, структуру таблиц и обмен с рабочими ПК.")
        caption.setObjectName("integrationHelp")
        status.addWidget(caption)
        self.btn_check = QPushButton("Проверить подключение")
        self.btn_check.setProperty("primary", True)
        self.btn_check.clicked.connect(self._refresh_labels_from_cfg)
        status.addWidget(self.btn_check, alignment=Qt.AlignLeft)
        layout.addWidget(diagnostics)
        layout.addStretch()
        self.connection_checked.connect(self._show_status)
        self._refresh_labels_from_cfg()

    def _refresh_labels_from_cfg(self):
        cfg = load_mssql_config(self.store)
        server = str(cfg.get("server") or "").strip()
        if server.upper() in ("MOCK", "DEMO"):
            server = ""
        self.lbl_cur_server.setText(server or "Не указан")
        self.lbl_cur_db.setText(str(cfg.get("database") or "ChestnyZnakDB"))
        driver = str(cfg.get("driver") or "").strip()
        driver_error = MSSQLManager.driver_configuration_error(driver)
        self.lbl_cur_driver.setText((driver + " · недоступен" if driver_error else driver) if driver else "Не выбран")
        self.lbl_cur_auth.setText("Учётная запись SQL Server" if cfg.get("auth_type") == "sql" else "Учётная запись Windows")
        self.lbl_cur_tls.setText({
            "no": "Шифрование не требуется",
            "optional": "Шифрование без проверки сертификата",
            "strict": "Шифрование с проверкой сертификата",
        }.get(cfg.get("encryption", "strict"), "Неизвестный режим"))
        self._connection_check = token = object()
        self.lbl_last_check.setText("Результата проверки пока нет")
        if not server:
            self.btn_check.setEnabled(False)
            message = "Не настроено. Укажите сервер в параметрах подключения."
            if driver_error:
                message += " " + driver_error
            _status_label(self.lbl_conn_status, "warning", message)
            return
        if driver_error:
            self.btn_check.setEnabled(False)
            _status_label(self.lbl_conn_status, "warning", driver_error)
            return
        self.btn_check.setEnabled(False)
        _status_label(self.lbl_conn_status, "neutral", "Проверка подключения…")
        signal = self.connection_checked
        _probe_sql(cfg, lambda ok, message, elapsed: signal.emit(token, ok, message, elapsed))

    def _show_status(self, token, ok, message, elapsed_ms):
        if token is not self._connection_check:
            return
        self.btn_check.setEnabled(True)
        checked = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        self.lbl_last_check.setText(f"Последняя проверка: {checked} · {elapsed_ms} мс")
        if ok:
            _status_label(self.lbl_conn_status, "ok", f"Тестовый SQL-запрос выполнен · {message}")
        else:
            _status_label(self.lbl_conn_status, "error", "Нет подтверждённой связи. " + message)

    def _open_settings_dialog(self):
        dialog = SQLServerConfigDialog(load_mssql_config(self.store), self)
        dialog.config_store = self.store
        dialog.settings_saved.connect(self._on_settings_saved)
        dialog.exec()

    def _on_settings_saved(self, config):
        self._refresh_labels_from_cfg()

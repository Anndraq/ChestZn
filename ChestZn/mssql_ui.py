"""Настройки подключения Dotmark к SQL Server и проверка состояния."""

from typing import Dict, Any, Optional
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QDialog, QVBoxLayout, QHBoxLayout, QFormLayout,
    QLabel, QLineEdit, QPushButton, QComboBox, QGroupBox, QMessageBox, QSpinBox
)

from mssql import MSSQLManager, load_mssql_config, save_mssql_config


class SQLServerConfigDialog(QDialog):
    """
    Модальное окно настройки подключения к SQL Server.
    """
    settings_saved = Signal(dict)

    def __init__(self, current_config: Optional[Dict[str, Any]] = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройка интеграции с Microsoft SQL Server")
        self.setMinimumWidth(560)
        self.config = current_config or load_mssql_config()

        self._init_ui()
        self._load_config_to_ui()

    def _init_ui(self):
        main_layout = QVBoxLayout(self)

        self.tab_conn = QWidget()
        self._setup_connection_tab()
        main_layout.addWidget(self.tab_conn)
        btn_layout = QHBoxLayout()

        btn_layout.addStretch()

        self.btn_save = QPushButton("💾 Сохранить настройки")
        self.btn_save.setStyleSheet("background-color: #2e7d32; color: white; font-weight: bold; padding: 6px 16px;")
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
        drivers = MSSQLManager.get_available_drivers()
        self.cmb_driver.addItems(drivers if drivers else MSSQLManager.DEFAULT_DRIVERS)
        form_layout.addRow("Драйвер ODBC:", self.cmb_driver)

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
        self.cmb_encrypt.addItem("Отключено (Encrypt=no, TrustServerCertificate=yes) — рекомендуется в LAN", "no")
        self.cmb_encrypt.addItem("Опционально (Encrypt=yes, TrustServerCertificate=yes)", "optional")
        self.cmb_encrypt.addItem("Строгое шифрование (Encrypt=yes, TrustServerCertificate=no)", "strict")
        form_layout.addRow("Режим шифрования TLS:", self.cmb_encrypt)

        self.spn_timeout = QSpinBox()
        self.spn_timeout.setRange(2, 60)
        self.spn_timeout.setValue(10)
        self.spn_timeout.setSuffix(" сек.")
        form_layout.addRow("Таймаут подключения:", self.spn_timeout)

        layout.addWidget(form_box)

        test_box = QHBoxLayout()
        self.btn_test_conn = QPushButton("⚡ Проверить подключение")
        self.btn_test_conn.clicked.connect(self._on_test_connection)
        test_box.addWidget(self.btn_test_conn)

        self.lbl_test_result = QLabel("Статус подключения: не проверялся")
        self.lbl_test_result.setStyleSheet("color: #888;")
        test_box.addWidget(self.lbl_test_result)
        test_box.addStretch()

        layout.addLayout(test_box)
        layout.addStretch()

    def _on_auth_type_changed(self):
        is_sql = (self.cmb_auth.currentData() == "sql")
        self.txt_user.setEnabled(is_sql)
        self.txt_password.setEnabled(is_sql)

    def _collect_config_from_ui(self) -> Dict[str, Any]:
        cfg = dict(self.config)
        cfg["mock_mode"] = False
        cfg["server"] = self.txt_server.text().strip()
        cfg["database"] = self.txt_database.text().strip() or "ChestnyZnakDB"
        cfg["driver"] = self.cmb_driver.currentText()
        cfg["auth_type"] = self.cmb_auth.currentData()
        cfg["user"] = self.txt_user.text().strip()
        if self.txt_password.text():
            cfg["password_encrypted"] = MSSQLManager._encrypt_password(self.txt_password.text())
        cfg["encryption"] = self.cmb_encrypt.currentData()
        cfg["timeout"] = self.spn_timeout.value()

        return cfg

    def _load_config_to_ui(self):
        cfg = self.config
        srv_str = str(cfg.get("server") or "").strip()
        if srv_str.upper() in ("MOCK", "DEMO"):
            srv_str = ""
        self.txt_server.setText(srv_str)
        self.txt_database.setText(cfg.get("database", "ChestnyZnakDB"))

        idx = self.cmb_driver.findText(cfg.get("driver", ""))
        if idx >= 0:
            self.cmb_driver.setCurrentIndex(idx)

        auth_val = cfg.get("auth_type", "windows")
        idx_auth = self.cmb_auth.findData(auth_val)
        if idx_auth >= 0:
            self.cmb_auth.setCurrentIndex(idx_auth)

        self.txt_user.setText(cfg.get("user", ""))
        self.spn_timeout.setValue(int(cfg.get("timeout", 10)))

        enc_val = cfg.get("encryption", "no")
        idx_enc = self.cmb_encrypt.findData(enc_val)
        if idx_enc >= 0:
            self.cmb_encrypt.setCurrentIndex(idx_enc)

        self._on_auth_type_changed()

    def _on_test_connection(self):
        cfg = self._collect_config_from_ui()
        mgr = MSSQLManager(cfg)
        self.lbl_test_result.setText("Подключение...")
        ok, msg = mgr.test_connection()
        if ok:
            self.lbl_test_result.setStyleSheet("color: #4caf50; font-weight: bold;")
            self.lbl_test_result.setText("✓ " + msg)
            QMessageBox.information(self, "Тест подключения", msg)
        else:
            self.lbl_test_result.setStyleSheet("color: #f44336; font-weight: bold;")
            self.lbl_test_result.setText("✗ " + msg)
            QMessageBox.critical(self, "Ошибка подключения", msg)

    def _on_save_clicked(self):
        cfg = self._collect_config_from_ui()
        self.settings_saved.emit(cfg)
        self.accept()


class SQLServerAdminPage(QWidget):
    connection_checked = Signal(object, bool, str)

    def __init__(self, config_store=None, parent=None):
        super().__init__(parent)
        self.store = config_store
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        header = QHBoxLayout()
        title = QLabel("SQL Server")
        title.setStyleSheet("font-size:18px; font-weight:600;")
        header.addWidget(title)
        header.addStretch()
        settings = QPushButton("Параметры подключения")
        settings.clicked.connect(self._open_settings_dialog)
        header.addWidget(settings)
        layout.addLayout(header)

        form = QFormLayout()
        self.lbl_cur_server = QLabel()
        self.lbl_cur_db = QLabel()
        self.lbl_conn_status = QLabel()
        self.lbl_conn_status.setWordWrap(True)
        form.addRow("Сервер", self.lbl_cur_server)
        form.addRow("База данных", self.lbl_cur_db)
        form.addRow("Статус", self.lbl_conn_status)
        layout.addLayout(form)
        self.btn_check = QPushButton("Проверить подключение")
        self.btn_check.clicked.connect(self._refresh_labels_from_cfg)
        layout.addWidget(self.btn_check, alignment=Qt.AlignLeft)
        layout.addStretch()
        self.connection_checked.connect(self._show_status)
        self._refresh_labels_from_cfg()

    def _refresh_labels_from_cfg(self):
        from threading import Thread

        cfg = load_mssql_config(self.store)
        self.lbl_cur_server.setText(cfg.get("server") or "Не указан")
        self.lbl_cur_db.setText(cfg.get("database") or "ChestnyZnakDB")
        self._connection_check = object()
        token = self._connection_check
        if not cfg.get("server"):
            self._show_status(token, False, "Укажите адрес сервера")
            return
        self.btn_check.setEnabled(False)
        self.lbl_conn_status.setStyleSheet("color:#8b97a6;")
        self.lbl_conn_status.setText("Проверка подключения…")

        def check():
            try:
                ok, message = MSSQLManager(cfg).test_connection()
            except Exception as exc:
                ok, message = False, str(exc)
            self.connection_checked.emit(token, ok, message)

        Thread(target=check, daemon=True).start()

    def _show_status(self, token, ok, message):
        if token is not self._connection_check:
            return
        self.btn_check.setEnabled(True)
        color = "#22c55e" if ok else "#ef4444"
        self.lbl_conn_status.setStyleSheet(f"color:{color}; font-weight:bold;")
        self.lbl_conn_status.setText("Подключено" if ok else message)

    def _open_settings_dialog(self):
        dialog = SQLServerConfigDialog(load_mssql_config(self.store), self)
        dialog.settings_saved.connect(self._on_settings_saved)
        dialog.exec()

    def _on_settings_saved(self, config):
        save_mssql_config(self.store, config)
        self._refresh_labels_from_cfg()

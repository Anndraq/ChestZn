"""Админ-панель: боковое меню + QStackedWidget с разделами."""
import re
from pathlib import Path
from typing import Optional
from threading import Thread

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QFrame, QLabel,
    QPushButton, QStackedWidget, QTableWidget, QTableWidgetItem,
    QHeaderView, QGridLayout, QSizePolicy, QAbstractItemView,
    QLineEdit, QComboBox, QMessageBox, QCheckBox, QSpinBox,
    QDoubleSpinBox, QInputDialog, QTabWidget, QMenu, QScrollArea,
    QTreeWidget, QTreeWidgetItem, QPlainTextEdit, QDialog, QListView
)

from edit_point_window import EditPointDialog
from device_dialogs import (
    EditComputerDialog, EditPrinterDialog, EditScannerDialog
)


from PySide6.QtCore import Qt, Signal, QSortFilterProxyModel, QEvent, QPoint
from PySide6.QtGui import QColor, QBrush

from store import Store
from barcode import render_datamatrix
from toast import Toast
from change_password_window import ChangePasswordWindow
from security_question_window import SecurityQuestionWindow
from printer import (list_printers, detect_language, load_config,
                     save_config, print_code, default_printer,
                     get_printer_for_point, set_printer_for_point)
from logger import log_file_path, log_dir_path, get_logger
log = get_logger("admin")
from backup import (
    purge_old_db_records, create_backup, list_backups,
    BACKUP_DIR, MAX_BACKUPS, AUTO_BACKUP_INTERVAL_DAYS,
    BACKUP_RETENTION_DAYS, cleanup_old_backups)
from export import export_pool, export_queue
import sync as sync_mod
from mssql_ui import SQLServerAdminPage


def table(headers: list) -> QTableWidget:
    t = QTableWidget(0, len(headers))
    t.setHorizontalHeaderLabels(headers)
    t.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
    t.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    t.verticalHeader().setVisible(False)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setShowGrid(False)
    t.setAlternatingRowColors(True)
    t.verticalHeader().setDefaultSectionSize(34)
    return t


def _is_light_theme() -> bool:
    """Быстрая проверка светлой темы из кэша styles.py (0 мс, без обращений к диску в cell())."""
    try:
        from styles import is_light_theme
        return is_light_theme()
    except Exception:
        return False


def cell(text, color: Optional[str] = None, mono: bool = False) -> QTableWidgetItem:
    it = QTableWidgetItem(str(text) if text is not None else "—")
    if color:
        c_low = str(color).lower()
        if _is_light_theme():
            light_map = {
                "#e6edf3": "#0f172a",
                "#f8fafc": "#0f172a",
                "#c9d1d9": "#1e293b",
                "#f1f5f9": "#0f172a",
                "#38bdf8": "#1d57ae",
                "#93c5fd": "#2e5988",
                "#4ade80": "#246e53",
                "#34d399": "#006b56",
                "#22c55e": "#006b56",
                "#f87171": "#dc2626",
                "#f59e0b": "#d97706",
            }
            color = light_map.get(c_low, color)
        it.setForeground(QBrush(QColor(color)))
    if mono:
        f = it.font(); f.setFamily("Consolas"); it.setFont(f)
    return it


class _ProductCombo(QComboBox):
    """Search only inside the popup. Typing never changes the selected product."""
    search_role = Qt.UserRole + 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self._popup = QFrame(self, Qt.Popup)
        self._popup.setFrameShape(QFrame.StyledPanel)
        layout = QVBoxLayout(self._popup)
        layout.setContentsMargins(5, 5, 5, 5)
        layout.setSpacing(3)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Поиск по названию, артикулу, GTIN или штрихкоду")
        self.search.setAccessibleName("Поиск товара")
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        self.results = QListView()
        self.results.setAccessibleName("Найденные товары")
        self.results.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.results.setTextElideMode(Qt.ElideRight)
        self._filter = QSortFilterProxyModel(self)
        self._filter.setSourceModel(self.model())
        self._filter.setFilterRole(self.search_role)
        self._filter.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.results.setModel(self._filter)
        layout.addWidget(self.results, 1)
        self._empty = QLabel("Товары не найдены")
        self._empty.setAlignment(Qt.AlignCenter)
        layout.addWidget(self._empty)
        self._empty.hide()
        self.search.textChanged.connect(self._filter_items)
        self.results.clicked.connect(self._choose)
        self.search.installEventFilter(self)
        self.results.installEventFilter(self)

    def _filter_items(self, text):
        self._filter.setFilterFixedString(text.strip())
        current = self._filter.mapFromSource(self.model().index(self.currentIndex(), 0))
        if not current.isValid():
            current = self._filter.index(0, 0)
        self.results.setCurrentIndex(current)
        self.results.setVisible(self._filter.rowCount() > 0)
        self._empty.setVisible(self._filter.rowCount() == 0)

    def showPopup(self):
        self.search.clear()
        self._filter_items("")
        screen = self.screen().availableGeometry()
        top = self.mapToGlobal(QPoint(0, 0))
        below = top.y() + self.height()
        width = min(self.width(), screen.width())
        row_h = max(self.results.sizeHintForRow(0), self.fontMetrics().height() + 8)
        wanted = self.search.sizeHint().height() + min(max(self.count(), 1), 9) * row_h + 20
        room_below = screen.bottom() + 1 - below
        room_above = top.y() - screen.top()
        upwards = room_below < wanted and room_above > room_below
        height = max(1, min(wanted, room_above if upwards else room_below))
        x = max(screen.left(), min(top.x(), screen.right() + 1 - width))
        self._popup.setGeometry(x, top.y() - height if upwards else below, width, height)
        self._popup.show()
        self.search.setFocus(Qt.PopupFocusReason)
        self.results.scrollTo(self.results.currentIndex())

    def hidePopup(self):
        self._popup.hide()
        super().hidePopup()

    def _choose(self, index):
        source = self._filter.mapToSource(index)
        if source.isValid():
            self.setCurrentIndex(source.row())
            self.hidePopup()
            self.activated.emit(source.row())

    def eventFilter(self, watched, event):
        if event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self.hidePopup()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                self._choose(self.results.currentIndex())
                return True
            if watched is self.search and key in (Qt.Key_Up, Qt.Key_Down):
                row = self.results.currentIndex().row() + (1 if key == Qt.Key_Down else -1)
                index = self._filter.index(max(0, min(row, self._filter.rowCount() - 1)), 0)
                self.results.setCurrentIndex(index)
                self.results.scrollTo(index)
                return True
        return super().eventFilter(watched, event)


class AdminWindow(QWidget):
    template_catalog_ready = Signal(int, str, object, str)
    template_binding_ready = Signal(str, object, str)
    dashboard_metrics_ready = Signal(object)
    journal_export_ready = Signal(int, str)

    def __init__(self, store: Store, parent=None):
        super().__init__(parent)
        self.store = store
        self.toast = Toast(self)

        from PySide6.QtCore import QTimer
        self._tpl_catalog_request = 0
        self._tpl_product_batch = ""
        self._tpl_catalog_error = ""
        self._tpl_binding = None
        self._tpl_drafts = {}
        self.template_binding_ready.connect(self._on_tpl_binding_ready, Qt.QueuedConnection)
        self.template_catalog_ready.connect(self._on_tpl_catalog_ready)
        self._tpl_preview_timer = QTimer(self)
        self._tpl_preview_timer.setSingleShot(True)
        self._tpl_preview_timer.setInterval(30)
        self._tpl_preview_timer.timeout.connect(self._tpl_refresh_preview_now)
        self.dashboard_metrics_ready.connect(self._on_dashboard_metrics_ready, Qt.QueuedConnection)
        self.journal_export_ready.connect(self._on_journal_export_ready, Qt.QueuedConnection)
        self._dashboard_metrics_timer = QTimer(self)
        self._dashboard_metrics_timer.setInterval(3000)
        self._dashboard_metrics_timer.timeout.connect(self._refresh_dashboard_metrics)
        self._dashboard_metrics_timer.start()

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        root = QHBoxLayout(content)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        # ============ SIDEBAR ============
        sidebar = QFrame(); sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(228)
        sb = QVBoxLayout(sidebar)
        sb.setContentsMargins(12, 6, 12, 10)
        sb.setSpacing(2)

        def section(text):
            lbl = QLabel(text)
            lbl.setObjectName("navSection")
            sb.addWidget(lbl)

        def nav(text, page_id, glyph):
            btn = QPushButton(text)
            btn.setObjectName("navBtn")
            btn.setFixedHeight(36)
            icon = QLabel(glyph, btn)
            icon.setObjectName("navIcon")
            icon.setGeometry(10, 0, 22, btn.height())
            icon.setAlignment(Qt.AlignCenter)
            icon.setAttribute(Qt.WA_TransparentForMouseEvents)
            if page_id is None:
                sb.addWidget(btn)
                return btn
            btn.setCheckable(True)
            btn.clicked.connect(lambda: self.switch(page_id))
            btn.setProperty("page_id", page_id)
            sb.addWidget(btn)
            return btn

        section("ОБЗОР")
        self.nav_dashboard = nav("Дашборд", "dashboard", "\ue80f")
        self.nav_queue     = nav("Очередь", "queue", "\ue823")
        self.nav_queue.hide()

        section("НАСТРОЙКА")
        self.nav_points       = nav("Точки и ПК", "devices", "\ue7f8")
        self.nav_devices      = nav("Устройства", "devices", "\ue772")
        self.nav_devices.hide()
        self.nav_templates    = nav("Шаблоны", "templates", "\ue8ec")
        self.nav_pool         = nav("Партии и маркировка", "pool", "\ue8b7")
        self.nav_printer      = nav("Принтеры по точкам", "printer", "\ue749")
        self.nav_printer.hide()

        section("ИНТЕГРАЦИЯ И ОБМЕН")
        self.nav_sql          = nav("SQL Server", "sql", "\ue7c3")
        self.nav_sync         = nav("Синхронизация", "sync", "\ue895")

        section("КОНТРОЛЬ")
        self.nav_journal       = nav("Журнал", "journal", "\ue81c")
        self.nav_discrepancies = nav("Расхождения", "discrepancies", "\ue7ba")
        self.nav_security      = nav("Безопасность", "security", "\ue72e")
        self.nav_logs          = nav("Логи", "logs", "\ue8a5")
        self.nav_backup        = nav("Бэкапы", "backup", "\ue896")

        sb.addStretch(1)

        self.lbl_sidebar_role = QLabel()
        self.lbl_sidebar_role.setObjectName("sidebarRole")
        self.lbl_sidebar_role.setWordWrap(True)
        self.lbl_sidebar_role.setAlignment(Qt.AlignCenter)
        sb.addWidget(self.lbl_sidebar_role)

        # ============ STACK (ленивая инициализация вкладок для мгновенного старта) ============
        self.stack = QStackedWidget()
        self._built_pages = set()
        self._page_builders = {
            0: self._page_dashboard,
            1: self._page_queue,
            2: self._page_points,
            3: self._page_devices,
            4: self._page_templates,
            5: self._page_pool,
            6: lambda: QWidget(),
            7: self._page_printer,
            8: self._page_journal,
            9: self._page_logs,
            10: self._page_backup,
            11: self._page_security,
            12: self._page_discrepancies,
            13: self._page_sync,
            14: self._build_sql_page,
        }
        for i in range(15):
            self.stack.addWidget(QWidget())

        root.addWidget(sidebar)
        root.addWidget(self.stack, stretch=1)

        self._journal_page = 0
        self._journal_total = 0

        self._ensure_page_built(0)
        self._apply_pc_role_ui()
        self.apply_theme(refresh_data=False)
        self.switch("dashboard")

    def _build_sql_page(self) -> QWidget:
        self.sql_server_page = SQLServerAdminPage(config_store=self.store, parent=self)
        return self.sql_server_page

    def _ensure_page_built(self, idx: int) -> None:
        if idx in self._built_pages:
            return
        builder = self._page_builders.get(idx)
        if not builder:
            return
        old_w = self.stack.widget(idx)
        new_w = builder()
        self.stack.insertWidget(idx, new_w)
        if old_w is not None:
            self.stack.removeWidget(old_w)
            old_w.deleteLater()
        self._built_pages.add(idx)
        self.apply_theme(refresh_data=False)

    # ------------------------------------------------------------------
    def switch(self, page_id: str):
        pages = {
            "dashboard": 0, "queue": 1, "points": 2,
            "devices": 3, "templates": 4, "pool": 5,
            "printer": 7,
            "journal": 8, "logs": 9, "backup": 10, "security": 11,
            "discrepancies": 12, "sync": 13, "sql": 14,
        }
        idx = pages.get(page_id, 0)
        self._ensure_page_built(idx)
        # Минимальный размер скрытого редактора не должен растягивать другие страницы.
        current = self.stack.currentWidget()
        if current is not self.stack.widget(idx):
            current.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            self.stack.widget(idx).setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            self.stack.setCurrentIndex(idx)
        for btn in [self.nav_dashboard, self.nav_queue, self.nav_points,
                    self.nav_devices, self.nav_templates, self.nav_pool,
                    self.nav_printer, self.nav_journal,
                    self.nav_logs, self.nav_backup, self.nav_security,
                    self.nav_discrepancies, self.nav_sync, self.nav_sql]:
            btn.setChecked(btn.property("page_id") == page_id)
        self.refresh(page_id)

    def refresh(self, page_id: str):
        if page_id == "dashboard":      self._refresh_dashboard()
        if page_id == "queue":          self._refresh_queue()
        if page_id == "points":         self._refresh_points()
        if page_id == "devices":
            self._refresh_devices()
            self._sync_load_master_points()
        if page_id == "templates":      self._refresh_templates()
        if page_id == "pool":           self._refresh_pool()
        if page_id == "printer":        self._refresh_printer()
        if page_id == "journal":        self._refresh_journal()
        if page_id == "logs":           self._refresh_logs()
        if page_id == "security":       self._refresh_security()
        if page_id == "backup":         self._refresh_backup()
        if page_id == "discrepancies":  self._refresh_discrepancies()
        if page_id == "sync":
            self._refresh_sync()
            self._sync_load_master_points()
        if page_id == "sql":            self._refresh_sql()

    # ==================================================================
    # DASHBOARD (KPI + Управление сменой + Сводка по точкам и сканерам)
    # ==================================================================
    def _apply_pc_role_ui(self):
        """Применяет режим работы: Мастер-ПК (сервер смены + MS SQL) или Обычный ПК (рабочий пост упаковки)."""
        try:
            role = sync_mod.get_pc_role(self.store)
            pc_name = sync_mod.get_pc_node_name(self.store)
        except Exception:
            role = "master"
            pc_name = "PC-MAIN"

        is_master = (role == "master")
        if hasattr(self, "dash_operator_export"):
            self.dash_operator_export.setVisible(self._can_export_operator_shift_report())
        if hasattr(self, "nav_sql"):
            self.nav_sql.setVisible(is_master)
            self.nav_pool.setVisible(is_master)
            self.nav_templates.setVisible(is_master)
        if hasattr(self, "lbl_sidebar_role"):
            role_text = "Мастер-ПК" if is_master else "Обычный ПК"
            self.lbl_sidebar_role.setText(f"{role_text}  ·  {pc_name}")

    def _page_dashboard(self) -> QWidget:

        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        head = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        title = QLabel("Управление сменой")
        title.setObjectName("title")
        title_col.addWidget(title)

        sub = QLabel("Сводка по точке, оборудованию и остаткам кодов")
        sub.setObjectName("subtitle")
        title_col.addWidget(sub)
        head.addLayout(title_col)
        head.addStretch(1)

        self.dash_operator_export = QPushButton("Отчёт по сотрудникам")
        self.dash_operator_export.setProperty("primary", True)
        self.dash_operator_export.setToolTip("Выгрузить CSV по сканам, ошибкам и печати за выбранную смену")
        self.dash_operator_export.clicked.connect(self._export_operator_shift_report)
        head.addWidget(self.dash_operator_export)
        report_button = QPushButton("История и отчёт по печати")
        report_button.clicked.connect(self._open_print_report)
        head.addWidget(report_button)
        btn_refresh_dash = QPushButton("Обновить")
        btn_refresh_dash.clicked.connect(self._refresh_dashboard)
        head.addWidget(btn_refresh_dash)
        v.addLayout(head)

        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)

        self.kpi_labels = {}
        for key, label, color in [
            ("scans",  "Сканов за смену",   "accent"),
            ("prints", "Принято на печать", "ok"),
            ("errors", "Ошибки обработки",  "err"),
            ("queue",  "В очереди обмена",  "warn"),
        ]:
            kpi_row.addWidget(self._make_kpi(key, label, color))

        v.addLayout(kpi_row)

        # Панель управления параметрами текущей смены (без разделения по операторам — только точка и лимит)
        shift_card = QFrame()
        shift_card.setObjectName("card")
        sc_layout = QVBoxLayout(shift_card)
        sc_layout.setContentsMargins(18, 14, 18, 14)
        sc_layout.setSpacing(10)

        sc_title = QLabel("Параметры смены на этом ПК")
        sc_title.setObjectName("sectionTitle")
        sc_layout.addWidget(sc_title)

        sc_row = QHBoxLayout()
        sc_row.setSpacing(14)

        sc_row.addWidget(QLabel("Активная точка:"))
        self.dash_point_combo = QComboBox()
        self.dash_point_combo.setMinimumWidth(220)
        self.dash_point_combo.addItem("Точка не настроена", "")
        sc_row.addWidget(self.dash_point_combo)

        # Лимит смены убран: размер партии задаётся заказом с сервера

        btn_save_shift = QPushButton("Применить")
        btn_save_shift.setProperty("primary", True)
        btn_save_shift.clicked.connect(self._dash_save_shift_settings)
        sc_row.addWidget(btn_save_shift)

        btn_reset_shift = QPushButton("Новая смена со сбросом счётчиков")
        btn_reset_shift.clicked.connect(self._dash_reset_shift_counters)
        sc_row.addWidget(btn_reset_shift)

        sc_row.addStretch(1)
        sc_layout.addLayout(sc_row)
        v.addWidget(shift_card)

        # Таблица сводки по точкам, сканерам и остаткам кодов ЧЗ
        pts_card = QFrame()
        pts_card.setObjectName("card")
        pv = QVBoxLayout(pts_card)
        pv.setContentsMargins(18, 14, 18, 14)
        pv.setSpacing(8)

        pts_head = QHBoxLayout()
        pts_lbl = QLabel("Оборудование и коды активной точки")
        pts_lbl.setObjectName("sectionTitle")
        pts_head.addWidget(pts_lbl)
        pts_head.addStretch(1)

        self.dash_route_lbl = QLabel("Загрузка сводки…")
        self.dash_route_lbl.setObjectName("caption")
        pts_head.addWidget(self.dash_route_lbl)
        pv.addLayout(pts_head)

        self.dash_points_table = table([
            "Точка", "Наименование", "Сканер", "Принтер",
            "Всего кодов", "Свободно", "Принято на печать", "Использовано"
        ])
        header = self.dash_points_table.horizontalHeader()
        for column in (0, 4, 5, 6, 7):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        header.setMinimumSectionSize(85)
        pv.addWidget(self.dash_points_table, stretch=1)
        v.addWidget(pts_card, stretch=1)
        totals_heading = QLabel("Итоги смены по сканерам")
        totals_heading.setObjectName("sectionTitle")
        v.addWidget(totals_heading)
        self.dash_scanner_totals = table(["ПК", "Точка", "Сканер", "Сканы", "Принято на печать", "Ошибки"])
        self.dash_scanner_totals.setToolTip("Печать принята принтером или подтверждена вручную. "
                                           "Физический выход этикетки автоматически не проверяется.")
        v.addWidget(self.dash_scanner_totals, stretch=1)

        return w

    def _open_print_report(self):
        from production_report_ui import PrintReportDialog
        from mssql import load_mssql_config
        PrintReportDialog(self, sync_mod.get_pc_node_name(self.store),
                          lambda: load_mssql_config(self.store), self._can_export_operator_shift_report).exec()

    def _can_export_operator_shift_report(self):
        """Экспорт доступен только явно настроенному Мастер-ПК."""
        import json
        import db

        try:
            role = self.store.get_setting("pc_role")
            if role not in (None, ""):
                return role == "master"
            cfg = db.APP_DIR / "config.json"
            return json.loads(cfg.read_text(encoding="utf-8")).get("pc_role") == "master"
        except (OSError, ValueError, TypeError, AttributeError):
            return False
        except Exception:
            log.warning("Не удалось определить роль ПК для отчёта", exc_info=True)
            return False

    def _export_operator_shift_report(self):
        import scan_reporting
        from datetime import timedelta
        from pathlib import Path
        from PySide6.QtCore import QDate, QDateTime, QTime
        from PySide6.QtWidgets import QDateTimeEdit, QDialogButtonBox, QFileDialog

        if not self._can_export_operator_shift_report():
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Отчёт по сотрудникам")
        dialog.setMinimumWidth(490)
        layout = QVBoxLayout(dialog)
        title = QLabel("Период смены")
        title.setStyleSheet("font-size:17px; font-weight:600;")
        layout.addWidget(title)
        hint = QLabel("Выберите начало и конец с точностью до часа по местному времени рабочих ПК. "
                      "Для ночной смены укажите следующую дату в конце. "
                      "Несинхронизированные данные не попадут в выгрузку.")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        today = QDate.currentDate()
        start = QDateTimeEdit(QDateTime(today, QTime(0, 0)), dialog)
        end = QDateTimeEdit(QDateTime(today.addDays(1), QTime(0, 0)), dialog)
        for label, field in (("Начало (включается)", start), ("Конец (не включается)", end)):
            field.setCalendarPopup(True)
            field.setDisplayFormat("dd.MM.yyyy HH':00'")
            layout.addWidget(QLabel(label))
            layout.addWidget(field)

        status = QLabel("")
        status.setWordWrap(True)
        layout.addWidget(status)
        controls = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, dialog)
        controls.button(QDialogButtonBox.Ok).setText("Скачать CSV")
        controls.button(QDialogButtonBox.Cancel).setText("Отмена")
        controls.rejected.connect(dialog.reject)
        layout.addWidget(controls)

        def period():
            return [field.dateTime().toPython().replace(minute=0, second=0, microsecond=0, tzinfo=None)
                    for field in (start, end)]

        def accept_period():
            first, last = period()
            if not timedelta() < last - first <= timedelta(days=scan_reporting.REPORT_DAYS):
                status.setText(f"Конец должен быть позже начала. Максимальный период: {scan_reporting.REPORT_DAYS} суток.")
                return
            dialog.accept()

        controls.accepted.connect(accept_period)
        if dialog.exec() != QDialog.Accepted:
            return
        first, last = period()
        picker = QFileDialog(self, "Сохранить отчёт по сотрудникам")
        picker.setNameFilter("Таблица CSV (*.csv)")
        picker.setAcceptMode(QFileDialog.AcceptSave)
        picker.setDefaultSuffix("csv")
        picker.selectFile(f"dotmark_operators_{first:%Y-%m-%d_%H-%M}.csv")
        if picker.exec() != QDialog.Accepted or not picker.selectedFiles():
            return
        path = picker.selectedFiles()[0]
        if not self._can_export_operator_shift_report():
            return
        try:
            count, notes = scan_reporting.export_operator_report(
                path, sync_mod.get_pc_node_name(self.store),
                first.isoformat(sep=" ", timespec="seconds"), last.isoformat(sep=" ", timespec="seconds"),
            )
        except Exception:
            log.exception("Не удалось выгрузить отчёт по сотрудникам")
            QMessageBox.warning(self, "Отчёт не сохранён", "Проверьте, доступна ли папка и не открыт ли файл в Excel.")
            return
        if notes:
            short_notes = "\n".join(notes[:4])
            if len(notes) > 4:
                short_notes += "\nОстальные примечания указаны в файле."
            message = QMessageBox(self)
            message.setIcon(QMessageBox.Information)
            message.setWindowTitle("Отчёт сохранён с примечаниями")
            message.setTextFormat(Qt.PlainText)
            message.setText(f"{Path(path).name}\nСтрок с итогами: {count}\n\n{short_notes}")
            message.exec()
        else:
            self.toast.show_message(f"Отчёт сохранён · строк: {count}", "ok")

    def _make_kpi(self, key: str, label: str, color: str) -> QFrame:
        box = QFrame()
        box.setObjectName("kpi")
        box.setFixedHeight(90)
        box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

        v = QVBoxLayout(box)
        v.setContentsMargins(18, 12, 18, 12)
        v.setSpacing(4)

        l = QLabel(label)
        l.setObjectName("metricLabel")
        val = QLabel("0")
        val.setObjectName("metric")
        val.setProperty("state", color)

        v.addWidget(l)
        v.addWidget(val)
        v.addStretch(1)

        self.kpi_labels[key] = val
        return box

    def _refresh_workstation_point(self, *, manual_point=None):
        refresh = getattr(self.window(), "refresh_local_point", None)
        if refresh is not None:
            return refresh(manual_point=manual_point)
        return sync_mod.resolve_local_point(self.store, manual_point=manual_point)

    def _dash_save_shift_settings(self):
        pt_id = self.dash_point_combo.currentData()
        if not pt_id:
            self.toast.show_message("Выберите активную точку смены", "warn")
            return
        location = self._refresh_workstation_point(manual_point=pt_id)
        if location.point_id != pt_id:
            self._refresh_dashboard()
            self.toast.show_message("Точка этого ПК задаётся в «Точки и ПК» или «Синхронизация».", "warn")
            return
        self.store.current_point = location.point_id
        operator = getattr(self.window(), "operator", None)
        if operator is not None:
            operator._refresh_counter()
        self._refresh_dashboard()
        self.toast.show_message(f"Точка смены: {location.point_name}", "ok")

    def _dash_reset_shift_counters(self):
        """Обнуляет счётчики сканов, печатей и ошибок при начале новой смены."""
        ans = QMessageBox.question(
            self,
            "Новая смена",
            "Сбросить счётчики сканирований, печатей и ошибок за текущую смену в 0?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if ans != QMessageBox.Yes:
            return

        try:
            self.store.reset_counters()
        except Exception:
            log.warning("Не удалось начать новую смену", exc_info=True)
            self.toast.show_message("Счётчики не сброшены. Попробуйте ещё раз.", "err")
            return

        try:
            win = self.window()
            if hasattr(win, "operator") and hasattr(win.operator, "_refresh_counter"):
                win.operator._refresh_counter()
        except Exception:
            pass

        self.store.log("Сброс счётчиков смены", point=self.store.current_point,
                       operator="Система", result="успех")
        self._refresh_dashboard()
        self.toast.show_message("Счётчики смены сброшены в 0", "ok")

    def _open_master_devices_window(self):
        from master_devices_window import AssignPrinterDialog

        operator = getattr(self.window(), "operator", None)
        dialog = AssignPrinterDialog(self, engine=getattr(operator, "engine", None))
        if operator is not None:
            dialog.binding_changed.connect(operator._on_printer_binding_changed)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
        self._refresh_devices()

    @staticmethod
    def _get_live_connected_devices():
        """
        Опрашивает физически подключенные в данный момент сканеры и принтеры
        через device_discovery (detect_local_scanners / detect_local_printers).
        Если ничего не подключено в данный момент — возвращает пустые списки.
        """
        import json
        from pathlib import Path

        try:
            from device_discovery import detect_local_scanners, detect_local_printers
            live_scanners = detect_local_scanners(connected_only=True) or []
            live_printers = detect_local_printers(connected_only=True) or []
        except Exception as e:
            log.debug("Ошибка опроса подключенных устройств: %s", e)
            live_scanners = []
            live_printers = []

        # Загружаем привязки из devices_config.json, но оставляем только те,
        # где устройство реально физически подключено прямо сейчас!
        bindings = {}
        try:
            from workstation_engine import _resolve_config_path
            cfg_p = _resolve_config_path("devices_config.json")
        except Exception:
            cfg_p = Path(__file__).resolve().parent / "devices_config.json"

        if cfg_p.exists():
            try:
                data = json.loads(cfg_p.read_text(encoding="utf-8"))
                bindings = data.get("bindings") or {}
            except Exception:
                bindings = {}

        live_pr_names = {pr["name"]: pr for pr in live_printers if pr.get("name")}
        rows_out = []
        used_printers = set()

        for sc in live_scanners:
            sc_dev = sc.get("device") or sc.get("name") or ""
            sc_title = sc.get("name") or sc_dev
            bound_pr = bindings.get(sc_dev) or bindings.get(sc_title) or ""
            if bound_pr and bound_pr in live_pr_names:
                used_printers.add(bound_pr)
                rows_out.append((sc_title, bound_pr, True))
            elif bound_pr:
                rows_out.append((sc_title, f"{bound_pr} (отключён)", False))
            else:
                rows_out.append((sc_title, "⚠️ Принтер не привязан", False))

        # Если есть физически подключенные сейчас принтеры, которые ещё не привязаны к подключенному сканеру
        for pr_name in live_pr_names:
            if pr_name not in used_printers:
                rows_out.append(("", pr_name, True))

        return rows_out

    def _render_scanner_totals(self, rows):
        if getattr(self, "_scanner_totals_cache", None) == rows:
            return
        self._scanner_totals_cache = rows
        table_widget = self.dash_scanner_totals
        table_widget.setUpdatesEnabled(False)
        try:
            table_widget.setRowCount(len(rows))
            for index, row in enumerate(rows):
                for column, key in enumerate(("pc_name", "point_id", "scanner_id", "scans", "prints", "errors")):
                    value = str(row[key])
                    item = table_widget.item(index, column)
                    if item is None:
                        item = cell(value)
                        table_widget.setItem(index, column, item)
                    elif item.text() != value:
                        item.setText(value)
                    if key == "pc_name":
                        item.setToolTip(row["node_id"])
                    elif key == "scanner_id":
                        item.setToolTip(row.get("device_id") or row["scanner_id"])
        finally:
            table_widget.setUpdatesEnabled(True)

    @staticmethod
    def _dashboard_reader_loop(requests, store, window_ref, stopped):
        from scan_reporting import DashboardMetricsReader
        from time import monotonic

        reader = DashboardMetricsReader()
        live_rows = []
        last_device_poll = None
        try:
            while not stopped.is_set():
                request = requests.get()
                if request is None or stopped.is_set():
                    return
                point_id, force = request
                try:
                    data = reader.read(store, force=force)
                    if stopped.is_set():
                        return
                    now = monotonic()
                    if force or last_device_poll is None or now - last_device_poll >= 12:
                        live_rows = AdminWindow._get_live_connected_devices()
                        last_device_poll = monotonic()
                    point = store.get_point(point_id) or {}
                    result = dict(data, point_id=point_id, point_name=point.get("name", "—"), live_rows=live_rows)
                except Exception:
                    if stopped.is_set():
                        return
                    log.warning("Не удалось обновить сводку дашборда", exc_info=True)
                    result = {"point_id": point_id, "error": True}
                target = window_ref()
                if target is None or stopped.is_set():
                    return
                try:
                    target.dashboard_metrics_ready.emit(dict(result, stopped=stopped))
                except RuntimeError:
                    return
                finally:
                    del target
        finally:
            reader.close()

    def _request_dashboard_metrics(self, *, force=False):
        if getattr(self, "_dashboard_inflight", False):
            self._dashboard_force_pending = getattr(self, "_dashboard_force_pending", False) or force
            return
        queue = getattr(self, "_dashboard_requests", None)
        stopped = getattr(self, "_dashboard_stop_event", None)
        if queue is None or stopped.is_set():
            from queue import Queue
            from threading import Event
            from PySide6.QtWidgets import QApplication
            import weakref

            queue = self._dashboard_requests = Queue()
            stopped = self._dashboard_stop_event = Event()
            if not getattr(self, "_dashboard_quit_hook", False):
                QApplication.instance().aboutToQuit.connect(self._stop_dashboard_reader)
                self._dashboard_quit_hook = True

            def stop_current(*_):
                stopped.set()
                queue.put(None)

            self.destroyed.connect(stop_current)
            self._dashboard_reader_thread = Thread(
                target=AdminWindow._dashboard_reader_loop, args=(queue, self.store, weakref.ref(self), stopped),
                name="dotmark-dashboard", daemon=True,
            )
            self._dashboard_reader_thread.start()
        self._dashboard_inflight = True
        queue.put((self.store.current_point or "", force))

    def _stop_dashboard_reader(self):
        event = getattr(self, "_dashboard_stop_event", None)
        if event is not None and not event.is_set():
            event.set()
            self._dashboard_requests.put(None)
        self._dashboard_inflight = False
        self._dashboard_force_pending = False

    def closeEvent(self, event):
        self._stop_dashboard_reader()
        super().closeEvent(event)

    def _refresh_dashboard_metrics(self):
        if self.isVisible() and self.stack.currentIndex() == 0:
            self._request_dashboard_metrics()

    def _refresh_dashboard(self):
        combo = self.dash_point_combo
        combo.clear()
        combo.addItem("Точка не настроена", "")
        for point in self.store.points:
            combo.addItem(f"{point['id']} — {point['name']}", point["id"])
        combo.setCurrentIndex(max(0, combo.findData(self.store.current_point)))
        self._request_dashboard_metrics(force=True)

    def _on_dashboard_metrics_ready(self, result):
        stopped = result["stopped"]
        if stopped is not self._dashboard_stop_event or stopped.is_set():
            return
        self._dashboard_inflight = False
        force = getattr(self, "_dashboard_force_pending", False)
        self._dashboard_force_pending = False
        same_point = result["point_id"] == (self.store.current_point or "")
        if not same_point or force:
            self._request_dashboard_metrics(force=True)
        if not same_point:
            return
        if result.get("error"):
            self.dash_route_lbl.setText("Не удалось обновить · показаны предыдущие данные")
            return
        for key in ("scans", "prints", "errors", "queue", "limit"):
            label = self.kpi_labels.get(key)
            if label is not None:
                number = result["queue"] if key == "queue" else result["counter"].get(key, 0)
                value = str(number)
                if label.text() != value:
                    label.setText(value)
        self._render_scanner_totals(result["scanner_rows"])
        live_rows = result["live_rows"]
        connected_scanners = [row for row in live_rows if row[0]]
        if connected_scanners:
            ready = sum(bool(row[1] and row[2]) for row in connected_scanners)
            route = f"Готовы к работе: {ready} из {len(connected_scanners)} пар"
        elif live_rows:
            route = "Сканеры не обнаружены"
        else:
            route = "Подключённых устройств нет"
        if self.dash_route_lbl.text() != route:
            self.dash_route_lbl.setText(route)
        self._render_dashboard_points(result)

    def _render_dashboard_points(self, result):
        live_rows = result["live_rows"] or [("", "", False)]
        point_id, name = result["point_id"], result["point_name"]
        stats = result["stats"].get(point_id, {})
        structure = (point_id, name, tuple(live_rows), _is_light_theme())
        table_widget = self.dash_points_table
        if getattr(self, "_dashboard_points_structure", None) != structure:
            self._dashboard_points_structure = structure
            table_widget.setUpdatesEnabled(False)
            try:
                table_widget.setRowCount(len(live_rows))
                for row, (scanner, printer, online) in enumerate(live_rows):
                    values = (cell(point_id, mono=True), cell(name), cell(scanner),
                              cell(printer, "#22c55e" if online else "#b96363"),
                              cell("", mono=True), cell("", "#22c55e", mono=True),
                              cell("", "#38bdf8", mono=True), cell("", mono=True))
                    for column, item in enumerate(values):
                        table_widget.setItem(row, column, item)
            finally:
                table_widget.setUpdatesEnabled(True)
        for column, key in ((4, "total"), (5, "free"), (6, "printed"), (7, "scanned")):
            item = table_widget.item(0, column)
            value = str(stats.get(key, 0))
            if item.text() != value:
                item.setText(value)

    # ==================================================================
    # QUEUE
    # ==================================================================
    def _page_queue(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        h = QHBoxLayout()
        tt = QLabel("Очередь синхронизации")
        tt.setObjectName("title")
        h.addWidget(tt)
        h.addStretch(1)

        btn_export = QPushButton("⬇ Экспорт CSV")
        btn_export.clicked.connect(self._export_queue)
        h.addWidget(btn_export)

        btn = QPushButton("🔄 Повторить все")
        btn.setProperty("primary", True)
        btn.clicked.connect(self._retry_all)
        h.addWidget(btn)

        v.addLayout(h)

        self.queue_table = table(["#", "GTIN", "SN", "Точка", "Оператор", "Время"])
        v.addWidget(self.queue_table, stretch=1)
        return w

    def _refresh_queue(self):
        t = self.queue_table
        t.setRowCount(0)
        for i, q in enumerate(self.store.queue):
            r = t.rowCount(); t.insertRow(r)
            t.setItem(r, 0, cell(str(i+1), mono=True))
            t.setItem(r, 1, cell(q["gtin"], mono=True))
            t.setItem(r, 2, cell(q["sn"], mono=True))
            t.setItem(r, 3, cell(q["point"]))
            t.setItem(r, 4, cell(q["operator"]))
            t.setItem(r, 5, cell(q["time"], mono=True))

    def _retry_all(self):
        n = len(self.store.queue)
        self.store.clear_queue()
        self.toast.show_message(f"Обработано: {n}", "ok")
        self._refresh_queue()
        self._refresh_dashboard()

    def _export_queue(self):
        result = export_queue(self)
        if result["ok"]:
            self.toast.show_message(result["info"], "ok")
        elif result["info"] != "Отменено":
            self.toast.show_message(f"Ошибка: {result['info']}", "err")

    # ==================================================================
    # POINTS
    # ==================================================================
    def _page_points(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        head = QHBoxLayout()
        tt = QLabel("Точки и подключённые компьютеры")
        tt.setObjectName("title")
        head.addWidget(tt)
        head.addStretch(1)

        btn_edit = QPushButton("✏️ Редактировать")
        btn_edit.setProperty("primary", True)
        btn_edit.clicked.connect(self._points_edit_selected)
        head.addWidget(btn_edit)

        btn_add_pc = QPushButton("➕ Добавить ПК")
        btn_add_pc.clicked.connect(self._points_add_computer)
        head.addWidget(btn_add_pc)

        btn_expand = QPushButton("▾ Развернуть все")
        btn_expand.clicked.connect(lambda: self.points_tree.expandAll())
        head.addWidget(btn_expand)

        btn_collapse = QPushButton("▸ Свернуть все")
        btn_collapse.clicked.connect(lambda: self.points_tree.collapseAll())
        head.addWidget(btn_collapse)

        btn_pts_refresh = QPushButton("🔄 Обновить")
        def _on_points_refresh():
            self._refresh_points(force_probe=True)
            if hasattr(self, "toast"):
                self.toast.show_message("Список точек и ПК обновлён", "ok")
        btn_pts_refresh.clicked.connect(_on_points_refresh)
        head.addWidget(btn_pts_refresh)

        v.addLayout(head)

        self.points_tree = QTreeWidget()
        self.points_tree.setHeaderLabels([
            "Точка / Компьютер", "Расположение / Роль",
            "Статус", "IP-адрес"
        ])
        self.points_tree.setColumnWidth(0, 320)
        self.points_tree.setColumnWidth(1, 260)
        self.points_tree.setColumnWidth(2, 120)
        self.points_tree.setColumnWidth(3, 160)
        self.points_tree.setAlternatingRowColors(False)
        self.points_tree.setRootIsDecorated(True)

        self.points_tree.itemDoubleClicked.connect(
            lambda item, col: self._points_edit_item(item)
        )
        self.points_tree.itemClicked.connect(
            lambda item, col: item.setExpanded(not item.isExpanded())
        )

        v.addWidget(self.points_tree, stretch=1)
        return w

    def _refresh_points(self, force_probe: bool = False):
        import socket
        self.store.reload_points()
        self.points_tree.clear()

        if not hasattr(self, "_remote_pc_cache"):
            self._remote_pc_cache = {}

        heartbeats = {}
        try:
            sync_folder = sync_mod.get_sync_folder(self.store)
            if hasattr(sync_mod, "read_pc_heartbeats"):
                heartbeats = sync_mod.read_pc_heartbeats(sync_folder)
        except Exception:
            heartbeats = {}
        remote_ips_to_probe = []

        try:
            my_role = sync_mod.get_pc_role(self.store)
            my_node = sync_mod.get_pc_node_name(self.store).strip()
        except Exception:
            my_role = "master"
            my_node = socket.gethostname() or "PC-MAIN"

        is_master = (my_role == "master")
        real_hostname = socket.gethostname().strip()
        real_ip = getattr(self, "_cached_real_ip", None)
        if not real_ip:
            real_ip = "127.0.0.1"
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(0.05)
                s.connect(("8.8.8.8", 80))
                real_ip = s.getsockname()[0]
                s.close()
            except Exception:
                try:
                    real_ip = socket.gethostbyname(real_hostname)
                except Exception:
                    real_ip = "127.0.0.1"
            self._cached_real_ip = real_ip

        location = self._refresh_workstation_point()
        cur_pt_id = location.point_id

        for p in self.store.points:
            item = QTreeWidgetItem(self.points_tree)

            item.setText(0, f"{p['id']} — {p['name']}")
            item.setText(1, p.get("address", "—"))
            item.setText(3, real_ip if p["id"] == cur_pt_id else p.get("ip", "—"))

            f = item.font(0)
            f.setBold(True)
            f.setPointSize(f.pointSize() + 1)
            item.setFont(0, f)

            computers = self.store.list_computers(point_id=p["id"])
            point_has_online_comp = False

            if not computers:
                child = QTreeWidgetItem(item)
                child.setText(0, "    Нет подключённых компьютеров")
                child.setForeground(0, QBrush(QColor("#64748b")))
            else:
                for c in computers:
                    ch = QTreeWidgetItem(item)
                    c_name = c.get("name", "ПК")
                    c_ip = (c.get("ip") or "").strip()
                    c_ip_l = c_ip.lower()
                    c_name_l = c_name.lower()

                    is_local = bool(location.computer_id and c["id"] == location.computer_id)

                    if is_local:
                        point_has_online_comp = True
                        display_name = f"{c_name} ({real_hostname})" if real_hostname and real_hostname.lower() != c_name_l else c_name
                        role_tag = "👑 Мастер-ПК" if is_master else "💻 Рабочий ПК"
                        ch.setText(0, f"    💻  {display_name}")
                        ch.setText(1, f"{role_tag} · {c.get('role', 'Основной оператор')}")
                        ch.setText(2, "🟢  онлайн")
                        ch.setForeground(2, QBrush(QColor("#22c55e")))
                        ch.setText(3, real_ip)
                    else:
                        if c_ip and c_ip not in ("—", ""):
                            remote_ips_to_probe.append(c_ip)
                        cached = self._remote_pc_cache.get(c_ip)
                        c_online = bool(cached[0]) if cached else False
                        lat = cached[1] if cached else None
                        c_node_l = str(c.get("sync_node") or "").strip().lower()
                        hb_match = (
                            heartbeats.get(c_node_l)
                            or heartbeats.get(c_name_l)
                            or heartbeats.get(c_ip_l)
                        )
                        hw_suffix = ""
                        if hb_match:
                            c_online = True
                            pr_cnt = int(hb_match.get("printers_online") or len(hb_match.get("printer_names") or []))
                            sc_cnt = int(hb_match.get("scanners_online") or len(hb_match.get("scanner_names") or []))
                            hw_suffix = f" · 🖨 {pr_cnt} · 📡 {sc_cnt}"
                        if c_online:
                            point_has_online_comp = True
                            latency_str = f" ({int(lat) if lat else '<1'} мс)" if lat is not None else ""
                            ch.setText(0, f"    💻  {c_name}")
                            ch.setText(1, f"{c.get('role', 'Рабочее место')} · подключён{hw_suffix}")
                            ch.setText(2, f"🟢  онлайн{latency_str}")
                            ch.setForeground(2, QBrush(QColor("#22c55e")))
                        else:
                            ch.setText(0, f"    💻  {c_name}")
                            ch.setText(1, f"{c.get('role', 'Рабочее место')} · не в сети")
                            ch.setText(2, "🔴  офлайн")
                            ch.setForeground(2, QBrush(QColor("#ef4444")))
                        ch.setText(3, c_ip or "—")

            if point_has_online_comp:
                item.setText(2, "🟢  онлайн")
                item.setForeground(2, QBrush(QColor("#22c55e")))
            else:
                item.setText(2, "🔴  офлайн")
                item.setForeground(2, QBrush(QColor("#ef4444")))

            item.setExpanded(point_has_online_comp)

        if remote_ips_to_probe:
            self._start_async_remote_pc_probe(remote_ips_to_probe, force=force_probe)
    # ==========================================================
    # Редактирование точек и компьютеров
    # ==========================================================
    def _points_edit_selected(self):
        items = self.points_tree.selectedItems()
        if not items:
            self.toast.show_message("Выберите точку или ПК", "warn")
            return
        self._points_edit_item(items[0])

    def _points_edit_item(self, item):
        if item is None:
            return

        point_id = self._points_item_point_id(item)
        if not point_id:
            return

        parent = item.parent()

        if parent is None:
            # Это точка
            point = self.store.get_point(point_id)
            if not point:
                return
            dlg = EditPointDialog(point, self)
            if dlg.exec() == EditPointDialog.Accepted and dlg.result_data:
                result = self.store.update_point(
                    point_id, **dlg.result_data
                )
                if result["ok"]:
                    self.toast.show_message(result["info"], "ok")
                    self._refresh_points()
                else:
                    self.toast.show_message(
                        f"Ошибка: {result['info']}", "err"
                    )
        else:
            # Это компьютер (JSON-хранилище точки)
            point = self.store.get_point(point_id)
            if not point:
                return
            computers = point.get("computers", [])
            idx = parent.indexOfChild(item)
            if idx < 0 or idx >= len(computers):
                return
            comp = computers[idx]

            dlg = EditComputerDialog(comp, point.get("name", ""), self)
            if dlg.exec() != EditComputerDialog.Accepted:
                return
            if not dlg.result_data:
                return

            action = dlg.result_data.get("action")
            new_computers = list(computers)

            if action == "delete":
                new_computers.pop(idx)
            else:
                new_computers[idx] = {
                    "name": dlg.result_data["name"],
                    "ip": dlg.result_data["ip"],
                    "role": dlg.result_data["role"],
                    "operator": dlg.result_data.get("operator", "—"),
                    "online": dlg.result_data["online"],
                }

            result = self.store.update_point(
                point_id, computers=new_computers
            )
            if result["ok"]:
                self.toast.show_message(
                    "Компьютер удалён" if action == "delete"
                    else "Компьютер сохранён", "ok"
                )
                self._refresh_points()
            else:
                self.toast.show_message(
                    f"Ошибка: {result['info']}", "err"
                )

    def _points_add_computer(self):
        items = self.points_tree.selectedItems()
        if not items:
            self.toast.show_message("Выберите точку", "warn")
            return

        item = items[0]
        if item.parent() is not None:
            item = item.parent()

        point_id = self._points_item_point_id(item)
        if not point_id:
            return

        point = self.store.get_point(point_id)
        if not point:
            return

        empty = {"name": "ПК-01", "ip": "", "role": "Основной оператор",
                 "operator": "—", "online": True}

        dlg = EditComputerDialog(empty, point.get("name", ""), self)
        if dlg.exec() != EditComputerDialog.Accepted:
            return
        if not dlg.result_data:
            return

        new_computers = list(point.get("computers", []))
        new_computers.append({
            "name": dlg.result_data["name"],
            "ip": dlg.result_data["ip"],
            "role": dlg.result_data["role"],
            "operator": dlg.result_data.get("operator", "—"),
            "online": dlg.result_data["online"],
        })

        result = self.store.update_point(
            point_id, computers=new_computers
        )
        if result["ok"]:
            self.toast.show_message("Компьютер добавлен", "ok")
            self._refresh_points()
        else:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")

    def _points_item_point_id(self, item) -> str:
        try:
            text = item.text(0).strip()
            if " — " in text:
                return text.split(" — ")[0].strip()
            parent = item.parent()
            if parent is not None:
                ptext = parent.text(0).strip()
                if " — " in ptext:
                    return ptext.split(" — ")[0].strip()
        except Exception:
            pass
        return ""

    # ==================================================================
    # DEVICES (компьютеры / принтеры / сканеры)
    # ==================================================================
    def _page_devices(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        head = QHBoxLayout()
        tt = QLabel("Точки и оборудование")
        tt.setObjectName("title")
        head.addWidget(tt)
        head.addStretch(1)

        btn_expand = QPushButton("▾ Развернуть всё")
        btn_expand.clicked.connect(lambda: self.devices_tree.expandAll())
        head.addWidget(btn_expand)

        btn_collapse = QPushButton("▸ Свернуть всё")
        btn_collapse.clicked.connect(lambda: self.devices_tree.collapseAll())
        head.addWidget(btn_collapse)

        btn_quick_bind = QPushButton("Привязать сканер к принтеру")
        btn_quick_bind.setToolTip("Настроить привязки сканеров и принтеров на этом ПК")
        btn_quick_bind.setProperty("primary", True)
        btn_quick_bind.clicked.connect(self._open_master_devices_window)
        head.addWidget(btn_quick_bind)

        btn_refresh = QPushButton("Обновить")
        def _on_manual_refresh():
            btn_refresh.setEnabled(False)
            btn_refresh.setText("Обновление...")
            from PySide6.QtWidgets import QApplication
            QApplication.processEvents()
            try:
                try:
                    from device_discovery import detect_local_printers, detect_local_scanners
                    detect_local_printers(force_refresh=True)
                    detect_local_scanners(force_refresh=True)
                except Exception as exc:
                    log.debug("Не удалось опросить местное оборудование: %s", exc)
                self._refresh_devices(force_probe=True)
            except Exception as exc:
                log.warning("Не удалось обновить точки и оборудование: %s", exc)
                self.toast.show_message("Не удалось обновить точки и оборудование", "err")
            else:
                if sync_mod.get_pc_role(self.store) == "worker":
                    self._sync_load_master_points(show_feedback=True)
                else:
                    self.toast.show_message("Точки, ПК и оборудование обновлены", "ok")
            finally:
                btn_refresh.setEnabled(True)
                btn_refresh.setText("Обновить")
        btn_refresh.clicked.connect(_on_manual_refresh)
        head.addWidget(btn_refresh)

        v.addLayout(head)

        sub = QLabel("Выберите точку или ПК, чтобы увидеть оборудование. Двойной щелчок открывает настройки.")
        sub.setWordWrap(True)
        sub.setObjectName("subtitle")
        v.addWidget(sub)
        self.devices_points_status = QLabel()
        self.devices_points_status.setObjectName("subtitle")
        self.devices_points_status.setWordWrap(True)
        v.addWidget(self.devices_points_status)

        self.devices_tree = QTreeWidget()
        self.devices_tree.setHeaderLabels([
            "Объект", "Роль / Подключение", "Статус",
            "IP / Порт", "Дополнительно"
        ])
        self.devices_tree.setColumnWidth(0, 320)
        self.devices_tree.setColumnWidth(1, 240)
        self.devices_tree.setColumnWidth(2, 110)
        self.devices_tree.setColumnWidth(3, 160)
        self.devices_tree.setColumnWidth(4, 220)
        self.devices_tree.setAlternatingRowColors(False)
        self.devices_tree.setRootIsDecorated(True)

        self.devices_tree.itemDoubleClicked.connect(
            lambda item, col: self._devices_edit_item(item)
        )
        self.devices_tree.itemClicked.connect(
            lambda item, col: item.setExpanded(not item.isExpanded())
        )
        self.devices_tree.itemSelectionChanged.connect(
            self._devices_on_selection
        )

        v.addWidget(self.devices_tree, stretch=1)

        actions = QHBoxLayout()
        actions.setSpacing(8)

        btn_add_point = QPushButton("Добавить точку")
        btn_add_point.clicked.connect(self._devices_add_point)
        actions.addWidget(btn_add_point)

        btn_delete_point = QPushButton("Удалить точку")
        btn_delete_point.clicked.connect(self._devices_delete_point)
        actions.addWidget(btn_delete_point)
        self._devices_point_buttons = (btn_add_point, btn_delete_point)

        btn_add_pc = QPushButton("Добавить ПК")
        btn_add_pc.setProperty("primary", True)
        btn_add_pc.clicked.connect(self._devices_add_computer)
        actions.addWidget(btn_add_pc)

        btn_add_printer = QPushButton("Добавить принтер")
        btn_add_printer.clicked.connect(self._devices_add_printer)
        actions.addWidget(btn_add_printer)

        btn_add_scanner = QPushButton("Добавить сканер")
        btn_add_scanner.clicked.connect(self._devices_add_scanner)
        actions.addWidget(btn_add_scanner)

        actions.addStretch(1)
        v.addLayout(actions)

        return w

    def _start_async_remote_pc_probe(self, ips_to_check: list, force: bool = False):
        """Параллельно в фоне проверяет доступность удалённых ПК и сетевых принтеров без фриза UI."""
        import threading
        import time
        from concurrent.futures import ThreadPoolExecutor
        from PySide6.QtCore import QTimer

        if not hasattr(self, "_remote_pc_cache"):
            self._remote_pc_cache = {}
        if getattr(self, "_probe_running", False):
            return

        now = time.time()
        stale_ips = [
            ip for ip in set(ips_to_check)
            if ip and ip not in ("—", "") and (force or (now - self._remote_pc_cache.get(ip, (False, None, 0.0))[2]) > 15.0)
        ]
        if not stale_ips:
            return

        self._probe_running = True

        def _worker():
            changed = False
            try:
                from device_discovery import check_computer_online
                def _ping_one(target_ip):
                    try:
                        alive, _, lat = check_computer_online(target_ip, timeout_ms=250)
                        return target_ip, bool(alive), lat
                    except Exception:
                        return target_ip, False, None

                with ThreadPoolExecutor(max_workers=min(8, len(stale_ips))) as pool:
                    for tip, alive, lat in pool.map(_ping_one, stale_ips):
                        old_val = self._remote_pc_cache.get(tip)
                        self._remote_pc_cache[tip] = (alive, lat, time.time())
                        if old_val is None or old_val[0] != alive:
                            changed = True
            except Exception as e:
                log.debug("async remote probe: %s", e)
            finally:
                self._probe_running = False
                if changed:
                    try:
                        QTimer.singleShot(0, self._refresh_devices)
                    except Exception:
                        pass

        threading.Thread(target=_worker, daemon=True).start()

    def _refresh_devices(self, force_probe: bool = False):
        import socket
        import time
        from datetime import datetime

        if not hasattr(self, "_remote_pc_cache"):
            self._remote_pc_cache = {}

        # 1. Быстрый кэшированный опрос локального оборудования
        try:
            from device_discovery import detect_local_printers, detect_local_scanners
            live_printers = detect_local_printers(connected_only=True, force_refresh=False) or []
            live_scanners = detect_local_scanners(connected_only=True, force_refresh=False) or []
        except Exception as e:
            log.debug("Ошибка опроса локальных устройств: %s", e)
            live_printers = []
            live_scanners = []

        live_pr_names = {p["name"].strip().lower() for p in live_printers if p.get("online")}
        live_sc_ports = {str(s.get("device") or "").strip().upper() for s in live_scanners}
        live_hid_names = {str(s.get("name") or "").strip().casefold() for s in live_scanners
                          if s.get("connect_type") == "USB-HID" and s.get("name")}
        engine = getattr(getattr(self.window(), "operator", None), "engine", None)
        active_readers = {str(pair.scanner_port).casefold(): getattr(pair, "scanner_online", None)
                          for pair in engine.pairs.values()} if engine else {}

        # 2. Роль и параметры запущенного ПК (с кэшированием IP)
        try:
            my_role = sync_mod.get_pc_role(self.store)
            my_node = sync_mod.get_pc_node_name(self.store).strip()
        except Exception:
            my_role = "master"
            my_node = socket.gethostname() or "PC-MAIN"

        is_master = (my_role == "master")
        real_hostname = socket.gethostname().strip()
        real_ip = getattr(self, "_cached_real_ip", None)
        if not real_ip:
            real_ip = "127.0.0.1"
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.settimeout(0.05)
                s.connect(("8.8.8.8", 80))
                real_ip = s.getsockname()[0]
                s.close()
            except Exception:
                try:
                    real_ip = socket.gethostbyname(real_hostname)
                except Exception:
                    real_ip = "127.0.0.1"
            self._cached_real_ip = real_ip

        sync_folder = sync_mod.get_sync_folder(self.store)
        heartbeats = sync_mod.read_pc_heartbeats(sync_folder)
        if is_master and force_probe:
            sync_mod.register_worker_heartbeats(heartbeats.values())
        self.store.reload_points()
        location = self._refresh_workstation_point()
        cur_pt_id = location.point_id
        self.devices_tree.clear()

        remote_ips_to_probe = []

        # The worker's local roster is not the Master's point directory. Join
        # by point ID only, never by name or index; do not write assignments.
        catalog = None if is_master else sync_mod.master_point_catalog(self.store)
        local_by_id = {str(row["id"]).casefold(): row for row in self.store.points}
        point_rows = catalog if catalog is not None else self.store.points
        self.devices_points_status.setVisible(not is_master)
        for btn in self._devices_point_buttons:
            btn.setEnabled(catalog is None)
            btn.setToolTip("Точки из общего справочника меняются на Мастер-ПК." if catalog is not None else "")
        for entry in point_rows:
            local = local_by_id.get(str(entry["id"]).casefold(), {})
            point = {**local, **entry}
            local_id = local.get("id")
            point_item = QTreeWidgetItem(self.devices_tree)
            point_item.setText(0, f"🏢  {point['id']} — {point['name']}")
            point_item.setText(1, point.get("address", "—"))
            point_item.setText(3, real_ip if point["id"] == cur_pt_id else point.get("ip", "—"))
            point_item.setData(0, Qt.UserRole, ("master_point" if catalog is not None else "point", local_id or point["id"]))

            f = point_item.font(0)
            f.setBold(True)
            f.setPointSize(f.pointSize() + 1)
            point_item.setFont(0, f)

            computers = self.store.list_computers(point_id=local_id) if local_id else []
            if (not is_master and point["id"] == cur_pt_id and not location.computer_id):
                # This PC is assigned here even without a matching local roster
                # row. Display live hardware, not another computer's bindings.
                computers = [{"id": None, "name": my_node}, *computers]

            if not computers and catalog is not None:
                point_item.setText(2, "Нет данных с ПК")
                continue
            if not computers:
                point_item.setText(2, "🔴  офлайн")
                point_item.setForeground(2, QBrush(QColor("#ef4444")))
                empty = QTreeWidgetItem(point_item)
                empty.setText(0, "    Нет компьютеров")
                empty.setForeground(0, QBrush(QColor("#64748b")))
                continue

            point_has_online_comp = False

            for comp in computers:
                c_item = QTreeWidgetItem(point_item)
                if comp["id"]:
                    c_item.setData(0, Qt.UserRole, ("computer", comp["id"]))
                cf = c_item.font(0)
                cf.setBold(True)
                c_item.setFont(0, cf)

                c_ip = (comp.get("ip") or "").strip()
                c_name = (comp.get("name") or "").strip()
                c_node = (comp.get("sync_node") or "").strip()
                hb_match = (
                    heartbeats.get(c_node.lower())
                    or heartbeats.get(c_name.lower())
                    or heartbeats.get(c_ip.lower())
                )
                is_local = comp["id"] is None or bool(location.computer_id and comp["id"] == location.computer_id)

                c_online = False

                if is_local:
                    c_online = True
                    point_has_online_comp = True
                    pc_name = (my_node if not is_master else c_name) or real_hostname
                    display_pc = f"{pc_name} ({real_hostname})" if real_hostname and real_hostname.casefold() != pc_name.casefold() else pc_name
                    role_badge = f"👑 Мастер-ПК · {comp.get('role', 'Основной оператор')}" if is_master else f"💻 Рабочий пост · {comp.get('role', 'Рабочее место')}"
                    c_item.setText(0, f"    💻  {display_pc}")
                    c_item.setText(1, role_badge)
                    c_item.setText(2, "🟢  онлайн")
                    c_item.setForeground(2, QBrush(QColor("#22c55e")))
                    c_item.setText(3, real_ip)
                    net_tag = f"HTTP :{sync_mod.DEFAULT_SYNC_PORT}" if is_master else "клиент HTTP"
                    c_item.setText(4, f"узел: {my_node} · {net_tag}")
                else:
                    if c_ip and c_ip not in ("—", ""):
                        remote_ips_to_probe.append(c_ip)
                    cached = self._remote_pc_cache.get(c_ip)
                    c_online = bool(cached[0]) if cached else False
                    lat = cached[1] if cached else None
                    latency_info = f" ({int(lat) if lat else '<1'} мс)" if c_online and lat is not None else ""

                    recent_sync_str = ""
                    if hb_match:
                        c_online = True
                        recent_sync_str = f"активен ({hb_match.get('_age_sec', 0):.0f}с назад)"
                    elif sync_folder:
                        inbox_file = sync_mod.inbox_path(sync_folder, point["id"])
                        if inbox_file.exists():
                            try:
                                mtime = inbox_file.stat().st_mtime
                                age_sec = time.time() - mtime
                                if age_sec < 86400:
                                    t_str = datetime.fromtimestamp(mtime).strftime("%H:%M")
                                    recent_sync_str = f"обмен по точке: {t_str}"
                            except Exception:
                                pass

                    if c_online:
                        point_has_online_comp = True
                        c_item.setText(0, f"    💻  {c_name}")
                        c_item.setText(1, f"{comp.get('role', 'Рабочий пост')} · подключён")
                        c_item.setText(2, f"🟢  онлайн{latency_info}")
                        c_item.setForeground(2, QBrush(QColor("#22c55e")))
                    else:
                        c_item.setText(0, f"    💻  {c_name}")
                        c_item.setText(1, f"{comp.get('role', 'Рабочий пост')} · не в сети")
                        c_item.setText(2, "🔴  офлайн")
                        c_item.setForeground(2, QBrush(QColor("#ef4444")))

                    c_item.setText(3, c_ip or "—")
                    extra_info = [f"узел: {comp.get('sync_node', '—')}"]
                    if recent_sync_str:
                        extra_info.append(recent_sync_str)
                    else:
                        extra_info.append("ожидание связи" if not c_online else "в сети")
                    c_item.setText(4, " · ".join(extra_info))

                # --- Принтеры ---
                printers = self.store.list_printers_for_computer(comp["id"]) if comp["id"] else []
                shown_pr_names = set()
                for pr in printers:
                    p_item = QTreeWidgetItem(c_item)
                    p_name = (pr.get("name") or "").strip()
                    shown_pr_names.add(p_name.lower())
                    p_ip = (pr.get("ip") or "").strip()
                    p_port = pr.get("port")
                    p_online = False
                    p_status_text = "🔴  офлайн"
                    p_status_color = QColor("#ef4444")

                    if is_local:
                        p_online = p_name.lower() in live_pr_names
                    elif hb_match:
                        p_online = p_name.lower() in {str(name).strip().lower()
                                                       for name in hb_match.get("printer_names") or []}
                    if p_online:
                        p_status_text = "🟢  онлайн"
                        p_status_color = QColor("#22c55e")
                    elif is_local or c_online:
                        p_status_text = "Не подтверждён"
                        p_status_color = QColor("#a66414")

                    p_item.setText(0, f"        🖨  {p_name}")
                    p_item.setText(1, f"язык: {pr.get('lang', 'auto')}")
                    p_item.setText(2, p_status_text)
                    p_item.setForeground(2, QBrush(p_status_color))

                    target = p_ip or "USB"
                    if p_port and p_ip:
                        target = f"{p_ip}:{p_port}"
                    p_item.setText(3, target)
                    try:
                        from printer import get_active_template_spec
                        tpl_s = get_active_template_spec(store=self.store)
                        p_item.setText(4, f"шаблон: {tpl_s.get('template_name', 'По умолчанию')} ({int(tpl_s.get('w', 58))}×{int(tpl_s.get('h', 40))} мм · {tpl_s.get('dpi', 203)} DPI)")
                    except Exception:
                        p_item.setText(4, "макет из вкладки «Шаблоны»")
                    p_item.setData(0, Qt.UserRole, ("printer", pr["id"]))

                if not is_local and hb_match:
                    for hpn in (hb_match.get("printer_names") or []):
                        hpn_s = str(hpn).strip()
                        if hpn_s and hpn_s.lower() not in shown_pr_names:
                            shown_pr_names.add(hpn_s.lower())
                            p_item = QTreeWidgetItem(c_item)
                            p_item.setText(0, f"        🖨  {hpn_s}")
                            p_item.setText(1, "удалённый ПК · по сети")
                            p_item.setText(2, "🟢  онлайн")
                            p_item.setForeground(2, QBrush(QColor("#22c55e")))
                            p_item.setText(3, c_ip or "USB")
                            p_item.setText(4, "обнаружен на рабочем ПК")

                if is_local:
                    for lp in live_printers:
                        lp_name = (lp.get("name") or "").strip()
                        if lp_name and lp_name.lower() not in shown_pr_names and not any(
                            lp_name.lower() in sn or sn in lp_name.lower() for sn in shown_pr_names
                        ):
                            p_item = QTreeWidgetItem(c_item)
                            p_item.setText(0, f"        🖨  {lp_name}")
                            p_item.setText(1, f"язык: {lp.get('lang', 'auto')} · найден на ПК")
                            p_item.setText(2, "🟢  онлайн")
                            p_item.setForeground(2, QBrush(QColor("#22c55e")))
                            p_item.setText(3, lp.get("port", "USB"))
                            p_item.setText(4, "подключён сейчас")

                # --- Сканеры ---
                scanners = self.store.list_scanners_for_computer(comp["id"]) if comp["id"] else []
                shown_sc_names = set()
                for sc in scanners:
                    s_item = QTreeWidgetItem(c_item)
                    sc_name = (sc.get("name") or "").strip()
                    shown_sc_names.add(sc_name.lower())
                    sc_enabled = bool(sc.get("enabled", True))
                    sc_type = str(sc.get("connect_type") or "usb-hid").lower()
                    com_port = (sc.get("com_port") or "").upper().rstrip(":")
                    sc_ip = (sc.get("ip") or "").strip()
                    sc_port = sc.get("port")
                    s_status_text = "🔴  отключён"
                    s_status_color = QColor("#ef4444")

                    if sc_enabled:
                        confirmed = False
                        if is_local:
                            if sc_type in ("usb-com", "bt-spp"):
                                confirmed = (com_port in live_sc_ports
                                             or active_readers.get(com_port.casefold()) is True)
                            elif sc_type == "tcp":
                                endpoint = f"{sc_ip}:{sc_port or 9100}".casefold()
                                confirmed = bool(sc_ip) and active_readers.get(endpoint) is True
                            else:
                                confirmed = sc_name.casefold() in live_hid_names
                        elif hb_match:
                            reported = {str(name).strip().casefold() for name in hb_match.get("scanner_names") or []}
                            confirmed = sc_name.casefold() in reported
                            if com_port:
                                confirmed = confirmed or any(value.endswith(f"({com_port.casefold()})")
                                                             for value in reported)
                        if confirmed:
                            s_status_text = "🟢  активен"
                            s_status_color = QColor("#22c55e")
                        elif is_local or c_online:
                            s_status_text = "Не подтверждён"
                            s_status_color = QColor("#a66414")

                    s_item.setText(0, f"        📡  {sc_name}")
                    s_item.setText(1, f"Тип подключения: {sc.get('connect_type', 'USB-HID')}")
                    s_item.setText(2, s_status_text)
                    s_item.setForeground(2, QBrush(s_status_color))

                    if sc_type in ("usb-com", "bt-spp") and com_port:
                        target = com_port
                    elif sc_type == "tcp" and sc_ip:
                        target = f"{sc_ip}:{sc_port or 9100}"
                    else:
                        target = "USB-HID (клавиатура)"
                    s_item.setText(3, target)

                    if sc.get("printer_id"):
                        printer_name = "—"
                        for pr in printers:
                            if pr["id"] == sc["printer_id"]:
                                printer_name = pr["name"]
                                break
                        s_item.setText(4, f"→ {printer_name}")
                    else:
                        s_item.setText(4, "принтер не назначен")

                    s_item.setData(0, Qt.UserRole, ("scanner", sc["id"]))

                if not is_local and hb_match:
                    hb_sc_list = list(hb_match.get("scanner_names") or [])
                    for hsn in hb_sc_list:
                        hsn_s = str(hsn).strip()
                        scanner_label = hsn_s.lower()
                        scanner_name = scanner_label.rsplit(" (", 1)[0]
                        if hsn_s and scanner_label not in shown_sc_names and scanner_name not in shown_sc_names:
                            shown_sc_names.add(hsn_s.lower())
                            s_item = QTreeWidgetItem(c_item)
                            s_item.setText(0, f"        📡  {hsn_s}")
                            s_item.setText(1, "удалённый ПК · по сети")
                            s_item.setText(2, "🟢  активен")
                            s_item.setForeground(2, QBrush(QColor("#22c55e")))
                            s_item.setText(3, c_ip or "USB")
                            s_item.setText(4, "подключён на рабочем ПК")

                if is_local:
                    for ls in live_scanners:
                        ls_name = (ls.get("name") or "").strip()
                        if ls_name and ls_name.lower() not in shown_sc_names and not any(
                            ls_name.lower() in sn or sn in ls_name.lower() for sn in shown_sc_names
                        ):
                            s_item = QTreeWidgetItem(c_item)
                            s_item.setText(0, f"        📡  {ls_name}")
                            s_item.setText(1, f"Тип подключения: {ls.get('connect_type', 'USB-HID')} · найден на ПК")
                            s_item.setText(2, "🟢  активен")
                            s_item.setForeground(2, QBrush(QColor("#22c55e")))
                            s_item.setText(3, ls.get("device") or "USB")
                            s_item.setText(4, "подключён сейчас")

                if force_probe and not is_local and hb_match:
                    c_item.setExpanded(True)

            # Итоговый статус точки в дереве (только зелёный или красный)
            if point_has_online_comp:
                point_item.setText(2, "🟢  онлайн")
                point_item.setForeground(2, QBrush(QColor("#22c55e")))
                point_item.setExpanded(True)
            else:
                point_item.setText(2, "🔴  офлайн")
                point_item.setForeground(2, QBrush(QColor("#ef4444")))

        # Запускаем фоновый опрос удалённых ПК без блокировки интерфейса
        if remote_ips_to_probe:
            self._start_async_remote_pc_probe(remote_ips_to_probe, force=force_probe)
    def _devices_on_selection(self):
        items = self.devices_tree.selectedItems()
        if not items:
            return
        data = items[0].data(0, Qt.UserRole)
        if not data:
            return
        # Ничего не делаем — просто выделение

    def _devices_edit_item(self, item):
        if item is None:
            return
        data = item.data(0, Qt.UserRole)
        if not data:
            return

        kind, obj_id = data

        if kind == "master_point":
            self.toast.show_message("Эта точка задаётся на Мастер-ПК. Выбрать точку для этого ПК можно в «Синхронизация».", "info")
            return
        if kind == "point":
            point = self.store.get_point(obj_id)
            if not point:
                return
            dlg = EditPointDialog(point, self)
            if dlg.exec() == EditPointDialog.Accepted and dlg.result_data:
                r = self.store.update_point(obj_id, **dlg.result_data)
                if r["ok"]:
                    self.toast.show_message(r["info"], "ok")
                    self._refresh_devices()
                else:
                    self.toast.show_message(f"Ошибка: {r['info']}", "err")

        elif kind == "computer":
            comp = self.store.get_computer(obj_id)
            if not comp:
                return
            point = self.store.get_point(comp["point_id"]) or {}
            dlg = EditComputerDialog(comp, point.get("name", ""), self)
            if dlg.exec() != EditComputerDialog.Accepted or not dlg.result_data:
                return
            if dlg.result_data.get("action") == "delete":
                r = self.store.delete_computer(obj_id)
            else:
                r = self.store.update_computer(obj_id, **dlg.result_data)
            if r["ok"]:
                self.toast.show_message(r["info"], "ok")
                self._refresh_devices()
            else:
                self.toast.show_message(f"Ошибка: {r['info']}", "err")

        elif kind == "printer":
            pr = self.store.get_printer(obj_id)
            if not pr:
                return
            comp = self.store.get_computer(pr["computer_id"]) or {}
            dlg = EditPrinterDialog(pr, comp.get("name", ""), self)
            if dlg.exec() != EditPrinterDialog.Accepted or not dlg.result_data:
                return
            if dlg.result_data.get("action") == "delete":
                r = self.store.delete_printer(obj_id)
            else:
                r = self.store.update_printer(obj_id, **dlg.result_data)
            if r["ok"]:
                self.toast.show_message(r["info"], "ok")
                self._refresh_devices()
            else:
                self.toast.show_message(f"Ошибка: {r['info']}", "err")

        elif kind == "scanner":
            sc = self.store.get_scanner(obj_id)
            if not sc:
                return
            comp = self.store.get_computer(sc["computer_id"]) or {}
            printers = self.store.list_printers_for_computer(sc["computer_id"])
            dlg = EditScannerDialog(sc, comp.get("name", ""), printers, self)
            if dlg.exec() != EditScannerDialog.Accepted or not dlg.result_data:
                return
            if dlg.result_data.get("action") == "delete":
                r = self.store.delete_scanner(obj_id)
            else:
                r = self.store.update_scanner(obj_id, **dlg.result_data)
            if r["ok"]:
                self.toast.show_message(r["info"] + " · На этом ПК изменения вступят в силу после перезапуска.", "ok")
                self._refresh_devices()
            else:
                self.toast.show_message(f"Ошибка: {r['info']}", "err")

    def _devices_get_selected(self):
        items = self.devices_tree.selectedItems()
        if not items:
            return (None, None)
        data = items[0].data(0, Qt.UserRole)
        if not data:
            return (None, None)
        return data

    def _devices_delete_point(self):
        kind, point_id = self._devices_get_selected()
        if kind != "point":
            self.toast.show_message("Выберите точку в дереве", "warn")
            return
        point = self.store.get_point(point_id)
        if not point:
            return
        if point_id == self.store.current_point or len(self.store.points) <= 1:
            self.toast.show_message("Нельзя удалить текущую или последнюю точку", "warn")
            return
        answer = QMessageBox.question(
            self, "Удаление точки",
            f"Удалить точку «{point_id} — {point['name']}»?\n\n"
            "Все привязанные ПК, принтеры и сканеры будут удалены из списка.\n"
            "История операций и коды сохранятся.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        result = self.store.delete_point(point_id)
        self.toast.show_message(result["info"], "ok" if result["ok"] else "err")
        if result["ok"]:
            self._refresh_devices()
            if hasattr(self, "points_tree"):
                self._refresh_points()

    def _devices_add_point(self):
        """Добавление новой рабочей точки (склада / поста) в разделе «Точки и ПК»."""
        existing_ids = {str(p.get("id") or "").upper() for p in (self.store.points or [])}
        next_num = 1
        while f"T-{next_num:02d}" in existing_ids:
            next_num += 1
        suggested_id = f"T-{next_num:02d}"

        dlg = QDialog(self)
        dlg.setWindowTitle("Dotmark · Новая рабочая точка")
        dlg.setMinimumWidth(420)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        hdr = QLabel("Добавление новой точки / поста")
        hdr.setStyleSheet("font-size: 16px; font-weight: 700;")
        lay.addWidget(hdr)

        form_card = QFrame()
        form_card.setObjectName("card")
        fg = QGridLayout(form_card)
        fg.setContentsMargins(14, 12, 14, 12)
        fg.setSpacing(10)

        ed_id = QLineEdit(suggested_id)
        ed_name = QLineEdit(f"Пост упаковки {next_num:02d}")
        ed_addr = QLineEdit("")
        ed_addr.setPlaceholderText("Например: Склад 2, Линия Б")

        fg.addWidget(QLabel("Код точки (ID):"), 0, 0)
        fg.addWidget(ed_id, 0, 1)
        fg.addWidget(QLabel("Название:"), 1, 0)
        fg.addWidget(ed_name, 1, 1)
        fg.addWidget(QLabel("Расположение / адрес:"), 2, 0)
        fg.addWidget(ed_addr, 2, 1)
        lay.addWidget(form_card)

        btns = QHBoxLayout()
        btns.addStretch(1)
        b_cancel = QPushButton("Отмена")
        b_cancel.clicked.connect(dlg.reject)
        b_ok = QPushButton("➕ Создать точку")
        b_ok.setProperty("primary", True)
        btns.addWidget(b_cancel)
        btns.addWidget(b_ok)
        lay.addLayout(btns)

        def _create():
            pid = ed_id.text().strip().upper()
            pname = ed_name.text().strip()
            paddr = ed_addr.text().strip()
            if not pid or not pname:
                QMessageBox.warning(dlg, "Внимание", "Укажите код точки и её название.")
                return
            if pid in existing_ids:
                QMessageBox.warning(dlg, "Дубликат", f"Точка с кодом «{pid}» уже существует.")
                return
            try:
                if hasattr(self.store, "create_point"):
                    res = self.store.create_point(id=pid, name=pname, address=paddr)
                    ok = res.get("ok", True) if isinstance(res, dict) else True
                    err_info = res.get("info", "") if isinstance(res, dict) else ""
                else:
                    import db
                    with db.get_conn() as conn:
                        conn.execute(
                            "INSERT INTO points (id, name, address) VALUES (?, ?, ?)",
                            (pid, pname, paddr),
                        )
                        conn.commit()
                    ok, err_info = True, ""
                if ok:
                    self.toast.show_message(f"Точка «{pid} — {pname}» создана", "ok")
                    self._refresh_devices()
                    dlg.accept()
                else:
                    QMessageBox.warning(dlg, "Ошибка", err_info or "Не удалось создать точку")
            except Exception as e:
                QMessageBox.warning(dlg, "Ошибка", f"Не удалось создать точку: {e}")

        b_ok.clicked.connect(_create)
        dlg.exec()

    def _devices_add_computer(self):
        kind, obj_id = self._devices_get_selected()

        if kind == "master_point" and not self.store.get_point(obj_id):
            self.toast.show_message("Этот справочник пришёл с Мастер-ПК. ПК к этой точке добавляют на мастере.", "info")
            return
        if kind in ("point", "master_point"):
            point_id = obj_id
        elif kind == "computer":
            comp = self.store.get_computer(obj_id)
            point_id = comp["point_id"] if comp else None
        else:
            point_id = None

        if not point_id:
            self.toast.show_message("Выберите точку или ПК в дереве", "warn")
            return

        point = self.store.get_point(point_id) or {}

        empty = {"name": "ПК-01", "ip": "", "role": "Основной оператор",
                 "sync_enabled": True, "online": True}
        dlg = EditComputerDialog(empty, point.get("name", ""), self)
        if dlg.exec() != EditComputerDialog.Accepted or not dlg.result_data:
            return

        r = self.store.create_computer(
            point_id=point_id,
            name=dlg.result_data["name"],
            ip=dlg.result_data["ip"],
            role=dlg.result_data["role"],
            sync_node=dlg.result_data.get("sync_node", ""),
            sync_enabled=dlg.result_data.get("sync_enabled", True),
            online=dlg.result_data.get("online", True),
        )
        if r["ok"]:
            self.toast.show_message(r["info"], "ok")
            self._refresh_devices()
        else:
            self.toast.show_message(f"Ошибка: {r['info']}", "err")

    def _devices_add_printer(self):
        kind, obj_id = self._devices_get_selected()

        if kind == "computer":
            computer_id = obj_id
        elif kind == "printer":
            pr = self.store.get_printer(obj_id)
            computer_id = pr["computer_id"] if pr else None
        elif kind == "scanner":
            sc = self.store.get_scanner(obj_id)
            computer_id = sc["computer_id"] if sc else None
        else:
            computer_id = None

        if not computer_id:
            self.toast.show_message("Выберите компьютер в дереве", "warn")
            return

        comp = self.store.get_computer(computer_id) or {}

        real_printers = [
            (pr.get("name", "") if isinstance(pr, dict) else str(pr))
            for pr in (list_printers() or [])
        ]
        real_printers = [n for n in real_printers if n]
        def_pr = default_printer()
        if isinstance(def_pr, dict):
            def_pr = def_pr.get("name", "")
        default_pr_name = def_pr or (real_printers[0] if real_printers else "Принтер этикеток")
        empty = {"name": default_pr_name, "ip": "", "port": 9100,
                 "lang": "auto", "width_mm": 58, "height_mm": 40,
                 "dpi": 203, "copies": 1, "online": True}
        dlg = EditPrinterDialog(empty, comp.get("name", ""), self)
        if dlg.exec() != EditPrinterDialog.Accepted or not dlg.result_data:
            return

        r = self.store.create_printer(
            computer_id=computer_id,
            name=dlg.result_data["name"],
            ip=dlg.result_data["ip"],
            port=dlg.result_data["port"],
            lang=dlg.result_data["lang"],
            width_mm=dlg.result_data["width_mm"],
            height_mm=dlg.result_data["height_mm"],
            dpi=dlg.result_data["dpi"],
            copies=dlg.result_data["copies"],
            online=dlg.result_data["online"],
        )
        if r["ok"]:
            self.toast.show_message(r["info"], "ok")
            self._refresh_devices()
        else:
            self.toast.show_message(f"Ошибка: {r['info']}", "err")

    def _devices_add_scanner(self):
        kind, obj_id = self._devices_get_selected()

        if kind == "computer":
            computer_id = obj_id
        elif kind == "scanner":
            sc = self.store.get_scanner(obj_id)
            computer_id = sc["computer_id"] if sc else None
        elif kind == "printer":
            pr = self.store.get_printer(obj_id)
            computer_id = pr["computer_id"] if pr else None
        else:
            computer_id = None

        if not computer_id:
            self.toast.show_message("Выберите компьютер в дереве", "warn")
            return

        comp = self.store.get_computer(computer_id) or {}
        printers = self.store.list_printers_for_computer(computer_id)

        empty = {"name": "Сканер M1", "operator": "",
                 "connect_type": "usb", "com_port": "", "bt_address": "",
                 "ip": "", "port": 9100, "printer_id": None, "enabled": True}
        dlg = EditScannerDialog(empty, comp.get("name", ""), printers, self)
        if dlg.exec() != EditScannerDialog.Accepted or not dlg.result_data:
            return

        r = self.store.create_scanner(
            computer_id=computer_id,
            name=dlg.result_data["name"],
            operator=dlg.result_data.get("operator", ""),
            printer_id=dlg.result_data.get("printer_id"),
            connect_type=dlg.result_data["connect_type"],
            com_port=dlg.result_data.get("com_port", ""),
            bt_address=dlg.result_data.get("bt_address", ""),
            ip=dlg.result_data.get("ip", ""),
            port=dlg.result_data.get("port", 9100),
            enabled=dlg.result_data.get("enabled", True),
        )
        if r["ok"]:
            self.toast.show_message(r["info"] + " · На этом ПК изменения вступят в силу после перезапуска.", "ok")
            self._refresh_devices()
        else:
            self.toast.show_message(f"Ошибка: {r['info']}", "err")

    # ==================================================================
    # TEMPLATES
    # ==================================================================
    def _page_templates(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(12)

        head = QHBoxLayout()
        tt = QLabel("Шаблоны этикеток")
        tt.setObjectName("title")
        head.addWidget(tt)
        head.addStretch(1)

        btn_new = QPushButton("Новый шаблон")
        btn_new.clicked.connect(self._tpl_create)
        head.addWidget(btn_new)

        btn_copy = QPushButton("Копировать")
        btn_copy.setToolTip("Скопировать текущий макет, включая несохранённые правки, без привязок к GTIN")
        btn_copy.clicked.connect(self._tpl_copy)
        head.addWidget(btn_copy)

        btn_del = QPushButton("Удалить")
        btn_del.clicked.connect(self._tpl_delete)
        head.addWidget(btn_del)

        v.addLayout(head)

        row = QHBoxLayout()
        row.setSpacing(14)

        self.tpl_list = QTableWidget(0, 1)
        self.tpl_list.setHorizontalHeaderLabels(["Шаблон"])
        hh_l = self.tpl_list.horizontalHeader()
        hh_l.setSectionResizeMode(0, QHeaderView.Stretch)
        self.tpl_list.verticalHeader().setVisible(False)
        self.tpl_list.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tpl_list.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tpl_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.tpl_list.setShowGrid(False)
        self.tpl_list.setFixedWidth(216)
        self.tpl_list.itemSelectionChanged.connect(self._on_template_select)
        template_list = QVBoxLayout()
        template_list.setSpacing(8)
        self.tpl_category_filter = QComboBox()
        self.tpl_category_filter.setFixedWidth(216)
        self.tpl_category_filter.setAccessibleName("Фильтр категорий шаблонов")
        self.tpl_category_filter.currentIndexChanged.connect(self._filter_templates)
        template_list.addWidget(self.tpl_category_filter)
        self.tpl_search = QLineEdit()
        self.tpl_search.setPlaceholderText("Поиск макетов")
        self.tpl_search.setAccessibleName("Поиск макетов по названию или коду")
        self.tpl_search.setClearButtonEnabled(True)
        self.tpl_search.setFixedWidth(216)
        self.tpl_search.textChanged.connect(self._filter_templates)
        template_list.addWidget(self.tpl_search)
        template_list.addWidget(self.tpl_list, stretch=1)
        row.addLayout(template_list)

        center_col = QVBoxLayout()
        center_col.setSpacing(10)

        top_bar = QHBoxLayout()
        top_bar.setSpacing(10)
        top_bar.addWidget(QLabel("Название:"))
        self.tpl_name_edit = QLineEdit()
        self.tpl_name_edit.setMinimumWidth(180)
        top_bar.addWidget(self.tpl_name_edit, stretch=1)

        btn_save = QPushButton("Сохранить шаблон")
        btn_save.setProperty("primary", True)
        btn_save.clicked.connect(self._tpl_save)
        top_bar.addWidget(btn_save)

        btn_bind_pkg = self.tpl_bind_button = QPushButton("Привязать к заказу")
        btn_bind_pkg.setToolTip("Привязать макет к заказу, в том числе уже назначенному рабочему ПК")
        btn_bind_pkg.clicked.connect(self._tpl_bind_to_package)
        top_bar.addWidget(btn_bind_pkg)

        btn_bind_gtin = QPushButton("Привязки GTIN")
        btn_bind_gtin.setToolTip("Назначить этот макет одному или нескольким полным GTIN")
        btn_bind_gtin.clicked.connect(self._tpl_bind_gtin)
        top_bar.addWidget(btn_bind_gtin)
        center_col.addLayout(top_bar)

        category_bar = QHBoxLayout()
        category_bar.setSpacing(10)
        category_bar.addWidget(QLabel("Категория:"))
        self.tpl_category_edit = QComboBox()
        self.tpl_category_edit.setAccessibleName("Категория выбранного шаблона")
        self.tpl_category_edit.setMinimumWidth(210)
        self.tpl_category_edit.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tpl_category_edit.setEnabled(False)
        self.tpl_category_edit.activated.connect(self._tpl_set_category)
        category_bar.addWidget(self.tpl_category_edit)
        category_bar.addStretch(1)
        center_col.addLayout(category_bar)

        center_col.addWidget(self._build_template_tab("combined"))

        # Предпросмотр этикетки с панелью настройки шрифтов, стиля и сетки сверху — в центре экрана
        center_col.addWidget(self._build_template_preview(), stretch=1)

        row.addLayout(center_col, stretch=1)
        v.addLayout(row, stretch=1)

        return w

    def _build_template_tab(self, tab_key: str) -> QWidget:
        tab = QWidget()
        v = QVBoxLayout(tab)
        v.setContentsMargins(12, 8, 12, 8)
        v.setSpacing(6)

        size_row = QHBoxLayout()
        size_row.setSpacing(8)

        size_row.addWidget(QLabel("Ширина:"))
        w_spin = QDoubleSpinBox()
        w_spin.setRange(10, 500)
        w_spin.setDecimals(0)
        w_spin.setSuffix(" мм")
        w_spin.setValue(58)
        w_spin.setFixedWidth(110)
        w_spin.valueChanged.connect(self._tpl_refresh_preview)
        size_row.addWidget(w_spin)

        size_row.addWidget(QLabel("Высота:"))
        h_spin = QDoubleSpinBox()
        h_spin.setRange(10, 500)
        h_spin.setDecimals(0)
        h_spin.setSuffix(" мм")
        h_spin.setValue(40)
        h_spin.setFixedWidth(110)
        h_spin.valueChanged.connect(self._tpl_refresh_preview)
        size_row.addWidget(h_spin)

        size_row.addSpacing(16)
        size_row.addWidget(QLabel("DPI:"))
        dpi_combo = QComboBox()
        dpi_combo.addItems(["203", "300", "600"])
        dpi_combo.setFixedWidth(85)
        dpi_combo.currentIndexChanged.connect(self._tpl_refresh_preview)
        size_row.addWidget(dpi_combo)

        orientation = QComboBox()
        orientation.addItems(["Альбомная", "Книжная"])
        orientation.setAccessibleName("Ориентация этикетки")
        orientation.setToolTip("Повернуть весь макет вместе с полями и поменять ширину и высоту местами.")
        orientation.activated.connect(lambda index: self._tpl_set_orientation(tab_key, index))
        size_row.addWidget(orientation)

        size_row.addStretch(1)
        hint_lbl = QLabel("Выберите поле на этикетке, чтобы изменить шрифт и положение")
        hint_lbl.setObjectName("caption")
        hint_lbl.setWordWrap(True)
        size_row.addWidget(hint_lbl)
        v.addLayout(size_row)

        # Скрытая модель таблицы полей для хранения данных шаблона без загромождения центра экрана
        t = QTableWidget(0, 7, tab)
        t.setVisible(False)
        t.itemChanged.connect(lambda _: self._tpl_refresh_preview())
        t.itemSelectionChanged.connect(lambda tk=tab_key, tbl=t: self._tpl_on_table_row_selected(tk, tbl))

        if not hasattr(self, "_tpl_tab_widgets"):
            self._tpl_tab_widgets = {}
        self._tpl_tab_widgets[tab_key] = {
            "w": w_spin, "h": h_spin, "dpi": dpi_combo, "fields": t, "orientation": orientation,
        }
        return tab

    def _refresh_templates(self):
        category = self.tpl_category_filter.currentData()
        selected = getattr(self, "_current_tpl_code", "")
        self.tpl_list.blockSignals(True)
        try:
            self.tpl_list.setRowCount(0)
            tpls = self.store.list_templates()
            for tpl in tpls:
                r = self.tpl_list.rowCount()
                self.tpl_list.insertRow(r)
                item = cell(tpl["name"])
                item.setData(Qt.UserRole, tpl["code"])
                item.setData(Qt.UserRole + 1, tpl["category"])
                item.setToolTip(tpl["category"] or "Без категории")
                self.tpl_list.setItem(r, 0, item)
            if tpls:
                row = next((i for i, tpl in enumerate(tpls) if tpl["code"] == selected), 0)
                self.tpl_list.selectRow(row)
        finally:
            self.tpl_list.blockSignals(False)

        if tpls:
            self._on_template_select()
        else:
            self._current_tpl_code = self._tpl_loaded_code = ""
            self._tpl_baseline = None
            self._tpl_source_config = {}
            self.tpl_name_edit.clear()
            self._fill_template_tab("combined", {})

        self._refresh_template_categories(category)
        self._filter_templates()
        self._tpl_refresh_catalog()

    def _template_categories(self):
        categories = {"одежда": "Одежда", "обувь": "Обувь"}
        for row in range(self.tpl_list.rowCount()):
            category = self.tpl_list.item(row, 0).data(Qt.UserRole + 1)
            if category:
                categories.setdefault(category.casefold(), category)
        return sorted(categories.values(), key=str.casefold)

    def _refresh_template_categories(self, selected):
        combo = self.tpl_category_filter
        previous = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem("Все категории", None)
            for category in self._template_categories():
                combo.addItem(category, category)
            combo.addItem("Без категории", "")
            combo.setCurrentIndex(max(0, combo.findData(selected)) if selected is not None else 0)
        finally:
            combo.blockSignals(previous)

        editor = self.tpl_category_edit
        previous = editor.blockSignals(True)
        try:
            editor.clear()
            editor.addItem("Без категории", "")
            for category in self._template_categories():
                editor.addItem(category, category)
            editor.insertSeparator(editor.count())
            editor.addItem("+ Новая категория…")
            self._sync_template_category_editor()
        finally:
            editor.blockSignals(previous)

    def _sync_template_category_editor(self):
        rows = self.tpl_list.selectionModel().selectedRows()
        item = self.tpl_list.item(rows[0].row(), 0) if rows else None
        category = item.data(Qt.UserRole + 1) if item is not None else ""
        self.tpl_category_edit.setCurrentIndex(max(0, self.tpl_category_edit.findData(category)))
        self.tpl_category_edit.setEnabled(bool(item is not None and not self.tpl_list.isRowHidden(item.row())))

    def _tpl_set_category(self, index):
        rows = self.tpl_list.selectionModel().selectedRows()
        if not rows or self.tpl_list.isRowHidden(rows[0].row()):
            self._sync_template_category_editor()
            return
        item = self.tpl_list.item(rows[0].row(), 0)
        current = item.data(Qt.UserRole + 1)
        category = self.tpl_category_edit.itemData(index)
        if category is None:
            while True:
                name, ok = QInputDialog.getText(self, "Новая категория", "Название категории:")
                if not ok:
                    self._sync_template_category_editor()
                    return
                name = name.strip()
                if name and name.casefold() not in {"все категории", "без категории", "+ новая категория…"}:
                    break
                QMessageBox.warning(self, "Ввод данных", "Введите название новой категории.")
            category = next((value for value in self._template_categories()
                             if value.casefold() == name.casefold()), name)

        if category == current:
            self._sync_template_category_editor()
            return
        result = self.store.set_template_category(item.data(Qt.UserRole), category)
        if not result["ok"]:
            self.toast.show_message(result["info"], "err")
            self._sync_template_category_editor()
            return
        item.setData(Qt.UserRole + 1, category)
        item.setToolTip(category or "Без категории")
        selected_filter = None if self.tpl_category_filter.currentData() is None else category
        self._refresh_template_categories(selected_filter)
        self._filter_templates()

    def _filter_templates(self):
        category = self.tpl_category_filter.currentData()
        query = self.tpl_search.text().strip().casefold()
        for row in range(self.tpl_list.rowCount()):
            item = self.tpl_list.item(row, 0)
            title = item.text().casefold()
            code = str(item.data(Qt.UserRole)).casefold()
            wrong_category = category is not None and item.data(Qt.UserRole + 1) != category
            self.tpl_list.setRowHidden(row, wrong_category or (query not in title and query not in code))
        self._sync_template_category_editor()

    def _on_template_select(self):
        self._sync_template_category_editor()
        rows = self.tpl_list.selectionModel().selectedRows()
        if not rows:
            return
        code = self.tpl_list.item(rows[0].row(), 0).data(Qt.UserRole)
        tpl = self.store.get_template(code)
        if not tpl:
            return
        loaded_code = getattr(self, "_tpl_loaded_code", "")
        if self._tpl_has_draft():
            if code == loaded_code:
                return  # Refresh of the list must not reload the live editor.
            self._tpl_drafts[loaded_code] = (
                self.tpl_name_edit.text(), self._collect_all_config(), self._tpl_baseline,
            )

        self._current_tpl_code = self._tpl_loaded_code = code
        draft = self._tpl_drafts.pop(code, None)
        name, config, baseline = draft if draft else (tpl["name"], tpl.get("config") or {}, None)
        self._tpl_source_config = config
        self.tpl_name_edit.setText(name)
        self._fill_template_tab("combined", config.get("combined", {}))
        self._tpl_baseline = baseline if draft else (name.strip(), self._collect_all_config())
        self._tpl_refresh_preview()

    def _tpl_has_draft(self):
        baseline = getattr(self, "_tpl_baseline", None)
        return baseline is not None and (self.tpl_name_edit.text().strip(), self._collect_all_config()) != baseline

    def _fill_template_tab(self, tab_key: str, tab_cfg: dict):
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return

        t = widgets["fields"]
        t.blockSignals(True)
        widgets["w"].blockSignals(True)
        widgets["h"].blockSignals(True)

        try:
            widgets["w"].setValue(float(tab_cfg.get("w", 58)))
            widgets["h"].setValue(float(tab_cfg.get("h", 40)))
            widgets["dpi"].setCurrentText(str(tab_cfg.get("dpi", 203)))

            t.setRowCount(0)
            for f in tab_cfg.get("fields", []):
                r = t.rowCount()
                t.insertRow(r)

                name = f.get("name", "")
                is_dm = (name == "dataMatrix")

                item_name = QTableWidgetItem(name)
                item_name.setFlags(item_name.flags() & ~Qt.ItemIsEditable)
                # Preserve fields not editable by this version when the layout is saved.
                item_name.setData(Qt.UserRole, dict(f))
                t.setItem(r, 0, item_name)

                t.setItem(r, 1, QTableWidgetItem(f.get("label", "")))

                chk = QCheckBox()
                chk.setChecked(bool(f.get("required")))
                wrap_chk = QWidget()
                wl = QHBoxLayout(wrap_chk)
                wl.setContentsMargins(0, 0, 0, 0)
                wl.addWidget(chk)
                wl.setAlignment(Qt.AlignCenter)
                t.setCellWidget(r, 2, wrap_chk)

                spin_font = QSpinBox()
                spin_font.setRange(6, 40)
                spin_font.setValue(int(f.get("font_size", 12)))
                spin_font.setAlignment(Qt.AlignCenter)
                if is_dm:
                    spin_font.setEnabled(False)
                    spin_font.setValue(0)
                spin_font.valueChanged.connect(self._tpl_refresh_preview)
                t.setCellWidget(r, 3, spin_font)

                spin_size = QDoubleSpinBox()
                spin_size.setRange(0, 200)
                spin_size.setDecimals(1)
                spin_size.setSuffix(" мм")
                spin_size.setValue(float(f.get("size", 20)))
                spin_size.setAlignment(Qt.AlignCenter)
                if not is_dm:
                    spin_size.setEnabled(False)
                    spin_size.setValue(0)
                spin_size.valueChanged.connect(self._tpl_refresh_preview)
                t.setCellWidget(r, 4, spin_size)

                xy_text = f"X:{f.get('x', 0)} Y:{f.get('y', 0)}"
                item_xy = QTableWidgetItem(xy_text)
                item_xy.setFlags(item_xy.flags() & ~Qt.ItemIsEditable)
                t.setItem(r, 5, item_xy)

                btn_rm = QPushButton("×")
                btn_rm.setFixedSize(28, 24)
                btn_rm.setStyleSheet(
                    "color:#ef4444; border:none; font-weight:700; "
                    "font-size:16px; padding:0; background:transparent;"
                )
                btn_rm.setCursor(Qt.PointingHandCursor)
                btn_rm.clicked.connect(
                    lambda _, k=tab_key, rr=r: self._tpl_remove_field(k, rr)
                )
                wrap_rm = QWidget()
                wl2 = QHBoxLayout(wrap_rm)
                wl2.setContentsMargins(0, 0, 0, 0)
                wl2.addWidget(btn_rm)
                wl2.setAlignment(Qt.AlignCenter)
                t.setCellWidget(r, 6, wrap_rm)

            t.resizeRowsToContents()
        finally:
            t.blockSignals(False)
            widgets["w"].blockSignals(False)
            widgets["h"].blockSignals(False)


    def _current_template(self):
        rows = self.tpl_list.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.tpl_list.item(rows[0].row(), 0)
        return self.store.get_template(item.data(Qt.UserRole)) if item else None

    def _tpl_insert_field(self, tab_key: str, name: str, x: int = 0, y: int = 0,
                          label: str = "", *, static_text: bool = False):
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]

        r = t.rowCount()
        t.insertRow(r)

        is_dm = (name == "dataMatrix")

        item_name = QTableWidgetItem(name)
        item_name.setFlags(item_name.flags() & ~Qt.ItemIsEditable)
        t.setItem(r, 0, item_name)
        if static_text:
            item_name.setData(Qt.UserRole, {"static_text": True})
        t.setItem(r, 1, QTableWidgetItem(label or name))

        chk = QCheckBox()
        wrap_chk = QWidget()
        wl = QHBoxLayout(wrap_chk)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.addWidget(chk)
        wl.setAlignment(Qt.AlignCenter)
        t.setCellWidget(r, 2, wrap_chk)

        spin_font = QSpinBox()
        spin_font.setRange(6, 40)
        spin_font.setValue(12)
        spin_font.setAlignment(Qt.AlignCenter)
        if is_dm:
            spin_font.setEnabled(False)
            spin_font.setValue(0)
        spin_font.valueChanged.connect(self._tpl_refresh_preview)
        t.setCellWidget(r, 3, spin_font)

        spin_size = QDoubleSpinBox()
        spin_size.setRange(0, 200)
        spin_size.setDecimals(1)
        spin_size.setSuffix(" мм")
        spin_size.setValue(20 if is_dm else 0)
        spin_size.setAlignment(Qt.AlignCenter)
        if not is_dm:
            spin_size.setEnabled(False)
        spin_size.valueChanged.connect(self._tpl_refresh_preview)
        t.setCellWidget(r, 4, spin_size)

        item_xy = QTableWidgetItem(f"X:{x} Y:{y}")
        item_xy.setFlags(item_xy.flags() & ~Qt.ItemIsEditable)
        t.setItem(r, 5, item_xy)

        btn_rm = QPushButton("×")
        btn_rm.setFixedSize(28, 24)
        btn_rm.setStyleSheet(
            "color:#ef4444; border:none; font-weight:700; "
            "font-size:16px; padding:0; background:transparent;"
        )
        btn_rm.setCursor(Qt.PointingHandCursor)
        btn_rm.clicked.connect(
            lambda _, k=tab_key, rr=r: self._tpl_remove_field(k, rr)
        )
        wrap_rm = QWidget()
        wl2 = QHBoxLayout(wrap_rm)
        wl2.setContentsMargins(0, 0, 0, 0)
        wl2.addWidget(btn_rm)
        wl2.setAlignment(Qt.AlignCenter)
        t.setCellWidget(r, 6, wrap_rm)

        t.resizeRowsToContents()
        self._tpl_refresh_preview()

    def _tpl_remove_field(self, tab_key: str, row_idx: int):
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if 0 <= row_idx < t.rowCount():
            t.removeRow(row_idx)
            self._tpl_refresh_preview()

    def _tpl_move_field(self, tab_key: str, direction: int):
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        rows = t.selectionModel().selectedRows()
        if not rows:
            return
        idx = rows[0].row()
        new_idx = idx + direction
        if new_idx < 0 or new_idx >= t.rowCount():
            return

        config = self._collect_all_config()[tab_key]
        fields = config["fields"]
        fields[idx], fields[new_idx] = fields[new_idx], fields[idx]
        self._fill_template_tab(tab_key, config)
        t.selectRow(new_idx)
        self._tpl_refresh_preview()


    def _collect_fields_from_table(self, tab_key: str) -> list:
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return []

        t = widgets["fields"]
        fields = []
        for r in range(t.rowCount()):
            name = t.item(r, 0).text() if t.item(r, 0) else ""
            label = t.item(r, 1).text() if t.item(r, 1) else ""

            wrap = t.cellWidget(r, 2)
            chk = wrap.findChild(QCheckBox) if wrap else None
            required = chk.isChecked() if chk else False

            spin_font = t.cellWidget(r, 3)
            font_size = 0 if name == "dataMatrix" else spin_font.value() if spin_font else 12

            spin_size = t.cellWidget(r, 4)
            size = None
            if name == "dataMatrix" and spin_size and spin_size.value() > 0:
                size = float(spin_size.value())

            xy_text = t.item(r, 5).text() if t.item(r, 5) else "X:0 Y:0"
            x, y = 0, 0
            try:
                parts = xy_text.split()
                x, y = (float(part.split(":", 1)[1]) for part in parts[:2])
                x = int(x) if x.is_integer() else x
                y = int(y) if y.is_integer() else y
            except Exception:
                pass

            if not name:
                continue

            extra = (
                t.item(r, 0).data(Qt.UserRole)
                if (t.item(r, 0) and isinstance(t.item(r, 0).data(Qt.UserRole), dict))
                else {}
            )
            field = {
                **extra,
                "name": name,
                "label": label,
                "required": required,
                "font_size": font_size,
                "bold": bool(extra.get("bold", False)),
                "italic": bool(extra.get("italic", False)),
                "line_spacing": float(extra.get("line_spacing") or 1.15),
                "width": extra.get("width"),
                "height": extra.get("height"),
                "x": x,
                "y": y,
            }
            if extra.get("static_text"):
                field["static_text"] = True
            if size is not None:
                field["size"] = size
            elif name == "dataMatrix":
                field.pop("size", None)
            fields.append(field)
        return fields


    def _update_field_position(self, tab_key: str, row_idx: int,
                                x: int, y: int):
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if row_idx < 0 or row_idx >= t.rowCount():
            return

        t.blockSignals(True)
        try:
            item = t.item(row_idx, 5)
            if item is None:
                item = QTableWidgetItem(f"X:{x} Y:{y}")
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                t.setItem(row_idx, 5, item)
            else:
                item.setText(f"X:{x} Y:{y}")
        finally:
            t.blockSignals(False)

    def _update_field_size(self, tab_key: str, row_idx: int, size_mm: float):
        """Обновить размер DataMatrix — через спинбокс колонки 4."""
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if row_idx < 0 or row_idx >= t.rowCount():
            return

        item = t.item(row_idx, 0)
        if item is not None:
            item.setData(Qt.UserRole, dict(item.data(Qt.UserRole) or {}, exact_dm_size=True))
        spin = t.cellWidget(row_idx, 4)
        if spin:
            spin.blockSignals(True)
            spin.setValue(float(size_mm))
            spin.blockSignals(False)

    def _update_field_font(self, tab_key: str, row_idx: int, font_size: int):
        """Обновить размер шрифта текстового поля."""
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if row_idx < 0 or row_idx >= t.rowCount():
            return

        spin = t.cellWidget(row_idx, 3)
        if spin:
            spin.blockSignals(True)
            spin.setValue(int(font_size))
            spin.blockSignals(False)
            self._tpl_update_font_badge(int(font_size))

    def _update_field_style(self, tab_key: str, row_idx: int, bold: Optional[bool] = None, italic: Optional[bool] = None, line_spacing: Optional[float] = None):
        """Обновить стиль шрифта (жирный / курсив / межстрочный интервал) текстового поля."""
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if row_idx < 0 or row_idx >= t.rowCount():
            return
        item = t.item(row_idx, 0)
        if not item:
            return
        extra = item.data(Qt.UserRole)
        if not isinstance(extra, dict):
            extra = {}
        else:
            extra = dict(extra)
        if bold is not None:
            extra["bold"] = bool(bold)
        if italic is not None:
            extra["italic"] = bool(italic)
        if line_spacing is not None:
            extra["line_spacing"] = float(line_spacing)
            if hasattr(self, "tpl_line_spacing_lbl"):
                self.tpl_line_spacing_lbl.setText(f"{float(line_spacing):.2f}")
        t.blockSignals(True)
        item.setData(Qt.UserRole, extra)
        t.blockSignals(False)

    def _update_field_dimensions(self, tab_key: str, row_idx: int, width_dots: int, height_dots: int):
        """Обновить заданную пользователем ширину и высоту рамки поля."""
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if row_idx < 0 or row_idx >= t.rowCount():
            return
        item = t.item(row_idx, 0)
        if not item:
            return
        extra = item.data(Qt.UserRole)
        if not isinstance(extra, dict):
            extra = {}
        else:
            extra = dict(extra)
        extra["width"] = int(width_dots)
        extra["height"] = int(height_dots)
        t.blockSignals(True)
        item.setData(Qt.UserRole, extra)
        t.blockSignals(False)

    def _update_field_label(self, tab_key: str, row_idx: int, new_label: str):
        """Обновить подпись текстового поля."""
        widgets = self._tpl_tab_widgets.get(tab_key)
        if not widgets:
            return
        t = widgets["fields"]
        if row_idx < 0 or row_idx >= t.rowCount():
            return
        t.blockSignals(True)
        item = t.item(row_idx, 1)
        if item is None:
            t.setItem(row_idx, 1, QTableWidgetItem(new_label))
        else:
            item.setText(new_label)
        t.blockSignals(False)


    def _tpl_add_field_active_tab(self):
        tab_key = "combined"
        existing = {f["name"].lower() for f in self._collect_fields_from_table(tab_key)
                    if not f.get("static_text")}
        preview = self.label_preview
        common = {"name_ru": "Название товара", "article": "Артикул", "model": "Модель",
                  "size": "Размер", "color": "Цвет", "gtin": "GTIN", "shk": "Штрихкод",
                  "sn": "Серийный номер", "date": "Дата", "qty": "Количество"}
        _code, sn, gtin, shk = preview._resolve_sample_dm()
        values = dict(gtin=gtin, shk=shk, sn=sn, qty="1 шт.")
        values.update(preview.product_fields)
        manual_choice = "Постоянный текст (ввести вручную)"
        options = {manual_choice: ("static_text", "")}
        if "datamatrix" not in existing:
            options["DataMatrix"] = ("dataMatrix", "")
        for key, value in values.items():
            if key.lower() in existing or key.lower() == "datamatrix":
                continue
            label = preview.field_captions.get(key) or common.get(key) or key.replace("_", " ")
            caption = f"{label} · {value[:65]}" if value else label
            if caption in options:
                caption = f"{caption} ({key})"
            options[caption] = (key, label)
        choice, ok = QInputDialog.getItem(
            self, "Добавить поле", "Источник поля:", list(options), editable=False
        )
        if not ok:
            return
        field, label = options[choice]
        static_text = choice == manual_choice
        if static_text:
            label, ok = QInputDialog.getMultiLineText(
                self, "Постоянный текст", "Введите строку для всех этикеток этого шаблона:"
            )
            label = label.strip()
            if not ok or not label:
                return

        row = self._tpl_tab_widgets[tab_key]["fields"].rowCount()
        self._tpl_insert_field(
            tab_key, field, x=16, y=min(220, 16 + row * 28), label=label, static_text=static_text
        )

    def _collect_all_config(self) -> dict:
        config = dict(getattr(self, "_tpl_source_config", {}) or {})
        config.setdefault("print_mode", "combined")
        for tab_key in self._tpl_tab_widgets:
            widgets = self._tpl_tab_widgets.get(tab_key)
            if not widgets:
                continue
            config[tab_key] = {
                **(config.get(tab_key) or {}),
                "w": widgets["w"].value(),
                "h": widgets["h"].value(),
                "dpi": int(widgets["dpi"].currentText()),
                "fields": self._collect_fields_from_table(tab_key),
            }
        return config

    def _tpl_save(self):
        tpl = self._current_template()
        if not tpl:
            self.toast.show_message("Не выбран шаблон", "warn")
            return

        name = self.tpl_name_edit.text().strip()
        if not name:
            self.toast.show_message("Введите название шаблона", "warn")
            return

        config = self._collect_all_config()

        if not config["combined"]["fields"]:
            self.toast.show_message("Добавьте хотя бы один элемент на этикетку", "warn")
            return

        if not self._tpl_text_fits(config["combined"]):
            return False

        result = self.store.update_template(
            code=tpl["code"], name=name, config=config,
        )
        if not result["ok"]:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")
            return False
        # Saving a local layout must not clear SQL preview data or trigger SQL.
        self._tpl_source_config = config
        self._tpl_baseline = (name, config)
        self.tpl_name_edit.setText(name)
        self.tpl_list.item(self.tpl_list.currentRow(), 0).setText(name)
        self._filter_templates()
        self.toast.show_message(result["info"], "ok")
        return True

    def _tpl_text_fits(self, section):
        from label_text_layout import label_size_dots, text_bounds
        from barcode import render_datamatrix_image
        dpi = int(section.get("dpi") or 203)
        bounds = text_bounds(*label_size_dots(float(section["w"]), float(section["h"]), dpi), dpi)
        for f in section.get("fields", []):
            if f.get("name") != "dataMatrix":
                continue
            side = round(float(f.get("size") or 19) * dpi / 25.4)
            try:
                if side < 16 or side > min(bounds.width(), bounds.height()):
                    raise ValueError("DataMatrix слишком мал или не помещается на этикетке с полями.")
                if self.label_preview._demo_code:
                    render_datamatrix_image(self.label_preview._demo_code, side, min_module_px=2 if f.get("exact_dm_size") else 1)
            except ValueError as error:
                self.toast.show_message(str(error), "warn")
                return False
        name = self.label_preview.first_text_overflow(section)
        if name:
            self.toast.show_message(
                f"Текст поля «{name}» не помещается. "
                "Увеличьте рамку в шаблоне.", "warn"
            )
            return False
        return True

    def _tpl_bind_gtin(self):
        from product_catalog import normalize_gtin

        template = self._current_template()
        if not template:
            self.toast.show_message("Выберите шаблон", "warn")
            return
        if not template["config"].get("combined", {}).get("fields"):
            self.toast.show_message("Сначала сохраните макет", "warn")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("Привязки шаблона к GTIN")
        dialog.resize(520, 370)
        layout = QVBoxLayout(dialog)
        title = QLabel(template["name"])
        title.setTextFormat(Qt.PlainText)
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        entry = QLineEdit()
        entry.setPlaceholderText("Полный GTIN из кода маркировки")
        layout.addWidget(entry)
        bindings_table = table(["GTIN"])
        bindings_table.setSelectionMode(QAbstractItemView.SingleSelection)
        layout.addWidget(bindings_table, 1)
        buttons = QHBoxLayout()
        add = QPushButton("Привязать GTIN")
        add.setProperty("primary", True)
        remove = QPushButton("Снять привязку")
        close = QPushButton("Закрыть")
        buttons.addWidget(add)
        buttons.addWidget(remove)
        buttons.addStretch()
        buttons.addWidget(close)
        layout.addLayout(buttons)

        def refresh():
            bindings = [binding for binding in self.store.list_bindings()
                        if binding["template_code"] == template["code"] and len(binding["gtin_prefix"]) == 14]
            bindings_table.setRowCount(len(bindings))
            for row, binding in enumerate(bindings):
                item = QTableWidgetItem(binding["gtin_prefix"])
                item.setData(Qt.UserRole, binding["id"])
                bindings_table.setItem(row, 0, item)
            remove.setEnabled(bool(bindings_table.selectedItems()))

        def bind():
            raw = entry.text().strip()
            gtin = normalize_gtin(raw) if raw.isascii() else ""
            if not gtin:
                QMessageBox.warning(dialog, "GTIN", "Введите полный GTIN (8, 12, 13 или 14 цифр).")
                return
            existing = next((binding for binding in self.store.list_bindings()
                             if binding["gtin_prefix"] == gtin), None)
            if existing and existing["template_code"] != template["code"]:
                previous = self.store.get_template(existing["template_code"])
                name = previous["name"] if previous else existing["template_code"]
                answer = QMessageBox.question(dialog, "Изменить привязку",
                    f"GTIN {gtin} уже связан с макетом «{name}». Заменить привязку?",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
            result = self.store.create_binding(template["code"], gtin)
            if result["ok"]:
                entry.clear()
                refresh()
            else:
                QMessageBox.warning(dialog, "Привязка GTIN", result["info"])

        def unbind():
            items = bindings_table.selectedItems()
            if not items:
                return
            result = self.store.delete_binding(items[0].data(Qt.UserRole))
            if result["ok"]:
                refresh()
            else:
                QMessageBox.warning(dialog, "Привязка GTIN", result["info"])

        bindings_table.itemSelectionChanged.connect(lambda: remove.setEnabled(bool(bindings_table.selectedItems())))
        add.clicked.connect(bind)
        entry.returnPressed.connect(bind)
        remove.clicked.connect(unbind)
        close.clicked.connect(dialog.accept)
        refresh()
        dialog.exec()

    def _tpl_bind_to_package(self):
        if self._tpl_binding is not None:
            return
        template = self._current_template()
        if not template:
            self.toast.show_message("Выберите шаблон", "warn")
            return
        # A SQL order ID is meaningful only against the server that supplied it.
        self._tpl_binding = (template["code"], template["name"], None)
        self._tpl_binding_job("choices", self._tpl_binding_choices)

    def _tpl_binding_choices(self):
        folder = sync_mod.get_sync_folder(self.store)
        packages = sync_mod.list_available_json_packages(
            self.store, folder=folder, include_outbox=False, auto_query_server=False, include_server_batches=False
        )
        if not packages:
            packages = sync_mod.list_available_json_packages(
                self.store, folder=folder, auto_query_server=False, include_server_batches=False
            )
        groups = {"local": [], "sql": []}
        seen = set()
        for item in sorted(packages, key=lambda row: row.get("mtime") or 0, reverse=True):
            key = (item["batch_title"], item["shk"])
            if key in seen:
                continue
            seen.add(key)
            groups["local"].append(item)
        groups["local"].sort(key=lambda row: (row["batch_title"].casefold(), row["shk"]))
        manager, sql_error = None, ""
        try:
            manager = self._pool_stock_manager()
            groups["sql"] = manager.supplier_template_batch_choices()
        except Exception as exc:
            sql_error = str(exc) or type(exc).__name__
        return groups, manager, folder, sql_error

    def _pick_template_binding_order(self, name, groups, sql_error):
        dialog = QDialog(self)
        dialog.setWindowTitle("Привязать к заказу")
        dialog.resize(780, 490)
        layout = QVBoxLayout(dialog)
        title = QLabel(f"Шаблон «{name}»")
        title.setTextFormat(Qt.PlainText)
        title.setObjectName("sectionTitle")
        layout.addWidget(title)

        search = QLineEdit()
        search.setPlaceholderText("Поиск по названию, номеру заказа или ШК")
        search.setClearButtonEnabled(True)
        layout.addWidget(search)

        tabs = QTabWidget()
        layout.addWidget(tabs, 1)
        known_templates = {tpl["code"]: tpl["name"] for tpl in self.store.list_templates()}
        lists = []
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = QPushButton("Отмена")
        apply = QPushButton("Привязать")
        apply.setProperty("primary", True)
        apply.setEnabled(False)
        buttons.addWidget(cancel)
        buttons.addWidget(apply)
        layout.addLayout(buttons)
        selected = None

        def current():
            orders = lists[tabs.currentIndex()]
            rows = orders.selectionModel().selectedRows()
            return orders.item(rows[0].row(), 0) if rows and not orders.isRowHidden(rows[0].row()) else None

        def update_button():
            apply.setEnabled(current() is not None)

        def submit():
            nonlocal selected
            item = current()
            if item is not None:
                selected = tuple(item.data(Qt.UserRole))
                dialog.accept()

        for kind, tab_label, description, id_column in (
            ("local", "В «Операторе»", "Заказы, которые здесь открывают через «Сменить заказ».", "ШК товара"),
            ("sql", "Для рабочих постов", "Заказы из SQL Server: Мастер-ПК назначает их через «Назначить посту».", "№ в SQL Server"),
        ):
            page = QWidget()
            page_layout = QVBoxLayout(page)
            help_text = QLabel(description)
            help_text.setWordWrap(True)
            page_layout.addWidget(help_text)
            if kind == "sql" and sql_error:
                message = QLabel("SQL Server недоступен. Список заказов для рабочих постов не загружен.")
                message.setWordWrap(True)
                message.setToolTip(str(sql_error))
                page_layout.addWidget(message)
            elif not groups[kind]:
                page_layout.addWidget(QLabel("Нет доступных заказов."))
            orders = table(["Заказ", id_column, "Текущий макет"])
            orders.setSelectionMode(QAbstractItemView.SingleSelection)
            orders.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
            for row in groups[kind]:
                r = orders.rowCount()
                orders.insertRow(r)
                order_name = row["batch_title"] if kind == "local" else row["title"]
                key = row["shk"] if kind == "local" else str(row["id"])
                code = row.get("template_code")
                current_name = known_templates.get(code) or ("Макет недоступен" if code else "Не привязан")
                entry = cell(order_name)
                entry.setData(Qt.UserRole, (kind, row if kind == "local" else row["id"]))
                orders.setItem(r, 0, entry)
                orders.setItem(r, 1, cell(key))
                orders.setItem(r, 2, cell(current_name))
            orders.itemSelectionChanged.connect(update_button)
            orders.cellDoubleClicked.connect(submit)
            page_layout.addWidget(orders, 1)
            lists.append(orders)
            tabs.addTab(page, tab_label)

        def refresh_filter(text):
            query = text.strip().casefold()
            for orders in lists:
                for r in range(orders.rowCount()):
                    matches = any(query in orders.item(r, c).text().casefold() for c in (0, 1))
                    orders.setRowHidden(r, not matches)
                orders.clearSelection()
            update_button()

        def change_tab():
            lists[tabs.currentIndex()].clearSelection()
            update_button()

        search.textChanged.connect(refresh_filter)
        tabs.currentChanged.connect(change_tab)
        cancel.clicked.connect(dialog.reject)
        apply.clicked.connect(submit)
        if not groups["local"] and groups["sql"]:
            tabs.setCurrentIndex(1)
        search.setFocus()
        return selected if dialog.exec() == QDialog.Accepted else None

    def _tpl_binding_job(self, stage, operation):
        # A stopped SQL service (including its connection timeout) must not block
        # the Qt event loop. Only the GUI thread opens the picker or changes widgets.
        self.tpl_bind_button.setEnabled(False)
        self.tpl_bind_button.setText("Загрузка партий…" if stage == "choices" else "Привязка…")

        def run():
            result, error = None, ""
            try:
                result = operation()
            except Exception as exc:
                error = str(exc) or type(exc).__name__
            try:
                self.template_binding_ready.emit(stage, result, error)
            except RuntimeError:
                pass  # the editor was closed

        Thread(target=run, name="dotmark-template-binding", daemon=True).start()

    def _on_tpl_binding_ready(self, stage, result, error):
        if self._tpl_binding is None:
            return
        code, name, manager = self._tpl_binding
        submit = False
        try:
            if stage == "choices" and (self._current_tpl_code != code or self.stack.currentIndex() != 4):
                return  # another template or screen was opened during loading
            if error:
                reason = ("Не удалось загрузить список партий." if stage == "choices" else
                          "Не удалось подтвердить привязку. Проверьте её перед повторной попыткой.")
                QMessageBox.warning(self, "Привязка шаблона",
                                    f"«{name}»: {reason}\nЛокальный макет не изменён.\n\n{error}")
                return
            if stage == "write":
                hint = ("Заново выберите этот заказ в «Операторе»." if result == "local" else
                        "Проверьте название макета на рабочем ПК перед печатью.")
                self.toast.show_message(f"Шаблон «{name}» привязан к заказу. {hint}", "ok")
                return
            groups, manager, folder, sql_error = result
            choice = self._pick_template_binding_order(name, groups, sql_error)
            if choice is None:
                return
            if self._tpl_has_draft():
                answer = QMessageBox.question(
                    self, "Изменения шаблона",
                    "Есть несохранённые изменения. Сохранить макет перед привязкой?",
                    QMessageBox.Save | QMessageBox.Cancel, QMessageBox.Cancel,
                )
                if answer != QMessageBox.Save or not self._tpl_save():
                    return
                self._tpl_binding = (code, self.tpl_name_edit.text(), manager)
            kind, target = choice
            if kind == "local":
                def bind_local():
                    outcome = sync_mod.bind_template_to_package(
                        self.store, target["filename"], code, folder, package_path=Path(target["path"])
                    )
                    if not outcome["ok"]:
                        raise ValueError(outcome["info"])
                    return "local"

                self._tpl_binding_job("write", bind_local)
            else:
                self._tpl_binding_job("write", lambda: manager.bind_supplier_template(target, code))
            submit = True
        finally:
            if not submit:
                self._tpl_binding = None
                self.tpl_bind_button.setEnabled(True)
                self.tpl_bind_button.setText("Привязать к заказу")

    def _tpl_create(self):
        """Удобное создание нового шаблона этикетки с выбором пресетов размеров и режима."""
        dlg = QDialog(self)
        dlg.setWindowTitle("Создание нового шаблона этикетки")
        dlg.resize(460, 320)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)

        hdr = QLabel("Параметры нового шаблона")
        hdr.setStyleSheet("font-size:15px; font-weight:700;")
        lay.addWidget(hdr)

        grid = QGridLayout()
        grid.setSpacing(10)

        grid.addWidget(QLabel("Название:"), 0, 0)
        name_edit = QLineEdit()
        name_edit.setPlaceholderText("например: Одежда 58х40 или Обувь ЧЗ 30х20")
        grid.addWidget(name_edit, 0, 1)

        grid.addWidget(QLabel("Размер этикетки:"), 1, 0)
        size_combo = QComboBox()
        size_combo.addItem("58 × 40 мм (стандарт термомаркера)", (58, 40))
        size_combo.addItem("58 × 30 мм (компактный)", (58, 30))
        size_combo.addItem("43 × 25 мм (малый формат)", (43, 25))
        size_combo.addItem("30 × 20 мм", (30, 20))
        size_combo.addItem("Свой размер...", None)
        grid.addWidget(size_combo, 1, 1)

        custom_box = QWidget()
        c_lay = QHBoxLayout(custom_box)
        c_lay.setContentsMargins(0, 0, 0, 0)
        c_lay.setSpacing(6)
        spin_w = QDoubleSpinBox(); spin_w.setRange(20, 150); spin_w.setValue(58); spin_w.setSuffix(" мм")
        spin_h = QDoubleSpinBox(); spin_h.setRange(15, 200); spin_h.setValue(40); spin_h.setSuffix(" мм")
        c_lay.addWidget(QLabel("Ш:"))
        c_lay.addWidget(spin_w)
        c_lay.addWidget(QLabel("В:"))
        c_lay.addWidget(spin_h)
        custom_box.setVisible(False)
        grid.addWidget(custom_box, 2, 1)

        def _on_size_change():
            data = size_combo.currentData()
            if data is None:
                custom_box.setVisible(True)
            else:
                custom_box.setVisible(False)
                spin_w.setValue(data[0])
                spin_h.setValue(data[1])
        size_combo.currentIndexChanged.connect(_on_size_change)

        grid.addWidget(QLabel("Разрешение (DPI):"), 4, 0)
        dpi_combo = QComboBox()
        dpi_combo.addItem("203 DPI (стандарт для большинства принтеров)", 203)
        dpi_combo.addItem("300 DPI (высокая чёткость)", 300)
        grid.addWidget(dpi_combo, 4, 1)

        lay.addLayout(grid)
        lay.addStretch(1)

        btn_box = QHBoxLayout()
        btn_box.setSpacing(10)
        btn_cancel = QPushButton("Отмена")
        btn_cancel.setAutoDefault(False)
        btn_cancel.clicked.connect(dlg.reject)
        btn_box.addWidget(btn_cancel)

        btn_ok = QPushButton("Создать шаблон")
        btn_ok.setDefault(True)
        btn_ok.setProperty("primary", True)
        btn_box.addWidget(btn_ok)
        lay.addLayout(btn_box)

        def _on_ok():
            title = name_edit.text().strip()
            if not title:
                QMessageBox.warning(dlg, "Ввод данных", "Введите название шаблона.")
                return

            w_val = spin_w.value()
            h_val = spin_h.value()
            sel_dpi = dpi_combo.currentData() or 203

            import re, time
            translit_map = {
                'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'yo',
                'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
                'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
                'ф': 'f', 'х': 'h', 'ц': 'ts', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch', 'ъ': '',
                'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya'
            }
            code_base = "".join(translit_map.get(ch, ch) for ch in title.lower())
            code_base = re.sub(r'[^a-z0-9_]+', '_', code_base).strip('_')
            code = f"{code_base[:16]}_{int(time.time()) % 10000}"

            dots_mm = sel_dpi / 25.4
            dm_sz_mm = round(min(w_val, h_val) * 0.45, 0)
            text_x_dots = int(round((dm_sz_mm + 4.0) * dots_mm))
            pad_dots = max(12, int(round(2.0 * dots_mm)))
            config = {
                "print_mode": "combined",
                "combined": {
                    "w": w_val, "h": h_val, "dpi": sel_dpi,
                    "fields": [
                        {"name": "dataMatrix", "label": "", "required": True,
                         "font_size": 0, "size": dm_sz_mm, "x": pad_dots, "y": pad_dots},
                        {"name": "name_ru", "label": "", "required": True,
                         "font_size": 9, "x": text_x_dots, "y": pad_dots},
                        {"name": "importer", "label": "Импортёр",
                         "required": False, "font_size": 8, "x": text_x_dots, "y": int(round(h_val * 0.45 * dots_mm))},
                    ],
                },
            }

            result = self.store.create_template(
                code=code, name=title, config=config, category=self.tpl_category_filter.currentData() or ""
            )
            if result.get("ok"):
                self.toast.show_message(f"Шаблон «{title}» успешно создан", "ok")
                self._current_tpl_code = code
                self.tpl_search.clear()
                self._refresh_templates()
                dlg.accept()
            else:
                QMessageBox.critical(dlg, "Ошибка", result.get("info", "Не удалось создать шаблон"))

        btn_ok.clicked.connect(_on_ok)
        dlg.exec()

    def _tpl_copy(self):
        from uuid import uuid4

        rows = self.tpl_list.selectionModel().selectedRows()
        if not rows or self.tpl_list.isRowHidden(rows[0].row()):
            self.toast.show_message("Выберите шаблон в списке", "warn")
            return
        code = self.tpl_list.item(rows[0].row(), 0).data(Qt.UserRole)
        source = self.store.get_template(code)
        if not source:
            self.toast.show_message("Шаблон не найден", "warn")
            return

        has_draft = code == self._tpl_loaded_code and self._tpl_has_draft()
        config = self._collect_all_config() if has_draft else source["config"]
        if has_draft and not config["combined"]["fields"]:
            self.toast.show_message("Добавьте хотя бы один элемент на этикетку", "warn")
            return
        if has_draft and not self._tpl_text_fits(config["combined"]):
            return
        source_name = (self.tpl_name_edit.text().strip() if has_draft else "") or source["name"]
        default_name = f"{source_name} (копия)"
        while True:
            name, ok = QInputDialog.getText(
                self, "Копировать шаблон", "Название нового шаблона:", text=default_name
            )
            if not ok:
                return
            name = name.strip()
            if name:
                break
            QMessageBox.warning(self, "Ввод данных", "Введите название нового шаблона.")

        new_code = f"copy_{uuid4().hex[:16]}"
        result = self.store.create_template(
            new_code, name, config=config, category=source["category"]
        )
        if not result["ok"]:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")
            return

        self._current_tpl_code = new_code
        self.tpl_search.clear()
        self._refresh_templates()
        suffix = " Правки остались в редакторе, исходный шаблон не изменён." if has_draft else ""
        self.toast.show_message(result["info"] + suffix, "ok")

    def _tpl_delete(self):
        tpl = self._current_template()
        if not tpl:
            self.toast.show_message("Не выбран шаблон", "warn")
            return

        reply = QMessageBox.warning(
            self, "Удалить шаблон?",
            f"Удалить «{tpl['name']}»?\n\nЭто действие нельзя отменить.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        result = self.store.delete_template(tpl["code"])
        if result["ok"]:
            self._tpl_drafts.pop(tpl["code"], None)
            if tpl["code"] == self._tpl_loaded_code:
                self._tpl_baseline = None  # Explicit deletion also discards the draft.
            self.toast.show_message(result["info"], "ok")
            self._refresh_templates()
        else:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")

    def _build_template_preview(self) -> QFrame:
        from label_preview import LabelPreviewWidget

        card = QFrame()
        card.setObjectName("card")

        v = QVBoxLayout(card)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(10)

        # Предпросмотр товара из выбранной партии
        top_hdr = QHBoxLayout()
        top_hdr.setSpacing(10)

        title = QLabel("Предпросмотр этикетки")
        title.setObjectName("sectionTitle")
        top_hdr.addWidget(title)
        top_hdr.addStretch(1)

        self.tpl_linked_dm_label = QLabel("ДМ: автовыбор из загруженной базы кодов")
        self.tpl_linked_dm_label.setObjectName("caption")
        self.tpl_linked_dm_label.setWordWrap(True)
        self.tpl_linked_dm_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        top_hdr.addWidget(self.tpl_linked_dm_label, stretch=3)
        v.addLayout(top_hdr)

        selection = QHBoxLayout()
        self.tpl_batch_combo = QComboBox()
        self.tpl_batch_combo.setMinimumWidth(210)
        self.tpl_batch_combo.addItem("Выберите партию", "")
        self.tpl_product_combo = _ProductCombo()
        self.tpl_product_combo.addItem("Выберите товар", None)
        for combo in (self.tpl_batch_combo, self.tpl_product_combo):
            combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)
        self.tpl_batch_combo.currentIndexChanged.connect(self._tpl_batch_selected)
        self.tpl_product_combo.currentIndexChanged.connect(self._tpl_product_selected)
        refresh_catalog = QPushButton("Обновить партии")
        refresh_catalog.clicked.connect(self._tpl_refresh_catalog)
        selection.addWidget(QLabel("Партия"))
        selection.addWidget(self.tpl_batch_combo, 1)
        selection.addWidget(QLabel("Товар"))
        selection.addWidget(self.tpl_product_combo, 2)
        selection.addWidget(refresh_catalog)
        v.addLayout(selection)

        self.tpl_tools_panel = QFrame()
        self.tpl_tools_panel.setObjectName("templateTools")
        tools = QVBoxLayout(self.tpl_tools_panel)
        tools.setContentsMargins(10, 8, 10, 8)
        tools.setSpacing(8)
        options = QHBoxLayout()
        options.setSpacing(8)
        options.addWidget(QLabel("Образец текста"))

        self.tpl_sample_combo = QComboBox()
        self.tpl_sample_combo.addItems(["Стандартный", "Короткий", "Длинный (тест)"])
        self.tpl_sample_combo.setFixedWidth(160)
        self.tpl_sample_combo.currentIndexChanged.connect(lambda idx: self.label_preview.set_sample_preset(idx))
        options.addWidget(self.tpl_sample_combo)
        options.addSpacing(8)
        options.addWidget(QLabel("Сетка"))

        self.tpl_grid_combo = QComboBox()
        self.tpl_grid_combo.addItems(["1 мм", "2 мм", "5 мм", "Откл"])
        self.tpl_grid_combo.setFixedWidth(78)
        self.tpl_grid_combo.currentIndexChanged.connect(self._tpl_on_grid_changed)
        options.addWidget(self.tpl_grid_combo)

        btn_ruler = QPushButton("Линейка")
        btn_ruler.setToolTip("Включить / выключить миллиметровую линейку сверху и слева")
        btn_ruler.setCheckable(True)
        btn_ruler.setChecked(True)
        btn_ruler.setFixedHeight(28)
        btn_ruler.clicked.connect(lambda: self.label_preview.toggle_ruler())
        options.addWidget(btn_ruler)

        btn_safe = QPushButton("Отступ 1,5 мм")
        btn_safe.setToolTip("Включить / выключить пунктир зоны безопасности (1.5 мм от края)")
        btn_safe.setCheckable(True)
        btn_safe.setChecked(True)
        btn_safe.setFixedHeight(28)
        btn_safe.clicked.connect(lambda: self.label_preview.toggle_safety_margin())
        options.addWidget(btn_safe)
        options.addStretch(1)
        tools.addLayout(options)

        geom = QHBoxLayout()
        geom.addWidget(QLabel("Код, мм:"))
        self.tpl_dm_preset = QComboBox()
        self.tpl_dm_preset.setAccessibleName("Размер DataMatrix")
        self.tpl_dm_preset.addItems(["10×10", "20×20", "Свой размер…"])
        self.tpl_dm_preset.activated.connect(self._tpl_set_dm_size)
        geom.addWidget(self.tpl_dm_preset)
        geom.addWidget(QLabel("Поворот поля:"))
        self.tpl_field_angle = QComboBox()
        self.tpl_field_angle.setAccessibleName("Поворот выбранного поля")
        self.tpl_field_angle.addItems(["0°", "90°", "180°", "270°"])
        self.tpl_field_angle.activated.connect(self._tpl_set_field_angle)
        geom.addWidget(self.tpl_field_angle)
        geom.addStretch(1)
        tools.addLayout(geom)

        tp_lay = QHBoxLayout()
        tp_lay.setSpacing(6)
        lbl_font = QLabel("Размер")
        tp_lay.addWidget(lbl_font)

        btn_font_minus = QPushButton("−")
        btn_font_minus.setToolTip("Уменьшить шрифт выбранного поля на 1 pt (или размер ДМ на 1 мм)")
        btn_font_minus.setFixedSize(30, 28)
        btn_font_minus.clicked.connect(lambda: self.label_preview.change_selected_font_size(-1))
        tp_lay.addWidget(btn_font_minus)

        self.tpl_font_size_lbl = QLabel("10 pt")
        self.tpl_font_size_lbl.setToolTip("Размер шрифта активного текстового поля (или размер DataMatrix)")
        self.tpl_font_size_lbl.setAlignment(Qt.AlignCenter)
        self.tpl_font_size_lbl.setFixedWidth(64)
        self.tpl_font_size_lbl.setFixedHeight(28)
        self.tpl_font_size_lbl.setObjectName("toolValue")
        tp_lay.addWidget(self.tpl_font_size_lbl)

        btn_font_plus = QPushButton("+")
        btn_font_plus.setToolTip("Увеличить шрифт выбранного поля на 1 pt (или размер ДМ на 1 мм)")
        btn_font_plus.setFixedSize(30, 28)
        btn_font_plus.clicked.connect(lambda: self.label_preview.change_selected_font_size(+1))
        tp_lay.addWidget(btn_font_plus)

        self.tpl_bold_btn = QPushButton("B Жирный")
        self.tpl_bold_btn.setToolTip("Полужирный стиль шрифта для выбранного текстового поля (Ctrl+B)")
        self.tpl_bold_btn.setCheckable(True)
        self.tpl_bold_btn.setFixedHeight(28)
        self.tpl_bold_btn.clicked.connect(lambda: self.label_preview.toggle_selected_bold())
        tp_lay.addWidget(self.tpl_bold_btn)

        self.tpl_italic_btn = QPushButton("I Курсив")
        self.tpl_italic_btn.setToolTip("Курсивный стиль шрифта для выбранного текстового поля (Ctrl+I)")
        self.tpl_italic_btn.setCheckable(True)
        self.tpl_italic_btn.setFixedHeight(28)
        self.tpl_italic_btn.clicked.connect(lambda: self.label_preview.toggle_selected_italic())
        tp_lay.addWidget(self.tpl_italic_btn)

        tp_lay.addSpacing(6)

        btn_ls_minus = QPushButton("↕−")
        btn_ls_minus.setToolTip("Уменьшить межстрочный интервал на 0.1 (плотнее строки)")
        btn_ls_minus.setFixedSize(32, 28)
        btn_ls_minus.clicked.connect(lambda: self.label_preview.change_selected_line_spacing(-0.1))
        tp_lay.addWidget(btn_ls_minus)

        self.tpl_line_spacing_lbl = QLabel("1.15")
        self.tpl_line_spacing_lbl.setToolTip("Текущий межстрочный интервал (от 0.8 до 2.5)")
        self.tpl_line_spacing_lbl.setAlignment(Qt.AlignCenter)
        self.tpl_line_spacing_lbl.setFixedWidth(46)
        self.tpl_line_spacing_lbl.setFixedHeight(28)
        self.tpl_line_spacing_lbl.setObjectName("toolValue")
        tp_lay.addWidget(self.tpl_line_spacing_lbl)

        btn_ls_plus = QPushButton("↕+")
        btn_ls_plus.setToolTip("Увеличить межстрочный интервал на 0.1 (свободнее строки)")
        btn_ls_plus.setFixedSize(32, 28)
        btn_ls_plus.clicked.connect(lambda: self.label_preview.change_selected_line_spacing(+0.1))
        tp_lay.addWidget(btn_ls_plus)

        tp_lay.addStretch(1)

        btn_add_f = QPushButton("＋ Поле")
        btn_add_f.setToolTip("Добавить постоянный текст, поле товара или DataMatrix")
        btn_add_f.setFixedHeight(28)
        btn_add_f.clicked.connect(self._tpl_add_field_active_tab)
        tp_lay.addWidget(btn_add_f)

        self.tpl_edit_field_btn = QPushButton("Редактировать поле")
        self.tpl_edit_field_btn.setToolTip("Изменить постоянный текст (F2 на предпросмотре)")
        self.tpl_edit_field_btn.setFixedHeight(28)
        self.tpl_edit_field_btn.setEnabled(False)
        self.tpl_edit_field_btn.clicked.connect(
            lambda: self.label_preview.edit_selected_field_label(static_only=True)
        )
        tp_lay.addWidget(self.tpl_edit_field_btn)

        btn_del_f = QPushButton("Удалить поле")
        btn_del_f.setToolTip("Удалить выбранное текстовое поле с этикетки (Delete)")
        btn_del_f.setFixedHeight(28)
        btn_del_f.clicked.connect(lambda: self.label_preview.delete_selected_field())
        tp_lay.addWidget(btn_del_f)

        tools.addLayout(tp_lay)
        v.addWidget(self.tpl_tools_panel)

        self.label_preview = LabelPreviewWidget(self)
        v.addWidget(self.label_preview, stretch=1)

        self.tpl_preview_size = QLabel("")
        self.tpl_preview_size.setObjectName("caption")
        self.tpl_preview_size.setAlignment(Qt.AlignCenter)
        v.addWidget(self.tpl_preview_size)

        return card

    def _tpl_set_dm_size(self, index):
        selected = self.label_preview._ensure_selected_field(prefer_text=False)
        if not selected or selected[2].get("name") != "dataMatrix":
            return
        key, row, field = selected
        if index == 2:
            size, ok = QInputDialog.getDouble(self, "Размер DataMatrix", "Сторона квадрата с полями, мм:",
                                              float(field.get("size") or 19), 1, 200, 1)
            if not ok:
                self._tpl_sync_selected_field_ui(field)
                return
        else:
            size = (10, 20)[index]
        self._update_field_size(key, row, size)
        self._tpl_refresh_preview_now()

    def _tpl_set_field_angle(self, index):
        selected = self.label_preview._ensure_selected_field(prefer_text=False)
        if not selected:
            return
        key, row, field = selected
        item = self._tpl_tab_widgets[key]["fields"].item(row, 0)
        opts = dict(item.data(Qt.UserRole) or {})
        angle = index * 90
        if (angle - int(opts.get("rotation") or 0)) % 180:
            opts["width"], opts["height"] = opts.get("height"), opts.get("width")
        opts["rotation"] = angle
        item.setData(Qt.UserRole, opts)
        self._tpl_refresh_preview_now()

    def _tpl_set_orientation(self, key, index):
        from label_text_layout import field_frame, label_size_dots, text_bounds
        section = self._collect_all_config()[key]
        w, h = float(section["w"]), float(section["h"])
        if w == h or (w < h) == (index == 1):
            self._tpl_refresh_preview_now()
            return
        dpi = int(section["dpi"])
        W, H = label_size_dots(w, h, dpi)
        bounds = text_bounds(W, H, dpi)
        clockwise = index == 1
        for f in section["fields"]:
            if f.get("name") == "dataMatrix":
                side = round(float(f.get("size") or 19) * dpi / 25.4)
                fw = fh = side
                x = max(bounds.x(), min(int(f.get("x") or 0), bounds.right() + 1 - side))
                y = max(bounds.y(), min(int(f.get("y") or 0), bounds.bottom() + 1 - side))
            else:
                r = field_frame(self.label_preview._preview_field_text(f), f, bounds, dpi).rect
                x, y, fw, fh = r.getRect()
                f["width"], f["height"] = f.get("height"), f.get("width")
            f["x"], f["y"] = ((H-y-fh, x) if clockwise else (y, W-x-fw))
            f["rotation"] = (int(f.get("rotation") or 0) + (90 if clockwise else -90)) % 360
        section["w"], section["h"] = h, w
        self._fill_template_tab(key, section)
        self._tpl_refresh_preview_now()

    def _tpl_on_grid_changed(self, idx: int):
        steps = [1.0, 2.0, 5.0, 0.0]
        if hasattr(self, "label_preview") and 0 <= idx < len(steps):
            self.label_preview.set_grid_step(steps[idx])
            self.label_preview.update()

    def _tpl_update_font_badge(self, font_size: int):
        """Обновляет индикатор размера шрифта активного поля в панели инструментов."""
        if hasattr(self, "tpl_font_size_lbl"):
            self.tpl_font_size_lbl.setText(f"{font_size} pt")

    def _tpl_sync_selected_field_ui(self, f: Optional[ dict ]):
        """Синхронизирует панель инструментов с выбранным полем."""
        if hasattr(self, "tpl_dm_preset"):
            dm = bool(f and f.get("name") == "dataMatrix")
            self.tpl_dm_preset.setEnabled(dm)
            size = float(f.get("size") or 19) if dm else 0
            self.tpl_dm_preset.setCurrentIndex({10: 0, 20: 1}.get(size, 2) if dm else -1)
            self.tpl_field_angle.setEnabled(bool(f))
            self.tpl_field_angle.setCurrentIndex(int(f.get("rotation") or 0) // 90 if f else -1)
        if hasattr(self, "tpl_edit_field_btn"):
            self.tpl_edit_field_btn.setEnabled(bool(f and f.get("static_text") and f.get("name") != "dataMatrix"))
        if not f:
            if hasattr(self, "tpl_font_size_lbl"):
                self.tpl_font_size_lbl.setText("-- pt")
            if hasattr(self, "tpl_bold_btn"):
                self.tpl_bold_btn.setChecked(False)
            if hasattr(self, "tpl_italic_btn"):
                self.tpl_italic_btn.setChecked(False)
            return

        if f.get("name") == "dataMatrix":
            sz = float(f.get("size") or 19)
            if hasattr(self, "tpl_font_size_lbl"):
                self.tpl_font_size_lbl.setText(f"ДМ {sz:g}мм")
            if hasattr(self, "tpl_bold_btn"):
                self.tpl_bold_btn.setChecked(False)
            if hasattr(self, "tpl_italic_btn"):
                self.tpl_italic_btn.setChecked(False)
            if hasattr(self, "tpl_line_spacing_lbl"):
                self.tpl_line_spacing_lbl.setText("—")
        else:
            pt = int(f.get("font_size") or 10)
            ls = float(f.get("line_spacing") or 1.15)
            if hasattr(self, "tpl_font_size_lbl"):
                self.tpl_font_size_lbl.setText(f"{pt} pt")
            if hasattr(self, "tpl_bold_btn"):
                self.tpl_bold_btn.setChecked(bool(f.get("bold", False)))
            if hasattr(self, "tpl_italic_btn"):
                self.tpl_italic_btn.setChecked(bool(f.get("italic", False)))
            if hasattr(self, "tpl_line_spacing_lbl"):
                self.tpl_line_spacing_lbl.setText(f"{ls:.2f}")

    def _tpl_on_table_row_selected(self, tab_key: str, table: QTableWidget):
        """Синхронизирует выбор строки в модели полей с визуальным холстом и индикатором шрифта."""
        row = table.currentRow()
        if hasattr(self, "label_preview") and row >= 0:
            self.label_preview._selected = (tab_key, row)
            self.label_preview.update()
            fields = self._collect_fields_from_table(tab_key)
            if 0 <= row < len(fields):
                self._tpl_sync_selected_field_ui(fields[row])

    def _tpl_update_linked_dm_status(self):
        if not hasattr(self, "tpl_linked_dm_label") or not hasattr(self, "label_preview"):
            return
        dm_code, sn_val, gtin_val, matched_shk = self.label_preview._resolve_sample_dm()
        if not dm_code:
            return
        fields = self.label_preview.product_fields
        self.tpl_linked_dm_label.setText(
            f"GTIN: {gtin_val}  ·  SN: {sn_val}  ·  "
            + (f"Полей товара: {len(fields)}" if fields else "Подробные данные товара отсутствуют")
        )

    def _tpl_refresh_catalog(self):
        self._tpl_catalog_query("batches", self.tpl_batch_combo.currentData() or "")

    def _tpl_batch_selected(self):
        # Only a *different* batch invalidates the last good product. Refreshing
        # the same batch must not erase its preview while SQL is unavailable.
        key = self.tpl_batch_combo.currentData() or ""
        if self._tpl_product_batch != key:
            self._tpl_catalog_error = ""
            self._tpl_catalog_request += 1
            self._tpl_product_batch = key
            self._tpl_set_products([], "")
        if key:
            self.tpl_linked_dm_label.setText("Загрузка товаров партии…")
            self.tpl_linked_dm_label.setToolTip("")
            self._tpl_catalog_query("products", key)

    def _tpl_set_products(self, records, wanted_gtin):
        combo = self.tpl_product_combo
        first_load = combo.count() <= 1
        combo.hidePopup()
        old = combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem("Выберите товар", None)
            selected = 1 if records and first_load and not wanted_gtin else 0
            for record in records:
                fields = record.get("label_fields") or {}
                name = fields.get("name_ru") or fields.get("name") or fields.get("test_name") or "Товар"
                article = fields.get("article") or fields.get("model") or fields.get("test_model")
                label = " · ".join(str(x) for x in (name, article, record["gtin"]) if x)
                combo.addItem(label, record)
                row = combo.count() - 1
                words = (label, record.get("shk"), fields.get("barcode"), fields.get("model"),
                         fields.get("article"), fields.get("size"), fields.get("color"))
                combo.setItemData(row, " ".join(str(x) for x in words if x), combo.search_role)
                if wanted_gtin and str(record["gtin"]) == wanted_gtin:
                    selected = row
            combo.setCurrentIndex(selected)
        finally:
            combo.blockSignals(old)
        self._tpl_product_selected()

    def _tpl_product_selected(self):
        record = self.tpl_product_combo.currentData()
        self.tpl_linked_dm_label.setToolTip("")
        if not record:
            self.label_preview.set_product_for_preview({"code": "", "gtin": ""})
            self.tpl_linked_dm_label.setText("Выберите партию и товар для предпросмотра")
            return
        self.label_preview.set_product_for_preview(record)
        self._tpl_update_linked_dm_status()
        if self._tpl_catalog_error:
            self.tpl_linked_dm_label.setText("Каталог недоступен. Показан последний загруженный образец этой партии.")
            self.tpl_linked_dm_label.setToolTip(self._tpl_catalog_error)

    def _tpl_catalog_query(self, kind, key):
        self._tpl_catalog_request += 1
        request = self._tpl_catalog_request

        def load():
            result = None
            error = ""
            try:
                if kind == "batches":
                    result, error = sync_mod.template_batch_choices(self.store)
                else:
                    result = sync_mod.template_batch_products(self.store,key)
            except Exception as exc:
                error = str(exc)
            try:
                self.template_catalog_ready.emit(request,kind,result,error)
            except RuntimeError:
                pass

        Thread(target=load, name="dotmark-template-catalog", daemon=True).start()

    def _on_tpl_catalog_ready(self, request, kind, result, error):
        if request != self._tpl_catalog_request:
            return
        if error or result is None:
            # An outage is not an empty catalog. Never replace the last good
            # selection with an empty result or write a sample to the template.
            cached = bool(self.tpl_product_combo.currentData())
            self._tpl_catalog_error = error or "Ошибка загрузки каталога"
            if not cached:
                self.label_preview.set_product_for_preview({"code": "", "gtin": ""})
            self.tpl_linked_dm_label.setText(
                "Каталог недоступен. Показан последний загруженный образец этой партии."
                if cached else "Каталог недоступен. Макет не изменён; обновите партии после подключения."
            )
            self.tpl_linked_dm_label.setToolTip(self._tpl_catalog_error)
            return
        self._tpl_catalog_error = ""
        self.tpl_linked_dm_label.setToolTip("")
        if kind == "batches":
            combo = self.tpl_batch_combo
            key = combo.currentData() or ""
            old = combo.blockSignals(True)
            try:
                combo.clear()
                combo.addItem("Выберите партию" if result else "Нет доступных партий", "")
                for batch, caption in result.items():
                    combo.addItem(caption, batch)
                combo.setCurrentIndex(max(0, combo.findData(key)))
            finally:
                combo.blockSignals(old)
            self._tpl_batch_selected()
            if not combo.currentData():
                self.tpl_linked_dm_label.setText(
                    "Выберите партию и товар для предпросмотра" if result else "Нет доступных партий для предпросмотра"
                )
            return
        record = self.tpl_product_combo.currentData() or {}
        self._tpl_set_products(result, str(record.get("gtin") or ""))
        if not result:
            self.tpl_linked_dm_label.setText("В партии нет кодов для предпросмотра")
        elif record and not self.tpl_product_combo.currentData():
            self.tpl_linked_dm_label.setText("Ранее выбранного товара больше нет в партии. Выберите другой товар.")

    def _tpl_refresh_preview(self):
        if hasattr(self, "_tpl_preview_timer"):
            self._tpl_preview_timer.start()

    def _tpl_refresh_preview_now(self):
        if hasattr(self, "label_preview"):
            selected = self.label_preview._ensure_selected_field(prefer_text=not self.label_preview._selected)
            self._tpl_sync_selected_field_ui(selected[2] if selected else None)
            self.label_preview.update()
        try:
            tab_key = "combined"
            widgets = self._tpl_tab_widgets.get(tab_key)
            if widgets:
                w_mm = widgets["w"].value()
                h_mm = widgets["h"].value()
                dpi = widgets["dpi"].currentText()
                widgets["orientation"].setCurrentIndex(int(w_mm < h_mm))
                self.tpl_preview_size.setText(
                    f"{int(w_mm)} × {int(h_mm)} мм · {dpi} DPI · Перетаскивание — мышь · Размер шрифта — колёсико или кнопки сверху"
                )
        except Exception:
            pass

    # ==================================================================
    # Партии и маркировка
    # ==================================================================
    def _page_pool(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(24, 20, 24, 20)
        top = QHBoxLayout()
        title = QLabel("Партии и маркировка")
        title.setObjectName("title")
        top.addWidget(title)
        top.addStretch()
        layout.setSpacing(12)
        self.pool_import_btn = QPushButton("Загрузить Excel")
        self.pool_import_btn.setProperty("primary", True)
        self.pool_import_btn.clicked.connect(self._import_codes_to_server)
        top.addWidget(self.pool_import_btn)
        refresh = QPushButton("Обновить")
        refresh.setToolTip("Перечитать партии и список рабочих ПК на связи")
        refresh.clicked.connect(self._refresh_pool_from_button)
        top.addWidget(refresh)
        layout.addLayout(top)

        self.pool_message = QLabel()
        self.pool_message.setObjectName("subtitle")
        self.pool_message.setWordWrap(True)
        self.pool_message.setTextFormat(Qt.PlainText)
        layout.addWidget(self.pool_message)
        self.pool_assignment_note = QLabel()
        self.pool_assignment_note.setTextFormat(Qt.PlainText)
        self.pool_assignment_note.setWordWrap(True)
        self.pool_assignment_note.hide()
        layout.addWidget(self.pool_assignment_note)
        self.pool_show_archived = QCheckBox("Показывать архив")
        self.pool_show_archived.toggled.connect(self._refresh_pool)
        layout.addWidget(self.pool_show_archived)
        self.pool_batch_table = table(["Партия", "Файл", "Куда загружена", "Загружена", "Всего", "Свободно", "Принято на печать"])
        self.pool_batch_table.doubleClicked.connect(self._open_batch_codes)
        self.pool_batch_table.itemSelectionChanged.connect(self._update_pool_actions)
        layout.addWidget(self.pool_batch_table, 1)
        actions = QHBoxLayout()
        for title, callback in (
            ("Коды партии", self._open_batch_codes),
            ("Сканы партии", self._open_batch_scans),
            ("История импортов", self._open_batch_import_history),
        ):
            button = QPushButton(title)
            button.clicked.connect(callback)
            actions.addWidget(button)
        self.pool_assign_btn = QPushButton("Назначить посту")
        self.pool_assign_btn.setProperty("primary", True)
        self.pool_assign_btn.setToolTip("Отправить рабочему ПК шаблон и коды выбранной партии")
        self.pool_assign_btn.clicked.connect(self._assign_batch_to_post)
        actions.addWidget(self.pool_assign_btn)
        self.pool_archive_btn = QPushButton("В архив")
        self.pool_archive_btn.setToolTip("Скрыть неиспользованную партию, сохранив коды и историю")
        self.pool_archive_btn.clicked.connect(self._change_pool_archive)
        actions.addWidget(self.pool_archive_btn)
        actions.addStretch()
        layout.addLayout(actions)
        self._update_pool_actions()
        return w

    def _update_pool_actions(self):
        if not hasattr(self, "pool_archive_btn"):
            return
        table = self.pool_batch_table
        item = table.item(table.currentRow(), 0) if table.selectedItems() else None
        row = item.data(Qt.UserRole) if item is not None else None
        archived = bool(row and row.get("archived_at"))
        self.pool_assign_btn.setEnabled(bool(row) and not archived)
        self.pool_archive_btn.setEnabled(bool(row))
        self.pool_archive_btn.setText("Вернуть из архива" if archived else "В архив")
        self.pool_archive_btn.setToolTip(
            "Вернуть партию в рабочий список" if archived
            else "Скрыть неиспользованную партию, сохранив коды и историю"
        )

    def _change_pool_archive(self):
        if sync_mod.get_pc_role(self.store) != "master":
            return
        batch = self._selected_pool_batch()
        if not batch:
            return
        archive = not batch.get("archived_at")
        if archive and QMessageBox.question(
            self, "Архив партии",
            "Убрать выбранную партию из рабочего списка? Коды и история останутся. "
            "Вернуть партию можно через «Показывать архив».",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            self._pool_stock_manager().set_supplier_batch_archived(batch["id"], archived=archive)
        except Exception as exc:
            QMessageBox.warning(self, "Архив партии", str(exc))
            return
        self.toast.show_message("Партия в архиве" if archive else "Партия возвращена из архива", "ok")
        self._refresh_pool()

    def _selected_pool_batch(self):
        item = self.pool_batch_table.item(self.pool_batch_table.currentRow(), 0)
        if item is None:
            self.toast.show_message("Выберите партию", "warn")
            return None
        return item.data(Qt.UserRole)

    def _open_batch_import_history(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("История импортов")
        dialog.resize(900, 500)
        layout = QVBoxLayout(dialog)
        imports = table(["Время", "Тип", "Название", "Файл", "Записей"])
        layout.addWidget(imports)
        try:
            mgr = self._pool_stock_manager()
            rows = [
                (row["imported_at"], "Партия КМ · архив" if row.get("archived_at") else "Партия КМ",
                 row["title"], row["source_name"], row["total"])
                for row in mgr.supplier_batch_index(include_archived=True)
            ]
            rows.extend((ts, "Данные товаров", "—", filename, count)
                        for ts, filename, count in mgr.supplier_catalog_imports())
            imports.setRowCount(len(rows))
            for index, values in enumerate(sorted(rows, key=lambda row: row[0], reverse=True)):
                for column, value in enumerate(values):
                    imports.setItem(index, column, cell(value))
        except Exception as exc:
            layout.addWidget(QLabel(str(exc)))
        dialog.exec()

    def _open_batch_scans(self):
        import print_jobs

        batch = self._selected_pool_batch()
        if batch is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Сканы партии «{batch['title']}»")
        dialog.resize(1050, 600)
        layout = QVBoxLayout(dialog)
        note = QLabel()
        layout.addWidget(note)
        scans = table(["Время", "ШК", "Серийный номер", "ПК", "Сканер", "Принтер", "Оператор", "Статус", "Подробности"])
        layout.addWidget(scans, 1)
        try:
            rows = self._pool_stock_manager().supplier_batch_scans(batch["id"])
            note.setText(f"Сканов: {len(rows)}")
            scans.setRowCount(len(rows))
            for index, row in enumerate(rows):
                values = (row["ts"], row["shk"], row["sn"], row["pc_name"], row["scanner"],
                          row["printer"], row["operator"],
                          "Отклонён" if row["state"] == "rejected" else print_jobs.STOCK_STATES.get(row["state"], row["state"]),
                          row["detail"])
                for column, value in enumerate(values):
                    scans.setItem(index, column, cell(value or "—"))
        except Exception as exc:
            note.setText(f"Не удалось получить сканы партии: {exc}")
        dialog.exec()

    def _pool_stock_manager(self):
        from mssql import MSSQLManager, load_mssql_config
        return MSSQLManager(load_mssql_config(self.store))

    def _pool_workers(self):
        heartbeats = sync_mod.read_pc_heartbeats(sync_mod.get_sync_folder(self.store))
        return {hb["worker_id"]: hb for hb in heartbeats.values()
                if hb.get("role") == "worker" and hb.get("worker_id") and hb.get("point_id")}

    def _refresh_pool_from_button(self):
        if not self._refresh_pool():
            return
        if sync_mod.get_pc_role(self.store) == "master":
            self.store.reload_points()
            count = len(self._pool_workers())
            self.toast.show_message(f"Партии обновлены. Рабочих ПК на связи: {count}.", "ok")
        else:
            self.toast.show_message("Партии обновлены.", "ok")

    def _refresh_pool(self):
        master = sync_mod.get_pc_role(self.store) == "master"
        self.pool_import_btn.setVisible(master)
        self.pool_assign_btn.setVisible(master)
        self.pool_archive_btn.setVisible(master)
        previous = self.pool_batch_table.item(self.pool_batch_table.currentRow(), 0)
        previous_row = previous.data(Qt.UserRole) if previous is not None else None
        previous_id = previous_row["id"] if previous_row else None
        self.pool_batch_table.setRowCount(0)
        self._update_pool_actions()
        try:
            rows = self._pool_stock_manager().supplier_batch_index(
                include_archived=self.pool_show_archived.isChecked()
            )
        except Exception as exc:
            self.pool_message.setText(f"Не удалось загрузить партии: {exc}")
            return False
        self.pool_message.setText(
            "Выберите партию: можно посмотреть коды, сканы и историю импорта."
            if rows else "Нет партий в этом списке. Чтобы увидеть скрытые партии, включите «Показывать архив»."
        )
        self.pool_batch_table.setRowCount(len(rows))
        selected = 0
        for index, row in enumerate(rows):
            for column, key in enumerate(("title", "source_name", "point", "imported_at", "total", "free", "printed")):
                value = row[key]
                if key == "point":
                    value = "SQL Server" if not value else f"SQL Server · ранее: {value}"
                if column == 0 and row.get("archived_at"):
                    value = f"{value} · Архив"
                item = cell(value)
                if column == 0:
                    item.setData(Qt.UserRole, row)
                self.pool_batch_table.setItem(index, column, item)
            if row["id"] == previous_id:
                selected = index
        if rows:
            self.pool_batch_table.selectRow(selected)
        self._update_pool_actions()
        return True

    def _open_batch_codes(self):
        import print_jobs

        batch = self._selected_pool_batch()
        if batch is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle(f"Коды партии «{batch['title']}»")
        dialog.resize(1160, 660)
        layout = QVBoxLayout(dialog)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        search = QLineEdit()
        search.setPlaceholderText("ШК товара, GTIN, серийный номер или код ЧЗ")
        controls.addWidget(search, 1)
        state = QComboBox()
        state.addItem("Все статусы",None)
        state_labels = {
            **print_jobs.STOCK_STATES,
            "free": "Свободен · не выдавался",
            "failed": "Ошибка печати",
            "uncertain": "Нужно проверить результат",
            "printed": "Принято на печать",
        }
        for key, label in state_labels.items():
            state.addItem(label, key)
        controls.addWidget(state)
        refresh = QPushButton("Найти")
        controls.addWidget(refresh)
        note = QLabel("Выберите код, чтобы увидеть историю")
        note.setTextFormat(Qt.PlainText)
        note.setWordWrap(True)
        layout.addWidget(note)
        help_text = QLabel(
            "Если этикетки нет, найдите товар по ШК. Для ошибки или неясного результата "
            "проверьте очередь и сам принтер. Повторяйте то же задание в «Оператор → Задания печати», "
            "только если этикетка точно не вышла."
        )
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        codes = table(["ШК товара", "GTIN", "Серийный номер", "Точка", "Состояние", "Код ЧЗ"])
        codes.horizontalHeaderItem(2).setToolTip(
            "Серийный номер из поля (21) DataMatrix. Может содержать буквы, цифры и знаки. "
            "При поиске вводите его без изменений."
        )
        codes.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        codes.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        history = table(["Время","Событие","Точка","ПК","Сканер","Принтер","Оператор","Подробности"])
        layout.addWidget(codes, 1)
        full_code = QLineEdit()
        full_code.setReadOnly(True)
        full_code.setPlaceholderText("Полный код ЧЗ выбранной строки")
        full_code.setAccessibleName("Полный код ЧЗ выбранной строки")
        layout.addWidget(full_code)
        layout.addWidget(QLabel("История выбранного кода"))
        layout.addWidget(history,1)

        def selected_code():
            item = codes.item(codes.currentRow(), 5) if codes.currentRow() >= 0 else None
            return item.data(Qt.UserRole) if item else None

        def display_part(value):
            # Показываем невидимые разделители отдельно; исходный КМ остаётся без изменений.
            return "".join(
                "[GS]" if ch == "\x1d" else f"[0x{ord(ch):02X}]"
                if ord(ch) < 32 or ord(ch) == 127 else ch
                for ch in str(value or "")
            ) or "—"

        def show_history():
            history.setRowCount(0)
            code = selected_code()
            full_code.setText(display_part(code) if code else "")
            if not code:
                return
            try:
                entries = self._pool_stock_manager().supplier_code_history(code)
            except Exception as exc:
                note.setText(f"История недоступна: {exc}")
                return
            for index,entry in enumerate(entries):
                history.insertRow(index)
                name = print_jobs.STOCK_EVENTS.get(entry["event"],entry["event"])
                if entry.get("is_copy"):
                    name = f"Копия · {name}"
                values = (entry.get("ts"),name,entry.get("point"),entry.get("pc_name"),entry.get("scanner"),
                          entry.get("printer"),entry.get("operator"),entry.get("detail"))
                for col,value in enumerate(values):
                    item = cell(str(value) if value else "—")
                    if value:
                        item.setToolTip(str(value))
                    history.setItem(index,col,item)

        def load():
            previous = selected_code()
            codes.setRowCount(0)
            history.setRowCount(0)
            try:
                rows = self._pool_stock_manager().supplier_stock(
                    batch_id=batch["id"], state=state.currentData(), search=search.text().strip()
                )
            except Exception as exc:
                note.setText(f"Список кодов недоступен: {exc}")
                return
            note.setText(
                "Показаны первые 500 кодов. Уточните ШК, серийник или статус."
                if len(rows) > 500 else f"Найдено: {len(rows)}. Полный код виден при наведении; [GS] — разделитель."
            )
            selected = 0
            shown = rows[:500]
            codes.setRowCount(len(shown))
            for index, row in enumerate(shown):
                visible_code = display_part(row["code"])
                values = (
                    display_part(row.get("barcode")), display_part(row.get("gtin")),
                    display_part(row.get("sn")), row.get("point") or "—",
                    state_labels.get(row["state"], row["state"]),
                    visible_code[:54] + ("…" if len(visible_code) > 54 else ""),
                )
                for col, value in enumerate(values):
                    item = cell(value, mono=col in (0, 1, 2, 5))
                    if col in (0, 1, 2):
                        item.setToolTip(value)
                    if col == 5:
                        item.setToolTip(visible_code)
                        item.setData(Qt.UserRole, row["code"])
                    codes.setItem(index, col, item)
                if row["code"] == previous:
                    selected = index
            if shown:
                codes.selectRow(selected)

        refresh.clicked.connect(load)
        state.currentIndexChanged.connect(load)
        search.returnPressed.connect(load)
        codes.currentItemChanged.connect(show_history)
        load()
        dialog.exec()

    def _assign_batch_to_post(self):
        if sync_mod.get_pc_role(self.store) != "master":
            return
        batch = self._selected_pool_batch()
        if batch is None or batch.get("archived_at"):
            return
        templates = self.store.list_templates()
        if not templates:
            QMessageBox.information(self, "Назначение партии", "Сначала сохраните макет в разделе «Шаблоны».")
            return
        options = {f"{tpl['name']} · {tpl['code']}": tpl["code"] for tpl in templates}
        choices = ["Выберите шаблон", *options]
        bound_code = batch.get("template_code")
        if bound_code:
            template = next((name for name, code in options.items() if code == bound_code), "")
            if not template:
                QMessageBox.information(self, "Назначение партии",
                                        "Привязанный макет недоступен. Сохраните другой шаблон и нажмите «Привязать к заказу».")
                return
        else:
            while True:
                template, ok = QInputDialog.getItem(
                    self, "Назначить партию", "Общий шаблон для GTIN без отдельной привязки:",
                    choices, 0, editable=False,
                )
                if not ok:
                    return
                if template in options:
                    break
                QMessageBox.information(self, "Назначение партии", "Выберите сохранённый шаблон этикетки.")
        self.store.reload_points()
        workers = self._pool_workers()
        if not workers:
            QMessageBox.information(
                self, "Рабочий ПК не найден",
                "Запустите Dotmark на рабочем ПК и проверьте связь с мастер-ПК в разделе «Синхронизация».",
            )
            return
        posts = {}
        for key, hb in workers.items():
            point_id = hb["point_id"]
            point = self.store.get_point(point_id) or {}
            point_label = f"{point_id} — {point['name']}" if point.get("name") and point["name"] != point_id else point_id
            posts[f"{hb.get('node_name') or 'Рабочий ПК'} · {point_label} · {key[-6:]}"] = key
        choice, ok = QInputDialog.getItem(self, "Назначить партию", "Кому выдать коды?", list(posts), editable=False)
        if not ok or choice not in posts:
            return
        count, ok = QInputDialog.getInt(
            self, "Назначить партию", "Сколько новых кодов выдать? 0 — вернуться к ранее выданным.",
            batch["free"], 0, batch["free"],
        )
        if not ok:
            return
        worker_id = posts[choice]
        current = self._pool_workers().get(worker_id)
        if current is None or current["point_id"] != workers[worker_id]["point_id"]:
            QMessageBox.information(self, "Назначение партии",
                                    "Рабочий ПК сменил точку или отключился. Выберите пост заново.")
            return
        try:
            ready = sync_mod.assign_supplier_batch(
                self.store, batch["id"], worker_id, count,
                current.get("node_name") or "", template_code=options[template],
            )
        except Exception as exc:
            QMessageBox.warning(self, "Назначение партии", str(exc))
            return
        self.pool_assignment_note.setText(
            f"Назначение сохранено: партия №{batch['id']} → {choice}. Выдано новых кодов: {count}; "
            f"неиспользованных у этого ПК: {ready}. Получение пока не подтверждено: "
            "проверьте название активной партии на рабочем ПК."
        )
        self.pool_assignment_note.show()
        self.toast.show_message("Назначение сохранено на мастер-ПК", "ok")
        self._refresh_pool()

    def _import_codes_to_server(self):
        from import_codes_window import ImportCodesWindow

        if ImportCodesWindow(self.store, self, to_server=True).exec() == QDialog.Accepted:
            self._refresh_pool()

    def _page_sync(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        def label(text, role="integrationHelp"):
            widget = QLabel(text)
            widget.setTextFormat(Qt.PlainText)
            widget.setWordWrap(True)
            widget.setObjectName(role)
            return widget

        def card(title):
            frame = QFrame()
            frame.setObjectName("card")
            layout = QVBoxLayout(frame)
            layout.setContentsMargins(16, 14, 16, 14)
            layout.setSpacing(8)
            layout.addWidget(label(title, "integrationSubheading"))
            v.addWidget(frame)
            return layout

        head = QHBoxLayout()
        head.addWidget(label("Синхронизация", "integrationHeading"), stretch=1)
        btn_refresh = QPushButton("Обновить статус")
        btn_refresh.clicked.connect(self._refresh_sync)
        head.addWidget(btn_refresh)
        v.addLayout(head)
        v.addWidget(label("Настройка связи между рабочими ПК и Мастер-ПК. Подключение к базе проверяется в разделе SQL Server."))

        role_layout = card("Роль и точка")
        rc = QGridLayout()
        rc.setHorizontalSpacing(12)
        rc.setVerticalSpacing(8)
        rc.addWidget(QLabel("Роль этого ПК"), 0, 0)
        self.sync_role_combo = QComboBox()
        self.sync_role_combo.addItem("Мастер-ПК", "master")
        self.sync_role_combo.addItem("Рабочий ПК", "worker")
        rc.addWidget(self.sync_role_combo, 0, 1)
        rc.addWidget(QLabel("Имя ПК"), 1, 0)
        self.sync_pc_name_edit = QLineEdit()
        self.sync_pc_name_edit.setPlaceholderText("Например: POST-01 или MASTER-PC")
        rc.addWidget(self.sync_pc_name_edit, 1, 1)
        rc.addWidget(QLabel("Целевая точка"), 2, 0)
        self.sync_target_point_combo = QComboBox()
        rc.addWidget(self.sync_target_point_combo, 2, 1)
        self.sync_load_points_btn = QPushButton("Загрузить точки с Мастер-ПК")
        self.sync_load_points_btn.clicked.connect(lambda: self._sync_load_master_points(show_feedback=True))
        rc.addWidget(self.sync_load_points_btn, 3, 1)
        self.sync_points_status = label("")
        rc.addWidget(self.sync_points_status, 4, 1)
        rc.setColumnStretch(1, 1)
        role_layout.addLayout(rc)
        btn_save_role = QPushButton("Применить роль")
        btn_save_role.clicked.connect(self._sync_save_pc_role)
        role_layout.addWidget(btn_save_role, alignment=Qt.AlignLeft)

        fc_v = card("Локальная связь")
        self.worker_net_widget = QWidget()
        net_layout = QVBoxLayout(self.worker_net_widget)
        net_layout.setContentsMargins(0, 0, 0, 0)
        net_layout.setSpacing(8)
        self.lbl_sync_master_target = label("")
        net_layout.addWidget(self.lbl_sync_master_target)
        self.sync_master_ip_edit = QLineEdit()
        self.sync_master_ip_edit.setPlaceholderText("IPv4 или имя Мастер-ПК")
        self.sync_master_ip_edit.textEdited.connect(self._sync_update_probe_label)
        net_layout.addWidget(self.sync_master_ip_edit)

        net_row = QHBoxLayout()
        btn_save_master_ip = QPushButton("Сохранить адрес")
        btn_save_master_ip.clicked.connect(self._sync_save_master_ip)
        net_row.addWidget(btn_save_master_ip)
        self.btn_test_master = QPushButton("Проверить доступ к Мастер-ПК")
        self.btn_test_master.setProperty("primary", True)
        self.btn_test_master.clicked.connect(self._sync_test_master_connection)
        net_row.addWidget(self.btn_test_master)
        net_row.addStretch()
        net_layout.addLayout(net_row)
        self.lbl_http_status = label("", "integrationStatus")
        net_layout.addWidget(self.lbl_http_status)
        self.lbl_sync_worker_id = label("")
        self.lbl_sync_worker_id.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_sync_worker_id.hide()
        net_layout.addWidget(self.lbl_sync_worker_id)
        net_layout.addWidget(label("Проверка не меняет настройки. Она проверяет доступ этого ПК с сохранённой целевой точкой по указанному адресу."))
        fc_v.addWidget(self.worker_net_widget)

        self.master_net_widget = QWidget()
        master_layout = QVBoxLayout(self.master_net_widget)
        master_layout.setContentsMargins(0, 0, 0, 0)
        master_layout.setSpacing(8)
        master_layout.addWidget(label("Укажите этот адрес в Dotmark на рабочих ПК:"))
        self.lbl_master_bind_addr = label("", "integrationStatus")
        self.lbl_master_bind_addr.setTextInteractionFlags(Qt.TextSelectableByMouse)
        master_layout.addWidget(self.lbl_master_bind_addr)
        self.btn_copy_master_ip = QPushButton("Скопировать IP")
        self.btn_copy_master_ip.clicked.connect(self._sync_copy_master_ip)
        master_layout.addWidget(self.btn_copy_master_ip, alignment=Qt.AlignLeft)
        self.lbl_master_srv_status = label("", "integrationStatus")
        master_layout.addWidget(self.lbl_master_srv_status)
        self.lbl_master_workers = label("")
        master_layout.addWidget(self.lbl_master_workers)
        self.lbl_master_last_report = label("")
        master_layout.addWidget(self.lbl_master_last_report)
        master_layout.addWidget(label("Отметка на Мастер-ПК не подтверждает запись в SQL Server. Не открывайте порт синхронизации для Интернета."))
        fc_v.addWidget(self.master_net_widget)
        self.lbl_sync_transport_status = label("", "integrationStatus")
        fc_v.addWidget(self.lbl_sync_transport_status)
        from docs_helper import open_doc
        transport_help = QPushButton("Настройка защищённой связи")
        def open_transport_guide():
            if not open_doc("network-upgrade.md"):
                self.toast.show_message("Не удалось открыть руководство по защищённой связи.", "warn")
        transport_help.clicked.connect(open_transport_guide)
        fc_v.addWidget(transport_help, alignment=Qt.AlignLeft)
        v.addStretch()
        return w

    def _sync_log_write(self, text: str):
        log.info("Синхронизация: %s", text)

    def _sync_save_pc_role(self):
        role = self.sync_role_combo.currentData() or "master"
        pc_name = self.sync_pc_name_edit.text().strip()
        target_pt = self.sync_target_point_combo.currentData() or ""
        sync_mod.set_pc_role(self.store, role, pc_name)
        try:
            self.store.set_setting("worker_point_id", target_pt)
            if role == "worker":
                self.store.set_setting("worker_point_explicit", "1")
        except Exception:
            self.toast.show_message("Не удалось сохранить целевую точку", "err")
            return
        location = self._refresh_workstation_point(manual_point="")
        if role == "master":
            if not sync_mod.start_master_http_server(self.store, port=sync_mod.DEFAULT_SYNC_PORT):
                self.toast.show_message("Роль сохранена, но сервер синхронизации не запустился", "err")
                self._apply_pc_role_ui()
                self._refresh_sync()
                return
        else:
            sync_mod.stop_master_http_server()
        self._apply_pc_role_ui()
        self._refresh_sync()
        role_title = "Мастер-ПК" if role == "master" else "Рабочий ПК"
        if role == "worker":
            publish = getattr(self.window(), "_publish_heartbeat_async", None)
            if publish is not None:
                publish()
        self._sync_log_write(f"Установлена роль: {role_title}; точка: {location.point_id or 'не настроена'}")
        self.toast.show_message(f"Режим сохранён: {role_title}", "ok")

    def _sync_copy_master_ip(self):
        from PySide6.QtGui import QGuiApplication
        ip_txt = getattr(self, "_sync_master_display_ip", "")
        if ip_txt:
            QGuiApplication.clipboard().setText(ip_txt)
            self.toast.show_message("IP Мастер-ПК скопирован", "ok")

    @staticmethod
    def _sync_valid_host(host):
        # The HTTP client expects a bare IPv4 address or a hostname, not a URL.
        if re.fullmatch(r"[0-9.]+", host):
            from ipaddress import IPv4Address
            try:
                IPv4Address(host)
                return True
            except ValueError:
                return False
        return bool(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9._-]{0,251}[a-zA-Z0-9])?", host))

    def _sync_save_master_ip(self):
        host = self.sync_master_ip_edit.text().strip()
        if host and not self._sync_valid_host(host):
            self.toast.show_message("Введите IPv4 или имя Мастер-ПК без порта и http://", "warn")
            return
        _, port = sync_mod.get_master_address(self.store)
        sync_mod.set_master_address(self.store, host, port)
        saved_host, saved_port = sync_mod.get_master_address(self.store)
        self._refresh_sync()
        if saved_host != host or saved_port != port:
            self.toast.show_message("Не удалось сохранить адрес Мастер-ПК", "err")
            return
        self._sync_log_write("Адрес Мастер-ПК сохранён")
        self.toast.show_message("Адрес Мастер-ПК сохранён", "ok")
        if host:
            self._sync_load_master_points(show_feedback=True)
            publish = getattr(self.window(), "_publish_heartbeat_async", None)
            if publish is not None:
                publish()

    @staticmethod
    def _sync_set_status(label, state, message):
        label.setProperty("state", state)
        label.setText(message)
        label.style().unpolish(label)
        label.style().polish(label)

    def _sync_probe_target(self, host, port):
        location = getattr(self.store, "local_point", None)
        if location is None:
            location = sync_mod.resolve_local_point(self.store)
        return host.casefold(), port, location.point_id, sync_mod.get_pc_role(self.store)

    def _sync_update_probe_label(self):
        host = self.sync_master_ip_edit.text().strip()
        _, port = sync_mod.get_master_address(self.store)
        target = self._sync_probe_target(host, port)
        pending = getattr(self, "_sync_probe_pending", None)
        last = getattr(self, "_sync_probe_last", None)
        if pending == target:
            state, message = "neutral", "Проверяем доступ для сохранённой точки…"
        elif last and last[0] == target:
            _, ok, checked_at, latency, detail = last
            if ok:
                state, message = "ok", f"Доступ этого ПК к точке подтверждён · {latency} мс · {checked_at}"
            else:
                state, message = "error", f"Доступ не подтверждён · {checked_at}. {detail}"
        else:
            state, message = "neutral", "Для этого адреса и точки доступ ещё не проверялся." if host else "Введите адрес Мастер-ПК."
        self._sync_set_status(self.lbl_http_status, state, message)

    def _sync_test_master_connection(self):
        from datetime import datetime
        from queue import Empty, SimpleQueue
        from PySide6.QtCore import QTimer

        host = self.sync_master_ip_edit.text().strip()
        if not self._sync_valid_host(host):
            self.toast.show_message("Введите IPv4 или имя Мастер-ПК без порта и http://", "warn")
            return
        _, port = sync_mod.get_master_address(self.store)
        target = self._sync_probe_target(host, port)
        self._sync_probe_pending = target
        self.btn_test_master.setEnabled(False)
        self._sync_update_probe_label()
        replies = SimpleQueue()

        def probe():
            try:
                data = sync_mod.test_master_connection(host, port, timeout=2.5, store=self.store)
                ok = bool(data.get("ok"))
                elapsed = max(0, round(float(data.get("latency_ms") or 0), 1)) if ok else 0
                detail = str(data.get("info") or "").strip()
            except Exception:
                ok, elapsed, detail = False, 0, ""
            replies.put((ok, elapsed, detail or "Проверьте настройки защищённой связи."))

        timer = QTimer(self)
        timer.setInterval(75)

        def collect():
            try:
                ok, elapsed, detail = replies.get_nowait()
            except Empty:
                return
            timer.stop()
            timer.deleteLater()
            checked_at = datetime.now().strftime("%d.%m.%Y %H:%M:%S")
            self._sync_probe_pending = None
            self._sync_probe_last = (target, ok, checked_at, elapsed, detail)
            self.btn_test_master.setEnabled(True)
            self._sync_update_probe_label()
            self._sync_log_write("Проверка связи: доступ подтверждён" if ok else "Проверка связи: доступ не подтверждён")

        Thread(target=probe, daemon=True).start()
        timer.timeout.connect(collect)
        timer.start()

    @staticmethod
    def _sync_local_ipv4_addresses():
        from PySide6.QtNetwork import QAbstractSocket, QNetworkInterface
        return sorted({
            address.toString()
            for address in QNetworkInterface.allAddresses()
            if address.protocol() == QAbstractSocket.IPv4Protocol and not address.isLoopback()
            and not address.toString().startswith("169.254.")
        })

    def _sync_load_master_points(self, *, show_feedback=False):
        import json
        from queue import Empty, SimpleQueue
        from PySide6.QtCore import QTimer

        if sync_mod.get_pc_role(self.store) != "worker":
            return
        address = sync_mod.get_master_address(self.store)
        def status(message):
            for label in ("sync_points_status", "devices_points_status"):
                if hasattr(self, label):
                    getattr(self, label).setText(message)

        if not address[0]:
            status("Мастер-ПК не указан. Показаны точки из локального справочника.")
            if show_feedback:
                self.toast.show_message("Сначала сохраните адрес Мастер-ПК", "warn")
            return
        if getattr(self, "_sync_points_pending", None) == address:
            self._sync_points_feedback |= show_feedback
            status("Загружаем точки с Мастер-ПК…")
            return
        self._sync_points_pending = address
        token = self._sync_points_token = getattr(self, "_sync_points_token", 0) + 1
        self._sync_points_feedback = show_feedback
        if hasattr(self, "sync_load_points_btn"):
            self.sync_load_points_btn.setEnabled(False)
        status("Загружаем точки с Мастер-ПК…")
        replies = SimpleQueue()

        def fetch():
            try:
                replies.put(sync_mod.download_master_points(address))
            except Exception as exc:
                log.info("Не удалось загрузить справочник точек: %s", exc)
                replies.put(None)

        timer = QTimer(self)

        def collect():
            try:
                points = replies.get_nowait()
            except Empty:
                return
            timer.stop()
            timer.deleteLater()
            if self._sync_points_token != token:
                return
            self._sync_points_pending = None
            if hasattr(self, "sync_load_points_btn"):
                self.sync_load_points_btn.setEnabled(True)
            if sync_mod.get_pc_role(self.store) != "worker" or sync_mod.get_master_address(self.store) != address:
                return
            if points is None:
                fallback = ("Показан последний полученный справочник."
                            if sync_mod.master_point_catalog(self.store) is not None else "Показаны локальные точки.")
                status("Справочник Мастер-ПК недоступен. " + fallback)
                return
            try:
                self.store.set_setting("master_point_catalog", json.dumps({"address": address, "points": points}))
            except Exception:
                status("Не удалось сохранить справочник точек.")
                return
            if hasattr(self, "sync_target_point_combo"):
                self._sync_fill_point_choices(points, self.sync_target_point_combo.currentData())
            if hasattr(self, "devices_tree"):
                self._refresh_devices()
            else:
                self._refresh_workstation_point()
            status(f"Точек с Мастер-ПК: {len(points)}")
            if self._sync_points_feedback:
                self.toast.show_message("Справочник точек обновлён с Мастер-ПК", "ok")

        timer.timeout.connect(collect)
        timer.start(75)
        Thread(target=fetch, daemon=True).start()

    def _refresh_sync(self):
        from datetime import datetime

        role = sync_mod.get_pc_role(self.store)
        pc_name = sync_mod.get_pc_node_name(self.store)
        idx = self.sync_role_combo.findData(role)
        if idx >= 0:
            self.sync_role_combo.setCurrentIndex(idx)
        self.sync_pc_name_edit.setText(pc_name)

        is_master = role == "master"
        self.master_net_widget.setVisible(is_master)
        self.worker_net_widget.setVisible(not is_master)
        transport_status = getattr(sync_mod, "sync_transport_status", None)
        status = {}
        if transport_status is not None:
            status = transport_status(self.store, master=is_master)
            self._sync_set_status(self.lbl_sync_transport_status,
                                  "ok" if status.get("ok") else "warning", status.get("info", ""))
        else:
            self.lbl_sync_transport_status.hide()
        worker_id = str(status.get("worker_id") or "")
        self.lbl_sync_worker_id.setText(f"Идентификатор для регистрации на Мастер-ПК: {worker_id}")
        self.lbl_sync_worker_id.setVisible(not is_master and bool(worker_id))
        points = getattr(self.store, "points", []) or []

        if is_master:
            bind_host = str(status.get("bind_host") or "").strip()
            port = status.get("port") or sync_mod.DEFAULT_SYNC_PORT
            if bind_host in ("127.0.0.1", "::1", "localhost"):
                address_info = f"{bind_host}:{port} · только этот ПК"
                self._sync_master_display_ip = ""
            elif bind_host in ("0.0.0.0", "::"):
                address_info = f"Порт {port}, все интерфейсы. Для подключения используйте имя из сертификата."
                self._sync_master_display_ip = ""
            elif bind_host:
                address_info = f"{bind_host}:{port}"
                self._sync_master_display_ip = bind_host
            else:
                address_info = "Защищённый адрес сервиса не определён"
                self._sync_master_display_ip = ""
            self.lbl_master_bind_addr.setText(address_info)
            self.btn_copy_master_ip.setEnabled(bool(self._sync_master_display_ip))
            running = sync_mod.is_master_http_running()
            self._sync_set_status(
                self.lbl_master_srv_status, "ok" if running else "warning",
                "Служба синхронизации запущена" if running else
                "Служба синхронизации остановлена. Проверьте, что роль Мастер-ПК применена.",
            )
            try:
                heartbeats = sync_mod.read_pc_heartbeats(sync_mod.get_sync_folder(self.store))
                count = len({
                    str(hb.get("worker_id") or hb.get("hostname") or hb.get("node_name") or hb.get("ip")).casefold()
                    for hb in heartbeats.values()
                    if hb.get("role") == "worker"
                    and any(hb.get(key) for key in ("worker_id", "hostname", "node_name", "ip"))
                })
                self.lbl_master_workers.setText(f"Рабочих ПК на связи: {count} · за последние 90 секунд")
            except (OSError, TypeError, ValueError):
                self.lbl_master_workers.setText("Не удалось обновить список рабочих ПК.")
            latest = None
            for point in points:
                point_id = point.get("id")
                if not point_id:
                    continue
                try:
                    stamp = datetime.fromisoformat(str(self.store.get_setting(f"last_import_{point_id}") or ""))
                    if latest is None or stamp > latest[0]:
                        latest = (stamp, str(point_id))
                except (TypeError, ValueError):
                    continue
            self.lbl_master_last_report.setText(
                f"Последняя отметка обработки отчёта: {latest[0]:%d.%m.%Y %H:%M:%S} · {latest[1]}"
                if latest else "Отметок обработки отчётов пока нет."
            )
        else:
            host, port = sync_mod.get_master_address(self.store)
            if not self.sync_master_ip_edit.isModified() or self.sync_master_ip_edit.text().strip() == host:
                self.sync_master_ip_edit.setText(host)
                self.sync_master_ip_edit.setModified(False)
            self.lbl_sync_master_target.setText(
                f"Сохранённый адрес: {host}:{port}" if host else f"Адрес ещё не задан · порт {port}"
            )
            self._sync_update_probe_label()

        try:
            location = getattr(self.store, "local_point", None)
            saved_point = location.point_id if location is not None else self.store.get_setting("worker_point_id") or ""
        except (OSError, ValueError):
            saved_point = ""
        self.sync_load_points_btn.setVisible(not is_master)
        self.sync_points_status.setVisible(not is_master)
        catalog = sync_mod.master_point_catalog(self.store) if not is_master else None
        if not getattr(self, "_sync_points_pending", None):
            self.sync_points_status.setText(
                f"Точек с Мастер-ПК: {len(catalog)}" if catalog is not None else "Показаны точки из локального справочника."
            )
        self._sync_fill_point_choices(catalog if catalog is not None else points, saved_point)

    def _sync_fill_point_choices(self, points, selected):
        self.sync_target_point_combo.blockSignals(True)
        try:
            self.sync_target_point_combo.clear()
            self.sync_target_point_combo.addItem("Точка не настроена", "")
            for point in points:
                point_id = point.get("id")
                if point_id:
                    self.sync_target_point_combo.addItem(
                        f"{point_id} — {point.get('name', point_id)}", point_id,
                    )
            idx = self.sync_target_point_combo.findData(selected)
            if idx >= 0:
                self.sync_target_point_combo.setCurrentIndex(idx)
        finally:
            self.sync_target_point_combo.blockSignals(False)


    # ==================================================================
    # DISCREPANCIES (расхождения: сканы vs коды)
    # ==================================================================
    def _page_discrepancies(self) -> QWidget:
        from PySide6.QtCore import QTimer

        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(12)

        head = QHBoxLayout()
        tt = QLabel("Расхождения")
        tt.setObjectName("integrationHeading")
        head.addWidget(tt, stretch=1)
        btn_refresh = QPushButton("Обновить")
        btn_refresh.clicked.connect(self._refresh_discrepancies)
        head.addWidget(btn_refresh)
        v.addLayout(head)

        scope = QHBoxLayout()
        scope.setSpacing(8)
        scope.addWidget(QLabel("Точка"))
        self.disc_point_filter = QComboBox()
        self.disc_point_filter.setMinimumWidth(180)
        self.disc_point_filter.addItem("Все точки", None)
        for point in self.store.points:
            self.disc_point_filter.addItem(f"{point['id']} — {point['name']}", point["id"])
        idx = self.disc_point_filter.findData(self.store.current_point)
        if idx >= 0:
            self.disc_point_filter.setCurrentIndex(idx)
        scope.addWidget(self.disc_point_filter)
        scope.addStretch()
        v.addLayout(scope)

        tabs = QTabWidget()
        v.addWidget(tabs, stretch=1)

        review = QWidget()
        review_layout = QVBoxLayout(review)
        review_layout.setContentsMargins(12, 12, 12, 12)
        review_layout.setSpacing(8)
        review_help = QLabel(
            "Здесь выданные коды без отметки о печати в локальных данных. Если по коду есть задание, "
            "сначала проверьте «Оператор → Задания печати» на рабочем ПК. Отсутствие отметки не доказывает, что этикетка не вышла."
        )
        review_help.setObjectName("integrationHelp")
        review_help.setWordWrap(True)
        review_layout.addWidget(review_help)
        search_row = QHBoxLayout()
        self.disc_print_search = QLineEdit()
        self.disc_print_search.setPlaceholderText("Поиск по ШК товара, GTIN, серийному номеру или коду ЧЗ")
        self.disc_print_search.setClearButtonEnabled(True)
        search_row.addWidget(self.disc_print_search, stretch=1)
        btn_export_unp = QPushButton("Экспорт списка CSV")
        btn_export_unp.clicked.connect(self._export_unprinted)
        search_row.addWidget(btn_export_unp)
        review_layout.addLayout(search_row)
        self.disc_unprinted_count = QLabel("")
        self.disc_unprinted_count.setObjectName("integrationHelp")
        review_layout.addWidget(self.disc_unprinted_count)

        self.disc_unprinted_table = table([
            "ШК товара", "GTIN", "Серийный номер", "Точка", "Оператор", "Статус на этом ПК"
        ])
        print_header = self.disc_unprinted_table.horizontalHeader()
        for column, width in enumerate((120, 125, 140, 76, 131)):
            print_header.setSectionResizeMode(column, QHeaderView.Interactive)
            print_header.resizeSection(column, width)
        print_header.setSectionResizeMode(5, QHeaderView.Stretch)
        self.disc_unprinted_table.setMinimumHeight(130)
        self.disc_unprinted_table.setSelectionMode(QAbstractItemView.SingleSelection)
        review_layout.addWidget(self.disc_unprinted_table, stretch=1)
        self.disc_selected_code = QLabel("")
        self.disc_selected_code.setTextFormat(Qt.PlainText)
        self.disc_selected_code.setWordWrap(True)
        self.disc_selected_code.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.disc_selected_code.setObjectName("integrationHelp")
        review_layout.addWidget(self.disc_selected_code)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.disc_retry_button = QPushButton("Повтор без задания")
        self.disc_retry_button.clicked.connect(self._disc_reprint_selected)
        actions.addWidget(self.disc_retry_button)
        self.disc_mark_button = QPushButton("Подтвердить выход этикетки")
        self.disc_mark_button.clicked.connect(self._disc_mark_selected_printed)
        actions.addWidget(self.disc_mark_button)
        actions.addStretch()
        review_layout.addLayout(actions)
        self.disc_unprinted_table.itemSelectionChanged.connect(self._disc_print_selection_changed)
        self._disc_print_selection_changed()
        tabs.addTab(review, "Проверка печати")

        comparison = QWidget()
        comp_layout = QVBoxLayout(comparison)
        comp_layout.setContentsMargins(12, 12, 12, 12)
        comp_layout.setSpacing(8)
        comp_help = QLabel("Сравнение по GTIN и точке. Перебор означает, что сканов больше, чем кодов в пуле.")
        comp_help.setObjectName("integrationHelp")
        comp_help.setWordWrap(True)
        comp_layout.addWidget(comp_help)
        filters = QHBoxLayout()
        filters.setSpacing(8)
        self.disc_only_overflow = QCheckBox("Только перебор")
        self.disc_only_overflow.stateChanged.connect(self._refresh_discrepancy_summary)
        filters.addWidget(self.disc_only_overflow)
        self.disc_only_unprinted = QCheckBox("Только без отметки печати")
        self.disc_only_unprinted.stateChanged.connect(self._refresh_discrepancy_summary)
        filters.addWidget(self.disc_only_unprinted)
        filters.addStretch()
        btn_export = QPushButton("Экспорт сверки CSV")
        btn_export.clicked.connect(self._export_discrepancies)
        filters.addWidget(btn_export)
        comp_layout.addLayout(filters)
        self.disc_summary = QLabel("")
        self.disc_summary.setObjectName("integrationHelp")
        comp_layout.addWidget(self.disc_summary)
        self.disc_table = table(["GTIN", "Точка", "Кодов", "Сканов", "Использовано", "Свободно", "Статус"])
        comp_layout.addWidget(self.disc_table, stretch=1)
        tabs.addTab(comparison, "Сканы и остатки")

        self._disc_print_search_timer = QTimer(w)
        self._disc_print_search_timer.setSingleShot(True)
        self._disc_print_search_timer.setInterval(180)
        self._disc_print_search_timer.timeout.connect(self._refresh_discrepancy_print_review)
        self.disc_print_search.textChanged.connect(lambda _: self._disc_print_search_timer.start())
        self.disc_print_search.returnPressed.connect(self._refresh_discrepancy_print_review)
        self.disc_point_filter.currentIndexChanged.connect(self._refresh_discrepancies)
        return w

    def _disc_print_selection_changed(self):
        selected = self.disc_unprinted_table.selectionModel().selectedRows()
        rows = getattr(self, "_unprinted_rows", [])
        row = rows[selected[0].row()] if selected and 0 <= selected[0].row() < len(rows) else None
        self.disc_retry_button.setEnabled(bool(row) and not row.get("status"))
        self.disc_mark_button.setEnabled(bool(row) and row.get("status") not in ("queued", "printing", "uncertain", "printed"))
        if not row:
            self.disc_selected_code.setText("Выберите строку, чтобы увидеть код ЧЗ и доступные действия.")
        else:
            code = self._disc_display_code(row.get("code"))
            self.disc_selected_code.setText(f"Код ЧЗ: {code}")

    @staticmethod
    def _disc_display_code(value):
        return "".join(
            "[GS]" if ch == "\x1d" else f"[0x{ord(ch):02X}]"
            if ord(ch) < 32 or ord(ch) == 127 else ch
            for ch in str(value or "")
        ) or "—"

    def _refresh_discrepancies(self):
        self._refresh_discrepancy_summary()
        self._refresh_discrepancy_print_review()

    def _query_discrepancy_summary(self):
        point = self.disc_point_filter.currentData()
        rows = self.store.get_discrepancies(point=point)
        if self.disc_only_unprinted.isChecked():
            pending = self._count_unprinted_by_gtin(point)
            rows = [r for r in rows if pending.get((r["gtin"], r["point"] or "—"), 0)]
        if self.disc_only_overflow.isChecked():
            rows = [r for r in rows if r["overflow"]]
        return rows

    def _refresh_discrepancy_summary(self):
        try:
            rows = self._query_discrepancy_summary()
        except Exception:
            log.exception("Не удалось загрузить сверку сканов и остатков")
            self.disc_table.setRowCount(0)
            self.disc_summary.setText("Не удалось загрузить сверку.")
            return

        t = self.disc_table
        t.setRowCount(0)

        total_overflow = 0

        for r in rows:
            i = t.rowCount(); t.insertRow(i)
            t.setItem(i, 0, cell(r["gtin"], mono=True))
            t.setItem(i, 1, cell(r["point"] or "—"))

            t.setItem(i, 2, cell(r["total"], mono=True))

            scans_color = "#ef4444" if r["overflow"] else "#e6edf3"
            t.setItem(i, 3, cell(r["scans"], scans_color, mono=True))

            t.setItem(i, 4, cell(r["used"], mono=True))
            t.setItem(i, 5, cell(r["free"], "#22c55e", mono=True))

            if r["overflow"]:
                status = f"Перебор +{r['scans'] - r['total']}"
                status_color = "#ef4444"
                total_overflow += 1
            else:
                status = "В пределах пула"
                status_color = "#22c55e"

            t.setItem(i, 6, cell(status, status_color))

        self.disc_summary.setText(
            f"Строк по GTIN и точке: {len(rows)} · "
            f"с перебором: {total_overflow}"
        )
        if total_overflow > 0:
            self.disc_summary.setStyleSheet(
                "color:#ef4444; font-size:11px; font-weight:600;"
            )
        else:
            self.disc_summary.setStyleSheet("color:#8b97a6; font-size:11px;")



    def _count_unprinted_by_gtin(self, point: str = None) -> dict:
        import db
        with db.get_conn() as conn:
            if point:
                rows = conn.execute(
                    "SELECT gtin, used_point AS point, COUNT(*) AS cnt "
                    "FROM pool_codes "
                    "WHERE used = 1 AND printed = 0 AND used_point = ? "
                    "GROUP BY gtin, used_point",
                    (point,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT gtin, used_point AS point, COUNT(*) AS cnt "
                    "FROM pool_codes "
                    "WHERE used = 1 AND printed = 0 "
                    "GROUP BY gtin, used_point"
                ).fetchall()
        return {(r["gtin"], r["point"] or "—"): r["cnt"] for r in rows}


    def _refresh_discrepancy_print_review(self):
        self._disc_print_search_timer.stop()
        self._refresh_unprinted_codes(self.disc_point_filter.currentData())

    @staticmethod
    def _query_discrepancy_print_review(point, search):
        # A master cannot infer a worker's print queue from the local pool.
        import db
        where = ["p.used=1 AND p.printed=0"]
        params = []
        if point:
            where.append("p.used_point=?")
            params.append(point)
        if search:
            search = re.sub(r"\[GS\]", "\x1d", search, flags=re.IGNORECASE)
            where.append(
                "(instr(lower(p.gtin),lower(?))>0 OR instr(lower(COALESCE(p.sn,'')),lower(?))>0 "
                "OR instr(lower(p.code),lower(?))>0 OR instr(lower(COALESCE(NULLIF(j.barcode,''),s.foreign_code,'')),lower(?))>0)"
            )
            params.extend([search] * 4)
        with db.get_conn() as conn:
            rows = conn.execute(
                "SELECT p.id,p.gtin,p.code,p.sn,p.used_point,p.created_at,j.status, "
                "COALESCE(NULLIF(j.barcode,''),s.foreign_code) AS barcode, "
                "COALESCE(NULLIF(j.operator,''),s.operator) AS operator "
                "FROM pool_codes p LEFT JOIN scan_events j ON j.rowid=("
                "SELECT rowid FROM scan_events WHERE cz_code=p.code AND is_copy=0 AND print_config IS NOT NULL "
                "ORDER BY rowid DESC LIMIT 1) "
                "LEFT JOIN scanned_shk s ON (NULLIF(j.barcode,'') IS NULL OR NULLIF(j.operator,'') IS NULL) "
                "AND s.id=(SELECT id FROM scanned_shk WHERE cz_code=p.code "
                "AND (p.used_point IS NULL OR point=p.used_point) ORDER BY id DESC LIMIT 1) "
                "WHERE " + " AND ".join(where) + " ORDER BY p.id DESC LIMIT 501",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def _refresh_unprinted_codes(self, point: str = None):
        term = self.disc_print_search.text().strip(" \r\n\t")
        failed = False
        try:
            rows = self._query_discrepancy_print_review(point, term)
        except Exception:
            log.exception("Не удалось загрузить коды для проверки печати")
            rows, failed = [], True

        self._unprinted_rows = rows[:500]
        t = self.disc_unprinted_table
        t.setRowCount(0)
        for r in self._unprinted_rows:
            idx = t.rowCount()
            t.insertRow(idx)
            status = r.get("status")
            status_text = {
                "queued": "В очереди",
                "printing": "Отправляется",
                "failed": "Ошибка печати",
                "uncertain": "Нужно проверить выход",
                "printed": "Передача зарегистрирована",
            }.get(status, "Нет записи очереди на этом ПК")
            status_color = (
                "#f87171" if status == "failed"
                else "#f59e0b" if status == "uncertain" else None
            )
            values = (r.get("barcode"), r.get("gtin"), r.get("sn"), r.get("used_point"), r.get("operator"), status_text)
            for col, value in enumerate(values):
                item = cell(value or "—", color=status_color if col == 5 else None, mono=col < 3)
                if col == 2:
                    item.setToolTip(self._disc_display_code(r.get("code")))
                elif col == 5:
                    item.setToolTip(status_text)
                t.setItem(idx, col, item)
        if failed:
            message = "Не удалось прочитать локальные данные. Нажмите «Обновить»."
        elif not rows:
            message = "По этому поиску ничего не найдено." if term else "Нет выданных кодов без отметки печати в этой выборке."
        elif len(rows) > 500:
            message = "Первые 500 записей. Уточните поиск или выберите точку."
        else:
            message = f"На проверку: {len(rows)}"
        self.disc_unprinted_count.setText(message)
        self._disc_print_selection_changed()

    @staticmethod
    def _disc_local_print_job_status(code):
        # A direct-admin reprint is only for legacy codes with no known queue entry.
        import db
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT status FROM scan_events WHERE cz_code=? AND print_config IS NOT NULL "
                "AND status IN ('queued','printing','failed','uncertain','printed') "
                "ORDER BY CASE WHEN status='printed' THEN 1 ELSE 0 END, rowid DESC LIMIT 1",
                (code,),
            ).fetchone()
        return row["status"] if row else None

    def _disc_allow_legacy_reprint(self, code):
        try:
            status = self._disc_local_print_job_status(code)
        except Exception:
            log.exception("Не удалось проверить очередь перед повтором печати")
            self.toast.show_message("Очередь не проверена. Повтор отменён.", "warn")
            return False
        if status == "printed":
            self.toast.show_message("Код уже передавался принтеру. Проверьте этикетку на посту.", "warn")
            return False
        if status:
            self.toast.show_message("По коду есть задание. Откройте «Оператор → Задания печати» на этом ПК.", "warn")
            return False
        return True

    def _disc_reprint_selected(self):
        rows = self.disc_unprinted_table.selectionModel().selectedRows()
        if not rows:
            self.toast.show_message("Выберите код из списка", "warn")
            return

        idx = rows[0].row()
        if idx >= len(getattr(self, "_unprinted_rows", [])):
            return

        r = self._unprinted_rows[idx]
        code = r.get("code")
        point = r.get("used_point") or self.store.current_point
        if not code:
            self.toast.show_message("У выбранной строки нет кода маркировки", "warn")
            return
        if not self._disc_allow_legacy_reprint(code):
            return
        reply = QMessageBox.question(
            self, "Повтор отправки кода",
            "Убедитесь, что этикетка не вышла и задание не ждёт печати на рабочем ПК. "
            "Если задание есть, используйте «Оператор → Задания печати» на рабочем ПК.\n\n"
            "Этикетка точно не вышла и задания в очереди нет? Отправить тот же код ещё раз?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes or not self._disc_allow_legacy_reprint(code):
            return

        from printer import print_code, load_config, get_printer_for_point
        cfg = load_config()
        cfg_for_point = get_printer_for_point(cfg, point)

        try:
            result = print_code(code, cfg_for_point)
        except Exception as e:
            result = {"ok": False, "info": f"{type(e).__name__}: {e}"}

        if result["ok"]:
            self.store.mark_printed(code, point=point)
            self.store.increment_counter("prints")
            self.store.log("Перепечать (админ)", point=point,
                           operator="админ", result="передано принтеру")
            self.toast.show_message("Задание передано принтеру. Проверьте выход этикетки.", "ok")
            self._refresh_discrepancies()
        else:
            self.store.increment_counter("errors")
            self.toast.show_message(f"Ошибка: {result['info']}", "err")


    def _disc_mark_selected_printed(self):
        rows = self.disc_unprinted_table.selectionModel().selectedRows()
        if not rows:
            self.toast.show_message("Выберите код из списка", "warn")
            return

        idx = rows[0].row()
        if idx >= len(getattr(self, "_unprinted_rows", [])):
            return

        r = self._unprinted_rows[idx]
        code = r.get("code")
        point = r.get("used_point") or self.store.current_point

        reply = QMessageBox.question(
            self, "Пометить как напечатанный?",
            f"Пометить код как напечатанный?\n\n"
            f"GTIN: {r.get('gtin')}\n"
            f"SN: {r.get('sn')}\n\n"
            f"Используйте, если этикетка напечатана вручную\n"
            f"или принтер напечатал, но система не подтвердила.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        self.store.mark_printed(code, point=point)
        self.store.log("Помечено напечатанным (админ)", point=point,
                       operator="админ", result="успех")
        self.toast.show_message("Помечено", "ok")
        self._refresh_discrepancies()


    def _export_unprinted(self):
        from PySide6.QtWidgets import QFileDialog
        import csv
        from datetime import datetime

        path, _ = QFileDialog.getSaveFileName(
            self,
            "Экспорт ненапечатанных",
            f"dotmark_unprinted_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.csv",
            "CSV (*.csv);;Все файлы (*)"
        )
        if not path:
            return

        self._refresh_discrepancy_print_review()
        rows = self._unprinted_rows
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f, delimiter=";")
                writer.writerow(["GTIN", "Код ЧЗ", "SN", "Точка", "Добавлен", "ШК товара", "Оператор", "Статус очереди"])
                for r in rows:
                    writer.writerow([
                        r.get("gtin", ""),
                        r.get("code", ""),
                        r.get("sn", ""),
                        r.get("used_point", ""),
                        r.get("created_at", ""),
                        r.get("barcode") or "",
                        r.get("operator") or "",
                        r.get("status") or "",
                    ])
            self.toast.show_message(f"Экспортировано: {len(rows)} строк", "ok")
        except Exception as e:
            self.toast.show_message(f"Ошибка: {e}", "err")


    def _export_discrepancies(self):
        from PySide6.QtWidgets import QFileDialog
        import csv
        from datetime import datetime

        path, _ = QFileDialog.getSaveFileName(
            self,
            "Экспорт расхождений",
            f"dotmark_discrepancies_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.csv",
            "CSV (*.csv);;Все файлы (*)"
        )
        if not path:
            return

        try:
            rows = self._query_discrepancy_summary()
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f, delimiter=";")
                writer.writerow([
                    "GTIN", "Точка", "Кодов", "Сканов",
                    "Использовано", "Свободно", "Перебор"
                ])
                for r in rows:
                    writer.writerow([
                        r["gtin"], r["point"] or "", r["total"], r["scans"],
                        r["used"], r["free"],
                        ("да" if r["overflow"] else "нет"),
                    ])
            self.toast.show_message(f"Экспортировано: {len(rows)} строк", "ok")
        except Exception as e:
            self.toast.show_message(f"Ошибка: {e}", "err")

    # ==================================================================
    # PRINTER (принтеры по точкам)
    # ==================================================================
    def _page_printer(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        tt = QLabel("Принтеры по точкам")
        tt.setObjectName("title")
        v.addWidget(tt)

        sub = QLabel(
            "Каждая точка использует свой принтер. "
            "Если для точки не задан — используется общий (fallback)."
        )
        sub.setObjectName("subtitle")
        sub.setWordWrap(True)
        v.addWidget(sub)

        point_card = QFrame(); point_card.setObjectName("card")
        pc = QHBoxLayout(point_card)
        pc.setContentsMargins(18, 12, 18, 12)
        pc.setSpacing(10)

        pc.addWidget(QLabel("Настроить принтер для точки:"))
        self.printer_point_combo = QComboBox()
        self.printer_point_combo.setFixedWidth(240)
        for p in self.store.points:
            self.printer_point_combo.addItem(
                f"{p['id']} — {p['name']}", p["id"]
            )
        idx = self.printer_point_combo.findData(self.store.current_point)
        if idx >= 0:
            self.printer_point_combo.setCurrentIndex(idx)
        self.printer_point_combo.currentIndexChanged.connect(self._refresh_printer_form)
        pc.addWidget(self.printer_point_combo)

        pc.addStretch(1)
        v.addWidget(point_card)

        card = QFrame(); card.setObjectName("card")
        cv = QVBoxLayout(card)
        cv.setContentsMargins(18, 14, 18, 14)
        cv.setSpacing(10)

        h = QHBoxLayout()
        h.addWidget(QLabel("Найденные принтеры Windows:"))
        btn_scan = QPushButton("🔄 Обновить список")
        btn_scan.clicked.connect(self._refresh_printer_table)
        h.addStretch(1)
        h.addWidget(btn_scan)
        cv.addLayout(h)

        self.printer_table = table(["Принтер", "Порт", "Язык", "По умолчанию"])
        self.printer_table.setMinimumHeight(150)
        self.printer_table.itemSelectionChanged.connect(self._on_printer_select)
        cv.addWidget(self.printer_table)

        v.addWidget(card)

        card2 = QFrame(); card2.setObjectName("card")
        g = QGridLayout(card2)
        g.setContentsMargins(18, 14, 18, 14)
        g.setSpacing(10)

        self.cfg_printer_name = QLineEdit()
        self.cfg_printer_ip   = QLineEdit()
        self.cfg_printer_port = QLineEdit()
        self.cfg_printer_lang = QComboBox()
        self.cfg_printer_lang.addItems(["auto", "zpl", "tspl", "ezpl", "windows"])
        self.cfg_label_w = QLineEdit()
        self.cfg_label_h = QLineEdit()
        self.cfg_dpi     = QComboBox()
        self.cfg_dpi.addItems(["203", "300", "600"])
        self.cfg_copies  = QLineEdit()

        self.cfg_label_w.hide()
        self.cfg_label_h.hide()
        self.cfg_dpi.hide()
        self.lbl_printer_tpl_info = QLabel("Из активного макета во вкладке «Шаблоны»")
        self.lbl_printer_tpl_info.setStyleSheet("color:#38bdf8; font-weight:600;")

        rows = [
            ("Принтер (имя Windows):", self.cfg_printer_name),
            ("IP-адрес (если сеть):",  self.cfg_printer_ip),
            ("Порт:",                  self.cfg_printer_port),
            ("Язык команд:",           self.cfg_printer_lang),
            ("Копий:",                 self.cfg_copies),
            ("Размер и DPI этикетки:", self.lbl_printer_tpl_info),
        ]
        for i, (lbl, widget) in enumerate(rows):
            l = QLabel(lbl); l.setStyleSheet("color:#8b97a6;")
            g.addWidget(l, i, 0)
            g.addWidget(widget, i, 1)

        v.addWidget(card2)

        fallback_card = QFrame(); fallback_card.setObjectName("card")
        fb = QVBoxLayout(fallback_card)
        fb.setContentsMargins(18, 12, 18, 12)
        fb.setSpacing(6)

        fb_title = QLabel("ОБЩИЙ ПРИНТЕР (FALLBACK)")
        fb_title.setStyleSheet(
            "color:#8b97a6; font-size:11px; font-weight:600; letter-spacing:1.5px;"
        )
        fb.addWidget(fb_title)

        self.fallback_label = QLabel("")
        self.fallback_label.setStyleSheet(
            "color:#8b97a6; font-size:11px; font-family:Consolas,monospace;"
        )
        self.fallback_label.setWordWrap(True)
        fb.addWidget(self.fallback_label)

        v.addWidget(fallback_card)

        h2 = QHBoxLayout()
        btn_save = QPushButton("💾 Сохранить для точки")
        btn_save.setProperty("primary", True)
        btn_save.clicked.connect(self._save_printer_cfg)
        h2.addWidget(btn_save)

        btn_clear = QPushButton("🗑 Очистить принтер точки")
        btn_clear.clicked.connect(self._clear_printer_cfg)
        h2.addWidget(btn_clear)

        btn_test = QPushButton("🧪 Тест печати")
        btn_test.clicked.connect(self._test_print)
        h2.addWidget(btn_test)

        h2.addStretch(1)
        v.addLayout(h2)

        v.addStretch(1)
        return w

    def _refresh_printer(self):
        self._refresh_printer_table()
        self._refresh_printer_form()

    def _refresh_printer_table(self):
        t = self.printer_table
        t.setRowCount(0)
        try:
            default = default_printer()
        except Exception:
            default = ""
        for p in list_printers():
            r = t.rowCount(); t.insertRow(r)
            lang = detect_language(p["name"])
            t.setItem(r, 0, cell(p["name"]))
            t.setItem(r, 1, cell(p["port"], mono=True))
            t.setItem(r, 2, cell(lang))
            t.setItem(r, 3, cell("да" if p["name"] == default else "", "#22c55e"))

    def _refresh_printer_form(self):
        cfg = load_config()
        point = self.printer_point_combo.currentData() or self.store.current_point
        point_cfg = get_printer_for_point(cfg, point)

        self.cfg_printer_name.setText(point_cfg.get("printer_name", ""))
        self.cfg_printer_ip.setText(point_cfg.get("printer_ip", ""))
        self.cfg_printer_port.setText(str(point_cfg.get("printer_port", 9100)))
        self.cfg_printer_lang.setCurrentText(point_cfg.get("printer_lang", "auto"))
        self.cfg_label_w.setText(str(point_cfg.get("label_width_mm", 58)))
        self.cfg_label_h.setText(str(point_cfg.get("label_height_mm", 40)))
        self.cfg_dpi.setCurrentText(str(point_cfg.get("dpi", 203)))
        self.cfg_copies.setText(str(point_cfg.get("copies", 1)))

        general_name = cfg.get("printer_name", "") or "—"
        general_ip = cfg.get("printer_ip", "") or "—"
        printers = cfg.get("printers") or {}

        if point in printers:
            self.fallback_label.setText(
                f"Для точки {point} задан принтер:\n"
                f"  {printers[point].get('printer_name', '—')} "
                f"({printers[point].get('printer_lang', 'auto')})\n"
                f"Общий (fallback): {general_name} / {general_ip}"
            )
        else:
            self.fallback_label.setText(
                f"Для точки {point} свой принтер НЕ задан.\n"
                f"Будет использоваться общий (fallback): "
                f"{general_name} / {general_ip}"
            )

    def _on_printer_select(self):
        rows = self.printer_table.selectionModel().selectedRows()
        if not rows:
            return
        idx = rows[0].row()
        name = self.printer_table.item(idx, 0).text()
        lang = self.printer_table.item(idx, 2).text()
        self.cfg_printer_name.setText(name)
        self.cfg_printer_lang.setCurrentText(lang)

    def _save_printer_cfg(self):
        cfg = load_config()
        point = self.printer_point_combo.currentData() or self.store.current_point

        printer_cfg = {
            "printer_name": self.cfg_printer_name.text().strip(),
            "printer_ip": self.cfg_printer_ip.text().strip(),
            "printer_lang": self.cfg_printer_lang.currentText(),
        }

        try:
            printer_cfg["printer_port"] = int(
                self.cfg_printer_port.text().strip() or 9100
            )
        except ValueError:
            printer_cfg["printer_port"] = 9100

        try:
            printer_cfg["label_width_mm"] = float(
                self.cfg_label_w.text().strip() or 58
            )
            printer_cfg["label_height_mm"] = float(
                self.cfg_label_h.text().strip() or 40
            )
        except ValueError:
            pass

        try:
            printer_cfg["dpi"] = int(self.cfg_dpi.currentText())
        except ValueError:
            printer_cfg["dpi"] = 203

        try:
            printer_cfg["copies"] = int(self.cfg_copies.text().strip() or 1)
        except ValueError:
            printer_cfg["copies"] = 1

        cfg = set_printer_for_point(cfg, point, printer_cfg)
        save_config(cfg)

        self.toast.show_message(f"Принтер для {point} сохранён", "ok")
        self._refresh_printer_form()

    def _clear_printer_cfg(self):
        cfg = load_config()
        point = self.printer_point_combo.currentData() or self.store.current_point

        printers = dict(cfg.get("printers") or {})
        if point in printers:
            del printers[point]
            cfg["printers"] = printers
            save_config(cfg)
            self.toast.show_message(
                f"Принтер для {point} удалён (будет использоваться общий)", "ok"
            )
        else:
            self.toast.show_message(
                f"Для точки {point} свой принтер не задан", "warn"
            )

        self._refresh_printer_form()

    def _test_print(self):
        cfg = load_config()
        point = self.printer_point_combo.currentData() or self.store.current_point
        point_cfg = dict(get_printer_for_point(cfg, point) or cfg)
        point_cfg["_is_test_print"] = True

        test_gtin = "04607000000000"
        try:
            st_list = self.store.pool_stats()
            if st_list and st_list[0].get("gtin"):
                test_gtin = str(st_list[0]["gtin"]).zfill(14)[:14]
        except Exception:
            pass

        sample = "01" + test_gtin + "21" + "SN00000001" + "\x1d91TEST\x1d92SAMPLE01"
        try:
            result = print_code(sample, point_cfg)
        except Exception as e:
            result = {"ok": False, "info": f"{type(e).__name__}: {e}"}

        if result["ok"]:
            self.toast.show_message(f"Тест ({point}): {result['info']}", "ok")
        else:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")

    # ==================================================================
    # BACKUP (Автобэкап раз в 2 недели / 14 дней + Автоудаление старше 6 месяцев / 180 дней)
    # ==================================================================
    def _page_backup(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        title = QLabel("Резервные копии")
        title.setObjectName("integrationHeading")
        v.addWidget(title)
        scope = QLabel("Копии локальной базы этого ПК. Данные SQL Server и файлы проекта сюда не входят.")
        scope.setObjectName("integrationHelp")
        scope.setWordWrap(True)
        v.addWidget(scope)

        self.backup_sub_lbl = QLabel(f"Папка: {BACKUP_DIR}")
        self.backup_sub_lbl.setTextFormat(Qt.PlainText)
        self.backup_sub_lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.backup_sub_lbl.setWordWrap(True)
        v.addWidget(self.backup_sub_lbl)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        create = QPushButton("Создать резервную копию")
        create.setProperty("primary", True)
        create.clicked.connect(self._backup_create)
        toolbar.addWidget(create)
        open_folder = QPushButton("Открыть папку")
        open_folder.clicked.connect(self._backup_open_folder)
        toolbar.addWidget(open_folder)
        refresh = QPushButton("Обновить")
        refresh.clicked.connect(self._refresh_backup)
        toolbar.addWidget(refresh)
        toolbar.addStretch(1)
        v.addLayout(toolbar)

        self.backup_table = table(["Файл копии", "Размер", "Сохранена", "Возраст"])
        header = self.backup_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeToContents)
        self.backup_table.setSelectionMode(QAbstractItemView.SingleSelection)
        v.addWidget(self.backup_table, stretch=1)

        maintenance = QHBoxLayout()
        self.backup_restore_btn = QPushButton("Восстановить выбранную копию")
        self.backup_restore_btn.setEnabled(False)
        self.backup_restore_btn.clicked.connect(self._backup_restore)
        self.backup_table.itemSelectionChanged.connect(
            lambda: self.backup_restore_btn.setEnabled(self.backup_table.selectionModel().hasSelection())
        )
        maintenance.addWidget(self.backup_restore_btn)
        cleanup = QPushButton("Очистить старые копии…")
        cleanup.clicked.connect(self._backup_cleanup_old_files)
        maintenance.addWidget(cleanup)
        maintenance.addStretch(1)
        v.addLayout(maintenance)

        self.backup_status = QLabel()
        self.backup_status.setObjectName("integrationStatus")
        self.backup_status.setTextFormat(Qt.PlainText)
        self.backup_status.setWordWrap(True)
        v.addWidget(self.backup_status)
        policy = QLabel(
            f"При запуске проверяется, пора ли сделать автокопию (интервал {AUTO_BACKUP_INTERVAL_DAYS} дней). "
            f"Хранение: до {BACKUP_RETENTION_DAYS} дней, до {MAX_BACKUPS} копий; самая свежая сохраняется."
        )
        policy.setObjectName("integrationHelp")
        policy.setWordWrap(True)
        v.addWidget(policy)

        disclosure = QPushButton("Обслуживание журнала действий")
        disclosure.setCheckable(True)
        disclosure.setChecked(False)
        v.addWidget(disclosure, alignment=Qt.AlignLeft)
        card = QFrame()
        card.setObjectName("card")
        details = QVBoxLayout(card)
        details.setContentsMargins(18, 14, 18, 14)
        explanation = QLabel("Срок хранения записей «Журнала». Это не срок хранения копий и не очистка технических логов.")
        explanation.setObjectName("integrationHelp")
        explanation.setWordWrap(True)
        details.addWidget(explanation)
        row = QHBoxLayout()
        row.addWidget(QLabel("Хранить записи, дней:"))
        self.cleanup_days = QLineEdit()
        self.cleanup_days.setFixedWidth(80)
        row.addWidget(self.cleanup_days)
        save = QPushButton("Сохранить срок")
        save.clicked.connect(self._cleanup_save_retention)
        row.addWidget(save)
        purge = QPushButton("Очистить записи сейчас…")
        purge.clicked.connect(self._cleanup_run)
        row.addWidget(purge)
        row.addStretch(1)
        details.addLayout(row)
        self.cleanup_status = QLabel()
        self.cleanup_status.setObjectName("integrationHelp")
        self.cleanup_status.setTextFormat(Qt.PlainText)
        self.cleanup_status.setWordWrap(True)
        details.addWidget(self.cleanup_status)
        card.hide()
        disclosure.toggled.connect(card.setVisible)
        v.addWidget(card)
        return w


    def _refresh_backup(self):
        files = list_backups()
        t = self.backup_table
        selected = t.item(t.currentRow(), 0) if t.selectedItems() else None
        previous_path = selected.data(Qt.UserRole) if selected is not None else None
        t.clearSelection()
        t.setRowCount(len(files))
        for index, entry in enumerate(files):
            name = cell(entry["name"], mono=True)
            name.setData(Qt.UserRole, entry["path"])
            name.setToolTip(entry["path"])
            t.setItem(index, 0, name)
            t.setItem(index, 1, cell(f"{entry['size_kb']} КБ", mono=True))
            t.setItem(index, 2, cell(entry["mtime"].strftime("%d.%m.%Y %H:%M"), mono=True))
            t.setItem(index, 3, cell(f"{entry.get('age_days', 0)} дн.", mono=True))
            if entry["path"] == previous_path:
                t.selectRow(index)
        self.backup_restore_btn.setEnabled(t.selectionModel().hasSelection())
        if files:
            self.backup_status.setText(f"Копий: {len(files)} · Последняя: {files[0]['mtime']:%d.%m.%Y %H:%M}")
        else:
            self.backup_status.setText("Копий пока нет. Создайте первую резервную копию.")
        try:
            self.cleanup_days.setText(str(self.store.get_audit_retention_days()))
        except Exception:
            self.cleanup_days.setText("180")
        last_cleanup = self.store.get_setting("last_cleanup")
        self.cleanup_status.setText(
            f"Последняя очистка: {last_cleanup}" if last_cleanup else "Очистка ещё не выполнялась."
        )


    def _backup_create(self):
        result = create_backup()
        if result["ok"]:
            self.toast.show_message(result["info"], "ok")
        else:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")
        self._refresh_backup()

    def _backup_cleanup_old_files(self):
        if QMessageBox.warning(
            self, "Удалить старые копии?",
            f"Удалятся копии старше {BACKUP_RETENTION_DAYS} дней и копии сверх лимита {MAX_BACKUPS}. "
            "Самая свежая останется. Это действие нельзя отменить.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        result = cleanup_old_backups(BACKUP_RETENTION_DAYS)
        count = result.get("deleted_count", 0)
        if not result.get("ok", True):
            self.toast.show_message(f"Ошибка: {result.get('info', '')}", "err")
        else:
            self.toast.show_message(f"Удалено копий: {count}" if count else "Нет копий для удаления", "ok")
        self._refresh_backup()


    def _backup_restore(self):
        rows = self.backup_table.selectionModel().selectedRows()
        if not rows:
            self.toast.show_message("Выберите бэкап из списка", "warn")
            return

        idx = rows[0].row()
        item = self.backup_table.item(idx, 0)
        name = item.text()
        path = item.data(Qt.UserRole)
        if not path:
            self.toast.show_message("Копия недоступна. Обновите список.", "warn")
            return

        reply = QMessageBox.warning(
            self, "Подтвердите восстановление",
            f"Восстановить БД из:\n{name}\n\n"
            "Приложение дождётся остановки сканеров и текущих отправок, затем закроется. "
            "Восстановление произойдёт после того, как вы снова запустите Dotmark, до начала печати.\n\n"
            "Текущая база будет сохранена отдельно. Изменения после даты копии не попадут в восстановленную базу.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        from backup import stage_restore
        result = stage_restore(path)
        if result["ok"]:
            self.toast.show_message("Восстановление подготовлено. Запустите Dotmark после закрытия.", "ok")
            self.window().close()
        else:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")

    def _backup_open_folder(self):
        import os
        try:
            BACKUP_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(BACKUP_DIR))
        except Exception as e:
            self.toast.show_message(f"Не удалось открыть: {e}", "err")

    def _cleanup_save_retention(self):
        try:
            days = int(self.cleanup_days.text().strip() or "365")
        except ValueError:
            self.toast.show_message("Введите число дней", "err")
            return
        if days < 7:
            self.toast.show_message("Минимум 7 дней", "warn")
            return
        self.store.set_audit_retention_days(days)
        self.toast.show_message(f"Хранить журнал: {days} дней", "ok")
        self._refresh_backup()

    def _cleanup_run(self):
        try:
            days = self.store.get_audit_retention_days()
        except Exception as exc:
            self.toast.show_message(f"Не удалось прочитать срок хранения: {exc}", "err")
            return
        if QMessageBox.warning(
            self, "Очистить журнал действий?",
            f"Записи старше сохранённого срока ({days} дней) будут удалены. "
            "Резервные копии и технические логи останутся.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        result = self.store.cleanup_old_audit()
        if result["ok"]:
            self.toast.show_message(result["info"], "ok")
        else:
            self.toast.show_message(f"Ошибка: {result['info']}", "err")
        self._refresh_backup()


    # ==================================================================
    # LOGS
    # ==================================================================
    def _page_logs(self) -> QWidget:
        from PySide6.QtCore import QTimer

        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)
        title = QLabel("Технические логи")
        title.setObjectName("integrationHeading")
        v.addWidget(title)
        self.log_path_label = QLabel(f"Активный файл: {log_file_path()}")
        self.log_path_label.setObjectName("integrationHelp")
        self.log_path_label.setTextFormat(Qt.PlainText)
        self.log_path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.log_path_label.setWordWrap(True)
        v.addWidget(self.log_path_label)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.log_level_combo = QComboBox()
        self.log_level_combo.setAccessibleName("Фильтр по уровню")
        self.log_level_combo.addItem("Все уровни", "")
        for level in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            self.log_level_combo.addItem(level, level)
        self.log_level_combo.currentIndexChanged.connect(self._refresh_logs)
        toolbar.addWidget(self.log_level_combo)

        self._log_search_timer = QTimer(self)
        self._log_search_timer.setSingleShot(True)
        self._log_search_timer.setInterval(180)
        self._log_search_timer.timeout.connect(self._refresh_logs)
        self.log_search = QLineEdit()
        self.log_search.setPlaceholderText("Поиск по сообщению или модулю")
        self.log_search.textChanged.connect(lambda _: self._log_search_timer.start())
        toolbar.addWidget(self.log_search, stretch=1)

        self.log_limit_combo = QComboBox()
        self.log_limit_combo.setAccessibleName("Максимальное число записей")
        for count in (100, 500, 1000, 5000):
            self.log_limit_combo.addItem(f"{count} строк", count)
        self.log_limit_combo.setCurrentIndex(1)
        self.log_limit_combo.currentIndexChanged.connect(self._refresh_logs)
        toolbar.addWidget(self.log_limit_combo)
        refresh = QPushButton("Обновить")
        refresh.clicked.connect(self._refresh_logs)
        toolbar.addWidget(refresh)
        folder = QPushButton("Открыть архив логов")
        folder.setToolTip("Открыть папку с текущим файлом и логами за предыдущие дни")
        folder.clicked.connect(self._open_logs_folder)
        toolbar.addWidget(folder)
        export = QPushButton("Сохранить выборку CSV")
        export.clicked.connect(self._export_logs)
        toolbar.addWidget(export)
        v.addLayout(toolbar)

        self.logs_table = table(["Время", "Уровень", "Модуль", "Сообщение"])
        self.logs_table.setObjectName("technicalLogsTable")
        header = self.logs_table.horizontalHeader()
        for column, width in enumerate((168, 98, 170)):
            header.setSectionResizeMode(column, QHeaderView.Interactive)
            self.logs_table.setColumnWidth(column, width)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        header.setSortIndicator(0, Qt.DescendingOrder)
        self.logs_table.setWordWrap(False)
        self.logs_table.setToolTip("Дважды нажмите строку, чтобы прочитать полное сообщение.")
        self.logs_table.cellDoubleClicked.connect(self._show_log_details)
        v.addWidget(self.logs_table, stretch=1)

        self.log_status = QLabel()
        self.log_status.setObjectName("integrationHelp")
        self.log_status.setTextFormat(Qt.PlainText)
        self.log_status.setWordWrap(True)
        v.addWidget(self.log_status)
        return w


    def _refresh_logs(self):
        from logger import LOG_PREVIEW_BYTES, read_log_tail

        table_widget = self.logs_table
        limit = self.log_limit_combo.currentData()
        try:
            entries, size, partial = read_log_tail(
                log_file_path(), limit=limit, level=self.log_level_combo.currentData(),
                search=self.log_search.text(),
            )
        except FileNotFoundError:
            table_widget.setRowCount(0)
            self.log_status.setText("Активный файл логов ещё не создан.")
            return
        except OSError as exc:
            table_widget.setRowCount(0)
            self.log_status.setText(f"Не удалось прочитать активный лог: {exc}")
            return

        level_colors = {"WARNING": "#f59e0b", "ERROR": "#ef4444", "CRITICAL": "#ef4444"}
        table_widget.setUpdatesEnabled(False)
        table_widget.setSortingEnabled(False)
        try:
            table_widget.setRowCount(len(entries))
            for row, (time_text, level, module, message) in enumerate(entries):
                table_widget.setItem(row, 0, cell(time_text, mono=True))
                table_widget.setItem(row, 1, cell(level, level_colors.get(level)))
                table_widget.setItem(row, 2, cell(module, mono=True))
                summary = cell(message.split("\n", 1)[0])
                summary.setData(Qt.UserRole, message)
                table_widget.setItem(row, 3, summary)
        finally:
            table_widget.setSortingEnabled(True)
            table_widget.setUpdatesEnabled(True)
        status = f"Показано: {len(entries)} записей · Активный файл: {size / 1024:,.0f} КБ."
        if partial:
            status += f" Просмотрены только последние {LOG_PREVIEW_BYTES // 1024} КБ; ранние записи не читались."
        if len(entries) == limit:
            status += f" Достигнут лимит {limit} строк."
        self.log_status.setText(status)


    def _show_log_details(self, row, _column):
        item = self.logs_table.item(row, 3)
        if item is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Подробности записи журнала")
        dialog.resize(680, 380)
        layout = QVBoxLayout(dialog)
        content = QPlainTextEdit(dialog)
        content.setReadOnly(True)
        content.setPlainText(str(item.data(Qt.UserRole) or item.text()))
        layout.addWidget(content)
        close = QPushButton("Закрыть", dialog)
        close.clicked.connect(dialog.accept)
        layout.addWidget(close, alignment=Qt.AlignRight)
        dialog.exec()

    def _open_logs_folder(self):
        import os
        folder = log_dir_path()
        try:
            os.startfile(folder)
        except Exception as e:
            self.toast.show_message(f"Не удалось открыть: {e}", "err")

    def _export_logs(self):
        from PySide6.QtWidgets import QFileDialog
        import csv
        from datetime import datetime

        t = self.logs_table
        if t.rowCount() == 0:
            self.toast.show_message("Нечего экспортировать", "warn")
            return

        default_name = f"dotmark_logs_{datetime.now().strftime('%Y-%m-%d_%H-%M')}.csv"
        path, _ = QFileDialog.getSaveFileName(
            self, "Сохранить логи", default_name, "CSV (*.csv);;Все файлы (*)"
        )
        if not path:
            return

        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f, delimiter=";")
                writer.writerow(["Время", "Уровень", "Модуль", "Сообщение"])
                for r in range(t.rowCount()):
                    row = [
                        t.item(r, 0).text() if t.item(r, 0) else "",
                        t.item(r, 1).text() if t.item(r, 1) else "",
                        t.item(r, 2).text() if t.item(r, 2) else "",
                        (t.item(r, 3).data(Qt.UserRole) or t.item(r, 3).text()) if t.item(r, 3) else "",
                    ]
                    # Содержимое лога в Excel должно оставаться текстом.
                    writer.writerow(
                        "'" + value
                        if value.startswith(("\t", "\r", "\n")) or value.lstrip()[:1] in ("=", "+", "-", "@")
                        else value for value in row
                    )
            log.info("Экспорт логов: %s (%s строк)", path, t.rowCount())
            self.toast.show_message(f"Экспортировано: {t.rowCount()} строк", "ok")
        except Exception as e:
            log.error("Ошибка экспорта логов: %s", e)
            self.toast.show_message(f"Ошибка: {e}", "err")

    # ==================================================================
    # JOURNAL
    # ==================================================================
    def _page_journal(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)

        head = QHBoxLayout()
        tt = QLabel("Журнал операций")
        tt.setObjectName("integrationHeading")
        head.addWidget(tt)
        head.addStretch(1)
        head.setSpacing(8)

        print_history_btn = QPushButton("История и отчёт по печати")
        print_history_btn.clicked.connect(self._open_print_report)
        head.addWidget(print_history_btn)
        self.journal_export_btn = QPushButton("Экспорт CSV")
        self.journal_export_btn.clicked.connect(self._export_journal)
        head.addWidget(self.journal_export_btn)

        btn_refresh = QPushButton("Обновить")
        btn_refresh.clicked.connect(self._refresh_journal)

        btn_more = QPushButton("Ещё")
        journal_menu = QMenu(btn_more)
        journal_menu.addAction("Проверить целостность журнала", self._verify_audit_chain)
        btn_more.setMenu(journal_menu)
        head.addWidget(btn_more)
        self.journal_scanners_toggle = QPushButton("История по сканерам")
        self.journal_scanners_toggle.setCheckable(True)
        self.journal_scanners_toggle.toggled.connect(self._toggle_journal_scanners)
        head.addWidget(self.journal_scanners_toggle)

        head.addWidget(btn_refresh)
        v.addLayout(head)

        filters = QFrame()
        filters.setObjectName("card")
        fields = QGridLayout(filters)
        fields.setContentsMargins(16, 14, 16, 14)
        v.addWidget(filters)
        fields.setHorizontalSpacing(10)
        fields.setVerticalSpacing(10)
        self.j_date_from = QLineEdit()
        self.j_date_to = QLineEdit()
        for edit in (self.j_date_from, self.j_date_to):
            edit.setPlaceholderText("ГГГГ-ММ-ДД")
            edit.setMinimumWidth(125)
        self.j_point = QComboBox()
        self.j_operator = QComboBox()
        self.j_result = QComboBox()
        self.j_page_size = QComboBox()
        self.j_page_size.addItems(["50", "100", "200", "500"])
        self.j_page_size.setCurrentText("100")
        self.j_page_size.currentTextChanged.connect(self._journal_reset_page)
        for i, (name, field) in enumerate((
            ("Начало", self.j_date_from), ("Конец", self.j_date_to), ("Точка", self.j_point),
            ("Оператор", self.j_operator), ("Результат", self.j_result), ("Строк", self.j_page_size),
        )):
            row, column = divmod(i, 3)
            fields.addWidget(QLabel(name), row, column * 2)
            fields.addWidget(field, row, column * 2 + 1)
            fields.setColumnStretch(column * 2 + 1, 1)

        row2 = QHBoxLayout()
        row2.setSpacing(8)

        self.j_search = QLineEdit()
        self.j_search.setPlaceholderText("Введите GTIN (14 цифр) или серийный номер (SN)…")
        self.j_search.returnPressed.connect(self._journal_reset_page)
        row2.addWidget(self.j_search, stretch=1)

        btn_apply = QPushButton("Применить")
        btn_apply.setProperty("primary", True)
        btn_apply.clicked.connect(self._journal_reset_page)
        row2.addWidget(btn_apply)

        btn_clear = QPushButton("Сбросить фильтры")
        btn_clear.clicked.connect(self._journal_clear_filters)
        row2.addWidget(btn_clear)

        fields.addWidget(QLabel("Поиск"), 2, 0)
        fields.addLayout(row2, 2, 1, 1, 5)

        self.journal_scanners_panel = QFrame()
        self.journal_scanners_panel.setObjectName("card")
        scanner_layout = QVBoxLayout(self.journal_scanners_panel)
        scanner_layout.setContentsMargins(12, 12, 12, 12)
        scanner_layout.setSpacing(8)
        scanner_info = QLabel(
            "Локальная история событий печати по устройствам. Учитывает период, точку и оператора. "
            "Сводку смены и отчёт по сотрудникам смотрите на дашборде."
        )
        scanner_info.setObjectName("integrationHelp")
        scanner_info.setWordWrap(True)
        scanner_layout.addWidget(scanner_info)
        scanner_actions = QHBoxLayout()
        self.journal_scanner_status = QLabel("")
        self.journal_scanner_status.setObjectName("integrationHelp")
        scanner_actions.addWidget(self.journal_scanner_status, stretch=1)
        btn_export_sc = QPushButton("Экспорт истории сканеров CSV")
        btn_export_sc.clicked.connect(self._export_scanner_report)
        scanner_actions.addWidget(btn_export_sc)
        scanner_layout.addLayout(scanner_actions)
        self.scanner_report_table = table([
            "Сканер", "Оператор", "Принтер", "Точка", "Успешных отправок", "Ошибок", "Последняя запись"
        ])
        self.scanner_report_table.setMaximumHeight(160)
        scanner_layout.addWidget(self.scanner_report_table)
        self.journal_scanners_panel.hide()
        v.addWidget(self.journal_scanners_panel)

        self.journal_table = table(["Дата и время", "Действие", "Точка", "Оператор",
                                    "GTIN", "Серийный номер", "Результат"])
        v.addWidget(self.journal_table, stretch=1)

        pag = QHBoxLayout()
        pag.setSpacing(8)

        self.j_btn_prev = QPushButton("◀ Назад")
        self.j_btn_prev.clicked.connect(self._journal_prev_page)
        pag.addWidget(self.j_btn_prev)

        self.j_btn_next = QPushButton("Вперёд ▶")
        self.j_btn_next.clicked.connect(self._journal_next_page)
        pag.addWidget(self.j_btn_next)

        pag.addSpacing(20)
        self.j_page_label = QLabel("Страница 1 из 1")
        self.j_page_label.setObjectName("caption")
        pag.addWidget(self.j_page_label)

        pag.addStretch(1)
        self.j_total_label = QLabel("Всего: 0")
        self.j_total_label.setObjectName("caption")
        pag.addWidget(self.j_total_label)

        v.addLayout(pag)
        return w

    def _journal_page_size(self) -> int:
        return int(self.j_page_size.currentText())

    def _journal_total_pages(self) -> int:
        size = self._journal_page_size()
        if self._journal_total == 0:
            return 1
        return (self._journal_total + size - 1) // size

    def _journal_reset_page(self):
        self._journal_page = 0
        self._refresh_journal()

    def _journal_prev_page(self):
        if self._journal_page > 0:
            self._journal_page -= 1
            self._refresh_journal()

    def _journal_next_page(self):
        if self._journal_page < self._journal_total_pages() - 1:
            self._journal_page += 1
            self._refresh_journal()

    def _journal_clear_filters(self):
        self.j_date_from.clear()
        self.j_date_to.clear()
        self.j_search.clear()
        self.j_point.setCurrentIndex(0)
        self.j_operator.setCurrentIndex(0)
        self.j_result.setCurrentIndex(0)
        self._journal_reset_page()

    def _journal_get_filters(self) -> dict:
        return {
            "date_from": self.j_date_from.text().strip() or None,
            "date_to":   self.j_date_to.text().strip() or None,
            "point":     self.j_point.currentData(),
            "operator":  self.j_operator.currentData(),
            "result":    self.j_result.currentData(),
            "search":    self.j_search.text().strip() or None,
        }

    def _journal_fill_filter_values(self):
        try:
            values = self.store.get_audit_filter_values()
        except Exception as e:
            log.error("Ошибка при получении значений фильтров: %s", e)
            return

        def _fill(combo: QComboBox, items: list, all_label: str):
            current = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(all_label, None)
            for item in items:
                combo.addItem(item, item)
            if current:
                idx = combo.findData(current)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
            combo.blockSignals(False)

        _fill(self.j_point,    values["points"],    "Все")
        _fill(self.j_operator, values["operators"], "Все")
        _fill(self.j_result,   values["results"],   "Все")

    def _query_scanner_report_rows(self, filters: dict) -> list:
        import db
        with db.get_conn() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(scanner_stats)")}
            if not {"scanner_name", "printer_name", "point_id", "date_str", "status", "ts"} <= columns:
                return []
            has_operator = "operator_name" in columns
            operator_col = "COALESCE(NULLIF(operator_name,''), '—')" if has_operator else "'—'"
            where, params = [], []
            for key, clause in (
                ("date_from", "date_str>=?"), ("date_to", "date_str<=?"), ("point", "point_id=?")
            ):
                if filters.get(key):
                    where.append(clause)
                    params.append(filters[key])
            if filters.get("operator"):
                if not has_operator:
                    return []
                where.append("operator_name=?")
                params.append(filters["operator"])
            where_sql = " WHERE " + " AND ".join(where) if where else ""
            rows = conn.execute(
                f"SELECT scanner_name,{operator_col} AS operator_display,"
                "COALESCE(printer_name,'') AS printer_name,point_id,"
                "SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok_cnt,"
                "SUM(CASE WHEN status<>'ok' THEN 1 ELSE 0 END) AS err_cnt,MAX(ts) AS last_ts "
                f"FROM scanner_stats{where_sql} "
                f"GROUP BY scanner_name,{operator_col},point_id,COALESCE(printer_name,'') "
                "ORDER BY ok_cnt DESC,scanner_name ASC,printer_name ASC",
                params,
            ).fetchall()
        return [dict(row, operator_name=row["operator_display"]) for row in rows]

    def _toggle_journal_scanners(self, checked):
        self.journal_scanners_panel.setVisible(checked)
        self.journal_scanners_toggle.setText("Скрыть историю сканеров" if checked else "История по сканерам")
        if checked:
            self._refresh_scanner_report(self._journal_get_filters())

    def _refresh_scanner_report(self, filters: dict):
        st = self.scanner_report_table
        st.setRowCount(0)
        try:
            rows = self._query_scanner_report_rows(filters)
        except Exception:
            log.exception("Не удалось прочитать историю по сканерам")
            self.journal_scanner_status.setText("Не удалось прочитать локальную историю.")
            return
        self.journal_scanner_status.setText(
            f"Групп записей: {len(rows)}" if rows else "За выбранный период нет локальных записей по сканерам."
        )
        for r in rows:
            idx = st.rowCount()
            st.insertRow(idx)
            values = (r.get("scanner_name"), r.get("operator_name"), r.get("printer_name"), r.get("point_id"),
                      int(r.get("ok_cnt") or 0), int(r.get("err_cnt") or 0), r.get("last_ts"))
            for col, value in enumerate(values):
                st.setItem(idx, col, cell(value if value or col in (4, 5) else "—", mono=col >= 4))

    def _export_scanner_report(self):
        from PySide6.QtWidgets import QFileDialog
        import csv
        from datetime import datetime
        filters = self._journal_get_filters()
        try:
            rows = self._query_scanner_report_rows(filters)
        except Exception:
            log.exception("Не удалось загрузить историю сканеров для экспорта")
            self.toast.show_message("Не удалось прочитать историю сканеров.", "err")
            return
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        path, _ = QFileDialog.getSaveFileName(
            self, "Экспорт отчёта по сканерам", f"dotmark_scanners_{stamp}.csv",
            "CSV (*.csv);;Все файлы (*)"
        )
        if not path:
            return
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["Сканер / Пост", "Оператор (ФИО)", "Принтер", "Точка", "Напечатано", "Ошибок", "Последний скан"])
                for r in rows:
                    w.writerow([
                        r.get("scanner_name", ""),
                        r.get("operator_name", ""),
                        r.get("printer_name", ""),
                        r.get("point_id", ""),
                        r.get("ok_cnt", 0),
                        r.get("err_cnt", 0),
                        r.get("last_ts", ""),
                    ])
        except OSError:
            log.exception("Не удалось сохранить историю сканеров")
            self.toast.show_message("Не удалось сохранить CSV. Проверьте папку или закройте открытый файл.", "err")
            return
        if hasattr(self, "toast"):
            self.toast.show_message("Отчёт по сканерам сохранён", "ok")

    def _refresh_journal(self):
        self._journal_fill_filter_values()
        filters = self._journal_get_filters()
        if self.journal_scanners_toggle.isChecked():
            self._refresh_scanner_report(filters)
        size = self._journal_page_size()
        offset = self._journal_page * size

        try:
            rows, total = self.store.query_audit(filters, limit=size, offset=offset)
            self._journal_total = total
            if not rows and self._journal_page > 0:
                self._journal_page = max(0, self._journal_total_pages() - 1)
                offset = self._journal_page * size
                rows, total = self.store.query_audit(filters, limit=size, offset=offset)
                self._journal_total = total
        except Exception:
            log.exception("Не удалось прочитать журнал операций")
            self.journal_table.setRowCount(0)
            self.j_total_label.setText("Не удалось загрузить журнал")
            self.j_btn_prev.setEnabled(False)
            self.j_btn_next.setEnabled(False)
            return

        t = self.journal_table
        t.setRowCount(0)

        result_colors = {
            "успех":     "#22c55e",
            "не найден": "#ef4444",
            "ошибка":    "#ef4444",
            "в очередь": "#f59e0b",
            "повтор":    "#f59e0b",
            "нет кодов": "#ef4444",
        }

        for r in rows:
            i = t.rowCount(); t.insertRow(i)
            t.setItem(i, 0, cell(r.get("created_at") or r.get("time") or "—", mono=True))
            t.setItem(i, 1, cell(r.get("action", "")))
            t.setItem(i, 2, cell(r.get("point") or "—"))
            t.setItem(i, 3, cell(r.get("operator") or "—"))
            t.setItem(i, 4, cell(r.get("gtin") or "—", mono=True))
            t.setItem(i, 5, cell(r.get("sn") or "—", mono=True))
            res = r.get("result") or "—"
            t.setItem(i, 6, cell(res, result_colors.get(res, "#f59e0b")))

        pages = self._journal_total_pages()
        self.j_page_label.setText(
            f"Страница {self._journal_page + 1} из {pages}"
        )
        self.j_total_label.setText(f"Записей: {total}" if total else "Нет записей по фильтрам")
        self.j_btn_prev.setEnabled(self._journal_page > 0)
        self.j_btn_next.setEnabled(self._journal_page < pages - 1)

    @staticmethod
    def _write_journal_csv(path, rows):
        import csv
        from contextlib import closing
        from tempfile import NamedTemporaryFile
        from scan_reporting import _excel_text

        target = Path(path)
        scratch = None
        count = 0
        try:
            with closing(rows), NamedTemporaryFile(
                "w", dir=target.parent, prefix=".dotmark-journal-", suffix=".tmp",
                encoding="utf-8-sig", newline="", delete=False,
            ) as output:
                scratch = Path(output.name)
                writer = csv.writer(output, delimiter=";")
                writer.writerow(("Время", "Действие", "Точка", "Оператор", "GTIN", "Серия", "Результат", "Создано"))
                for row in rows:
                    writer.writerow(_excel_text(row.get(key) or "") for key in
                                    ("time", "action", "point", "operator", "gtin", "sn", "result", "created_at"))
                    count += 1
            scratch.replace(target)
            return count
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)

    def _export_journal(self):
        from PySide6.QtWidgets import QFileDialog
        from datetime import datetime

        if not self.journal_export_btn.isEnabled():
            return
        filters = self._journal_get_filters()
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        path, _ = QFileDialog.getSaveFileName(
            self, "Экспорт журнала", f"dotmark_journal_{stamp}.csv", "CSV (*.csv);;Все файлы (*)"
        )
        if not path:
            return
        self.journal_export_btn.setEnabled(False)
        self.journal_export_btn.setText("Экспорт журнала…")
        store = self.store
        sink = self.journal_export_ready
        write = self._write_journal_csv

        def export():
            count, message = 0, ""
            try:
                count = write(path, store.iter_audit_for_export(filters))
                log.info("Экспорт журнала (с фильтрами): %s строк → %s", count, path)
            except Exception:
                log.exception("Ошибка экспорта журнала")
                message = "Журнал не сохранён. Проверьте доступ к папке и не открыт ли файл в Excel."
            try:
                sink.emit(count, message)
            except RuntimeError:
                pass  # Пользователь закрыл админку; готовый CSV уже сохранён.

        Thread(target=export, name="dotmark-journal-export", daemon=True).start()

    def _on_journal_export_ready(self, count, message):
        self.journal_export_btn.setText("Экспорт CSV")
        self.journal_export_btn.setEnabled(True)
        if message:
            self.toast.show_message(message, "err")
        else:
            self.toast.show_message(f"Экспортировано {count} строк", "ok")

    def _verify_audit_chain(self):
        result = self.store.verify_audit_chain()

        if result["ok"]:
            QMessageBox.information(self, "Проверка журнала", result["info"])
        else:
            lines = [f"Всего записей: {result['total']}",
                     f"Повреждений: {len(result['broken'])}", ""]
            for b in result["broken"][:20]:
                lines.append(f"#{b['id']}  {b['time']}  {b['action']}")
                lines.append(f"    {b['reason']}")
            if len(result["broken"]) > 20:
                lines.append(f"...и ещё {len(result['broken']) - 20}")

            QMessageBox.warning(self, "⚠ Журнал повреждён", "\n".join(lines))
            log.warning("Журнал повреждён: %s повреждений", len(result["broken"]))

    # ==================================================================
    # SECURITY
    # ==================================================================
    def _page_security(self) -> QWidget:
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(14)
        title = QLabel("Безопасность")
        title.setObjectName("integrationHeading")
        v.addWidget(title)
        scope = QLabel("Локальный вход администратора и восстановление доступа на этом ПК.")
        scope.setObjectName("integrationHelp")
        scope.setWordWrap(True)
        v.addWidget(scope)

        password_card = QFrame()
        password_card.setObjectName("card")
        password = QVBoxLayout(password_card)
        password.setContentsMargins(18, 14, 18, 14)
        password.setSpacing(10)
        self.sec_title1 = QLabel("Пароль администратора")
        self.sec_title1.setObjectName("integrationSubheading")
        password.addWidget(self.sec_title1)
        help_text = QLabel("Для смены понадобится текущий пароль.")
        help_text.setObjectName("integrationHelp")
        password.addWidget(help_text)
        change = QPushButton("Сменить пароль")
        change.setProperty("primary", True)
        change.clicked.connect(self._on_change_password)
        password.addWidget(change, alignment=Qt.AlignLeft)
        v.addWidget(password_card)

        recovery_card = QFrame()
        recovery_card.setObjectName("card")
        recovery = QVBoxLayout(recovery_card)
        recovery.setContentsMargins(18, 14, 18, 14)
        recovery.setSpacing(10)
        self.sec_title2 = QLabel("Восстановление доступа")
        self.sec_title2.setObjectName("integrationSubheading")
        recovery.addWidget(self.sec_title2)
        self.security_status = QLabel()
        self.security_status.setObjectName("integrationStatus")
        self.security_status.setTextFormat(Qt.PlainText)
        self.security_status.setWordWrap(True)
        recovery.addWidget(self.security_status)
        self.btn_security = QPushButton("Настроить контрольный вопрос")
        self.btn_security.clicked.connect(self._on_change_security)
        recovery.addWidget(self.btn_security, alignment=Qt.AlignLeft)
        v.addWidget(recovery_card)
        v.addStretch(1)
        return w


    def _refresh_security(self):
        login = "admin"
        has_question = self.store.has_security_question(login)
        if has_question:
            question = self.store.get_security_question(login)
            self.security_status.setText(f"Восстановление настроено. Вопрос: {question}")
            self.security_status.setProperty("state", "ok")
            self.btn_security.setText("Изменить контрольный вопрос")
        else:
            self.security_status.setText("Восстановление недоступно: контрольный вопрос не настроен.")
            self.security_status.setProperty("state", "warning")
            self.btn_security.setText("Настроить контрольный вопрос")
        style = self.security_status.style()
        style.unpolish(self.security_status)
        style.polish(self.security_status)


    def _on_change_password(self):
        win = ChangePasswordWindow(self.store, "admin", self)
        result = win.exec()
        if result == ChangePasswordWindow.Accepted and win.changed:
            self.toast.show_message("Пароль изменён", "ok")

    def _on_change_security(self):
        win = SecurityQuestionWindow(self.store, "admin", self)
        result = win.exec()
        if result == SecurityQuestionWindow.Accepted:
            self.toast.show_message("Секретный вопрос обновлён", "ok")
            self._refresh_security()


    # ==================================================================
    # SQL SERVER (АСИНХРОННАЯ ИНТЕГРАЦИЯ БЕЗ ЗАВИСАНИЯ UI)
    # ==================================================================
    def _refresh_sql(self):
        """Обновление состояния страницы SQL Server при переключении на неё."""
        if hasattr(self, "sql_server_page"):
            try:
                queue_count = len(self.store.queue) if hasattr(self.store, "queue") else 0
                if hasattr(self.sql_server_page, "lbl_queue_count"):
                    self.sql_server_page.lbl_queue_count.setText(f"{queue_count} в очереди")
            except Exception as e:
                log.error("Ошибка обновления страницы SQL Server: %s", e)

    def apply_theme(self, theme_name: Optional[str] = None, refresh_data: bool = True):
        """Быстрое переключение темы оформления без тройной перекомпиляции QSS и без пересборки скрытых вкладок."""
        from PySide6.QtWidgets import QApplication
        from styles import get_qss, set_current_theme, is_light_theme

        if theme_name:
            t_str = set_current_theme(theme_name)
            is_lt = (t_str == "light")
        else:
            is_lt = is_light_theme()
            t_str = "light" if is_lt else "dark"

        # 1. Единоразово обновляем глобальный QSS приложения (если тема изменилась)
        try:
            app = QApplication.instance()
            if app is not None and getattr(app, "_applied_theme_name", None) != t_str:
                app.setStyleSheet(get_qss(t_str))
                app._applied_theme_name = t_str
        except Exception:
            pass

        # 2. Полотно редактора и локальные компоненты.
        if hasattr(self, "label_preview"):
            self.label_preview.update()

        if hasattr(self, "sync_log"):
            if is_lt:
                self.sync_log.setStyleSheet(
                    "background:#e3e8ee; color:#1e293b; font-family:Consolas,monospace; font-size:12px; "
                    "border:1px solid #cfd6e0; border-radius:8px; padding:10px;"
                )
            else:
                self.sync_log.setStyleSheet(
                    "background:#0d1117; color:#c9d1d9; font-family:Consolas,monospace; font-size:12px; "
                    "border:1px solid #2a3542; border-radius:8px; padding:10px;"
                )

        sec_col = "#2d3748" if is_lt else "#e6edf3"
        if hasattr(self, "backup_sub_lbl"):
            bkp_col = "#216149" if is_lt else "#34d399"
            self.backup_sub_lbl.setStyleSheet(f"color:{bkp_col}; font-size:12px; font-weight:600;")

        for lbl_s in (getattr(self, "sec_title1", None), getattr(self, "sec_title2", None)):
            if lbl_s is not None:
                lbl_s.setStyleSheet(f"color:{sec_col}; font-size:14px; font-weight:700;")

        self._apply_pc_role_ui()
        if hasattr(self, "sql_server_page") and hasattr(self.sql_server_page, "apply_theme"):
            self.sql_server_page.apply_theme(t_str)

        # 3. Обновляем ТОЛЬКО текущую открытую вкладку (вместо всех 6 вкладок одновременно)
        if refresh_data:
            try:
                cur_idx = self.stack.currentIndex()
                idx_to_page = {
                    0: "dashboard", 1: "queue", 2: "points", 3: "devices",
                    4: "templates", 5: "pool", 7: "printer", 8: "journal",
                    9: "logs", 10: "backup", 11: "security", 12: "discrepancies",
                    13: "sync", 14: "sql"
                }
                cur_page = idx_to_page.get(cur_idx, "dashboard")
                self.refresh(cur_page)
            except Exception:
                pass

        # 4. Синхронно обновляем тему окна оператора
        try:
            win = self.window()
            if hasattr(win, "operator") and hasattr(win.operator, "apply_theme"):
                win.operator.apply_theme(t_str)
        except Exception:
            pass

"""
Dotmark — Окно оператора маркировки (operator_window.py)
Разработано по принципам дизайн-системы Контур.Маркировки:
1. Синхронизация прямо на экране оператора (кнопка «Выбрать заказ / партию кодов» с поиском и компактной карточкой прогресса).
2. Никаких блокирующих всплывающих окон QMessageBox при ошибках сканирования (крупный цветной статус со звуком, сбрасывающийся при следующем скане).
3. Статус «Ожидание сканирования / ручного ввода» с цветовой индикацией готовности.
4. Повтор печати: кнопка с выпадающим списком (1 последняя / 3 последних / 5 последних).
5. Удалён лимит смены и кнопка «Полный журнал» (вместо неё — компактная лента последних 5 напечатанных марок).
6. Состояние отдельных постов и фиксированный маршрут печати без подстановки соседнего принтера.
7. Полная адаптивность под Светлую и Тёмную темы (базовый шрифт 15px, контрастные карточки без тёмных пятен в светлой теме).
"""

import re
import json
import time
from html import escape
from threading import Thread
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QFrame, QTableWidget, QTableWidgetItem, QStyledItemDelegate,
    QHeaderView, QAbstractItemView, QMenu, QProgressBar,
    QDialog, QMessageBox, QApplication, QSizePolicy,
    QGridLayout, QComboBox, QScrollArea, QStyle, QTabWidget
)
from PySide6.QtCore import Qt, QTimer, Slot, QSize, Signal, QRect
from PySide6.QtGui import QFont, QColor, QBrush, QAction, QCursor

from store import Store
from styles import get_current_theme, set_state
from toast import Toast
from logger import get_logger
from barcode import render_datamatrix, parse_datamatrix_gs1, encode_gs1_datamatrix_svg
import sync as sync_mod
import print_jobs
import aggregation

log = get_logger("operator")


class _PostStatusDelegate(QStyledItemDelegate):
    """Рисует конфликт независимо от общих QSS-правил строк таблицы."""

    def paint(self, painter, option, index):
        if not index.data(Qt.UserRole):
            super().paint(painter, option, index)
            return

        rect = option.rect
        painter.save()
        try:
            painter.setClipRect(rect)
            painter.fillRect(rect, index.data(Qt.BackgroundRole))
            size = 16
            icon_rect = QRect(rect.left() + 10, rect.center().y() - size // 2, size, size)
            icon = index.data(Qt.DecorationRole)
            if icon is not None:
                icon.paint(painter, icon_rect)
            font = QFont(option.font)
            font.setBold(True)
            painter.setFont(font)
            painter.setPen(index.data(Qt.ForegroundRole).color())
            text_rect = rect.adjusted(32, 0, -10, 0)
            text = painter.fontMetrics().elidedText(index.data(Qt.DisplayRole), Qt.ElideRight, text_rect.width())
            painter.drawText(text_rect, Qt.AlignLeft | Qt.AlignVCenter, text)
        finally:
            painter.restore()


class OperatorWindow(QWidget):
    assigned_order_received = Signal(bool)

    def __init__(self, store: Store, parent=None):
        super().__init__(parent)
        self.store = store
        self.toast = Toast(self)
        self._last_printed_codes: List[Dict[str, Any]] = []
        self._active_batch_info: Optional[Dict[str, Any]] = None
        self._assignment_inflight = False
        self.assigned_order_received.connect(self._on_assigned_order_received)
        self._is_light = (get_current_theme() == "light")
        self._post_operator_ids = {}
        self._posts_render_timer = QTimer(self)
        self._posts_render_timer.setSingleShot(True)
        self._posts_render_timer.setInterval(100)
        self._posts_render_timer.timeout.connect(self._refresh_posts_panel)

        self._init_ui()

        # Инициализируем многопоточное ядро рабочих мест
        try:
            from workstation_engine import WorkstationEngine
            self.engine = WorkstationEngine(store_instance=self.store, parent=self)
            self.engine.print_job_finished.connect(self._on_print_job_finished)
            self.engine.pair_updated.connect(self._on_pair_updated)
            self.engine.start_all()
        except Exception as e:
            log.warning("WorkstationEngine инициализирован с предупреждением: %s", e)
            self.engine = None

        from hid_scanners import HidScanners
        self.hid_scanners = HidScanners(self)

        # Таймер периодического обновления статуса принтера и остатка партии (каждые 3 сек)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(3000)
        self._poll_timer.timeout.connect(self._on_poll_tick)
        self._poll_timer.start()

        # Первичное заполнение
        self._refresh_header_route()
        self._refresh_posts_panel()
        self._refresh_counter()
        self._restore_or_check_active_batch()
        self._poll_assigned_order()

    # ==========================================================================
    # ИНТЕРФЕЙС (КОМПОНОВКА ПО СТАНДАРТУ КОНТУР.МАРКИРОВКИ)
    # ==========================================================================
    def _init_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        root = QVBoxLayout(content)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(12)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        # ---------------- 1. ШАПКА (HEADER) ----------------
        self.header_card = QFrame()
        self.header_card.setObjectName("headerCard")
        self.header_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        header_card = self.header_card
        h_lay = QHBoxLayout(header_card)
        h_lay.setContentsMargins(0, 0, 0, 0)
        h_lay.setSpacing(9)

        # Имя точки
        self.lbl_point = QLabel()
        self.lbl_point.setObjectName("sectionTitle")
        self.lbl_point.setTextFormat(Qt.PlainText)
        self.refresh_point_label()
        h_lay.addWidget(self.lbl_point)
        h_lay.addSpacing(5)

        h_lay.addStretch(1)

        self.btn_posts_login = QPushButton("Операторы постов")
        self.btn_posts_login.setFixedHeight(34)
        self.btn_posts_login.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_posts_login.setToolTip("Закрепить операторов (ФИО + PIN) за сканерами и принтерами на этом ПК")
        self.btn_posts_login.clicked.connect(self._open_posts_operators_dialog)
        h_lay.addWidget(self.btn_posts_login)

        # Оператор смены
        self.lbl_operator_name = QLabel("Нет активного поста")
        self.lbl_operator_name.setObjectName("caption")
        h_lay.addWidget(self.lbl_operator_name)

        root.addWidget(header_card)

        self.post_operator_banner = QFrame()
        self.post_operator_banner.setObjectName("warningBanner")
        banner_layout = QHBoxLayout(self.post_operator_banner)
        banner_layout.setContentsMargins(12, 7, 12, 7)
        icon = QLabel("⚠")
        icon.setObjectName("bannerIcon")
        banner_layout.addWidget(icon)
        self.lbl_post_operator_warning = QLabel()
        self.lbl_post_operator_warning.setObjectName("bannerLabel")
        self.lbl_post_operator_warning.setTextFormat(Qt.PlainText)
        self.lbl_post_operator_warning.setWordWrap(True)
        banner_layout.addWidget(self.lbl_post_operator_warning, stretch=1)
        self.btn_post_operator_warning = QPushButton("Операторы постов")
        self.btn_post_operator_warning.setObjectName("bannerButton")
        # В верхней строке есть эта же кнопка для навигации с клавиатуры.
        self.btn_post_operator_warning.setFocusPolicy(Qt.NoFocus)
        self.btn_post_operator_warning.clicked.connect(self._open_posts_operators_dialog)
        banner_layout.addWidget(self.btn_post_operator_warning)
        self.post_operator_banner.hide()
        root.addWidget(self.post_operator_banner)

        # ---------------- 2. ПАНЕЛЬ ВЫБОРА И ПРОГРЕССА ПАРТИИ (СИНХРОНИЗАЦИЯ) ----------------
        self.batch_card = QFrame()
        self.batch_card.setObjectName("batchCard")
        batch_card = self.batch_card
        batch_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        batch_layout = QVBoxLayout(batch_card)
        batch_layout.setContentsMargins(16, 10, 16, 10)
        batch_layout.setSpacing(8)
        b_lay = QHBoxLayout()
        batch_layout.addLayout(b_lay)
        b_lay.setSpacing(16)
        b_lay.setAlignment(Qt.AlignVCenter)

        # Левый блок: статус-бейдж + название заказа + детали
        batch_info_w = QWidget()
        batch_info_col = QVBoxLayout(batch_info_w)
        batch_info_col.setContentsMargins(0, 0, 0, 0)
        batch_info_col.setSpacing(5)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)

        self.lbl_batch_badge = QLabel("Ожидание")
        self.lbl_batch_badge.setObjectName("batchBadge")
        self.lbl_batch_badge.setFixedHeight(23)
        self.lbl_batch_badge.setAlignment(Qt.AlignCenter)
        title_row.addWidget(self.lbl_batch_badge, alignment=Qt.AlignVCenter)

        self.lbl_batch_title = QLabel("Заказ не выбран")
        self.lbl_batch_title.setObjectName("batchTitle")
        self.lbl_batch_title.setWordWrap(True)
        self.lbl_batch_title.setTextFormat(Qt.PlainText)
        title_row.addWidget(self.lbl_batch_title, stretch=1, alignment=Qt.AlignVCenter)
        batch_info_col.addLayout(title_row)

        self.lbl_batch_sub = QLabel("Заказ не назначен")
        self.lbl_batch_sub.setObjectName("caption")
        self.lbl_batch_sub.setWordWrap(True)
        self.lbl_batch_sub.setTextFormat(Qt.PlainText)
        batch_info_col.addWidget(self.lbl_batch_sub)
        batch_info_w.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        b_lay.addWidget(batch_info_w, stretch=2, alignment=Qt.AlignVCenter)

        # Прогресс виден только для выбранного заказа.
        self.batch_progress_widget = QFrame()
        self.batch_progress_widget.setObjectName("batchProgressBox")
        self.batch_progress_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.batch_progress_widget.setMinimumWidth(250)
        self.batch_progress_col = QVBoxLayout(self.batch_progress_widget)
        self.batch_progress_col.setContentsMargins(0, 0, 0, 0)
        self.batch_progress_col.setSpacing(7)

        prog_top = QHBoxLayout()
        prog_top.setContentsMargins(0, 0, 0, 0)
        prog_top.setSpacing(8)
        self.lbl_batch_prog_cap = QLabel("Товарных этикеток принято на печать")
        self.lbl_batch_prog_cap.setObjectName("caption")
        prog_top.addWidget(self.lbl_batch_prog_cap)
        prog_top.addStretch(1)

        self.lbl_batch_counter = QLabel("0 / 0 шт. (0%)")
        self.lbl_batch_counter.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_batch_counter.setObjectName("batchCounter")
        prog_top.addWidget(self.lbl_batch_counter)
        self.batch_progress_col.addLayout(prog_top)

        self.batch_progress_bar = QProgressBar()
        self.batch_progress_bar.setRange(0, 100)
        self.batch_progress_bar.setValue(0)
        self.batch_progress_bar.setTextVisible(False)
        self.batch_progress_bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.batch_progress_bar.setFixedHeight(8)
        self.batch_progress_bar.setObjectName("batchProgress")
        self.batch_progress_col.addWidget(self.batch_progress_bar)
        self.batch_progress_widget.setVisible(False)
        b_lay.addWidget(self.batch_progress_widget, stretch=2, alignment=Qt.AlignVCenter)
        b_lay.addSpacing(12)

        # Правый блок: сгруппированные кнопки управления заказом
        self.btn_select_batch = QPushButton("Выбрать заказ")
        self.btn_select_batch.setCursor(Qt.PointingHandCursor)
        self.btn_select_batch.clicked.connect(self._open_batch_picker)

        self.btn_clear_batch = QPushButton("Снять")
        self.btn_clear_batch.setObjectName("clearBatch")
        self.btn_clear_batch.setToolTip("Снять выбранную партию и очистить активный заказ")
        self.btn_clear_batch.setCursor(Qt.PointingHandCursor)
        self.btn_clear_batch.clicked.connect(lambda: self._clear_active_batch())
        self.btn_clear_batch.setVisible(False)

        order_actions = QGridLayout()
        order_actions.setHorizontalSpacing(8)
        order_actions.setVerticalSpacing(6)
        order_actions.addWidget(self.btn_select_batch, 0, 0)
        order_actions.addWidget(self.btn_clear_batch, 0, 1)
        b_lay.addLayout(order_actions)

        root.addWidget(batch_card)
        pallet_row = QHBoxLayout()
        self.pallet_status = QLabel()
        self.pallet_status.setObjectName("caption")
        self.pallet_status.setWordWrap(True)
        pallet_row.addWidget(self.pallet_status, stretch=1)
        self.btn_pallet_settings = QPushButton("Настроить палеты")
        self.btn_pallet_settings.clicked.connect(self._configure_pallets)
        self.btn_finish_pallet = QPushButton("Закончить паллет")
        self.btn_finish_pallet.clicked.connect(lambda: self._finish_pallet())
        self.btn_close_order = QPushButton("Закрыть партию")
        self.btn_close_order.clicked.connect(lambda: self._finish_pallet(close_batch=True))
        self.btn_reopen_order = QPushButton("Вернуть партию")
        self.btn_reopen_order.setProperty("primary", True)
        self.btn_reopen_order.clicked.connect(self._reopen_batch)
        self.btn_reopen_order.hide()
        history = QPushButton("История палет")
        history.clicked.connect(self._open_pallet_history)
        order_actions.addWidget(self.btn_pallet_settings, 1, 0)
        order_actions.addWidget(history, 1, 1)
        self.btn_pallet_label = QPushButton("Принтер и этикетка палет")
        self.btn_pallet_label.clicked.connect(self._configure_pallet_label)
        self.btn_pallet_label.setToolTip("Отдельный принтер и формат этикетки для всех заказов на этом ПК")
        pallet_row.addWidget(self.btn_pallet_label)
        pallet_row.addWidget(self.btn_finish_pallet)
        pallet_row.addWidget(self.btn_close_order)
        pallet_row.addWidget(self.btn_reopen_order)
        batch_layout.addLayout(pallet_row)

        # ---------------- 3. СТАТУС-БАННЕР И ВВОД ШТРИХКОДА ----------------
        self.status_card = QFrame()
        self.status_card.setObjectName("statusCard")
        self.status_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        st_lay = QVBoxLayout(self.status_card)
        st_lay.setContentsMargins(16, 13, 16, 15)
        st_lay.setSpacing(10)

        status_row = QHBoxLayout()
        status_row.setSpacing(12)
        self.status_icon = QLabel("\ue8fe")
        self.status_icon.setObjectName("scanIcon")
        self.status_icon.setFixedSize(40, 40)
        self.status_icon.setAlignment(Qt.AlignCenter)
        status_row.addWidget(self.status_icon)
        messages = QVBoxLayout()
        messages.setSpacing(1)
        self.lbl_status = QLabel("Ожидание сканирования")
        self.lbl_status.setObjectName("scanTitle")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setTextFormat(Qt.PlainText)
        messages.addWidget(self.lbl_status)
        self.lbl_status_sub = QLabel("Поднесите штрихкод товара к сканеру или введите его вручную")
        self.lbl_status_sub.setObjectName("caption")
        self.lbl_status_sub.setWordWrap(True)
        self.lbl_status_sub.setTextFormat(Qt.PlainText)
        messages.addWidget(self.lbl_status_sub)
        status_row.addLayout(messages, stretch=1)
        st_lay.addLayout(status_row)

        # Поле ввода штрихкода
        input_row = QHBoxLayout()
        input_row.setSpacing(10)

        self.scan_input = QLineEdit()
        self.scan_input.setObjectName("scanInput")
        self.scan_input.setPlaceholderText("Ожидание сканирования / ручного ввода...")
        self.scan_input.setMinimumHeight(46)
        self.scan_input.returnPressed.connect(self._on_manual_enter)
        input_row.addWidget(self.scan_input, stretch=1)

        self.btn_scan = QPushButton("Напечатать")
        self.btn_scan.setObjectName("printLabel")
        self.btn_scan.setProperty("primary", True)
        self.btn_scan.setMinimumHeight(46)
        self.btn_scan.setMinimumWidth(160)
        self.btn_scan.clicked.connect(lambda: self.do_scan(mode="manual"))
        input_row.addWidget(self.btn_scan)

        # КНОПКА ПОВТОРА ПЕЧАТИ С ВЫПАДАЮЩИМ СПИСКОМ (1 / 3 / 5)
        self.btn_reprint = QPushButton("Повтор печати ▾")
        self.btn_reprint.setMinimumHeight(46)
        self.btn_reprint.setFixedWidth(170)
        self.btn_reprint.clicked.connect(self._show_reprint_menu)
        input_row.addWidget(self.btn_reprint)

        st_lay.addLayout(input_row)
        root.addWidget(self.status_card)

        # ---------------- 4. КАРТОЧКА ПОСЛЕДНЕГО ТОВАРА И СЧЁТЧИКИ ----------------
        mid_row = QHBoxLayout()
        mid_row.setSpacing(12)

        # Карточка последней напечатанной позиции
        self.last_card = QFrame()
        self.last_card.setObjectName("lastCard")
        self.last_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        last_card = self.last_card
        lc_lay = QVBoxLayout(last_card)
        lc_lay.setContentsMargins(16, 10, 16, 10)
        lc_lay.setSpacing(3)

        self.lc_title = QLabel("Последняя этикетка, принятая на печать")
        self.lc_title.setObjectName("caption")
        lc_lay.addWidget(self.lc_title)

        self.lbl_last_product = QLabel("В этом сеансе пока нет отправленных этикеток")
        self.lbl_last_product.setObjectName("sectionTitle")
        self.lbl_last_product.setWordWrap(True)
        self.lbl_last_product.setTextFormat(Qt.PlainText)
        lc_lay.addWidget(self.lbl_last_product)

        self.lbl_last_details = QLabel("GTIN: —  ·  Серийный номер: —")
        self.lbl_last_details.setObjectName("codeDetail")
        self.lbl_last_details.setTextFormat(Qt.PlainText)
        lc_lay.addWidget(self.lbl_last_details)

        self.lbl_last_dm = QLabel("DataMatrix: —")
        self.lbl_last_dm.setObjectName("codeDetail")
        self.lbl_last_dm.setTextFormat(Qt.PlainText)
        self.lbl_last_dm.setWordWrap(True)
        lc_lay.addWidget(self.lbl_last_dm)

        mid_row.addWidget(last_card, stretch=2)

        # Показатели смены (БЕЗ лимита!)
        self.kpi_card = QFrame()
        self.kpi_card.setObjectName("kpiCard")
        self.kpi_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        kpi_card = self.kpi_card
        kc_lay = QHBoxLayout(kpi_card)
        kc_lay.setContentsMargins(18, 12, 18, 12)
        kc_lay.setSpacing(16)

        def _make_kpi(label_text, color):
            box = QVBoxLayout()
            box.setSpacing(2)
            box.setAlignment(Qt.AlignVCenter)
            lbl = QLabel(label_text)
            lbl.setObjectName("metricLabel")
            val = QLabel("0")
            val.setObjectName("metric")
            val.setProperty("state", color)
            box.addStretch(1)
            box.addWidget(lbl)
            box.addWidget(val)
            box.addStretch(1)
            kc_lay.addLayout(box)
            return val

        self.kpi_prints = _make_kpi("Принято на печать", "ok")
        self.kpi_scans = _make_kpi("Сканов", "accent")
        self.kpi_errors = _make_kpi("Ошибок", "err")

        mid_row.addWidget(kpi_card, stretch=1)
        root.addLayout(mid_row)

        # ---------------- 4.5. ТАБЛО АКТИВНЫХ ПОСТОВ (МУЛЬТИПОСТОВЫЙ РЕЖИМ) ----------------
        self.posts_panel = QFrame()
        self.posts_panel.setObjectName("postsPanel")
        pp_lay = QVBoxLayout(self.posts_panel)
        pp_lay.setContentsMargins(1, 10, 1, 5)
        pp_lay.setSpacing(8)

        self.posts_title = QLabel("Рабочие посты на этом ПК")
        self.posts_title.setObjectName("sectionTitle")
        self.posts_title.setIndent(15)
        pp_lay.addWidget(self.posts_title)

        self.posts_table = QTableWidget(0, 5)
        self.posts_table.setHorizontalHeaderLabels(["Пост / сканер", "Оператор", "Принтер", "Принято на печать", "Статус"])
        p_hdr = self.posts_table.horizontalHeader()
        p_hdr.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        p_hdr.setMinimumSectionSize(155)
        p_hdr.setFixedHeight(34)
        p_hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(4, QHeaderView.Stretch)
        self.posts_table.verticalHeader().setVisible(False)
        self.posts_table.verticalHeader().setDefaultSectionSize(32)
        self.posts_table.setShowGrid(False)
        self.posts_table.setAlternatingRowColors(True)
        self.posts_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.posts_table.setItemDelegateForColumn(4, _PostStatusDelegate(self.posts_table))
        pp_lay.addWidget(self.posts_table)
        self.posts_panel.setVisible(False)
        root.addWidget(self.posts_panel)

        # ---------------- 5. ЛЕНТА ПОСЛЕДНИХ 5 НАПЕЧАТАННЫХ МАРОК ----------------
        history_panel = QFrame()
        history_panel.setObjectName("historyPanel")
        history_layout = QVBoxLayout(history_panel)
        history_layout.setContentsMargins(1, 10, 1, 5)
        history_layout.setSpacing(8)
        self.hist_title = QLabel("Принято на печать")
        history_caption = QLabel("Последние 5 заданий сеанса")
        history_caption.setObjectName("caption")
        history_header = QHBoxLayout()
        self.hist_title.setObjectName("sectionTitle")
        self.hist_title.setIndent(15)
        history_header.addWidget(self.hist_title)
        history_header.addSpacing(6)
        history_header.addWidget(history_caption)
        history_header.addStretch()
        history_layout.addLayout(history_header)

        self.history_table = QTableWidget(0, 5)
        self.history_table.setHorizontalHeaderLabels([
            "Время", "Штрихкод (ШК)", "GTIN ЧЗ", "Серийный номер (SN)", "Статус"
        ])
        h_hdr = self.history_table.horizontalHeader()
        h_hdr.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        h_hdr.setMinimumSectionSize(135)
        h_hdr.setFixedHeight(34)
        h_hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        h_hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        h_hdr.setSectionResizeMode(2, QHeaderView.Stretch)
        h_hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        h_hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.history_table.setShowGrid(False)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.verticalHeader().setDefaultSectionSize(34)
        self.history_table.setMinimumHeight(90)
        self.history_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        history_layout.addWidget(self.history_table, stretch=1)
        root.addWidget(history_panel, stretch=1)
        self.apply_theme()

    # ==========================================================================
    # ДИНАМИЧЕСКИЙ СТАТУС ПРИНТЕРА И АВТО-БЛОКИРОВКА
    # ==========================================================================
    def _refresh_header_route(self):
        """Ручная печать через готовый пост; поле доступно и для служебных сканов."""
        try:
            key, route, error = self._print_readiness()
            manual_allowed = bool(key and not error)
            legacy = self._legacy_enter_is_scan()
            hid_allowed = legacy and not self._print_readiness("USB-HID")[2]
            connected = self._printer_online(route, self._local_printer_inventory()) if manual_allowed else None
            previously_ready = getattr(self, "_header_print_ready", False)
            self._header_print_ready = manual_allowed or hid_allowed

            # Не блокируем ввод бэйджа и поиск палеты из-за отсутствия допуска к печати.
            self.scan_input.setEnabled(self.engine is not None)
            self.btn_scan.setEnabled(manual_allowed)
            if manual_allowed:
                name = self._route_printer_name(route)
                detail = f"Ручная печать: {key} → {name}"
                if connected is False:
                    detail += " · принтер отключён, задание останется в его очереди."
                placeholder = "Введите ШК и нажмите «Напечатать»" if legacy else "Введите ШК товара"
            else:
                detail = error
                placeholder = "Сканируйте на своём посту" if hid_allowed else error
            hint = (detail + "\nEnter использует привязку USB-HID. Ручная печать — кнопкой «Напечатать»."
                    if legacy else detail)
            self.scan_input.setPlaceholderText(placeholder)
            self.scan_input.setToolTip(hint)
            self.btn_scan.setToolTip(detail)
            if self._header_print_ready and not previously_ready:
                self._show_status("ready", "Готов к обработке")
        except Exception as exc:
            log.debug("_refresh_header_route: %s", exc)

    def _poll_assigned_order(self):
        if self._assignment_inflight or not sync_mod.uses_assigned_orders(self.store):
            return
        if not sync_mod.get_master_address(self.store)[0]:
            return
        self._assignment_inflight = True

        def fetch():
            changed = False
            try:
                changed = sync_mod.receive_assigned_order(self.store)
            except Exception as exc:
                log.debug("Не удалось получить назначение партии: %s", exc)
            finally:
                try:
                    self.assigned_order_received.emit(changed)
                except RuntimeError:
                    pass

        Thread(target=fetch, daemon=True).start()

    @Slot(bool)
    def _on_assigned_order_received(self, changed):
        self._assignment_inflight = False
        if changed:
            self._restore_or_check_active_batch()

    def _on_poll_tick(self):
        self._poll_assigned_order()
        if not self.isVisible():
            return
        self._refresh_header_route()
        self._refresh_batch_progress()
        self._refresh_counter()
        self._refresh_posts_panel()

    # ==========================================================================
    # СИНХРОНИЗАЦИЯ И ВЫБОР ПАРТИИ ПРЯМО В ОКНЕ ОПЕРАТОРА
    # ==========================================================================
    def _open_batch_picker(self):
        """Выбирает только локальные JSON-партии вне рабочего поста."""
        if sync_mod.uses_assigned_orders(self.store):
            self.toast.show_message("Рабочий ПК получает партии, назначенные ему на Мастер-ПК", "warn")
            return
        dlg = QDialog(self)
        dlg.setWindowTitle("Выбор локальной партии")
        dlg.resize(880, 520)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        hdr = QLabel("Выберите локальную партию. Серверные партии назначаются в разделе «Партии и маркировка».")
        hdr.setWordWrap(True)
        hdr.setObjectName("sectionTitle")
        lay.addWidget(hdr)

        # Поле живого поиска по заказам
        search_edit = QLineEdit()
        search_edit.setPlaceholderText("🔍 Поиск по названию заказа, товару или ШК...")
        search_edit.setMinimumHeight(36)
        lay.addWidget(search_edit)

        t = QTableWidget(0, 5)
        t.setHorizontalHeaderLabels(["Имя заказа / партии", "ШК товара", "GTIN ЧЗ", "Кодов в партии", "Статус"])
        t.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        t.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        t.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        t.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        t.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        t.verticalHeader().setVisible(False)
        t.setSelectionBehavior(QAbstractItemView.SelectRows)
        t.setSelectionMode(QAbstractItemView.SingleSelection)
        t.setEditTriggers(QAbstractItemView.NoEditTriggers)
        lay.addWidget(t, stretch=1)

        import socket
        all_pkgs = sync_mod.list_available_json_packages(
            self.store, include_outbox=False, auto_query_server=False, include_server_batches=False
        )
        if not all_pkgs:
            all_pkgs = sync_mod.list_available_json_packages(
                self.store, include_outbox=True, auto_query_server=False, include_server_batches=False
            )

        # Убираем дубликаты по (название партии, ШК), отдавая приоритет свежим
        seen_keys = set()
        raw_pkgs = []
        for p in sorted(all_pkgs, key=lambda x: x.get("mtime") or 0, reverse=True):
            key = (str(p.get("batch_title") or p.get("filename")), str(p.get("shk") or ""))
            if key not in seen_keys:
                seen_keys.add(key)
                raw_pkgs.append(p)
        raw_pkgs.sort(key=lambda x: (x.get("batch_title") or "", x.get("shk") or ""))

        try:
            my_pc_name = sync_mod.get_pc_node_name(self.store).strip().lower()
        except Exception:
            my_pc_name = ""
        my_host = socket.gethostname().strip().lower()
        active_title = ((self._active_batch_info or {}).get("title") or (self.store.get_setting("active_batch_name") or "")).strip()

        def _populate_table():
            q = search_edit.text().strip().lower()
            t.setRowCount(0)
            pkgs = raw_pkgs
            if q:
                pkgs = [
                    p for p in raw_pkgs
                    if q in (p.get("batch_title") or "").lower()
                    or q in (p.get("shk") or "").lower()
                    or q in (p.get("gtin") or "").lower()
                ]
            for p in pkgs:
                r = t.rowCount(); t.insertRow(r)
                b_title = p.get("batch_title") or p.get("filename")
                it_title = QTableWidgetItem(b_title)
                it_title.setData(Qt.UserRole, p)
                t.setItem(r, 0, it_title)
                t.setItem(r, 1, QTableWidgetItem(p.get("shk") or "—"))
                t.setItem(r, 2, QTableWidgetItem(p.get("gtin") or "—"))
                t.setItem(r, 3, QTableWidgetItem(f"{p.get('total_codes', 0)} шт."))

                claimed_by = str(p.get("claimed_by") or "").strip()
                claimed_low = claimed_by.lower()
                is_claimed_by_me = bool(claimed_by) and (
                    (my_pc_name and my_pc_name in claimed_low)
                    or (my_host and my_host in claimed_low)
                )

                # Если партия помечена нашим ПК, но сейчас не выбрана — это устаревшая пометка, считаем её свободной ("Готов")
                if is_claimed_by_me and b_title != active_title:
                    claimed_by = ""

                if active_title and b_title == active_title:
                    st_text = "Выбрана сейчас"
                    st_color = QColor("#2563eb")
                elif not claimed_by:
                    st_text = "Готов"
                    st_color = QColor("#2e856e")
                else:
                    st_text = f"Выдан ({claimed_by})"
                    st_color = QColor("#dc2626")

                st_item = QTableWidgetItem(st_text)
                st_item.setForeground(QBrush(st_color))
                t.setItem(r, 4, st_item)
            if t.rowCount() > 0:
                t.selectRow(0)

        search_edit.textChanged.connect(lambda _: _populate_table())
        _populate_table()

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)
        btn_cancel = QPushButton("Отмена")
        btn_cancel.clicked.connect(dlg.reject)
        btn_row.addWidget(btn_cancel)

        btn_apply = QPushButton("Загрузить выбранную партию")
        btn_apply.setProperty("primary", True)
        btn_apply.setProperty("primary", True)
        btn_row.addWidget(btn_apply)
        lay.addLayout(btn_row)

        def _on_apply():
            sel = t.selectionModel().selectedRows()
            if not sel:
                return
            idx = sel[0].row()
            chosen = t.item(idx, 0).data(Qt.UserRole) if t.item(idx, 0) else None
            if not chosen:
                return
            pt = self.store.current_point
            if not pt:
                self.toast.show_message("Сначала назначьте этому ПК точку.", "warn")
                return
            if sync_mod.uses_assigned_orders(self.store):
                dlg.reject()
                return
            res = sync_mod.claim_and_import_json_package(self.store, Path(chosen["path"]), point_id=pt)
            if res.get("ok"):
                tpl_code = str(res.get("template_code") or "").strip()
                tpl_name = str(res.get("template_name") or "").strip()
                msg_tpl = f" (шаблон: {tpl_name})" if tpl_name else ""
                self.toast.show_message(f"Партия «{chosen['batch_title']}» загружена{msg_tpl}!", "ok")
                self._active_batch_info = {
                    "title": chosen["batch_title"],
                    "shk": chosen["shk"],
                    "gtin": chosen["gtin"],
                    "path": chosen["path"],
                    "template_code": tpl_code,
                    "template_name": tpl_name,
                }
                self.store.set_setting("active_batch_name", chosen["batch_title"])
                self.store.set_setting("active_batch_gtin", chosen["gtin"])
                self.store.set_setting("active_package_id", res.get("filename") or chosen.get("file_name") or "")
                self.store.set_setting("active_batch_shk", chosen["shk"])
                self.store.set_setting("active_batch_template_code", tpl_code)
                self.store.set_setting("active_batch_template_name", tpl_name)
                self._refresh_batch_progress()
                dlg.accept()
            else:
                QMessageBox.warning(dlg, "Ошибка", res.get("info", "Не удалось загрузить партию"))

        btn_apply.clicked.connect(_on_apply)
        t.doubleClicked.connect(lambda _: _on_apply())
        dlg.exec()

    def _clear_active_batch(self, *, release=True):
        """Очищает привязку активной партии и снимает отметку 'Выдан' в JSON-файле для текущего ПК."""
        prev_info = self._active_batch_info or {}
        prev_title = prev_info.get("title") or (self.store.get_setting("active_batch_name") or "")
        self._active_batch_info = None
        self.store.set_setting("active_batch_name", "")
        self.store.set_setting("active_batch_gtin", "")
        self.store.set_setting("active_package_id", "")
        self.store.set_setting("active_batch_shk", "")
        self.store.set_setting("active_batch_template_code", "")
        self.store.set_setting("active_batch_template_name", "")
        if not release:
            self._refresh_batch_progress()
            return

        try:
            import json
            my_pc = sync_mod.get_pc_node_name(self.store).strip().lower()
            folder = sync_mod.get_sync_folder(self.store)
            for sub in (sync_mod.packages_dir(folder), folder / "master" / "outbox"):
                if not sub.exists():
                    continue
                for jf in sub.glob("*.json"):
                    try:
                        data = json.loads(jf.read_text(encoding="utf-8"))
                        if not isinstance(data, dict):
                            continue
                        claimed = str(data.get("claimed_by") or "").strip().lower()
                        b_title = str(data.get("package_title") or "").strip()
                        if claimed and (my_pc in claimed or (prev_title and b_title == prev_title)):
                            data["claimed_by"] = ""
                            data["claimed_at"] = ""
                            jf.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
                    except Exception:
                        pass
        except Exception:
            pass

        self._refresh_batch_progress()
        self.toast.show_message("Выбор партии сброшен", "ok")

    def _restore_or_check_active_batch(self):
        saved_name = self.store.get_setting("active_batch_name") or ""
        self._active_batch_info = None
        if sync_mod.uses_assigned_orders(self.store) and (
            not self.store.get_setting("assigned_order_revision")
            or self.store.get_setting("active_package_id") != self.store.get_setting("assigned_package_id")
        ):
            saved_name = ""
        saved_shk = self.store.get_setting("active_batch_shk") or ""
        if saved_name:
            self._active_batch_info = {"title": saved_name, "shk": saved_shk,
                                       "gtin": self.store.get_setting("active_batch_gtin") or ""}
        self._refresh_batch_progress()

    def _refresh_batch_progress(self):
        """Обновляет остатки по текущей партии или показывает, что партия не выбрана."""
        import db

        managed = sync_mod.uses_assigned_orders(self.store)
        self.btn_select_batch.setVisible(not managed)

        def _set_empty_state():
            self._refresh_pallet_status()
            signature = ("empty", managed, self._is_light, bool(managed and sync_mod.get_master_address(self.store)[0]))
            if getattr(self, "_batch_view_signature", None) == signature:
                return
            self._batch_view_signature = signature
            self.lbl_batch_title.setText("Заказ не выбран")
            if managed:
                hint = ("Ожидание назначения с Мастер-ПК" if sync_mod.get_master_address(self.store)[0] else
                        "Укажите адрес Мастер-ПК в разделе «Синхронизация»")
            else:
                hint = "Выберите локальную партию или назначьте серверную в разделе «Партии и маркировка»"
            self.lbl_batch_sub.setText(hint)
            self.lbl_batch_counter.setText("0 / 0 шт. (0%)")
            self.batch_progress_bar.setValue(0)
            if hasattr(self, "lbl_batch_badge"):
                self.lbl_batch_badge.setText("Ожидание")
                set_state(self.lbl_batch_badge, "empty")
            if hasattr(self, "btn_select_batch"):
                self.btn_select_batch.setText("Выбрать заказ")
            if hasattr(self, "btn_clear_batch"):
                self.btn_clear_batch.setVisible(False)
            if hasattr(self, "batch_progress_widget"):
                self.batch_progress_widget.setVisible(False)

        if not self._active_batch_info:
            _set_empty_state()
            return

        title = self._active_batch_info.get("title", "Партия")
        shk = self._active_batch_info.get("shk", "")
        free_cnt = 0
        total_cnt = 0
        printed_cnt = 0

        try:
            with db.get_conn() as conn:
                saved = conn.execute("SELECT value FROM meta WHERE key='active_package_id'").fetchone()
                package_id = (saved[0] or "") if saved else ""
                gtin = self._active_batch_info.get("gtin") or ""
                # 'used' reserves a product code before dispatch; it does not mark it printed.
                # Pallet labels and reprints are queue-only copies and never mark pool stock.
                base = ("SELECT COUNT(*) AS total, SUM(used=0) AS free, "
                        "SUM(printed=1) AS printed FROM pool_codes WHERE ")
                if package_id:
                    r = conn.execute(base + "package_id=?", (package_id,)).fetchone()
                elif gtin:
                    r = conn.execute(base + "import_batch=? AND LTRIM(TRIM(gtin),'0')=?",
                                     (title, gtin.lstrip("0"))).fetchone()
                else:
                    r = conn.execute(base + "import_batch=?", (title,)).fetchone()
                if r:
                    total_cnt = r["total"] or 0
                    free_cnt = r["free"] or 0
                    printed_cnt = r["printed"] or 0
        except Exception as exc:
            log.debug("Не удалось обновить остатки партии: %s", exc)
            self._batch_view_signature = None
            self.lbl_batch_sub.setText("Остатки временно недоступны. Назначение сохранено.")
            return

        current_key = aggregation.batch_key(self.store.current_point or "", title, package_id, gtin)
        state = aggregation.batch_state(current_key)
        closed = bool(state and state["closed_at"])
        if total_cnt == 0 and not managed and not closed:
            self._active_batch_info = None
            try:
                self.store.set_setting("active_batch_name", "")
                self.store.set_setting("active_batch_gtin", "")
                self.store.set_setting("active_package_id", "")
                self.store.set_setting("active_batch_shk", "")
            except Exception:
                pass
            _set_empty_state()
            return

        percent_tenths = printed_cnt * 1000 // total_cnt if total_cnt else 0
        percent = percent_tenths // 10
        progress_pct = f"{percent_tenths / 10:g}".replace(".", ",")
        self._refresh_pallet_status(free_cnt, key=current_key, state=state)
        template_name = self.store.get_setting("active_batch_template_name") or ""
        template_error = self.store.get_setting("assigned_template_error") or "" if managed else ""
        signature = (title, shk, free_cnt, total_cnt, printed_cnt, managed, closed, self._is_light,
                     template_name, template_error)
        if getattr(self, "_batch_view_signature", None) == signature:
            return
        self._batch_view_signature = signature

        if hasattr(self, "lbl_batch_badge"):
            self.lbl_batch_badge.setText("Партия закрыта" if closed else "Активный заказ")
            set_state(self.lbl_batch_badge, "empty" if closed else "active")

        pretty_title = title.replace("_", " ")
        self.lbl_batch_title.setText(pretty_title)
        shk_part = f"ШК: {shk}  ·  " if shk else ""
        template_part = f"  ·  Шаблон: {template_name}" if template_name else ""
        self.lbl_batch_sub.setText(template_error or f"{shk_part}Свободно кодов: {free_cnt} шт.{template_part}")
        self.lbl_batch_counter.setText(f"{printed_cnt} / {total_cnt} шт. ({progress_pct}%)")
        self.batch_progress_bar.setValue(percent)

        if hasattr(self, "btn_select_batch"):
            self.btn_select_batch.setText("Сменить заказ")
        if hasattr(self, "btn_clear_batch"):
            self.btn_clear_batch.setVisible(not managed)
        if hasattr(self, "batch_progress_widget"):
            self.batch_progress_widget.setVisible(True)
    # ==========================================================================
    # СКАНИРОВАНИЕ И ОБРАБОТКА КОДОВ (БЕЗ МОДАЛЬНЫХ ОКОН ОШИБОК)
    # ==========================================================================
    def _pallet_batch_key(self):
        name = self.store.get_setting("active_batch_name") or ""
        if not name or not self.store.current_point:
            return ""
        return aggregation.batch_key(
            self.store.current_point, name, self.store.get_setting("active_package_id") or "",
            self.store.get_setting("active_batch_gtin") or "",
        )

    def _refresh_pallet_status(self, free_codes=None, *, key="", state=None):
        can_close = bool(state and not state["closed_at"] and not state["pending"])
        pallet_error = self._pallet_print_error(state) if can_close and state["quantity"] else ""
        signature = (key, free_codes, pallet_error, () if state is None else (
            state["closed_at"], state["quantity"], state["capacity"], state["pending"]
        ))
        if getattr(self, "_pallet_view_signature", None) == signature:
            return
        self._pallet_view_signature = signature
        active = bool(key and not (state and state["closed_at"]))
        self.btn_pallet_settings.setVisible(active)
        self.btn_finish_pallet.setVisible(bool(active and state))
        self.btn_close_order.setVisible(bool(active and state))
        self.btn_reopen_order.setVisible(bool(state and state["closed_at"]))
        self.btn_finish_pallet.setEnabled(bool(can_close and state["quantity"] and not pallet_error))
        self.btn_close_order.setEnabled(can_close and not pallet_error)
        self.btn_finish_pallet.setToolTip(pallet_error)
        self.btn_close_order.setToolTip(pallet_error)
        suggestion = bool(can_close and free_codes == 0 and state["quantity"] and not pallet_error)
        self.btn_finish_pallet.setText(f"Закончить паллет ({state['quantity']} шт.)" if suggestion else "Закончить паллет")
        self.pallet_status.setVisible(bool(state))
        if not state:
            self.pallet_status.clear()
        elif state["closed_at"]:
            self.pallet_status.setText("Печать приостановлена. Закрытые палеты сохранены.")
        elif state["pending"]:
            self.pallet_status.setText(f"Общая палета: {state['quantity']} из {state['capacity']}. "
                                       f"Товарных заданий в работе или с ошибкой: {state['pending']}.")
        elif pallet_error:
            self.pallet_status.setText(f"Общая палета: {state['quantity']} из {state['capacity']} шт. {pallet_error}")
        elif free_codes == 0 and state["quantity"]:
            self.pallet_status.setText(f"Коды партии закончились. Закончите паллет на {state['quantity']} шт.")
        else:
            self.pallet_status.setText(f"Общая палета: {state['quantity']} из {state['capacity']} шт.")

    def _pallet_label_point(self):
        return str(self.store.current_point or "").strip()

    def _configure_pallet_label(self):
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QCheckBox, QDialogButtonBox, QDoubleSpinBox, QFormLayout
        from device_discovery import detect_local_printers

        point = self._pallet_label_point()
        if not point:
            QMessageBox.warning(self, "Принтер палет", "Сначала назначьте точку для этого ПК.")
            return
        key = self._pallet_batch_key()
        state = aggregation.batch_state(key) if key else None
        previous = aggregation.label_profile(point) or (json.loads(state["printer_json"]) if state else {})
        dialog = QDialog(self)
        dialog.setWindowTitle("Принтер и этикетка палет")
        layout = QFormLayout(dialog)
        hint = QLabel("Один принтер палетных этикеток для всех операторов на этом ПК. Настройки действуют на следующие этикетки.", dialog)
        hint.setWordWrap(True)
        layout.addRow(hint)
        devices = QComboBox(dialog)
        devices.addItem("Выберите отдельный принтер", None)
        for printer in detect_local_printers(connected_only=False):
            if printer.get("name"):
                devices.addItem(printer["name"], printer)
        saved = previous.get("printer_name") or ""
        for index in range(1, devices.count()):
            if devices.itemData(index)["name"].casefold() == saved.casefold():
                devices.setCurrentIndex(index)
                break
        else:
            if saved:
                devices.addItem(f"{saved} (не найден в Windows)", {"name": saved, "lang": previous.get("printer_lang")})
                devices.setCurrentIndex(devices.count() - 1)
        layout.addRow("Принтер палетных этикеток", devices)

        dimensions = []
        for title, field, default, bounds in (
            ("Ширина", "label_width_mm", 58, (30, 210)), ("Высота", "label_height_mm", 40, (20, 297)),
        ):
            spin = QDoubleSpinBox(dialog)
            spin.setRange(*bounds)
            spin.setSuffix(" мм")
            spin.setValue(previous.get(field) or default)
            layout.addRow(title, spin)
            dimensions.append(spin)
        dpi = QComboBox(dialog)
        resolutions = sorted({203, 300, 600, int(previous.get("dpi") or 203)})
        for resolution in resolutions:
            dpi.addItem(str(resolution), resolution)
        dpi.setCurrentIndex(dpi.findData(int(previous.get("dpi") or 203)))
        layout.addRow("Разрешение (dpi)", dpi)
        show_order = QCheckBox("Показывать название заказа", dialog)
        show_order.setChecked(previous.get("show_order", True))
        show_barcode = QCheckBox("Печатать штрихкод для поиска палеты", dialog)
        show_barcode.setChecked(previous.get("show_barcode", True))
        layout.addRow(show_order)
        layout.addRow(show_barcode)
        preview = QLabel(dialog)
        preview.setWordWrap(True)
        preview.setAlignment(Qt.AlignCenter)
        preview.setMinimumSize(290, 145)
        layout.addRow("Предпросмотр", preview)
        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Save).setText("Сохранить")
        buttons.button(QDialogButtonBox.Cancel).setText("Отмена")
        layout.addRow(buttons)

        def config():
            device = devices.currentData() or {}
            return {"printer_name": device.get("name", ""), "printer_lang": device.get("lang") or "auto",
                    "label_width_mm": dimensions[0].value(), "label_height_mm": dimensions[1].value(),
                    "dpi": dpi.currentData(), "show_order": show_order.isChecked(),
                    "show_barcode": show_barcode.isChecked(), "dedicated": True}

        def redraw(*_):
            cfg = config()
            try:
                img = aggregation.label_image(
                    "90000000000000000001",
                    {"w": cfg["label_width_mm"], "h": cfg["label_height_mm"], "dpi": cfg["dpi"]},
                    {"number": 12, "quantity": 48, "batch": state["name"] if state else "Пример заказа",
                     "show_order": cfg["show_order"], "show_barcode": cfg["show_barcode"]},
                )
            except ValueError as exc:
                preview.setText(str(exc))
                buttons.button(QDialogButtonBox.Save).setEnabled(False)
            else:
                preview.setPixmap(QPixmap.fromImage(img).scaled(290, 145, Qt.KeepAspectRatio, Qt.SmoothTransformation))
                buttons.button(QDialogButtonBox.Save).setEnabled(bool(cfg["printer_name"]))

        def save():
            cfg = config()
            owners = self.engine.printer_binding_conflicts(cfg) if self.engine else []
            if owners:
                QMessageBox.warning(dialog, "Принтер занят", self._reserved_printer_message(cfg["printer_name"], owners))
                return
            if point != self._pallet_label_point():
                QMessageBox.warning(dialog, "Точка изменилась", "Откройте настройки для новой точки.")
                dialog.reject()
                return
            aggregation.save_label_profile(point, cfg)
            dialog.accept()

        for widget in dimensions:
            widget.valueChanged.connect(redraw)
        dpi.currentIndexChanged.connect(redraw)
        devices.currentIndexChanged.connect(redraw)
        show_order.toggled.connect(redraw)
        show_barcode.toggled.connect(redraw)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(save)
        redraw()
        if dialog.exec() == QDialog.Accepted:
            self.toast.show_message("Принтер и этикетка палет сохранены", "ok")
        dialog.deleteLater()

    def _configure_pallets(self):
        from PySide6.QtWidgets import QDialogButtonBox, QFormLayout, QSpinBox

        key = self._pallet_batch_key()
        if not key:
            return
        point = self._pallet_label_point()
        state = aggregation.batch_state(key)
        profile = aggregation.label_profile(point)
        if not profile and not state:
            self._configure_pallet_label()
            profile = aggregation.label_profile(point)
            if not profile or self._pallet_batch_key() != key:
                return
        config = profile or json.loads(state["printer_json"])
        dialog = QDialog(self)
        dialog.setWindowTitle("Общая палета текущего заказа")
        layout = QFormLayout(dialog)
        capacity = QSpinBox(dialog)
        capacity.setRange(1, 999999)
        capacity.setValue(state["capacity"] if state else int(self.store.get_setting("last_pallet_capacity") or 100))
        layout.addRow("Товаров на палете", capacity)
        hint = QLabel("Все операторы этого заказа на данном ПК пополняют одну палету. "
                      "В учёт идут следующие товарные этикетки, принятые на печать.", dialog)
        hint.setWordWrap(True)
        layout.addRow(hint)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Cancel).setText("Отмена")
        layout.addRow(buttons)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        if dialog.exec() != QDialog.Accepted or self._pallet_batch_key() != key:
            return
        try:
            aggregation.configure(key, self.store.get_setting("active_batch_name"), capacity.value(), config)
            self.store.set_setting("last_pallet_capacity", capacity.value())
        except ValueError as exc:
            QMessageBox.warning(self, "Настройки палет", str(exc))
        self._refresh_batch_progress()

    def _pallet_print_error(self, state):
        if self.engine is None:
            return "Очередь печати недоступна."
        try:
            config = aggregation.label_profile(self._pallet_label_point()) or json.loads(state["printer_json"])
        except (ValueError, TypeError):
            return "Не удалось загрузить настройки принтера палетных этикеток."
        return self.engine.pallet_readiness(config)

    def _finish_pallet(self, *, close_batch=False):
        point = self._pallet_label_point()
        key = self._pallet_batch_key()
        state = aggregation.batch_state(key) if key else None
        if not state:
            return
        title = "Закрыть партию" if close_batch else "Закончить паллет"
        quantity = state["quantity"]
        if not quantity and not close_batch:
            return
        error = self._pallet_print_error(state) if quantity else ""
        if error:
            self.toast.show_message(error, "warn")
            return
        message = f"Поставить общую этикетку на {quantity} шт. в очередь?" if quantity else "Закрыть текущую партию?"
        if quantity and close_batch:
            message = f"Поставить общую этикетку на {quantity} шт. в очередь и закрыть партию?"
        if QMessageBox.question(self, title, message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if point != self._pallet_label_point() or key != self._pallet_batch_key():
            self.toast.show_message("Текущая партия изменилась. Проверьте её и повторите.", "warn")
            return
        error = self._pallet_print_error(state) if quantity else ""
        if error:
            self.toast.show_message(error, "warn")
            self._refresh_batch_progress()
            return
        try:
            aggregation.finish_pallet(key, point, close_batch=close_batch,
                                      expected=(state["pallet_code"], quantity))
        except ValueError as exc:
            QMessageBox.warning(self, title, str(exc))
            self._refresh_batch_progress()
            return
        if self.engine and quantity:
            self.engine.pump_print_queue()
        self._refresh_batch_progress()

    def _reopen_batch(self):
        key = self._pallet_batch_key()
        if not key:
            return
        try:
            aggregation.reopen_batch(key)
        except ValueError as exc:
            QMessageBox.warning(self, "Вернуть партию", str(exc))
        else:
            self.toast.show_message("Партия открыта для продолжения печати", "ok")
        self._refresh_batch_progress()

    def _open_pallet_history(self, initial_search=""):
        if not isinstance(initial_search, str):
            initial_search = ""
        dialog = QDialog(self)
        dialog.setWindowTitle("История палет")
        dialog.resize(1080, 620)
        layout = QVBoxLayout(dialog)
        search = QLineEdit()
        search.setPlaceholderText("Штрихкод палета, партия, серийный номер или DataMatrix")
        search.setText(initial_search)
        layout.addWidget(search)
        groups = QTableWidget(0, 6)
        groups.setHorizontalHeaderLabels(["Код палета", "Партия", "№", "Количество", "Этикетка", "Закрытие партии"])
        items = QTableWidget(0, 6)
        items.setHorizontalHeaderLabels(["Серийный номер", "DataMatrix", "Сканер", "Принтер", "Оператор", "Время печати"])
        for table in (groups, items):
            table.setSelectionBehavior(QAbstractItemView.SelectRows)
            table.setSelectionMode(QAbstractItemView.SingleSelection)
            table.setEditTriggers(QAbstractItemView.NoEditTriggers)
            table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
            layout.addWidget(table)
        statuses = {"open": "Набирается", "queued": "В очереди", "printing": "Печать",
                    "printed": "Отправлена", "failed": "Ошибка", "uncertain": "Требуется проверка"}

        def render(table, values):
            table.setRowCount(len(values))
            for row, fields in enumerate(values):
                for column, value in enumerate(fields):
                    text = "" if value is None else str(value)
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    table.setItem(row, column, item)

        def selected_code():
            item = groups.item(groups.currentRow(), 0)
            return item.text() if item is not None and item.isSelected() else None

        def show_contents():
            code = selected_code()
            records = aggregation.contents(code) if code else []
            render(items, [tuple(item[k] for k in ("sn", "cz_code", "scanner_id", "printer_id", "operator", "printed_at"))
                           for item in records])

        def refresh():
            previous = selected_code()
            records = aggregation.history(search.text().strip())
            was_blocked = groups.blockSignals(True)
            try:
                render(groups, [(p["code"], p["name"], p["number"], p["quantity"],
                                 statuses.get(p["status"], p["status"]), p["closed_at"]) for p in records])
                if records:
                    row = next((index for index, row in enumerate(records) if row["code"] == previous), 0)
                    groups.selectRow(row)
                else:
                    groups.setCurrentCell(-1, -1)
            finally:
                groups.blockSignals(was_blocked)
            show_contents()

        groups.itemSelectionChanged.connect(show_contents)
        search.returnPressed.connect(refresh)
        update = QPushButton("Найти / обновить")
        update.clicked.connect(refresh)
        layout.addWidget(update)
        refresh()
        dialog.exec()
        dialog.deleteLater()

    @staticmethod
    def _local_printer_inventory():
        from device_discovery import detect_local_printers
        try:
            printers = detect_local_printers(connected_only=False, force_refresh=False) or []
            return {str(pr["name"]).strip().casefold(): pr for pr in printers if str(pr.get("name") or "").strip()}
        except Exception as exc:
            log.debug("Не удалось прочитать список принтеров: %s", exc)
            return {}

    @staticmethod
    def _route_printer_name(route):
        name = str(route.get("printer_name") or route.get("name") or "").strip()
        ip = str(route.get("printer_ip") or route.get("ip") or "").strip()
        if ip:
            port = route.get("printer_port") or route.get("port") or 9100
            return f"{name} ({ip}:{port})" if name else f"{ip}:{port}"
        return name

    @staticmethod
    def _printer_online(route, inventory):
        if route.get("_route_error"):
            return False
        if route.get("printer_ip") or route.get("ip"):
            # Без подключения к TCP-принтеру известно только его назначение.
            return None
        name = str(route.get("printer_name") or route.get("name") or "").strip().casefold()
        return bool((inventory.get(name) or {}).get("online"))

    @staticmethod
    def _reserved_printer_message(name, owners):
        return f"Принтер «{name}» уже закреплён за постом: {', '.join(owners)}."

    def _print_readiness(self, scanner_key=None):
        if self.engine is None:
            return "", {}, "Очередь печати недоступна."
        return self.engine.print_readiness(scanner_key)

    def _legacy_keyboard_input(self):
        raw = getattr(self, "hid_scanners", None)
        return not (raw and (raw.enrolled or raw.failed))

    def _legacy_enter_is_scan(self):
        return self._legacy_keyboard_input() and self.engine is not None and bool(self.engine.printer_routes())

    def refresh_point_label(self):
        name, tooltip = sync_mod.point_display(self.store)
        self.lbl_point.setText(name)
        self.lbl_point.setToolTip(f"<qt>{escape(tooltip)}</qt>")

    def _on_manual_enter(self):
        raw = getattr(self, "hid_scanners", None)
        if raw and raw.enrolled and raw.failed:
            self._show_status("error", "Ввод по Enter недоступен", sub="Для ручного ввода нажмите «Напечатать».")
            return
        if self._legacy_enter_is_scan():
            # Даже медленный USB-HID в клавиатурном режиме нельзя считать ручной печатью.
            self.do_scan(mode="auto", scanner_key="USB-HID")
        else:
            self.do_scan(mode="manual")

    def _submit_hid_barcode(self, barcode, scanner_key):
        if self.engine:
            pair = self.engine.get_scanner_pair(scanner_key)
            if pair:
                self.engine.handle_incoming_scan(pair.pair_id, barcode)

    def _restore_scan_focus(self, after=None):
        """Возвращаем каретку в активном окне, не забирая фокус у другого ввода."""
        if (not self.scan_input.isVisible() or not self.scan_input.isEnabled()
                or QApplication.activeWindow() is not self.window()
                or QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None):
            return
        if QApplication.focusWidget() in (None, self, after):
            self.scan_input.setFocus(Qt.OtherFocusReason)

    def do_scan(self, mode="auto", scanner_key=None):
        barcode = self.scan_input.text().strip()
        self.scan_input.clear()
        self._restore_scan_focus(after=self.btn_scan)
        if not barcode:
            return
        if self.engine is None:
            self._show_status("error", "Очередь печати недоступна")
            return

        physical_key = scanner_key or (None if mode == "manual" else "USB-HID")
        from workstation_engine import clean_scanned_barcode
        code = clean_scanned_barcode(barcode)
        if re.fullmatch(r"OP-[0-9]+", code, re.IGNORECASE):
            # Вход не должен зависеть от допуска к товарной печати.
            pair = self.engine.get_scanner_pair(physical_key) if physical_key else None
            if pair is not None:
                self.engine.handle_incoming_scan(pair.pair_id, code)
            else:
                self._show_status("error", "Вход по бэйджу возможен только со сканера поста",
                                  sub="Используйте сканер своего поста или войдите через «Операторы постов».")
            return
        # Движок проверяет конкретную пару, а палетный штрихкод ищет без печати.
        key = physical_key or "Ручной ввод"
        result = self.engine.submit_scan(barcode, key, {})
        if result.get("pallet"):
            self._open_pallet_history(result["pallet_code"])
            return
        if not result.get("ok"):
            self._show_status("error", result.get("info") or "Сбой сканирования")
            QApplication.beep()
            self._refresh_counter()
            return
        self._show_status("ready", "Этикетка поставлена в очередь печати")
        self._refresh_counter()
        self._refresh_batch_progress()

    @Slot(dict)
    def _on_print_job_finished(self, job):
        self._restore_scan_focus()
        self._refresh_counter()
        self._on_pair_updated(0, {})
        if job["status"] == "uncertain":
            self._show_status("error", "Результат печати неизвестен",
                              sub="Проверьте этикетку и очередь принтера. Откройте «Задания печати».")
            return
        if job["status"] != "printed":
            pallet = job["id"].startswith("pallet:")
            self._show_status("error", "Сбой печати этикетки палеты" if pallet else "Сбой печати",
                              sub="Откройте «Задания печати» для повтора.")
            if pallet:
                self.toast.show_message("Не удалось отправить этикетку палеты. См. «Задания печати».", "error")
            return
        if job["is_copy"]:
            message = "Этикетка палета отправлена на принтер" if job["id"].startswith("pallet:") else "Копия отправлена на принтер"
            self.toast.show_message(message, "ok")
            return

        config = json.loads(job["print_config"])
        barcode, gtin, sn, code = job["barcode"], job["gtin"], job["sn"], job["cz_code"]
        item = dict(
            job, time=datetime.now().strftime("%H:%M:%S"), barcode=barcode, gtin=gtin, sn=sn,
            code=code, template_code=config.get("template_code"), status="Принято на печать",
        )
        self._last_printed_codes.insert(0, item)
        self._last_printed_codes = self._last_printed_codes[:10]
        self.lbl_last_product.setText(f"ШК {barcode} (Заказ: {job['batch_name'] or '—'})")
        self.lbl_last_details.setText(f"GTIN: {gtin}  ·  Серийный номер: {sn}")
        visible_code = "".join("␝" if c == "\x1d" else c if c.isprintable() else f"\\x{ord(c):02X}"
                               for c in code[:38])
        self.lbl_last_dm.setText(f"Data Matrix: {visible_code}{'…' if len(code) > 38 else ''}")
        self._add_history_row(item)
        self._show_status("success", "Этикетка отправлена на принтер", sub=f"Серийный номер: {sn}")
        self._refresh_batch_progress()
        self._auto_push_printed_async(code, gtin, sn, point_id=job["point_id"])

    def _auto_push_printed_async(self, cz_code: str, gtin_val: str, sn_val: str, point_id=None):
        """Автоматически в фоне отправляет отчёт о напечатанном коде на Мастер-ПК или в MS SQL Server."""
        import threading
        def _bg():
            try:
                role = sync_mod.get_pc_role(self.store)
                pt = point_id or self.store.current_point
                if not pt:
                    return
                if role != "master":
                    m_host, _ = sync_mod.get_master_address(self.store) if hasattr(sync_mod, "get_master_address") else ("", 8765)
                    if m_host and hasattr(sync_mod, "send_report_via_http"):
                        sync_mod.send_report_via_http(self.store, pt)
                else:
                    from mssql import MSSQLManager, load_mssql_config
                    cfg = load_mssql_config(self.store)
                    if str(cfg.get("server") or "").strip().upper() not in ("", "MOCK", "DEMO"):
                        mapping = cfg.get("mapping", {}).get("status", {})
                        table_name = mapping.get("table", "dbo.ChestnyZnakCodes")
                        mgr = MSSQLManager(cfg)
                        mgr.export_code_statuses(mapping, table_name, [{
                            "code": cz_code, "gtin": gtin_val, "sn": sn_val,
                            "used": 1, "printed": 1, "used_point": pt,
                        }])
            except Exception:
                pass
        threading.Thread(target=_bg, daemon=True).start()

    def _show_status(self, kind: str, message: str, sub: str = ""):
        """Встроенный цветовой статус без блокирующих диалогов (мягкая палитра)."""
        if kind == "error":
            self.status_icon.setText("\ue783")
            sub = sub or "Отсканируйте следующий штрихкод для сброса ошибки"
        elif kind == "success":
            self.status_icon.setText("\ue73e")
            sub = sub or "Готово к сканированию следующего товара"
        else:
            self.status_icon.setText("\ue8fe")
            sub = sub or "Поднесите штрихкод товара к сканеру"
        self.lbl_status.setText(message)
        self.lbl_status_sub.setText(sub)
        for widget in (self.status_card, self.status_icon, self.lbl_status):
            set_state(widget, kind)

    # ==========================================================================
    # ПОВТОР ПЕЧАТИ (1 / 3 / 5)
    # ==========================================================================
    def _show_reprint_menu(self):
        """Меню повтора последних напечатанных этикеток."""
        menu = QMenu(self)
        act1 = menu.addAction("🖨 1 последняя этикетка")
        act3 = menu.addAction("🖨 3 последних этикетки")
        act5 = menu.addAction("🖨 5 последних этикеток")

        act1.triggered.connect(lambda: self._reprint_last_n(1))
        act3.triggered.connect(lambda: self._reprint_last_n(3))
        act5.triggered.connect(lambda: self._reprint_last_n(5))
        menu.addSeparator()
        menu.addAction("Задания печати", self._open_print_jobs)

        menu.exec(QCursor.pos())

    def _reprint_last_n(self, count: int):
        point = self.store.current_point
        recent = [item for item in self._last_printed_codes if point and item.get("point_id") == point]
        items = list(reversed(recent[:count]))
        if not items:
            self.toast.show_message("На этой точке пока нет недавних этикеток", "warn")
            return
        sources = {str(item.get("scanner_id") or "").strip().upper() for item in items}
        source = next(iter(sources)) if len(sources) == 1 else ""
        key, route, error = self._print_readiness(source if source not in ("", "РУЧНОЙ ВВОД") else None)
        if error:
            self.toast.show_message(error, "warn")
            return
        if QMessageBox.question(
            self, "Копии этикеток",
            f"Копии уйдут на принтер «{self._route_printer_name(route)}» поста {key}. "
            "Если этикетка не вышла, используйте «Задания печати» для повтора конкретного задания. Продолжить?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        if self.store.current_point != point:
            self.toast.show_message("Точка изменилась. Повторите операцию.", "warn")
            return
        _, current, error = self._print_readiness(key)
        if not error and current.get("_operator_id") != route.get("_operator_id"):
            self.toast.show_message("Оператор поста изменился. Повторите операцию.", "warn")
            return
        if error or print_jobs.printer_target(route) != print_jobs.printer_target(current):
            self.toast.show_message(error or "Принтер поста изменился. Повторите операцию.", "warn")
            return
        count = self.engine.enqueue_reprints(items, current, scanner_key=key)
        self.toast.show_message(
            f"Копий в очереди печати: {count}" if count else "Пост больше не готов к печати.",
            "ok" if count else "warn",
        )

    def _open_print_jobs(self):
        if self.engine is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Задания печати")
        dialog.resize(1050, 480)
        outer = QVBoxLayout(dialog)
        tabs = QTabWidget()
        outer.addWidget(tabs)
        queue_tab = QWidget()
        layout = QVBoxLayout(queue_tab)
        hint = QLabel("Если этикетка не вышла, сначала проверьте очередь и сам принтер. Для ошибки "
                      "повторите выбранное задание с тем же кодом; если этикетка уже вышла, подтвердите печать.")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        retry_hint = QLabel()
        retry_hint.setTextFormat(Qt.PlainText)
        retry_hint.setWordWrap(True)
        retry_hint.hide()
        layout.addWidget(retry_hint)
        jobs_table = QTableWidget(0, 7)
        jobs_table.setObjectName("unfinishedJobs")
        jobs_table.setHorizontalHeaderLabels(["Сканер", "Принтер", "Партия", "ШК товара", "Серийный номер", "Статус", "Сообщение"])
        jobs_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        jobs_table.setSelectionMode(QAbstractItemView.SingleSelection)
        jobs_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        jobs_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(jobs_table)
        actions = QHBoxLayout()
        refresh = QPushButton("Обновить")
        retry = QPushButton("Повторить выбранное")
        confirm = QPushButton("Этикетка уже напечатана")
        reroute = QPushButton("Перенести на новый принтер")
        close = QPushButton("Закрыть")
        for button in (refresh, retry, confirm, reroute):
            actions.addWidget(button)
        layout.addLayout(actions)
        jobs = []

        def refresh_jobs():
            print_jobs.recover_interrupted()
            jobs[:] = print_jobs.unfinished()
            jobs_table.setRowCount(len(jobs))
            for index, job in enumerate(jobs):
                try:
                    config = json.loads(job["print_config"])
                except (TypeError, ValueError):
                    config = {}
                if not isinstance(config, dict):
                    config = {}
                printer = config.get("printer_name") or config.get("printer_ip") or job["printer_id"]
                status = {"queued": "В очереди", "printing": "Печать", "failed": "Ошибка",
                          "uncertain": "Требуется проверка"}[job["status"]]
                if job["status"] == "printing" and self.engine.is_saving_print_result(job["id"]):
                    status = "Сохранение результата"
                for column, value in enumerate((job["scanner_id"], printer, job["batch_name"],
                                                job["barcode"], job["sn"], status, job["error"])):
                    jobs_table.setItem(index, column, QTableWidgetItem(str(value or "")))
            jobs_table.clearSelection()

        def selected_job():
            rows = jobs_table.selectionModel().selectedRows()
            return jobs[rows[0].row()] if rows else None

        def retry_selected():
            job = selected_job()
            if not job or job["status"] not in ("failed", "uncertain"):
                return
            error = self.engine.job_print_error(job)
            if error:
                QMessageBox.warning(dialog, "Повтор печати недоступен", error)
                update_actions()
                return
            if QMessageBox.question(
                dialog, "Повтор печати",
                "Проверьте принтер и очередь печати Windows. Если этикетка уже вышла или задание "
                "ещё в очереди, нажмите «Нет».\\n\\nПодтверждаете, что этикетка не вышла и задания "
                "нет в очереди? Повторить печать того же кода?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) == QMessageBox.Yes:
                error = self.engine.job_print_error(job)
                if error:
                    QMessageBox.warning(dialog, "Повтор печати недоступен", error)
                else:
                    try:
                        if print_jobs.retry(job["id"], confirmed_not_printed=job["status"] == "uncertain"):
                            self.engine.pump_print_queue()
                    except Exception:
                        log.exception("Не удалось сохранить повтор задания печати")
                        QMessageBox.warning(dialog, "Повтор не запущен", "Не удалось записать изменение задания.")
                refresh_jobs()

        def reroute_selected():
            from admin_guard import require_admin

            job = selected_job()
            if not job or not print_jobs.is_known_unsent(job):
                return
            route, error = self.engine.replacement_route_for_job(job)
            if not route:
                if error:
                    QMessageBox.warning(dialog, "Перенос недоступен", error)
                return
            current_target = print_jobs.printer_target(route)
            if not require_admin(self.store, dialog, "Перенос задания печати"):
                return
            old_config = json.loads(job["print_config"])
            old_name = self._route_printer_name(old_config) or job["printer_id"]
            new_name = self._route_printer_name(route) or current_target
            if QMessageBox.question(
                dialog, "Перенос задания печати",
                f"Старый принтер: {old_name}\nНовый принтер: {new_name}\n\n"
                "Задание не было отправлено. Проверьте, что этикетки нет и в очереди старого принтера "
                "не осталось копии. Отправить тот же код на новый принтер?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return
            route, error = self.engine.replacement_route_for_job(job)
            if error or not route or print_jobs.printer_target(route) != current_target:
                QMessageBox.warning(dialog, "Перенос недоступен", error or "Назначение принтера изменилось.")
            else:
                try:
                    if print_jobs.reroute_unsent(job["id"], job["printer_id"], job["retry_count"], route):
                        self.engine.pump_print_queue()
                    else:
                        QMessageBox.warning(dialog, "Перенос недоступен", "Состояние задания изменилось. Обновите список.")
                except Exception:
                    log.exception("Не удалось сохранить перенос задания печати")
                    QMessageBox.warning(dialog, "Перенос не выполнен", "Не удалось записать изменение задания.")
            refresh_jobs()

        def confirm_printed():
            job = selected_job()
            if not job or job["status"] != "uncertain":
                return
            if QMessageBox.question(
                dialog, "Подтверждение печати", "Отметить выбранную этикетку напечатанной?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) == QMessageBox.Yes:
                try:
                    updated = print_jobs.finish(job["id"], True, confirmed=True)
                except Exception:
                    log.exception("Не удалось записать подтверждение печати")
                    QMessageBox.warning(dialog, "Подтверждение не сохранено", "Не удалось записать изменение задания.")
                else:
                    if updated:
                        self.engine.print_job_finished.emit(updated)
                refresh_jobs()

        def update_actions():
            job = selected_job()
            can_retry = bool(job and job["status"] in ("failed", "uncertain"))
            error = self.engine.job_print_error(job) if can_retry else ""
            retry.setEnabled(can_retry and not error)
            confirm.setEnabled(bool(job and job["status"] == "uncertain"))
            is_unsent = bool(job and print_jobs.is_known_unsent(job))
            route, reroute_error = self.engine.replacement_route_for_job(job) if is_unsent else ({}, "")
            reroute.setEnabled(bool(route))
            if route:
                error = "Новый принтер назначен. Перенос доступен администратору только для неотправленного задания."
            elif not error:
                error = reroute_error
            elif job and not is_unsent:
                error += " Автоматически переносить задание с неподтверждённым результатом нельзя."
            retry_hint.setText(error)
            retry_hint.setVisible(bool(error))

        from printed_history_ui import PrintedHistory
        tabs.addTab(PrintedHistory(self), "Напечатанные этикетки")
        tabs.addTab(queue_tab, "Очередь и ошибки")
        bottom = QHBoxLayout()
        bottom.addStretch()
        bottom.addWidget(close)
        outer.addLayout(bottom)
        refresh.clicked.connect(refresh_jobs)
        close.clicked.connect(dialog.reject)
        retry.clicked.connect(retry_selected)
        confirm.clicked.connect(confirm_printed)
        reroute.clicked.connect(reroute_selected)
        jobs_table.itemSelectionChanged.connect(update_actions)
        refresh_jobs()
        update_actions()
        dialog.exec()
        dialog.deleteLater()

    # ==========================================================================
    # ИСТОРИЯ И СЧЁТЧИКИ
    # ==========================================================================
    def _add_history_row(self, item: Dict[str, Any]):
        t = self.history_table
        r = 0
        t.insertRow(r)
        t.setItem(r, 0, QTableWidgetItem(item.get("time", "")))
        t.setItem(r, 1, QTableWidgetItem(item.get("barcode", "")))
        t.setItem(r, 2, QTableWidgetItem(item.get("gtin", "")))
        t.setItem(r, 3, QTableWidgetItem(item.get("sn", "")))
        st = QTableWidgetItem(item.get("status", "Успех"))
        t.setItem(r, 4, st)
        if t.rowCount() > 5:
            t.removeRow(t.rowCount() - 1)

    def _record_kpi(self, is_scan=False, is_print=False, is_error=False, print_count=1):
        if is_scan:
            self.store.increment_counter("scans")
        if is_print:
            self.store.increment_counter("prints", print_count)
        if is_error:
            self.store.increment_counter("errors")
        self._refresh_counter()

    def _refresh_counter(self):
        self.store.counter.update(self.store._load_counter())
        c = self.store.counter
        for label, key in ((self.kpi_prints, "prints"), (self.kpi_scans, "scans"), (self.kpi_errors, "errors")):
            value = str(c.get(key, 0))
            if label.text() != value:
                label.setText(value)

    def showEvent(self, event):
        super().showEvent(event)
        try:
            cur_lt = (get_current_theme() == "light")
            if cur_lt != self._is_light:
                self.apply_theme("light" if cur_lt else "dark")
        except Exception:
            pass

    def apply_theme(self, theme_name: str = ""):
        """Перекрашивает статусы постов без пересборки таблицы и смены фокуса."""
        is_light = (theme_name or get_current_theme()) == "light"
        if is_light == self._is_light:
            return
        self._is_light = is_light
        table = getattr(self, "posts_table", None)
        if table is not None:
            for row in range(table.rowCount()):
                item = table.item(row, 4)
                if item is not None and item.data(Qt.UserRole):
                    self._set_post_conflict_style(item, True)

    def _set_post_conflict_style(self, item, blocked):
        if blocked:
            fg, bg = ("#9f2038", "#ffe8ec") if self._is_light else ("#ffabb6", "#492333")
            item.setForeground(QColor(fg))
            item.setBackground(QColor(bg))
            item.setIcon(self.posts_table.style().standardIcon(QStyle.SP_MessageBoxCritical))
            font = item.font()
            font.setBold(True)
            item.setFont(font)
            # Синяя заливка выбранной ячейки не должна скрывать красный статус.
            if item.isSelected():
                item.setSelected(False)
            item.setFlags(item.flags() & ~Qt.ItemIsSelectable)
            item.setData(Qt.UserRole, True)
        else:
            for role in (Qt.UserRole, Qt.ForegroundRole, Qt.BackgroundRole, Qt.DecorationRole, Qt.FontRole):
                item.setData(role, None)
            item.setFlags(item.flags() | Qt.ItemIsSelectable)

    @Slot(str, str)
    def _on_printer_binding_changed(self, scanner_key, printer_name):
        self._refresh_post_access()

    def _refresh_post_access(self):
        self._refresh_header_route()
        self._refresh_posts_panel()
        self._refresh_batch_progress()

    @Slot(int, dict)
    def _on_pair_updated(self, pair_id, _details):
        """Изменение допуска сразу; серии обычных сканов склеиваем."""
        pair = self.engine.pairs.get(pair_id) if self.engine else None
        operator_id = getattr(pair, "operator_id", None)
        if self._post_operator_ids.get(pair_id) != operator_id:
            self._post_operator_ids[pair_id] = operator_id
            self._posts_render_timer.stop()
            self._refresh_post_access()
            return
        if self.isVisible() and not self._posts_render_timer.isActive():
            self._posts_render_timer.start()

    def _cached_post_bindings(self):
        import workstation_engine

        path = workstation_engine._resolve_config_path("devices_config.json")
        try:
            stamp = path.stat()
            key = (path, stamp.st_mtime_ns, stamp.st_size)
        except FileNotFoundError:
            self._post_bindings_file_cache = None
            return {}, {}
        cached = getattr(self, "_post_bindings_file_cache", None)
        if cached and cached[0] == key:
            return cached[1]
        config = json.loads(path.read_text(encoding="utf-8"))
        pair = (dict(config.get("bindings") or {}), dict(config.get("bindings_operators") or {}))
        self._post_bindings_file_cache = (key, pair)
        return pair

    def _refresh_posts_panel(self):
        if not hasattr(self, "posts_panel") or not hasattr(self, "posts_table"):
            return
        try:
            engine = self.engine
            eng_pairs = {p.scanner_port.strip().upper(): p for p in engine.pairs.values()} if engine else {}
            routes = engine.printer_routes() if engine else {}
            b_ops = {}
            if not engine or any(key not in eng_pairs for key in routes):
                bindings, b_ops = self._cached_post_bindings()
                if not engine:
                    routes = {key: {"printer_name": name} for key, name in bindings.items()}

            inventory = self._local_printer_inventory()
            rows_data = []
            missing_operators = []
            for key, raw_route in routes.items():
                pair = eng_pairs.get(key)
                route = engine.printer_route(key) if engine else raw_route
                name = self._route_printer_name(raw_route) or "—"
                checked_key, checked_route, status = self._print_readiness(key)
                # Ненастроенный/отключённый маршрут объясняется отдельным статусом.
                needs_operator = bool(checked_key == key and status and not checked_route.get("_route_error")
                                      and print_jobs.printer_target(checked_route)
                                      and not checked_route.get("_operator_id"))
                saved_name = (getattr(pair, "operator_name", "") if pair else
                              (b_ops.get(key) or {}).get("operator_name"))
                op_nm = (checked_route.get("_operator_name")
                         or (saved_name if route.get("_route_error") or not engine else "")
                         or "Не назначен")
                if not status:
                    if not engine:
                        status = "Очередь печати недоступна"
                    elif self._printer_online(route, inventory) is False:
                        status = "Принтер отключён"
                    else:
                        status = getattr(pair, "last_status", "Ожидание сканирования")
                status_tip = status
                conflicts = engine.printer_binding_conflicts(raw_route, key) if engine and route.get("_route_error") else []
                if conflicts:
                    status = "Принтер занят"
                    status_tip = (
                        f"<qt>Принтер «{escape(name)}» также назначен посту: {escape(', '.join(conflicts))}."
                        "<br>Печать заблокирована. Назначьте разные принтеры в «Админ → Точки и ПК».</qt>"
                    )
                name_post = str(getattr(pair, "name", "") or key).strip() or key
                # У старого автоматически созданного заголовка принтер был зашит в имя.
                generated = re.fullmatch(rf"(Пост #\d+) \({re.escape(key)} → .+\)", name_post, re.IGNORECASE)
                if generated:
                    name_post = generated.group(1)
                label = f"{name_post} ({key})" if name_post != key else key
                if needs_operator:
                    assignment = f"{key} → {self._route_printer_name(checked_route)}"
                    if name_post != key:
                        assignment += f" · {name_post}"
                    missing_operators.append(assignment)
                rows_data.append((label, op_nm, name, str(getattr(pair, "prints_count", 0)),
                                  status, status_tip, bool(conflicts)))

            if len(missing_operators) == 1:
                warning = "Назначьте оператора: " + missing_operators[0] + "\nПечать на этом посту заблокирована."
            elif missing_operators:
                warning = "Назначьте операторов:\n" + "\n".join(missing_operators)
                warning += "\nПечать на этих постах заблокирована."
            else:
                warning = ""
            if self.lbl_post_operator_warning.text() != warning:
                self.lbl_post_operator_warning.setText(warning)
            self.post_operator_banner.setVisible(bool(warning))

            operator_label = ("Нет настроенных постов" if not rows_data else
                              f"С оператором: {sum(r[1] != 'Не назначен' for r in rows_data)} из {len(rows_data)}")
            if self.lbl_operator_name.text() != operator_label:
                self.lbl_operator_name.setText(operator_label)
            signature = tuple(rows_data)
            if getattr(self, "_posts_render_signature", None) == signature:
                return
            self._posts_render_signature = signature
            self.posts_panel.setVisible(bool(rows_data))
            t = self.posts_table
            t.setUpdatesEnabled(False)
            try:
                t.setRowCount(len(rows_data))
                if rows_data:
                    # В компактном окне оставляем место для двух целых строк постов.
                    rows_height = min(len(rows_data), 2) * t.verticalHeader().defaultSectionSize()
                    min_height = (t.horizontalHeader().sizeHint().height() + rows_height
                                  + t.horizontalScrollBar().sizeHint().height() + 2 * t.frameWidth())
                    t.setMinimumHeight(min_height)
                    t.setMaximumHeight(min_height if len(rows_data) <= 2 else max(145, min_height))
                for r, (*cells, status_tip, blocked) in enumerate(rows_data):
                    for col, value in enumerate(cells):
                        item = t.item(r, col)
                        if item is None:
                            item = QTableWidgetItem(value)
                            t.setItem(r, col, item)
                        elif item.text() != value:
                            item.setText(value)
                        tip = status_tip if col == 4 else value
                        if item.toolTip() != tip:
                            item.setToolTip(tip)
                        if col == 4 and bool(item.data(Qt.UserRole)) != blocked:
                            self._set_post_conflict_style(item, blocked)
            finally:
                t.setUpdatesEnabled(True)
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            log.debug("_refresh_posts_panel: %s", exc)

    def _open_posts_operators_dialog(self):
        """Окно входа операторов по ФИО + PIN и закрепления их за сканерами/постами."""
        from workstation_engine import (
            list_operators, add_operator, verify_operator_pin,
            reset_operator_pin, delete_operator, _resolve_config_path
        )
        dlg = QDialog(self)
        dlg.setWindowTitle("Посты и операторы смены (ФИО + PIN)")
        dlg.setMinimumWidth(680)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(20, 18, 20, 18)
        lay.setSpacing(12)

        hdr = QLabel("Вход операторов по ФИО + PIN и привязка к сканеру")
        hdr.setObjectName("sectionTitle")
        lay.addWidget(hdr)

        sub = QLabel(
            "Закрепите каждого сотрудника за своим сканером/постом (введите PIN-код), "
            "или отсканируйте персональный бэйдж (OP-XXXX) прямо нужным сканером."
        )
        sub.setWordWrap(True)
        sub.setObjectName("subtitle")
        lay.addWidget(sub)

        cfg_p = _resolve_config_path("devices_config.json")
        try:
            cfg_d = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
            bindings = dict(cfg_d.get("bindings") or {})
        except (OSError, ValueError, AttributeError, TypeError):
            bindings = {}

        # Блок 1: Вход на пост по PIN
        f_card = QFrame()
        f_card.setObjectName("card")
        fg = QGridLayout(f_card)
        fg.setContentsMargins(14, 12, 14, 12)
        fg.setSpacing(8)

        cmb_post = QComboBox()
        routes = (self.engine.printer_routes() if self.engine else
                  {key: {"printer_name": name} for key, name in bindings.items()})
        for sc_k, route in routes.items():
            printer_name = self._route_printer_name(route) or "Без привязки"
            cmb_post.addItem(f"{sc_k} → {printer_name}", sc_k)
        if cmb_post.count() == 0:
            cmb_post.addItem("Нет настроенных постов", None)
            sub.setText("Сначала привяжите сканер к принтеру в «Админ → Точки и ПК».")

        cmb_op = QComboBox()
        ed_pin = QLineEdit()
        ed_pin.setEchoMode(QLineEdit.Password)
        ed_pin.setPlaceholderText("PIN (мин. 4 символа)")
        ed_pin.setMaximumWidth(180)

        def _reload_op_combo():
            cmb_op.clear()
            for op in list_operators(active_only=True):
                cmb_op.addItem(f"{op['full_name']} ({op['badge_code']})", op["id"])

        fg.addWidget(QLabel("Пост / Сканер:"), 0, 0)
        fg.addWidget(cmb_post, 0, 1, 1, 2)
        fg.addWidget(QLabel("Оператор (ФИО):"), 1, 0)
        fg.addWidget(cmb_op, 1, 1)
        fg.addWidget(ed_pin, 1, 2)

        btn_row = QHBoxLayout()
        b_login = QPushButton("✅ Войти на пост")
        b_login.setProperty("primary", True)
        b_logout = QPushButton("🚪 Снять с поста")
        b_login.setEnabled(bool(routes))
        b_logout.setEnabled(bool(routes))
        btn_row.addStretch(1)
        btn_row.addWidget(b_logout)
        btn_row.addWidget(b_login)
        fg.addLayout(btn_row, 2, 0, 1, 3)
        lay.addWidget(f_card)

        # Блок 2: Справочник операторов смены
        lbl_list = QLabel("Справочник операторов смены (ФИО и бэйджи):")
        lbl_list.setStyleSheet("font-size:13px; font-weight:700;")
        lay.addWidget(lbl_list)

        op_tbl = QTableWidget(0, 4)
        op_tbl.setHorizontalHeaderLabels(["ФИО оператора", "Бэйдж для сканера", "Сброс PIN", "Удалить"])
        op_tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        op_tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.Fixed)
        op_tbl.setColumnWidth(1, 140)
        op_tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.Fixed)
        op_tbl.setColumnWidth(2, 165)
        op_tbl.horizontalHeader().setSectionResizeMode(3, QHeaderView.Fixed)
        op_tbl.setColumnWidth(3, 84)
        op_tbl.verticalHeader().setVisible(False)
        op_tbl.verticalHeader().setDefaultSectionSize(44)
        op_tbl.setMaximumHeight(190)
        lay.addWidget(op_tbl)

        add_row = QHBoxLayout()
        ed_new_fio = QLineEdit()
        ed_new_fio.setPlaceholderText("ФИО нового оператора (например, Иванов И.И.)")
        ed_new_pin = QLineEdit()
        ed_new_pin.setEchoMode(QLineEdit.Password)
        ed_new_pin.setPlaceholderText("PIN (4+ цифр)")
        ed_new_pin.setMaximumWidth(130)
        b_add_op = QPushButton("➕ Добавить оператора")
        add_row.addWidget(ed_new_fio, stretch=1)
        add_row.addWidget(ed_new_pin)
        add_row.addWidget(b_add_op)
        lay.addLayout(add_row)

        def _render_ops_table():
            _reload_op_combo()
            ops = list_operators(active_only=True)
            op_tbl.setRowCount(0)
            for op in ops:
                r = op_tbl.rowCount()
                op_tbl.insertRow(r)
                op_tbl.setItem(r, 0, QTableWidgetItem(str(op["full_name"])))
                op_tbl.setItem(r, 1, QTableWidgetItem(str(op["badge_code"])))
                op_tbl.setRowHeight(r, 44)
                w_rst = QWidget()
                l_rst = QHBoxLayout(w_rst)
                l_rst.setContentsMargins(6, 0, 6, 0)
                l_rst.setAlignment(Qt.AlignCenter)
                b_rst = QPushButton("🔄 Сбросить PIN")
                b_rst.setFixedHeight(28)
                b_rst.setStyleSheet("padding:2px 10px; min-height:0px; max-height:28px; font-size:12px;")
                b_rst.clicked.connect(lambda checked=False, oid=op["id"], nm=op["full_name"]: _do_reset_pin(oid, nm))
                l_rst.addWidget(b_rst)
                op_tbl.setCellWidget(r, 2, w_rst)

                w_del = QWidget()
                l_del = QHBoxLayout(w_del)
                l_del.setContentsMargins(6, 0, 6, 0)
                l_del.setAlignment(Qt.AlignCenter)
                b_del = QPushButton("🗑")
                b_del.setFixedHeight(28)
                b_del.setStyleSheet("padding:2px 10px; min-height:0px; max-height:28px; font-size:12px;")
                b_del.clicked.connect(lambda checked=False, oid=op["id"]: _do_del_op(oid))
                l_del.addWidget(b_del)
                op_tbl.setCellWidget(r, 3, w_del)

        def _do_reset_pin(oid, nm):
            from PySide6.QtWidgets import QInputDialog
            npin, ok = QInputDialog.getText(dlg, "Сброс PIN", f"Введите новый PIN для {nm} (мин. 4 символа):", QLineEdit.Password)
            if ok:
                r = reset_operator_pin(oid, npin)
                if r.get("ok"):
                    self.toast.show_message(f"PIN для {nm} обновлён", "ok")
                else:
                    QMessageBox.warning(dlg, "Ошибка", r.get("info", "Ошибка сброса PIN"))

        def _do_del_op(oid):
            result = delete_operator(oid)
            if not result.get("ok"):
                QMessageBox.warning(dlg, "Ошибка", result.get("info", "Не удалось удалить оператора."))
                return
            _render_ops_table()
            self._refresh_post_access()

        def _do_add_op():
            r = add_operator(ed_new_fio.text(), ed_new_pin.text())
            if not r.get("ok"):
                QMessageBox.warning(dlg, "Ошибка", r.get("info", "Не удалось добавить"))
                return
            ed_new_fio.clear()
            ed_new_pin.clear()
            _render_ops_table()
            self.toast.show_message(f"Добавлен оператор: {r['full_name']} ({r['badge_code']})", "ok")

        def _save_assignment(sc_k, operator=None):
            try:
                # Другой сканер мог зарегистрировать бэйдж, пока окно было открыто.
                config = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
                assignments = dict(config.get("bindings_operators") or {})
                for saved_key in tuple(assignments):
                    if saved_key.strip().upper() == sc_k:
                        del assignments[saved_key]
                if operator:
                    assignments[sc_k] = {"operator_id": operator["id"], "operator_name": operator["full_name"]}
                config["bindings_operators"] = assignments
                cfg_p.parent.mkdir(parents=True, exist_ok=True)
                cfg_p.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
            except (OSError, ValueError, AttributeError, TypeError):
                QMessageBox.warning(dlg, "Посты", "Не удалось сохранить назначение оператора поста.")
                return False

            pair = self.engine.get_scanner_pair(sc_k) if self.engine else None
            if pair:
                pair.operator_id = int(operator["id"]) if operator else 0
                pair.operator_name = operator["full_name"] if operator else ""
                pair.last_status = f"👤 Вошёл оператор: {pair.operator_name}" if operator else "Ожидание оператора"
                self._post_operator_ids[pair.pair_id] = pair.operator_id
            self._refresh_post_access()
            return True

        def _do_login():
            oid = cmb_op.currentData()
            sc_k = str(cmb_post.currentData() or "")
            if not sc_k:
                return
            if not oid:
                QMessageBox.warning(dlg, "Внимание", "Сначала добавьте оператора ниже.")
                return
            vr = verify_operator_pin(oid, ed_pin.text())
            if not vr.get("ok"):
                QMessageBox.warning(dlg, "Ошибка входа", vr.get("info", "Неверный PIN"))
                return
            if _save_assignment(sc_k, vr):
                ed_pin.clear()
                self.toast.show_message(f"{vr['full_name']} закреплён за постом {sc_k}", "ok")

        def _do_logout():
            sc_k = str(cmb_post.currentData() or "")
            if sc_k and _save_assignment(sc_k):
                self.toast.show_message(f"Пост {sc_k} освобождён", "ok")

        b_add_op.clicked.connect(_do_add_op)
        b_login.clicked.connect(_do_login)
        b_logout.clicked.connect(_do_logout)
        _render_ops_table()

        b_close_row = QHBoxLayout()
        b_close_row.addStretch(1)
        b_close = QPushButton("Закрыть")
        b_close.clicked.connect(dlg.accept)
        b_close_row.addWidget(b_close)
        lay.addLayout(b_close_row)

        dlg.exec()
        self._refresh_posts_panel()
        self._restore_scan_focus(after=self.btn_posts_login)
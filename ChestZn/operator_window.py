"""
Dotmark — Окно оператора маркировки (operator_window.py)
Разработано по принципам дизайн-системы Контур.Маркировки:
1. Синхронизация прямо на экране оператора (кнопка «Выбрать заказ / партию кодов» с поиском и компактной карточкой прогресса).
2. Никаких блокирующих всплывающих окон QMessageBox при ошибках сканирования (крупный цветной статус со звуком, сбрасывающийся при следующем скане).
3. Статус «Ожидание сканирования / ручного ввода» с цветовой индикацией готовности.
4. Повтор печати: кнопка с выпадающим списком (1 последняя / 3 последних / 5 последних).
5. Удалён лимит смены и кнопка «Полный журнал» (вместо неё — компактная лента последних 5 напечатанных марок).
6. Живой мониторинг оборудования: блокировка сканирования при отключённом принтере и мгновенная авто-разблокировка при подключении.
7. Полная адаптивность под Светлую и Тёмную темы (базовый шрифт 15px, контрастные карточки без тёмных пятен в светлой теме).
"""

import os
import re
import json
import time
from threading import Thread
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, List

from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QFrame, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QMenu, QProgressBar,
    QDialog, QMessageBox, QApplication, QSizePolicy,
    QGridLayout, QComboBox
)
from PySide6.QtCore import Qt, QTimer, Slot, QSize, Signal
from PySide6.QtGui import QFont, QColor, QBrush, QAction, QCursor

from store import Store
from toast import Toast
from logger import get_logger
from barcode import render_datamatrix, parse_datamatrix_gs1, encode_gs1_datamatrix_svg
import sync as sync_mod
import print_jobs
import aggregation
from printer import (
    load_config,
    detect_language, default_printer
)

log = get_logger("operator")


def get_current_theme() -> str:
    """Возвращает текущую тему ('dark' или 'light') из config.json."""
    try:
        cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            return data.get("app_theme", "dark")
    except Exception:
        pass
    return "dark"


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

        self._init_ui()

        # Инициализируем многопоточное ядро рабочих мест
        try:
            from workstation_engine import WorkstationEngine
            self.engine = WorkstationEngine(store_instance=self.store, parent=self)
            self.engine.print_job_finished.connect(self._on_print_job_finished)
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
        is_lt = self._is_light
        bg_card = "#e8ecf1" if is_lt else "#0f172a"
        border_card = "#c2cbd6" if is_lt else "#1e293b"
        text_main = "#1e293b" if is_lt else "#f8fafc"
        text_sub = "#475569" if is_lt else "#94a3b8"
        bg_subtle = "#dde3eb" if is_lt else "#1e293b"

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(12)

        # ---------------- 1. ШАПКА (HEADER) ----------------
        self.header_card = QFrame()
        self.header_card.setObjectName("headerCard")
        self.header_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        header_card = self.header_card
        header_card.setStyleSheet(
            f"QFrame#headerCard {{ background:{bg_subtle}; border-radius:10px; "
            f"border:1px solid {border_card}; padding:4px; }}"
        )
        h_lay = QHBoxLayout(header_card)
        h_lay.setContentsMargins(14, 8, 14, 8)
        h_lay.setSpacing(12)

        # Имя точки
        cur_pt = self.store.current_point or "T-01"
        pt_obj = self.store.get_point(cur_pt) or {}
        self.lbl_point = QLabel(f"📍 Пост: {cur_pt} · {pt_obj.get('name', 'Линия упаковки')}")
        self.lbl_point.setStyleSheet(f"font-size:15px; font-weight:700; color:{text_main};")
        h_lay.addWidget(self.lbl_point)

        # Индикатор сканера
        self.lbl_op = QLabel("📡 Сканер: Готов")
        self.lbl_op.setFixedHeight(32)
        self.lbl_op.setStyleSheet(
            "background:#3b6ea5; color:#ffffff; font-size:13px; font-weight:600; "
            "padding:4px 10px; border-radius:6px;"
        )
        h_lay.addWidget(self.lbl_op)

        # Живой индикатор / кнопка выбора принтера
        self._manual_printer_name = str(self.store.get_setting("operator_manual_printer") or "").strip()
        self.lbl_printer = QPushButton("🖨 Принтер: Опрос... ▾")
        self.lbl_printer.setFixedHeight(32)
        self.lbl_printer.setCursor(QCursor(Qt.PointingHandCursor))
        self.lbl_printer.setToolTip("Нажмите, чтобы выбрать принтер вручную или включить авто-маршрутизацию по сканеру")
        self.lbl_printer.setStyleSheet(
            f"QPushButton {{ background:{bg_card}; color:{text_sub}; font-size:13px; font-weight:600; "
            f"padding:4px 10px; border-radius:6px; border:1px solid {border_card}; }}"
        )
        self.lbl_printer.clicked.connect(self._open_printer_select_menu)
        h_lay.addWidget(self.lbl_printer)

        h_lay.addStretch(1)

        # Кнопка привязки Сканер ↔ Принтер
        self.btn_bind_hw = QPushButton("🔗 Привязка Сканер ↔ Принтер")
        self.btn_bind_hw.setFixedHeight(32)
        self.btn_bind_hw.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_bind_hw.setStyleSheet(
            f"QPushButton {{ background:{bg_card}; color:{text_main}; border:1px solid {border_card}; "
            f"border-radius:6px; padding:4px 12px; font-size:13px; font-weight:600; }} "
            f"QPushButton:hover {{ border-color:#3b82f6; color:#3b82f6; }}"
        )
        self.btn_bind_hw.clicked.connect(self._open_quick_bind_dialog)
        h_lay.addWidget(self.btn_bind_hw)

        self.btn_posts_login = QPushButton("👥 Посты / PIN")
        self.btn_posts_login.setFixedHeight(32)
        self.btn_posts_login.setCursor(QCursor(Qt.PointingHandCursor))
        self.btn_posts_login.setToolTip("Закрепить операторов (ФИО + PIN) за сканерами и принтерами на этом ПК")
        self.btn_posts_login.setStyleSheet(
            f"QPushButton {{ background:{bg_card}; color:{text_main}; border:1px solid {border_card}; "
            f"border-radius:6px; padding:4px 12px; font-size:13px; font-weight:600; }} "
            f"QPushButton:hover {{ border-color:#3b82f6; color:#3b82f6; }}"
        )
        self.btn_posts_login.clicked.connect(self._open_posts_operators_dialog)
        h_lay.addWidget(self.btn_posts_login)

        # Оператор смены
        self.lbl_operator_name = QLabel("👤 Оператор")
        self.lbl_operator_name.setStyleSheet(f"color:{text_sub}; font-size:14px; font-weight:500;")
        h_lay.addWidget(self.lbl_operator_name)

        root.addWidget(header_card)

        # ---------------- 2. ПАНЕЛЬ ВЫБОРА И ПРОГРЕССА ПАРТИИ (СИНХРОНИЗАЦИЯ) ----------------
        self.batch_card = QFrame()
        self.batch_card.setObjectName("batchCard")
        batch_card = self.batch_card
        batch_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        batch_card.setStyleSheet(
            f"QFrame#batchCard {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}"
        )
        b_lay = QHBoxLayout(batch_card)
        b_lay.setContentsMargins(16, 12, 16, 12)
        b_lay.setSpacing(14)
        b_lay.setAlignment(Qt.AlignVCenter)

        # Левый блок: статус-бейдж + название заказа + детали
        batch_info_w = QWidget()
        batch_info_w.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        batch_info_w.setStyleSheet("background:transparent;")
        batch_info_col = QVBoxLayout(batch_info_w)
        batch_info_col.setContentsMargins(0, 0, 0, 0)
        batch_info_col.setSpacing(5)

        title_row = QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(8)

        self.lbl_batch_badge = QLabel("НЕТ ЗАКАЗА")
        self.lbl_batch_badge.setFixedHeight(22)
        self.lbl_batch_badge.setAlignment(Qt.AlignCenter)
        self.lbl_batch_badge.setStyleSheet(
            f"background:{bg_subtle}; color:{text_sub}; border:1px solid {border_card}; "
            "border-radius:6px; font-size:10px; font-weight:700; padding:0 8px; letter-spacing:0.6px;"
        )
        title_row.addWidget(self.lbl_batch_badge, alignment=Qt.AlignVCenter)

        self.lbl_batch_title = QLabel("Заказ / партия не выбрана")
        self.lbl_batch_title.setStyleSheet(f"color:{text_main}; font-size:15px; font-weight:700; background:transparent;")
        title_row.addWidget(self.lbl_batch_title, stretch=1, alignment=Qt.AlignVCenter)
        batch_info_col.addLayout(title_row)

        self.lbl_batch_sub = QLabel("Нажмите «Выбрать заказ», чтобы загрузить марки с сервера")
        self.lbl_batch_sub.setStyleSheet(f"color:{text_sub}; font-size:12px; background:transparent;")
        batch_info_col.addWidget(self.lbl_batch_sub)
        batch_info_w.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Fixed)
        b_lay.addWidget(batch_info_w, alignment=Qt.AlignVCenter)
        b_lay.addStretch(1)

        # Средний блок: широкая капсула прогресса (видна только когда заказ выбран)
        self.batch_progress_widget = QFrame()
        self.batch_progress_widget.setObjectName("batchProgressBox")
        self.batch_progress_widget.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.batch_progress_widget.setMinimumWidth(360)
        prog_bg = "#e1e7ef" if is_lt else "#131820"
        self.batch_progress_widget.setStyleSheet(
            f"QFrame#batchProgressBox {{ background:{prog_bg}; border:1px solid {border_card}; border-radius:10px; }}"
        )
        self.batch_progress_col = QVBoxLayout(self.batch_progress_widget)
        self.batch_progress_col.setContentsMargins(16, 9, 16, 10)
        self.batch_progress_col.setSpacing(7)

        prog_top = QHBoxLayout()
        prog_top.setContentsMargins(0, 0, 0, 0)
        prog_top.setSpacing(8)
        self.lbl_batch_prog_cap = QLabel("Прогресс партии")
        self.lbl_batch_prog_cap.setStyleSheet(f"color:{text_sub}; font-size:11px; font-weight:600; border:none; background:transparent;")
        prog_top.addWidget(self.lbl_batch_prog_cap)
        prog_top.addStretch(1)

        self.lbl_batch_counter = QLabel("0 / 0 шт. (0%)")
        self.lbl_batch_counter.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.lbl_batch_counter.setStyleSheet(
            "color:#3b6ea5; font-size:12px; font-weight:700; font-family:Consolas,monospace; border:none; background:transparent;"
        )
        prog_top.addWidget(self.lbl_batch_counter)
        self.batch_progress_col.addLayout(prog_top)

        self.batch_progress_bar = QProgressBar()
        self.batch_progress_bar.setRange(0, 100)
        self.batch_progress_bar.setValue(0)
        self.batch_progress_bar.setTextVisible(False)
        self.batch_progress_bar.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.batch_progress_bar.setMinimumWidth(320)
        self.batch_progress_bar.setFixedHeight(10)
        track_col = "#dce3ec" if is_lt else "#1e293b"
        self.batch_progress_bar.setStyleSheet(
            f"QProgressBar {{ background:{track_col}; border-radius:5px; border:none; }} "
            f"QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3b6ea5, stop:1 #5a94d6); border-radius:5px; }}"
        )
        self.batch_progress_col.addWidget(self.batch_progress_bar)
        self.batch_progress_widget.setVisible(False)
        b_lay.addWidget(self.batch_progress_widget, stretch=3, alignment=Qt.AlignVCenter)
        b_lay.addStretch(1)

        # Правый блок: сгруппированные кнопки управления заказом
        btn_group = QHBoxLayout()
        btn_group.setContentsMargins(0, 0, 0, 0)
        btn_group.setSpacing(8)

        self.btn_select_batch = QPushButton("📦 Выбрать заказ")
        self.btn_select_batch.setProperty("primary", True)
        self.btn_select_batch.setFixedHeight(36)
        self.btn_select_batch.setCursor(Qt.PointingHandCursor)
        self.btn_select_batch.setStyleSheet(
            "QPushButton { background:#3b6ea5; color:#ffffff; font-weight:700; font-size:13px; "
            "padding:0 16px; border-radius:8px; border:none; } "
            "QPushButton:hover { background:#2e5988; }"
        )
        self.btn_select_batch.clicked.connect(self._open_batch_picker)
        btn_group.addWidget(self.btn_select_batch)

        self.btn_clear_batch = QPushButton("✕ Снять")
        self.btn_clear_batch.setFixedHeight(36)
        self.btn_clear_batch.setToolTip("Снять выбранную партию и очистить активный заказ")
        self.btn_clear_batch.setCursor(Qt.PointingHandCursor)
        self.btn_clear_batch.setStyleSheet(
            f"QPushButton {{ background:{bg_subtle}; color:{text_sub}; border:1px solid {border_card}; "
            f"border-radius:8px; font-weight:600; font-size:12px; padding:0 12px; }} "
            f"QPushButton:hover {{ background:#ef4444; color:#ffffff; border-color:#ef4444; }}"
        )
        self.btn_clear_batch.clicked.connect(lambda: self._clear_active_batch())
        self.btn_clear_batch.setVisible(False)
        btn_group.addWidget(self.btn_clear_batch)

        b_lay.addLayout(btn_group)

        root.addWidget(batch_card)
        pallet_row = QHBoxLayout()
        self.pallet_status = QLabel()
        self.pallet_status.setWordWrap(True)
        pallet_row.addWidget(self.pallet_status, stretch=1)
        self.btn_pallet_settings = QPushButton("Настроить палеты")
        self.btn_pallet_settings.clicked.connect(self._configure_pallets)
        self.btn_finish_pallet = QPushButton("Закончить паллет")
        self.btn_finish_pallet.clicked.connect(lambda: self._finish_pallet())
        self.btn_close_order = QPushButton("Закрыть партию")
        self.btn_close_order.clicked.connect(lambda: self._finish_pallet(close_batch=True))
        history = QPushButton("История палет")
        history.clicked.connect(self._open_pallet_history)
        for button in (self.btn_pallet_settings, self.btn_finish_pallet, self.btn_close_order, history):
            pallet_row.addWidget(button)
        root.addLayout(pallet_row)

        # ---------------- 3. СТАТУС-БАННЕР И ВВОД ШТРИХКОДА ----------------
        self.status_card = QFrame()
        self.status_card.setObjectName("statusCard")
        self.status_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.status_card.setStyleSheet(
            f"QFrame#statusCard {{ background:{bg_card}; border-radius:12px; border:2px solid #3b6ea5; }}"
        )
        st_lay = QVBoxLayout(self.status_card)
        st_lay.setContentsMargins(20, 16, 20, 16)
        st_lay.setSpacing(10)

        # Крупная статусная плашка (Ожидание сканирования / Ошибка без модальных окон)
        self.lbl_status = QLabel("🟢 Ожидание сканирования / ручного ввода")
        self.lbl_status.setAlignment(Qt.AlignCenter)
        self.lbl_status.setStyleSheet("color:#3b6ea5; font-size:18px; font-weight:800; letter-spacing:0.5px;")
        st_lay.addWidget(self.lbl_status)

        self.lbl_status_sub = QLabel("Поднесите штрихкод товара к сканеру или введите цифры вручную")
        self.lbl_status_sub.setAlignment(Qt.AlignCenter)
        self.lbl_status_sub.setStyleSheet(f"color:{text_sub}; font-size:13px;")
        st_lay.addWidget(self.lbl_status_sub)

        # Поле ввода штрихкода
        input_row = QHBoxLayout()
        input_row.setSpacing(10)

        self.scan_input = QLineEdit()
        self.scan_input.setObjectName("scanInput")
        self.scan_input.setPlaceholderText("Ожидание сканирования / ручного ввода...")
        self.scan_input.setMinimumHeight(46)
        self.scan_input.setStyleSheet(
            f"QLineEdit#scanInput {{ background:{bg_subtle}; color:{text_main}; font-size:16px; font-weight:600; "
            f"padding:8px 14px; border:1px solid {border_card}; border-radius:8px; font-family:Consolas,monospace; }} "
            f"QLineEdit#scanInput:focus {{ border:2px solid #3b6ea5; background:{bg_card}; }} "
            f"QLineEdit#scanInput:disabled {{ background:#e2e8f0; color:#94a3b8; border:1px solid #cbd5e1; }}"
        )
        self.scan_input.returnPressed.connect(self._on_manual_enter)
        input_row.addWidget(self.scan_input, stretch=1)

        self.btn_scan = QPushButton("🖨 Напечатать")
        self.btn_scan.setProperty("primary", True)
        self.btn_scan.setMinimumHeight(46)
        self.btn_scan.setMinimumWidth(160)
        self.btn_scan.setStyleSheet(
            "QPushButton { background:#2e856e; color:#ffffff; font-size:15px; font-weight:700; border-radius:8px; } "
            "QPushButton:hover { background:#246e53; }"
        )
        self.btn_scan.clicked.connect(lambda: self.do_scan(mode="manual"))
        input_row.addWidget(self.btn_scan)

        # КНОПКА ПОВТОРА ПЕЧАТИ С ВЫПАДАЮЩИМ СПИСКОМ (1 / 3 / 5)
        self.btn_reprint = QPushButton("🔄 Повтор печати ▾")
        self.btn_reprint.setMinimumHeight(46)
        self.btn_reprint.setFixedWidth(170)
        self.btn_reprint.setStyleSheet(
            f"QPushButton {{ background:{bg_subtle}; color:{text_main}; font-size:14px; font-weight:600; "
            f"padding:6px 14px; border-radius:8px; border:1px solid {border_card}; }} "
            f"QPushButton:hover {{ background:#cbd5e1; }}"
        )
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
        last_card.setStyleSheet(f"QFrame#lastCard {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}")
        lc_lay = QVBoxLayout(last_card)
        lc_lay.setContentsMargins(14, 12, 14, 12)
        lc_lay.setSpacing(6)

        self.lc_title = QLabel("ПОСЛЕДНЯЯ НАПЕЧАТАННАЯ ЭТИКЕТКА")
        lc_title = self.lc_title
        lc_title.setStyleSheet(f"color:{text_sub}; font-size:12px; font-weight:700; letter-spacing:1px;")
        lc_lay.addWidget(lc_title)

        self.lbl_last_product = QLabel("— пока нет напечатанных кодов —")
        self.lbl_last_product.setStyleSheet(f"font-size:15px; font-weight:700; color:{text_main};")
        lc_lay.addWidget(self.lbl_last_product)

        self.lbl_last_details = QLabel("ШК: —  |  GTIN ЧЗ: —  |  SN: —")
        self.lbl_last_details.setStyleSheet(f"font-family:Consolas,monospace; color:{text_sub}; font-size:13px;")
        lc_lay.addWidget(self.lbl_last_details)

        self.lbl_last_dm = QLabel("DataMatrix: —")
        self.lbl_last_dm.setStyleSheet("font-family:Consolas,monospace; color:#2e856e; font-size:12px;")
        self.lbl_last_dm.setWordWrap(True)
        lc_lay.addWidget(self.lbl_last_dm)

        mid_row.addWidget(last_card, stretch=2)

        # Показатели смены (БЕЗ лимита!)
        self.kpi_card = QFrame()
        self.kpi_card.setObjectName("kpiCard")
        self.kpi_card.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        kpi_card = self.kpi_card
        self.kpi_lbls = []
        kpi_card.setStyleSheet(f"QFrame#kpiCard {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}")
        kc_lay = QHBoxLayout(kpi_card)
        kc_lay.setContentsMargins(18, 12, 18, 12)
        kc_lay.setSpacing(16)

        def _make_kpi(label_text, color):
            box = QVBoxLayout()
            box.setSpacing(2)
            box.setAlignment(Qt.AlignVCenter)
            lbl = QLabel(label_text)
            self.kpi_lbls.append(lbl)
            lbl.setStyleSheet(f"color:{text_sub}; font-size:12px; font-weight:600; background:transparent;")
            val = QLabel("0")
            val.setStyleSheet(f"color:{color}; font-size:24px; font-weight:800; font-family:Consolas,monospace; background:transparent;")
            box.addStretch(1)
            box.addWidget(lbl)
            box.addWidget(val)
            box.addStretch(1)
            kc_lay.addLayout(box)
            return val

        self.kpi_prints = _make_kpi("Напечатано", "#2e856e")
        self.kpi_scans = _make_kpi("Сканов", "#3b6ea5")
        self.kpi_errors = _make_kpi("Ошибок", "#c04d53")

        mid_row.addWidget(kpi_card, stretch=1)
        root.addLayout(mid_row)

        # ---------------- 4.5. ТАБЛО АКТИВНЫХ ПОСТОВ (МУЛЬТИПОСТОВЫЙ РЕЖИМ) ----------------
        self.posts_panel = QFrame()
        self.posts_panel.setObjectName("postsPanel")
        self.posts_panel.setStyleSheet(
            f"QFrame#postsPanel {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}"
        )
        pp_lay = QVBoxLayout(self.posts_panel)
        pp_lay.setContentsMargins(14, 10, 14, 10)
        pp_lay.setSpacing(6)

        pp_hdr = QHBoxLayout()
        pp_title = QLabel("👥 АКТИВНЫЕ ПОСТЫ НА ЭТОМ ПК (1 СКАНЕР = 1 ПРИНТЕР = 1 ОПЕРАТОР)")
        pp_title.setStyleSheet(f"color:{text_sub}; font-size:11px; font-weight:700; letter-spacing:0.8px; border:none; background:transparent;")
        pp_hdr.addWidget(pp_title)
        pp_hdr.addStretch(1)
        pp_lay.addLayout(pp_hdr)

        self.posts_table = QTableWidget(0, 5)
        self.posts_table.setHorizontalHeaderLabels(["Пост / Сканер", "Оператор (ФИО)", "Принтер", "Напечатано", "Статус"])
        p_hdr = self.posts_table.horizontalHeader()
        p_hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        p_hdr.setSectionResizeMode(4, QHeaderView.Stretch)
        self.posts_table.verticalHeader().setVisible(False)
        self.posts_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.posts_table.setMaximumHeight(135)
        self.posts_table.setStyleSheet("border:none;")
        pp_lay.addWidget(self.posts_table)
        self.posts_panel.setVisible(False)
        root.addWidget(self.posts_panel)

        # ---------------- 5. ЛЕНТА ПОСЛЕДНИХ 5 НАПЕЧАТАННЫХ МАРОК ----------------
        hist_head = QHBoxLayout()
        self.hist_title = QLabel("ИСТОРИЯ ПОСЛЕДНИХ НАПЕЧАТАННЫХ МАРОК СМЕНЫ")
        hist_title = self.hist_title
        hist_title.setStyleSheet(f"color:{text_sub}; font-size:12px; font-weight:700; letter-spacing:1px;")
        hist_head.addWidget(hist_title)
        hist_head.addStretch(1)
        root.addLayout(hist_head)

        self.history_table = QTableWidget(0, 5)
        self.history_table.setHorizontalHeaderLabels([
            "Время", "Штрихкод (ШК)", "GTIN ЧЗ", "Серийный номер (SN)", "Статус"
        ])
        h_hdr = self.history_table.horizontalHeader()
        h_hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        h_hdr.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        h_hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        h_hdr.setSectionResizeMode(3, QHeaderView.Stretch)
        h_hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.history_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.history_table.setShowGrid(False)
        self.history_table.setAlternatingRowColors(True)
        self.history_table.verticalHeader().setDefaultSectionSize(34)
        self.history_table.setMinimumHeight(170)
        self.history_table.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.history_table.setStyleSheet(
            f"QTableWidget {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; color:{text_main}; font-size:13px; }} "
            f"QHeaderView::section {{ background:{bg_subtle}; color:{text_sub}; font-weight:700; border:none; border-bottom:1px solid {border_card}; padding:7px 10px; }}"
        )
        root.addWidget(self.history_table, stretch=1)
        self.apply_theme()

    # ==========================================================================
    # ДИНАМИЧЕСКИЙ СТАТУС ПРИНТЕРА И АВТО-БЛОКИРОВКА
    # ==========================================================================
    def _refresh_header_route(self):
        """Проверяет реальный статус принтера и сканера: если принтер отключён — блокирует сканирование."""
        try:
            is_lt = self._is_light
            ok_bg = "#dfece6" if is_lt else "#11241d"
            ok_fg = "#246e53" if is_lt else "#6ee7b7"
            ok_bd = "#b3d9c9" if is_lt else "#2b5c49"

            err_bg = "#eedee0" if is_lt else "#24171a"
            err_fg = "#9f3a44" if is_lt else "#e5989b"
            err_bd = "#d6b0b5" if is_lt else "#6b343b"

            # 1. Проверка статуса сканера
            live_scanners = []
            try:
                from device_discovery import detect_local_scanners
                live_scanners = detect_local_scanners(connected_only=True, force_refresh=False) or []
            except Exception:
                live_scanners = []

            if hasattr(self, "lbl_op"):
                self.lbl_op.setVisible(True)
                sc_sig = (bool(live_scanners), live_scanners[0].get("name") if live_scanners else "", is_lt)
                if getattr(self, "_last_sc_sig", None) != sc_sig:
                    self._last_sc_sig = sc_sig
                    if live_scanners:
                        sc_name = live_scanners[0].get("name") or "Сканер: Готов"
                        self.lbl_op.setText(f"📡 {sc_name}")
                        self.lbl_op.setStyleSheet(
                            f"background:{ok_bg}; color:{ok_fg}; font-size:13px; font-weight:700; "
                            f"padding:0 12px; border-radius:8px; border:1px solid {ok_bd};"
                        )
                    else:
                        self.lbl_op.setText("Сканер отключён")
                        self.lbl_op.setStyleSheet(
                            f"background:{err_bg}; color:{err_fg}; font-size:13px; font-weight:700; "
                            f"padding:0 12px; border:1px solid {err_bd}; border-radius:8px;"
                        )

            # Статус относится к этому полю ввода, а не к соседним постам.
            manual_pr = self._manual_printer_name
            current_route = self._printer_for_input()
            is_conn = bool(current_route.get("online"))
            pr_name = current_route.get("printer_name", "")

            if is_conn:
                mode_tag = " · ручной ввод" if manual_pr else ""
                self.lbl_printer.setText(f"🖨 {pr_name}{mode_tag} ▾")
                self.lbl_printer.setStyleSheet(
                    f"QPushButton {{ background:{ok_bg}; color:{ok_fg}; font-size:13px; font-weight:700; "
                    f"padding:0 12px; border-radius:8px; border:1px solid {ok_bd}; }}"
                )
                if not self.scan_input.isEnabled():
                    self.scan_input.setEnabled(True)
                    self.scan_input.setPlaceholderText("Ожидание сканирования / ручного ввода...")
                    self._show_status("ready", "🟢 Ожидание сканирования / ручного ввода", sub="Поднесите штрихкод товара к сканеру или введите цифры вручную")
            else:
                self.lbl_printer.setText(f"{pr_name} · отключён ▾" if pr_name else "Принтер отключён ▾")
                self.lbl_printer.setStyleSheet(
                    f"QPushButton {{ background:{err_bg}; color:{err_fg}; font-size:13px; font-weight:700; "
                    f"padding:0 12px; border-radius:8px; border:1px solid {err_bd}; }}"
                )
                has_target = bool(print_jobs.printer_target(current_route))
                self.scan_input.setEnabled(has_target)
                self.scan_input.setPlaceholderText(
                    "Задания сохранятся в очереди" if has_target else "Выберите принтер для начала работы"
                )
        except Exception as e:
            log.debug("_refresh_header_route: %s", e)
    def _poll_assigned_order(self):
        if self._assignment_inflight or not sync_mod.uses_assigned_orders(self.store):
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

    def _open_printer_select_menu(self):
        """Позволяет оператору быстро выбрать принтер вручную или включить авто-режим по сканеру."""
        menu = QMenu(self)
        act_auto = menu.addAction("Авто для поля ввода")
        act_auto.setCheckable(True)
        act_auto.setChecked(not bool(getattr(self, "_manual_printer_name", "")))
        act_auto.triggered.connect(lambda: self._set_manual_printer(""))
        menu.addSeparator()

        try:
            from device_discovery import detect_local_printers
            printers = detect_local_printers(connected_only=False, force_refresh=False) or []
        except Exception:
            printers = []

        if not printers:
            act_empty = menu.addAction("Принтеры не найдены")
            act_empty.setEnabled(False)
        else:
            cur_m = str(getattr(self, "_manual_printer_name", "") or "").strip()
            for pr in printers:
                p_name = str(pr.get("name") or "").strip()
                if not p_name:
                    continue
                st = "🟢" if pr.get("online") else "⚪"
                act = menu.addAction(f"{st} {p_name}")
                act.setCheckable(True)
                act.setChecked(p_name == cur_m)
                act.triggered.connect(lambda checked=False, name=p_name: self._set_manual_printer(name))

        menu.exec(self.lbl_printer.mapToGlobal(self.lbl_printer.rect().bottomLeft()))
        self.scan_input.setFocus()

    def _set_manual_printer(self, printer_name: str):
        chosen_printer = str(printer_name or "").strip()
        try:
            self.store.set_setting("operator_manual_printer", chosen_printer)
        except Exception as exc:
            self.toast.show_message(f"Не удалось сохранить принтер: {exc}", "err")
            return
        self._manual_printer_name = chosen_printer
        self._refresh_header_route()
        if self._manual_printer_name:
            self.toast.show_message(f"Принтер для поля ввода: {self._manual_printer_name}", "ok")
        else:
            self.toast.show_message("Для поля ввода включён автоматический выбор", "ok")
        self.scan_input.setFocus()

    # ==========================================================================
    # СИНХРОНИЗАЦИЯ И ВЫБОР ПАРТИИ ПРЯМО В ОКНЕ ОПЕРАТОРА
    # ==========================================================================
    def _open_batch_picker(self):
        """Открывает диалог выбора партии кодов с сервера (через Мастер-ПК) с живым поиском."""
        dlg = QDialog(self)
        dlg.setWindowTitle("Выбор партии / заказа с сервера")
        dlg.resize(880, 520)

        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        hdr = QLabel("Выберите заказ с сервера для текущего рабочего места")
        hdr.setStyleSheet("font-size:16px; font-weight:700;")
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
        m_host, _ = sync_mod.get_master_address(self.store) if hasattr(sync_mod, "get_master_address") else ("", 8765)
        if m_host and sync_mod.get_pc_role(self.store) != "master" and hasattr(sync_mod, "fetch_packages_via_http"):
            try:
                all_pkgs = sync_mod.fetch_packages_via_http(self.store) or []
            except Exception:
                all_pkgs = []
            if not all_pkgs:
                all_pkgs = sync_mod.list_available_json_packages(self.store, include_outbox=True, auto_query_server=False)
        else:
            all_pkgs = sync_mod.list_available_json_packages(self.store, include_outbox=False, auto_query_server=False)
            if not all_pkgs:
                all_pkgs = sync_mod.list_available_json_packages(self.store, include_outbox=True, auto_query_server=False)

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
        btn_apply.setStyleSheet("background:#3b6ea5; color:#ffffff; font-weight:700; padding:6px 16px; border-radius:6px;")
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
            pt = self.store.current_point or "T-01"
            m_host, _ = sync_mod.get_master_address(self.store) if hasattr(sync_mod, "get_master_address") else ("", 8765)
            if m_host and sync_mod.get_pc_role(self.store) != "master" and chosen.get("filename") and hasattr(sync_mod, "claim_package_via_http"):
                res = sync_mod.claim_package_via_http(self.store, chosen.get("file_name") or chosen.get("filename"), point_id=pt)
            else:
                res = sync_mod.claim_and_import_json_package(self.store, Path(chosen["path"]), point_id=pt)
            if res.get("ok"):
                tpl_code = str(res.get("template_code") or chosen.get("template_code") or "").strip()
                tpl_name = str(res.get("template_name") or chosen.get("template_name") or "").strip()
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
            self.lbl_batch_title.setText("Заказ / партия не выбрана")
            self.lbl_batch_sub.setText("Ожидание партии от старшего смены" if managed else
                                       "Нажмите «Выбрать заказ», чтобы загрузить марки с сервера")
            self.lbl_batch_counter.setText("0 / 0 шт. (0%)")
            self.batch_progress_bar.setValue(0)
            if hasattr(self, "lbl_batch_badge"):
                self.lbl_batch_badge.setText("НЕТ ЗАКАЗА")
                bg_s = "#e6eaef" if self._is_light else "#0f172a"
                fg_s = "#5a6778" if self._is_light else "#8b97a6"
                bd_s = "#cfd6e0" if self._is_light else "#2a3542"
                self.lbl_batch_badge.setStyleSheet(
                    f"background:{bg_s}; color:{fg_s}; border:1px solid {bd_s}; "
                    "border-radius:6px; font-size:10px; font-weight:700; padding:0 8px; letter-spacing:0.6px;"
                )
            if hasattr(self, "btn_select_batch"):
                self.btn_select_batch.setText("📦 Выбрать заказ")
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

        try:
            with db.get_conn() as conn:
                package_id = self.store.get_setting("active_package_id")
                gtin = self._active_batch_info.get("gtin") or ""
                r = conn.execute(
                    "SELECT COUNT(*) AS total, SUM(CASE WHEN used=0 THEN 1 ELSE 0 END) AS free "
                    "FROM pool_codes WHERE ((? != '' AND package_id = ?) OR (? = '' AND import_batch = ?)) "
                    "AND (? != '' OR ? = '' OR LTRIM(TRIM(gtin), '0') = ?)",
                    (package_id or "", package_id, package_id or "", title,
                     package_id or "", gtin, gtin.lstrip("0")),
                ).fetchone()
                if r:
                    total_cnt = r["total"] or 0
                    free_cnt = r["free"] or 0
        except Exception:
            pass

        if total_cnt == 0 and not managed:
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

        used_cnt = total_cnt - free_cnt
        percent = int((used_cnt / total_cnt) * 100) if total_cnt > 0 else 0

        if hasattr(self, "lbl_batch_badge"):
            self.lbl_batch_badge.setText("● АКТИВНЫЙ ЗАКАЗ")
            if self._is_light:
                self.lbl_batch_badge.setStyleSheet(
                    "background:#dbeafe; color:#1e40af; border:1px solid #93c5fd; "
                    "border-radius:6px; font-size:10px; font-weight:700; padding:0 8px; letter-spacing:0.6px;"
                )
            else:
                self.lbl_batch_badge.setStyleSheet(
                    "background:#172554; color:#60a5fa; border:1px solid #1d4ed8; "
                    "border-radius:6px; font-size:10px; font-weight:700; padding:0 8px; letter-spacing:0.6px;"
                )

        pretty_title = title.replace("_", " ")
        self.lbl_batch_title.setText(pretty_title)
        shk_part = f"ШК: {shk}  ·  " if shk else ""
        self.lbl_batch_sub.setText(
            f"{shk_part}Осталось: {free_cnt} шт.  ·  Обработано: {used_cnt} шт."
        )
        self.lbl_batch_counter.setText(f"{used_cnt} / {total_cnt} шт. ({percent}%)")
        self.batch_progress_bar.setValue(percent)
        self._refresh_pallet_status(free_cnt)

        if hasattr(self, "btn_select_batch"):
            self.btn_select_batch.setText("📦 Сменить заказ")
        if hasattr(self, "btn_clear_batch"):
            self.btn_clear_batch.setVisible(not managed)
        if hasattr(self, "batch_progress_widget"):
            self.batch_progress_widget.setVisible(True)
    # ==========================================================================
    # СКАНИРОВАНИЕ И ОБРАБОТКА КОДОВ (БЕЗ МОДАЛЬНЫХ ОКОН ОШИБОК)
    # ==========================================================================
    def _pallet_batch_key(self):
        name = self.store.get_setting("active_batch_name") or ""
        if not name:
            return ""
        return aggregation.batch_key(
            self.store.current_point or "T-01", name, self.store.get_setting("active_package_id") or "",
            self.store.get_setting("active_batch_gtin") or "",
        )

    def _refresh_pallet_status(self, free_codes=None):
        key = self._pallet_batch_key() if self._active_batch_info else ""
        state = aggregation.batch_state(key) if key else None
        active = bool(key and not (state and state["closed_at"]))
        self.btn_pallet_settings.setVisible(active)
        self.btn_finish_pallet.setVisible(bool(active and state))
        self.btn_close_order.setVisible(bool(active and state))
        self.btn_finish_pallet.setEnabled(bool(state and state["quantity"] and not state["pending"]))
        self.btn_close_order.setEnabled(bool(state and not state["pending"]))
        suggestion = bool(state and free_codes == 0 and state["quantity"] and not state["pending"])
        self.btn_finish_pallet.setText(f"Закончить паллет ({state['quantity']} шт.)" if suggestion else "Закончить паллет")
        if not state:
            self.pallet_status.clear()
        elif state["closed_at"]:
            self.pallet_status.setText("Партия закрыта.")
        elif state["pending"]:
            self.pallet_status.setText(f"На палете {state['quantity']} из {state['capacity']}. "
                                       f"Товарных заданий в работе или с ошибкой: {state['pending']}.")
        elif free_codes == 0 and state["quantity"]:
            self.pallet_status.setText(f"Коды партии закончились. Закончите паллет на {state['quantity']} шт.")
        else:
            self.pallet_status.setText(f"На текущем палете {state['quantity']} из {state['capacity']} шт.")

    def _configure_pallets(self):
        from PySide6.QtWidgets import QDialogButtonBox, QFormLayout, QSpinBox
        from device_discovery import detect_local_printers

        key = self._pallet_batch_key()
        if not key:
            return
        state = aggregation.batch_state(key)
        dialog = QDialog(self)
        dialog.setWindowTitle("Настройки палет текущей партии")
        layout = QFormLayout(dialog)
        capacity = QSpinBox(dialog)
        capacity.setRange(1, 999999)
        capacity.setValue(state["capacity"] if state else int(self.store.get_setting("last_pallet_capacity") or 100))
        devices = QComboBox(dialog)
        devices.addItem("Выберите принтер", None)
        for printer in detect_local_printers(connected_only=False):
            if printer.get("name"):
                devices.addItem(printer["name"], printer)
        if state:
            previous = json.loads(state["printer_json"])
            for index in range(1, devices.count()):
                if devices.itemData(index).get("name") == previous.get("printer_name"):
                    devices.setCurrentIndex(index)
                    break
        layout.addRow("Товаров на палете", capacity)
        layout.addRow("Принтер общей этикетки", devices)
        layout.addRow(QLabel("Учёт начнётся со следующих принятых сканов."))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        layout.addRow(buttons)
        buttons.rejected.connect(dialog.reject)
        buttons.accepted.connect(dialog.accept)
        if dialog.exec() != QDialog.Accepted:
            return
        selected = devices.currentData()
        if not selected:
            QMessageBox.warning(self, "Настройки палет", "Выберите принтер.")
            return
        defaults = self._printer_for_input()
        config = {
            "printer_name": selected["name"],
            "printer_lang": selected.get("lang") or "auto",
        }
        for key_name in ("label_width_mm", "label_height_mm", "dpi"):
            if defaults.get(key_name):
                config[key_name] = defaults[key_name]
        try:
            aggregation.configure(key, self.store.get_setting("active_batch_name"), capacity.value(), config)
            self.store.set_setting("last_pallet_capacity", capacity.value())
        except ValueError as exc:
            QMessageBox.warning(self, "Настройки палет", str(exc))
        self._refresh_batch_progress()

    def _finish_pallet(self, *, close_batch=False):
        key = self._pallet_batch_key()
        state = aggregation.batch_state(key) if key else None
        if not state:
            return
        title = "Закрыть партию" if close_batch else "Закончить паллет"
        quantity = state["quantity"]
        if not quantity and not close_batch:
            return
        message = f"Поставить общую этикетку на {quantity} шт. в очередь?" if quantity else "Закрыть текущую партию?"
        if quantity and close_batch:
            message = f"Поставить общую этикетку на {quantity} шт. в очередь и закрыть партию?"
        if QMessageBox.question(self, title, message, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            aggregation.finish_pallet(key, self.store.current_point, close_batch=close_batch,
                                      expected=(state["pallet_code"], quantity))
        except ValueError as exc:
            QMessageBox.warning(self, title, str(exc))
            self._refresh_batch_progress()
            return
        if close_batch:
            self._clear_active_batch(release=False)
        if self.engine:
            self.engine.pump_print_queue()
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
                    item = QTableWidgetItem(str(value or ""))
                    item.setToolTip(str(value or ""))
                    table.setItem(row, column, item)

        def show_contents():
            row = groups.currentRow()
            code = groups.item(row, 0).text() if row >= 0 and groups.item(row, 0) else None
            records = aggregation.contents(code) if code else []
            render(items, [tuple(item[k] for k in ("sn", "cz_code", "scanner_id", "printer_id", "operator", "printed_at"))
                           for item in records])

        def refresh():
            records = aggregation.history(search.text().strip())
            render(groups, [(p["code"], p["name"], p["number"], p["quantity"],
                             statuses.get(p["status"], p["status"]), p["closed_at"]) for p in records])
            if records:
                groups.selectRow(0)
            show_contents()

        groups.itemSelectionChanged.connect(show_contents)
        search.returnPressed.connect(refresh)
        update = QPushButton("Найти / обновить")
        update.clicked.connect(refresh)
        layout.addWidget(update)
        refresh()
        dialog.exec()
        dialog.deleteLater()

    def _printer_for_input(self, scanner_key=None):
        import printer
        from workstation_engine import find_windows_printer, resolve_bound_printer_for_scan

        pair = self.engine.get_scanner_pair(scanner_key) if scanner_key and self.engine else None
        chosen = self._manual_printer_name if not scanner_key else ""
        name = chosen or (pair.printer_name if pair else resolve_bound_printer_for_scan(scanner_key or "USB-HID"))
        ip = pair.printer_ip if pair else ""
        config = load_config()
        point = self.store.current_point or "T-01"
        if name or ip:
            config.update((config.get("printers") or {}).get(point) or {})
            device = find_windows_printer(name) if name and not ip else None
            lang = (
                pair.printer_lang if pair and pair.printer_lang != "auto"
                else (device or {}).get("lang") or detect_language(name)
            )
            config.update(
                printer_name=name, name=name, printer_ip=ip, ip=ip, printer_lang=lang, lang=lang,
                connected=bool(ip or (device and device.get("online"))),
                online=bool(ip or (device and device.get("online"))),
            )
            if pair:
                config.update(printer_port=pair.printer_port, port=pair.printer_port)
        elif scanner_key and (
            scanner_key.upper() != "USB-HID" or (
                self.engine and any(
                    post.enabled and post.scanner_port.strip().upper() != "USB-HID"
                    for post in self.engine.pairs.values()
                )
            )
        ):
            config.update(printer_name="", name="", printer_ip="", ip="", connected=False, online=False)
        else:
            get_point_printer = getattr(printer, "_orig_get_printer_for_point", printer.get_printer_for_point)
            config = get_point_printer(config, point)
        config["_fixed_printer"] = True
        return config

    def _on_manual_enter(self):
        raw = getattr(self, "hid_scanners", None)
        if raw and raw.enrolled and raw.failed:
            self._show_status("error", "Ввод по Enter недоступен", sub="Для ручного ввода используйте кнопку обработки.")
            return
        self.do_scan(mode="manual")

    def _submit_hid_barcode(self, barcode, scanner_key):
        if self.engine:
            pair = self.engine.get_scanner_pair(scanner_key)
            if pair:
                self.engine.handle_incoming_scan(pair.pair_id, barcode)

    def do_scan(self, mode="auto", scanner_key=None):
        barcode = self.scan_input.text().strip()
        self.scan_input.clear()
        if not barcode:
            return
        if self.engine is None:
            self._show_status("error", "Очередь печати недоступна")
            return

        key = scanner_key or ("Ручной ввод" if mode == "manual" else "USB-HID")
        result = self.engine.submit_scan(barcode, key, self._printer_for_input(scanner_key))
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
        self._refresh_counter()
        self._refresh_posts_panel()
        if job["status"] != "printed":
            self._show_status("error", "Сбой печати", sub="Откройте «Задания печати» для повтора.")
            return
        if job["is_copy"]:
            message = "Этикетка палета отправлена на принтер" if job["id"].startswith("pallet:") else "Копия отправлена на принтер"
            self.toast.show_message(message, "ok")
            return

        config = json.loads(job["print_config"])
        barcode, gtin, sn, code = job["barcode"], job["gtin"], job["sn"], job["cz_code"]
        item = dict(
            job, time=datetime.now().strftime("%H:%M:%S"), barcode=barcode, gtin=gtin, sn=sn,
            code=code, template_code=config.get("template_code"), status="Напечатано",
        )
        self._last_printed_codes.insert(0, item)
        self._last_printed_codes = self._last_printed_codes[:10]
        self.lbl_last_product.setText(f"ШК {barcode} (Заказ: {job['batch_name'] or '—'})")
        self.lbl_last_details.setText(f"ШК: {barcode}  |  GTIN ЧЗ: {gtin}  |  SN: {sn}")
        self.lbl_last_dm.setText(f"DataMatrix: {code[:38]}{'...' if len(code) > 38 else ''}")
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
                pt = point_id or self.store.current_point or "T-01"
                if role != "master":
                    m_host, _ = sync_mod.get_master_address(self.store) if hasattr(sync_mod, "get_master_address") else ("", 8765)
                    if m_host and hasattr(sync_mod, "send_report_via_http"):
                        sync_mod.send_report_via_http(self.store, pt)
                else:
                    from mssql import MSSQLManager, load_mssql_config
                    cfg = load_mssql_config(self.store)
                    if not cfg.get("mock_mode") and cfg.get("server") not in ("", "MOCK"):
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
        is_lt = self._is_light
        if kind == "error":
            err_bg = "#eedee0" if is_lt else "#24171a"
            err_bd = "#d6b0b5" if is_lt else "#6b343b"
            err_fg = "#9f3a44" if is_lt else "#e5989b"
            err_sub = "#b05b63" if is_lt else "#c9888c"
            self.status_card.setStyleSheet(f"QFrame#statusCard {{ background:{err_bg}; border-radius:12px; border:1px solid {err_bd}; }}")
            self.lbl_status.setText(message)
            self.lbl_status.setStyleSheet(f"color:{err_fg}; font-size:17px; font-weight:700; background:transparent;")
            self.lbl_status_sub.setText(sub or "Отсканируйте следующий штрихкод для сброса ошибки")
            self.lbl_status_sub.setStyleSheet(f"color:{err_sub}; font-size:13px; background:transparent;")
        elif kind == "success":
            ok_bg = "#dfece6" if is_lt else "#11241d"
            ok_bd = "#b3d9c9" if is_lt else "#2b5c49"
            ok_fg = "#246e53" if is_lt else "#6ee7b7"
            ok_sub = "#3b8269" if is_lt else "#a7f3d0"
            self.status_card.setStyleSheet(f"QFrame#statusCard {{ background:{ok_bg}; border-radius:12px; border:1px solid {ok_bd}; }}")
            self.lbl_status.setText(message)
            self.lbl_status.setStyleSheet(f"color:{ok_fg}; font-size:17px; font-weight:700; background:transparent;")
            self.lbl_status_sub.setText(sub or "Готово к сканированию следующего товара")
            self.lbl_status_sub.setStyleSheet(f"color:{ok_sub}; font-size:13px; background:transparent;")
        else:
            border_c = "#3b6ea5"
            bg_c = "#e8ecf1" if is_lt else "#161b22"
            text_s = "#5a6778" if is_lt else "#8b97a6"
            self.status_card.setStyleSheet(f"QFrame#statusCard {{ background:{bg_c}; border-radius:12px; border:2px solid {border_c}; }}")
            self.lbl_status.setText(message)
            self.lbl_status.setStyleSheet("color:#3b6ea5; font-size:17px; font-weight:700; background:transparent;")
            self.lbl_status_sub.setText(sub or "Поднесите штрихкод товара к сканеру")
            self.lbl_status_sub.setStyleSheet(f"color:{text_s}; font-size:13px; background:transparent;")
    # ==========================================================================
    # ПОВТОР ПЕЧАТИ (1 / 3 / 5)
    # ==========================================================================
    def _show_reprint_menu(self):
        """Меню повтора последних напечатанных этикеток."""
        menu = QMenu(self)
        menu.setStyleSheet(
            "QMenu { background:#1e293b; color:#f8fafc; border:1px solid #475569; padding:4px; border-radius:6px; } "
            "QMenu::item { padding:8px 18px; border-radius:4px; font-size:14px; font-weight:600; } "
            "QMenu::item:selected { background:#3b6ea5; }"
        )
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
        if not self._last_printed_codes:
            self.toast.show_message("История печати пуста", "warn")
            return
        if self.engine is None:
            self.toast.show_message("Очередь печати недоступна", "err")
            return
        count = self.engine.enqueue_reprints(
            list(reversed(self._last_printed_codes[:count])), self._printer_for_input(),
        )
        self.toast.show_message(
            f"Копий в очереди печати: {count}" if count else "Выберите принтер для повтора",
            "ok" if count else "warn",
        )

    def _open_print_jobs(self):
        if self.engine is None:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Задания печати")
        dialog.resize(980, 420)
        layout = QVBoxLayout(dialog)
        jobs_table = QTableWidget(0, 6)
        jobs_table.setHorizontalHeaderLabels(["Сканер", "Принтер", "Партия", "Серийный номер", "Статус", "Сообщение"])
        jobs_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        jobs_table.setSelectionMode(QAbstractItemView.SingleSelection)
        jobs_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        jobs_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        layout.addWidget(jobs_table)
        actions = QHBoxLayout()
        refresh = QPushButton("Обновить")
        retry = QPushButton("Повторить выбранное")
        confirm = QPushButton("Этикетка уже напечатана")
        close = QPushButton("Закрыть")
        for button in (refresh, retry, confirm, close):
            actions.addWidget(button)
        layout.addLayout(actions)
        jobs = []

        def refresh_jobs():
            print_jobs.recover_interrupted()
            jobs[:] = print_jobs.unfinished()
            jobs_table.setRowCount(len(jobs))
            for index, job in enumerate(jobs):
                config = json.loads(job["print_config"])
                printer = config.get("printer_name") or config.get("printer_ip") or job["printer_id"]
                status = {"queued": "В очереди", "printing": "Печать", "failed": "Ошибка",
                          "uncertain": "Требуется проверка"}[job["status"]]
                for column, value in enumerate((job["scanner_id"], printer, job["batch_name"],
                                                job["sn"], status, job["error"])):
                    jobs_table.setItem(index, column, QTableWidgetItem(str(value or "")))
            jobs_table.clearSelection()

        def selected_job():
            rows = jobs_table.selectionModel().selectedRows()
            return jobs[rows[0].row()] if rows else None

        def retry_selected():
            job = selected_job()
            if not job or job["status"] not in ("failed", "uncertain"):
                return
            if QMessageBox.question(
                dialog, "Повтор печати", "Убедитесь, что этикетка не вышла. Повторить печать того же кода?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) == QMessageBox.Yes:
                print_jobs.retry(job["id"])
                self.engine.pump_print_queue()
                refresh_jobs()

        def confirm_printed():
            job = selected_job()
            if not job or job["status"] != "uncertain":
                return
            if QMessageBox.question(
                dialog, "Подтверждение печати", "Отметить выбранную этикетку напечатанной?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) == QMessageBox.Yes:
                updated = print_jobs.finish(job["id"], True, confirmed=True)
                if updated:
                    self.engine.print_job_finished.emit(updated)
                refresh_jobs()

        def update_actions():
            job = selected_job()
            retry.setEnabled(bool(job and job["status"] in ("failed", "uncertain")))
            confirm.setEnabled(bool(job and job["status"] == "uncertain"))

        refresh.clicked.connect(refresh_jobs)
        close.clicked.connect(dialog.reject)
        retry.clicked.connect(retry_selected)
        confirm.clicked.connect(confirm_printed)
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
        st.setForeground(QBrush(QColor("#2e856e")))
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
        self.kpi_prints.setText(str(c.get("prints", 0)))
        self.kpi_scans.setText(str(c.get("scans", 0)))
        self.kpi_errors.setText(str(c.get("errors", 0)))

    def showEvent(self, event):
        super().showEvent(event)
        try:
            cur_lt = (get_current_theme() == "light")
            if cur_lt != self._is_light:
                self.apply_theme("light" if cur_lt else "dark")
        except Exception:
            pass

    def apply_theme(self, theme_name: str = ""):
        """Динамически применяет светлую или тёмную тему ко всем карточкам и элементам окна оператора."""
        is_lt = (theme_name == "light") if theme_name else (get_current_theme() == "light")
        self._is_light = is_lt

        if is_lt:
            bg_main = "#dce2ea"
            bg_card = "#e8ecf1"
            bg_subtle = "#dde3eb"
            border_card = "#c2cbd6"
            text_main = "#1e293b"
            text_sub = "#475569"
            disabled_bg = "#d4dbe4"
            disabled_fg = "#94a3b8"
            disabled_bd = "#cbd5e1"
            reprint_hover = "#cbd5e1"
            clear_bg = "#fef2f2"
            clear_bd = "#fecaca"
        else:
            bg_main = "#0f1419"
            bg_card = "#161b22"
            bg_subtle = "#1c2129"
            border_card = "#30363d"
            text_main = "#e6edf3"
            text_sub = "#8b949e"
            disabled_bg = "#161b22"
            disabled_fg = "#6e7681"
            disabled_bd = "#30363d"
            reprint_hover = "#30363d"
            clear_bg = "#24171a"
            clear_bd = "#6b343b"

        self.setStyleSheet(f"OperatorWindow {{ background:{bg_main}; }}")

        if hasattr(self, "header_card"):
            self.header_card.setStyleSheet(
                f"QFrame#headerCard {{ background:{bg_subtle}; border-radius:10px; border:1px solid {border_card}; padding:4px; }}"
            )
        if hasattr(self, "lbl_point"):
            self.lbl_point.setStyleSheet(f"font-size:15px; font-weight:700; color:{text_main}; background:transparent;")
        if hasattr(self, "btn_bind_hw"):
            self.btn_bind_hw.setStyleSheet(
                f"QPushButton {{ background:{bg_card}; color:{text_main}; border:1px solid {border_card}; "
                f"border-radius:6px; padding:4px 12px; font-size:13px; font-weight:600; }} "
                f"QPushButton:hover {{ border-color:#3b82f6; color:#3b82f6; }}"
            )
        if hasattr(self, "lbl_operator_name"):
            self.lbl_operator_name.setStyleSheet(f"color:{text_sub}; font-size:14px; font-weight:500; background:transparent;")

        if hasattr(self, "batch_card"):
            self.batch_card.setStyleSheet(
                f"QFrame#batchCard {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}"
            )
        if hasattr(self, "lbl_batch_title"):
            self.lbl_batch_title.setStyleSheet(f"color:{text_main}; font-size:15px; font-weight:700; background:transparent;")
        if hasattr(self, "lbl_batch_sub"):
            self.lbl_batch_sub.setStyleSheet(f"color:{text_sub}; font-size:12px; background:transparent;")
        if hasattr(self, "batch_progress_widget"):
            prog_bg = "#e1e7ef" if is_lt else "#131820"
            self.batch_progress_widget.setStyleSheet(
                f"QFrame#batchProgressBox {{ background:{prog_bg}; border:1px solid {border_card}; border-radius:10px; }}"
            )
        if hasattr(self, "lbl_batch_prog_cap"):
            self.lbl_batch_prog_cap.setStyleSheet(f"color:{text_sub}; font-size:11px; font-weight:600; border:none; background:transparent;")
        if hasattr(self, "lbl_batch_counter"):
            counter_col = "#2e5988" if is_lt else "#60a5fa"
            self.lbl_batch_counter.setStyleSheet(
                f"color:{counter_col}; font-size:12px; font-weight:700; font-family:Consolas,monospace; border:none; background:transparent;"
            )
        if hasattr(self, "btn_clear_batch"):
            self.btn_clear_batch.setStyleSheet(
                f"QPushButton {{ background:{bg_subtle}; color:{text_sub}; border:1px solid {border_card}; "
                f"border-radius:8px; font-weight:600; font-size:12px; padding:0 12px; }} "
                f"QPushButton:hover {{ background:#c05b63; color:#ffffff; border-color:#c05b63; }}"
            )
        if hasattr(self, "batch_progress_bar"):
            track_col = "#dce3ec" if is_lt else "#1e293b"
            self.batch_progress_bar.setStyleSheet(
                f"QProgressBar {{ background:{track_col}; border-radius:5px; border:none; }} "
                f"QProgressBar::chunk {{ background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3b6ea5, stop:1 #5a94d6); border-radius:5px; }}"
            )
        if hasattr(self, "_refresh_header_route"):
            self._refresh_header_route()
        if hasattr(self, "_refresh_batch_progress"):
            self._refresh_batch_progress()

        if hasattr(self, "scan_input"):
            self.scan_input.setStyleSheet(
                f"QLineEdit#scanInput {{ background:{bg_subtle}; color:{text_main}; font-size:16px; font-weight:600; "
                f"padding:8px 14px; border:1px solid {border_card}; border-radius:8px; font-family:Consolas,monospace; }} "
                f"QLineEdit#scanInput:focus {{ border:2px solid #3b6ea5; background:{bg_card}; }} "
                f"QLineEdit#scanInput:disabled {{ background:{disabled_bg}; color:{disabled_fg}; border:1px solid {disabled_bd}; }}"
            )
        if hasattr(self, "btn_reprint"):
            self.btn_reprint.setStyleSheet(
                f"QPushButton {{ background:{bg_subtle}; color:{text_main}; font-size:14px; font-weight:600; "
                f"padding:6px 14px; border-radius:8px; border:1px solid {border_card}; }} "
                f"QPushButton:hover {{ background:{reprint_hover}; }}"
            )

        if hasattr(self, "last_card"):
            self.last_card.setStyleSheet(f"QFrame#lastCard {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}")
        if hasattr(self, "lc_title"):
            self.lc_title.setStyleSheet(f"color:{text_sub}; font-size:12px; font-weight:700; letter-spacing:1px; background:transparent;")
        if hasattr(self, "lbl_last_product"):
            self.lbl_last_product.setStyleSheet(f"font-size:15px; font-weight:700; color:{text_main}; background:transparent;")
        if hasattr(self, "lbl_last_details"):
            self.lbl_last_details.setStyleSheet(f"font-family:Consolas,monospace; color:{text_sub}; font-size:13px; background:transparent;")
        if hasattr(self, "lbl_last_dm"):
            self.lbl_last_dm.setStyleSheet("font-family:Consolas,monospace; color:#2e856e; font-size:12px; background:transparent;")

        if hasattr(self, "kpi_card"):
            self.kpi_card.setStyleSheet(f"QFrame#kpiCard {{ background:{bg_card}; border-radius:10px; border:1px solid {border_card}; }}")
        for lbl in getattr(self, "kpi_lbls", []):
            lbl.setStyleSheet(f"color:{text_sub}; font-size:12px; font-weight:600; background:transparent;")

        if hasattr(self, "hist_title"):
            self.hist_title.setStyleSheet(f"color:{text_sub}; font-size:12px; font-weight:700; letter-spacing:1px; background:transparent;")
        if hasattr(self, "history_table"):
            alt_bg = "#e1e6ed" if is_lt else "#131922"
            self.history_table.setStyleSheet(
                f"QTableWidget {{ background:{bg_card}; alternate-background-color:{alt_bg}; border-radius:10px; border:1px solid {border_card}; color:{text_main}; font-size:13px; }} "
                f"QHeaderView::section {{ background:{bg_subtle}; color:{text_sub}; font-weight:700; border:none; border-bottom:1px solid {border_card}; padding:7px 10px; }}"
            )

        if hasattr(self, "scan_input") and self.scan_input.isEnabled():
            self._show_status(
                "ready",
                self.lbl_status.text() if hasattr(self, "lbl_status") else "🟢 Ожидание сканирования / ручного ввода",
                sub=self.lbl_status_sub.text() if hasattr(self, "lbl_status_sub") else "Поднесите штрихкод товара к сканеру"
            )
    def _open_quick_bind_dialog(self):
        from master_devices_window import AssignPrinterDialog

        dialog = AssignPrinterDialog(self, engine=self.engine)
        dialog.binding_changed.connect(self._on_printer_binding_changed)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
            self.scan_input.setFocus()

    @Slot(str, str)
    def _on_printer_binding_changed(self, scanner_key, printer_name):
        self._refresh_header_route()
        self._refresh_posts_panel()

    def _refresh_posts_panel(self):
        if not hasattr(self, "posts_panel") or not hasattr(self, "posts_table"):
            return
        try:
            from workstation_engine import _resolve_config_path
            cfg_p = _resolve_config_path("devices_config.json")
            cfg_d = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
            bindings = dict(cfg_d.get("bindings") or {})
            b_ops = dict(cfg_d.get("bindings_operators") or {})
            eng_pairs = list(getattr(getattr(self, "engine", None), "pairs", {}).values())

            rows_data = []
            if eng_pairs:
                for p in eng_pairs:
                    op_nm = getattr(p, "operator_name", "") or b_ops.get(p.scanner_port, {}).get("operator_name", "") or "Не назначен"
                    rows_data.append((
                        f"{p.name} ({p.scanner_port})",
                        op_nm,
                        p.printer_name or "—",
                        str(getattr(p, "prints_count", 0)),
                        getattr(p, "last_status", "Ожидание"),
                    ))
            elif bindings:
                for sc_k, pr_v in bindings.items():
                    op_nm = b_ops.get(sc_k, {}).get("operator_name", "") or "Не назначен"
                    rows_data.append((sc_k, op_nm, pr_v, "0", "Готов"))

            show_panel = len(rows_data) >= 2 or any(r[1] != "Не назначен" for r in rows_data)
            self.posts_panel.setVisible(show_panel)
            if not show_panel:
                return

            t = self.posts_table
            t.setRowCount(0)
            for sc_s, op_s, pr_s, cnt_s, st_s in rows_data:
                r = t.rowCount()
                t.insertRow(r)
                t.setItem(r, 0, QTableWidgetItem(str(sc_s)))
                t.setItem(r, 1, QTableWidgetItem(str(op_s)))
                t.setItem(r, 2, QTableWidgetItem(str(pr_s)))
                t.setItem(r, 3, QTableWidgetItem(str(cnt_s)))
                t.setItem(r, 4, QTableWidgetItem(str(st_s)))
        except Exception as e:
            log.debug("_refresh_posts_panel: %s", e)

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
        hdr.setStyleSheet("font-size:16px; font-weight:700;")
        lay.addWidget(hdr)

        sub = QLabel(
            "Закрепите каждого сотрудника за своим сканером/постом (введите PIN-код), "
            "или отсканируйте персональный бэйдж (OP-XXXX) прямо нужным сканером."
        )
        sub.setWordWrap(True)
        sub.setStyleSheet("color:#8b97a6; font-size:12px;")
        lay.addWidget(sub)

        cfg_p = _resolve_config_path("devices_config.json")
        cfg_d = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
        bindings = dict(cfg_d.get("bindings") or {})
        b_ops = dict(cfg_d.get("bindings_operators") or {})

        # Блок 1: Вход на пост по PIN
        f_card = QFrame()
        f_card.setObjectName("card")
        fg = QGridLayout(f_card)
        fg.setContentsMargins(14, 12, 14, 12)
        fg.setSpacing(8)

        cmb_post = QComboBox()
        for sc_k, pr_v in bindings.items():
            cmb_post.addItem(f"📡 {sc_k}  →  🖨 {pr_v}", sc_k)
        if cmb_post.count() == 0:
            cmb_post.addItem("📡 Основной пост (USB-HID)", "USB-HID")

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
            delete_operator(oid)
            _render_ops_table()

        def _do_add_op():
            r = add_operator(ed_new_fio.text(), ed_new_pin.text())
            if not r.get("ok"):
                QMessageBox.warning(dlg, "Ошибка", r.get("info", "Не удалось добавить"))
                return
            ed_new_fio.clear()
            ed_new_pin.clear()
            _render_ops_table()
            self.toast.show_message(f"Добавлен оператор: {r['full_name']} ({r['badge_code']})", "ok")

        def _do_login():
            oid = cmb_op.currentData()
            sc_k = str(cmb_post.currentData() or "USB-HID")
            if not oid:
                QMessageBox.warning(dlg, "Внимание", "Сначала добавьте оператора ниже.")
                return
            vr = verify_operator_pin(oid, ed_pin.text())
            if not vr.get("ok"):
                QMessageBox.warning(dlg, "Ошибка входа", vr.get("info", "Неверный PIN"))
                return
            b_ops[sc_k] = {"operator_id": vr["id"], "operator_name": vr["full_name"]}
            cfg_d["bindings_operators"] = b_ops
            cfg_p.parent.mkdir(parents=True, exist_ok=True)
            cfg_p.write_text(json.dumps(cfg_d, ensure_ascii=False, indent=2), encoding="utf-8")
            if hasattr(self, "engine"):
                for p in self.engine.pairs.values():
                    if p.scanner_port == sc_k:
                        p.operator_id = int(vr["id"])
                        p.operator_name = vr["full_name"]
                        p.last_status = f"👤 Вошёл оператор: {vr['full_name']}"
            if sc_k == "USB-HID" and hasattr(self, "lbl_operator_name"):
                self.lbl_operator_name.setText(f"👤 {vr['full_name']}")
            ed_pin.clear()
            self._refresh_posts_panel()
            self.toast.show_message(f"{vr['full_name']} закреплён за постом {sc_k}", "ok")

        def _do_logout():
            sc_k = str(cmb_post.currentData() or "USB-HID")
            b_ops.pop(sc_k, None)
            cfg_d["bindings_operators"] = b_ops
            cfg_p.parent.mkdir(parents=True, exist_ok=True)
            cfg_p.write_text(json.dumps(cfg_d, ensure_ascii=False, indent=2), encoding="utf-8")
            if hasattr(self, "engine"):
                for p in self.engine.pairs.values():
                    if p.scanner_port == sc_k:
                        p.operator_id = 0
                        p.operator_name = ""
                        p.last_status = "Ожидание оператора"
            self._refresh_posts_panel()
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
        self.scan_input.setFocus()
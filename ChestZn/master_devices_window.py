"""Локальная настройка пар сканер — принтер для оператора и администратора."""
import logging
import threading

from PySide6.QtCore import QSignalBlocker, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout,
)

import device_discovery
from workstation_engine import _resolve_config_path, load_scanner_bindings, save_scanner_binding

log = logging.getLogger("Dotmark.DeviceBindings")


class AssignPrinterDialog(QDialog):
    """Редактирует привязки на этом ПК, не останавливая работающие посты."""

    binding_changed = Signal(str, str)
    inventory_ready = Signal(list, list, str)

    def __init__(self, parent=None, engine=None):
        super().__init__(parent)
        self.setWindowTitle("Привязка сканера к принтеру")
        self.setMinimumWidth(560)
        self.engine = engine
        operator = engine.parent() if engine is not None else None
        self.hid_scanners = getattr(operator, "hid_scanners", None)
        self.config_path = _resolve_config_path()
        try:
            self.bindings = load_scanner_bindings(self.config_path)
        except (OSError, ValueError) as exc:
            log.warning("Не удалось прочитать привязки: %s", exc)
            self.bindings = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        info = QLabel("Для отдельной привязки USB-HID опознайте каждый сканер пробным сканированием.")
        info.setWordWrap(True)
        layout.addWidget(info)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        form = QFormLayout()
        self.cmb_scanner = QComboBox()
        self.cmb_printer = QComboBox()
        form.addRow("Сканер", self.cmb_scanner)
        form.addRow("Принтер", self.cmb_printer)
        layout.addLayout(form)

        row = QHBoxLayout()
        self.refresh_button = QPushButton("Обновить устройства")
        row.addWidget(self.refresh_button)
        identify = QPushButton("Опознать USB-HID")
        identify.setEnabled(bool(self.hid_scanners and self.hid_scanners.api))
        identify.clicked.connect(self._identify_hid)
        row.addWidget(identify)
        self.forget_hid = QPushButton("Забыть USB-HID")
        self.forget_hid.clicked.connect(self._forget_hid)
        row.addWidget(self.forget_hid)
        row.addStretch()
        close_button = QPushButton("Закрыть")
        row.addWidget(close_button)
        self.save_button = QPushButton("Сохранить привязку")
        self.save_button.setProperty("primary", True)
        row.addWidget(self.save_button)
        layout.addLayout(row)

        self.printers = []
        self.scanners = []
        self.cmb_scanner.currentIndexChanged.connect(self._select_printer)
        self.cmb_printer.currentIndexChanged.connect(self._update_save_button)
        self.refresh_button.clicked.connect(self.refresh_inventory)
        self.save_button.clicked.connect(self._save)
        close_button.clicked.connect(self.reject)
        self.inventory_ready.connect(self._show_inventory)
        self._show_inventory([], [], "")
        self.refresh_inventory()

    @Slot()
    def refresh_inventory(self):
        self.refresh_button.setEnabled(False)
        self.status.setText("Поиск подключённых сканеров и принтеров…")
        signal = self.inventory_ready

        def detect():
            try:
                # Принудительный опрос одного списка обновляет оба кэша.
                scanners = device_discovery.detect_local_scanners(force_refresh=True)
                printers = device_discovery.detect_local_printers(connected_only=False)
                error = ""
            except Exception as exc:
                log.warning("Не удалось обновить список устройств: %s", exc)
                scanners, printers = [], []
                error = "Не удалось обновить список устройств."
            try:
                signal.emit(scanners, printers, error)
            except RuntimeError:
                # Диалог мог быть закрыт до завершения опроса.
                pass

        threading.Thread(target=detect, daemon=True).start()

    @Slot(list, list, str)
    def _show_inventory(self, scanners, printers, error):
        self.refresh_button.setEnabled(True)
        if error:
            self.status.setText(error)
            return

        scanner_key = self.cmb_scanner.currentData()
        self.scanners = scanners
        enrolled = self.hid_scanners.enrolled if self.hid_scanners else {}
        display_names = dict(enrolled)
        for scanner in scanners:
            key = str(scanner.get("device") or "").strip().upper()
            if key and (not enrolled or key != "USB-HID"):
                name = scanner.get("name") or key
                display_names[key] = name if key in name else f"{name} · {key}"
        if not enrolled and ("USB-HID" in display_names or "USB-HID" in self.bindings or not display_names):
            display_names["USB-HID"] = "USB-HID · общий клавиатурный ввод"
        for key in self.bindings:
            if enrolled and key == "USB-HID":
                continue
            display_names.setdefault(key, f"{key} · из настроек")
        if self.engine is not None:
            for pair in self.engine.pairs.values():
                key = pair.scanner_port.strip().upper()
                if key and (not enrolled or key != "USB-HID"):
                    display_names.setdefault(key, f"{pair.name} · {key}")

        self.printers = printers
        with QSignalBlocker(self.cmb_scanner):
            self.cmb_scanner.clear()
            for key, name in display_names.items():
                self.cmb_scanner.addItem(name, key)
            self.cmb_scanner.setCurrentIndex(max(0, self.cmb_scanner.findData(scanner_key)))
        self._select_printer()
        com_count = sum(item.get("device") != "USB-HID" for item in scanners)
        self.status.setText(f"Найдено COM-сканеров: {com_count}. Опознано USB-HID: {len(enrolled)}. "
                            f"Принтеров: {len(printers)}.")

    @Slot()
    def _identify_hid(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Опознание USB-HID")
        layout = QVBoxLayout(dialog)
        instruction = QLabel("Отсканируйте любой товарный штрихкод нужным сканером. Этикетка при опознании не печатается.")
        instruction.setWordWrap(True)
        layout.addWidget(instruction)
        cancel = QPushButton("Отмена")
        cancel.clicked.connect(dialog.reject)
        layout.addWidget(cancel)
        detected = []

        def complete(key, error):
            if key:
                detected.append(key)
                dialog.accept()
            else:
                instruction.setText(error)

        def start():
            if not self.hid_scanners.begin_identification(dialog, complete):
                instruction.setText("Windows не разрешила зарегистрировать ввод. Закройте окно и попробуйте ещё раз.")

        QTimer.singleShot(0, start)
        try:
            dialog.exec()
        finally:
            self.hid_scanners.end_identification()
            dialog.deleteLater()
        if detected:
            self._show_inventory(self.scanners, self.printers, "")
            self.cmb_scanner.setCurrentIndex(self.cmb_scanner.findData(detected[0]))
            self.status.setText("Сканер опознан. Выберите его принтер и сохраните привязку.")

    @Slot()
    def _forget_hid(self):
        key = self.cmb_scanner.currentData()
        if not self.hid_scanners or key not in self.hid_scanners.enrolled:
            return
        name = self.hid_scanners.enrolled[key]
        if QMessageBox.question(
            self, "Удалить привязку сканера", f"Забыть устройство «{name}» и его привязку?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        try:
            self.hid_scanners.forget(key)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Не удалось снять привязку", str(exc))
            return
        self.bindings.pop(key, None)
        self._show_inventory(self.scanners, self.printers, "")
        self.binding_changed.emit(key, "")

    def _assigned_printer(self, scanner_key):
        if scanner_key in self.bindings:
            return self.bindings[scanner_key]
        if self.engine is not None and scanner_key:
            for pair in self.engine.pairs.values():
                if pair.scanner_port.strip().upper() == scanner_key:
                    return pair.printer_name
        return ""

    @Slot()
    def _select_printer(self):
        selected = self._assigned_printer(self.cmb_scanner.currentData())
        with QSignalBlocker(self.cmb_printer):
            self.cmb_printer.clear()
            self.cmb_printer.addItem("Без привязки", "")
            for printer in self.printers:
                name = str(printer.get("name") or "").strip()
                if name:
                    caption = name if printer.get("online") else f"{name} · отключён"
                    self.cmb_printer.addItem(caption, name)
            if selected and self.cmb_printer.findData(selected) < 0:
                self.cmb_printer.addItem(f"{selected} · из настроек", selected)
            self.cmb_printer.setCurrentIndex(max(0, self.cmb_printer.findData(selected)))
        self._update_save_button()

    @Slot()
    def _update_save_button(self):
        key = self.cmb_scanner.currentData()
        self.save_button.setEnabled(bool(key) and self.cmb_printer.currentData() != self._assigned_printer(key))
        self.forget_hid.setEnabled(bool(self.hid_scanners and key in self.hid_scanners.enrolled))

    @Slot()
    def _save(self):
        key = self.cmb_scanner.currentData()
        printer = self.cmb_printer.currentData()
        if not key or printer is None:
            return
        try:
            save_scanner_binding(key, printer)
            if self.engine is not None:
                self.engine.update_printer_binding(key, printer)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Привязка не сохранена", str(exc))
            return
        self.bindings[key] = printer
        self._update_save_button()
        self.status.setText(f"{key} → {printer}" if printer else f"Привязка {key} снята.")
        self.binding_changed.emit(key, printer)

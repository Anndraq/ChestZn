"""The operator's completed-original tab, not a retry of a failed job."""
from html import escape

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

import printed_history as history
from logger import get_logger

log = get_logger("operator.history")


class PrintedHistory(QWidget):
    def __init__(self, owner):
        super().__init__()
        self.owner = owner
        self.point = owner.store.current_point
        self.cursors = [None]
        self.following = None
        self.rows = []
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        filters.addWidget(QLabel("Кто печатал:"))
        self.employee = QComboBox()
        self.employee.setObjectName("historyOperators")
        filters.addWidget(self.employee, 1)
        refresh = QPushButton("Обновить историю")
        filters.addWidget(refresh)
        layout.addLayout(filters)
        self.table = QTableWidget(0, 8)
        self.table.setObjectName("historyRows")
        self.table.setHorizontalHeaderLabels(["Время", "Оператор", "Сканер", "Принтер", "Партия",
                                              "ШК товара", "Серийный номер", "Результат"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table, 1)
        self.hint = QLabel()
        self.hint.setTextFormat(Qt.PlainText)
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        buttons = QHBoxLayout()
        self.previous = QPushButton("Назад")
        self.next = QPushButton("Далее")
        self.counter = QLabel()
        self.copy = QPushButton("Напечатать копию выбранной этикетки")
        self.copy.setObjectName("historyCopy")
        self.copy.setAutoDefault(False)
        for w in (self.previous, self.counter, self.next):
            buttons.addWidget(w)
        buttons.addStretch()
        buttons.addWidget(self.copy)
        layout.addLayout(buttons)
        refresh.clicked.connect(self.refresh)
        self.employee.currentIndexChanged.connect(self.reset_page)
        self.previous.clicked.connect(self.previous_page)
        self.next.clicked.connect(self.next_page)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.copy.clicked.connect(self.copy_selected)
        self.point_timer = QTimer(self)
        self.point_timer.setInterval(250)
        self.point_timer.timeout.connect(self._check_point)
        self.refresh()

    def showEvent(self, event):
        super().showEvent(event)
        if self._check_point():
            self.point_timer.start()

    def hideEvent(self, event):
        self.point_timer.stop()
        super().hideEvent(event)

    def _check_point(self):
        if self.point and self.owner.store.current_point == self.point:
            return True
        self.point_timer.stop()
        self.point = None
        self.employee.blockSignals(True)
        self.employee.clear()
        self.employee.blockSignals(False)
        self._failed("Точка не назначена или изменилась. Откройте историю заново.")
        return False

    def refresh(self):
        if not self._check_point():
            return
        previous = self.employee.currentData()
        self.employee.blockSignals(True)
        try:
            self.employee.clear()
            self.employee.addItem("Все операторы")
            for employee_id, name in history.operators(self.point):
                if employee_id is not None:
                    label = f"{name or 'Без имени'} (№{employee_id})"
                else:
                    label = (name + " (архив, без ID)") if name else "Оператор не записан"
                self.employee.addItem(label, [employee_id, name])
            for i in range(1, self.employee.count()):
                if self.employee.itemData(i) == previous:
                    self.employee.setCurrentIndex(i)
                    break
        except Exception:
            log.exception("Не удалось прочитать операторов истории")
            self._failed("Не удалось прочитать историю. Нажмите «Обновить историю».")
            return
        finally:
            self.employee.blockSignals(False)
        self.reset_page()

    def reset_page(self, *_):
        self.cursors = [None]
        self.load()

    def previous_page(self):
        if len(self.cursors) > 1:
            self.cursors.pop()
            self.load()

    def next_page(self):
        if self.following is not None:
            self.cursors.append(self.following)
            self.load()

    def _failed(self, message):
        self.rows, self.following = [], None
        self.table.clearSelection()
        self.table.setRowCount(0)
        for button in (self.previous, self.next, self.copy):
            button.setEnabled(False)
        self.counter.clear()
        self.hint.setText(message)

    def load(self):
        if not self._check_point():
            return
        try:
            rows, self.following = history.page(self.point, self.employee.currentData(), self.cursors[-1])
        except Exception:
            log.exception("Не удалось получить страницу истории")
            self._failed("Не удалось загрузить историю. Нажмите «Обновить историю».")
            return
        self.table.clearSelection()
        self.rows = rows
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            values = (r["stamp"], r["operator"] or "Не записан", r["scanner_id"], r["printer_id"],
                      r["batch_name"], r["barcode"], r["sn"], "Подтверждено вручную" if r["confirmed"] else "Принято к печати")
            for j, value in enumerate(values):
                cell = QTableWidgetItem(str(value or ""))
                if j == 0:
                    cell.setData(Qt.UserRole, r["id"])
                self.table.setItem(i, j, cell)
        self.previous.setEnabled(len(self.cursors) > 1)
        self.next.setEnabled(self.following is not None)
        self.counter.setText(f"Стр. {len(self.cursors)}")
        self.selection_changed()

    def selected(self):
        rows = self.table.selectionModel().selectedRows()
        if len(rows) == 1 and rows[0].row() < len(self.rows):
            row = self.rows[rows[0].row()]
            cell = self.table.item(rows[0].row(), 0)
            if cell and cell.data(Qt.UserRole) == row["id"]:
                return row

    def selection_changed(self):
        self.copy.setEnabled(False)
        if self.point is None or not self._check_point():
            return
        row = self.selected()
        if row is None:
            self.hint.setText("Выберите оригинал. Копии не входят в этот список."
                              if self.rows else "Нет напечатанных оригиналов для выбранного оператора на этой точке.")
            return
        try:
            context = history.prepare(self.owner.engine, self.point, row)
        except ValueError as exc:
            self.hint.setText(str(exc))
            return
        except Exception:
            log.exception("Ошибка проверки оригинала")
            self.hint.setText("Не удалось проверить данные оригинала. Копия недоступна.")
            return
        self.hint.setText("Архив: снимок исходного макета не сохранён. Используется текущая версия того же шаблона."
                          if context["legacy"] else "Копия сохранит код, макет и данные исходной этикетки.")
        self.copy.setEnabled(True)

    def copy_selected(self):
        row = self.selected()
        if row is None:
            return
        try:
            ctx = history.prepare(self.owner.engine, self.point, row)
            warning = ("\nСтарое задание: исходный макет не сохранён. Будет использована текущая версия того же "
                       "шаблона. Внешний вид может отличаться.\n" if ctx["legacy"] else "")
            message = (f"Напечатать одну копию этикетки с тем же кодом?\n"
                       f"Оригинал: {row['stamp']} · {row['operator'] or 'не записан'}\n"
                       f"Партия: {row['batch_name'] or 'не указана'} · Серийный номер: {row['sn']}\n"
                       f"Копия: {ctx['operator']} · {ctx['key']} → {ctx['target']}\n"
                       f"{warning}\nНовый код не будет выделен.")
            if QMessageBox.question(self, "Копия выбранной этикетки", "<p>" + escape(message).replace("\n", "<br>") + "</p>",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            if not self._check_point():
                return
            if self.selected() != row:
                raise ValueError("Выбранная строка изменилась. Выберите этикетку заново.")
            history.enqueue_confirmed(self.owner.engine, row, ctx)
        except ValueError as exc:
            QMessageBox.warning(self, "Копия недоступна", str(exc))
            self.selection_changed()
            return
        except Exception:
            log.exception("Не удалось оформить копию этикетки")
            QMessageBox.warning(self, "Проверьте очередь", "Не удалось подтвердить операцию. Проверьте очередь перед повтором.")
            self.selection_changed()
            return
        self.load()
        self.hint.setText("Одна копия поставлена в очередь. Результат можно проверить в журнале.")

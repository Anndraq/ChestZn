"""
Окно импорта кодов ЧЗ из xlsx (файл ЦРПТ).

Логика:
1. Админ выбирает файл .xlsx.
2. Приложение парсит его и показывает предпросмотр:
   - заказ, количество GTIN, количество кодов;
   - список GTIN с количеством.
3. На Мастер-ПК импорт сохраняется только в SQL Server. До явного назначения кодов посту нет.
4. У автономного локального импорта отдельное подтверждение точки.
"""
from pathlib import Path
from threading import Thread

from PySide6.QtWidgets import (
    QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QInputDialog, QComboBox, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QMessageBox, QFrame,
    QTextEdit, QSizePolicy
)
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QBrush, QShortcut, QKeySequence

from logger import get_logger

log = get_logger("import_codes")


def _cell(text, color=None, mono=False) -> QTableWidgetItem:
    it = QTableWidgetItem(str(text) if text is not None else "—")
    if color:
        it.setForeground(QBrush(QColor(color)))
    if mono:
        f = it.font()
        f.setFamily("Consolas")
        it.setFont(f)
    return it


class ImportCodesWindow(QDialog):
    """
    Модальное окно импорта кодов ЧЗ из xlsx.

    accept() — если импорт завершён (можно обновить пул в родителе).
    reject() — если отменили.
    """

    server_import_finished = Signal(object, str)

    def __init__(self, store, parent=None, *, to_server=False):
        super().__init__(parent)
        self.store = store
        self.to_server = to_server
        self._uploading = False
        self.server_import_finished.connect(self._on_server_import_finished)
        self._parsed_rows = []
        self._catalog_products = {}
        self._rejected_rows = 0
        self._order_name = None
        self._file_path = None

        self.setWindowTitle("ChestZn · Импорт кодов ЧЗ")
        self.setModal(True)
        self.setMinimumSize(820, 640)
        self.setObjectName("importCodesWindow")

        self._build_ui()

        QShortcut(QKeySequence("Escape"), self, self.reject)

    # ------------------------------------------------------------------
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(12)

        # ---------- Заголовок ----------
        title = QLabel("ЗАГРУЗКА EXCEL В SQL SERVER" if self.to_server else "ИМПОРТ КОДОВ ЧЗ (ФАЙЛ ЦРПТ)")
        title.setAlignment(Qt.AlignCenter)
        title.setObjectName("sectionTitle")
        root.addWidget(title)

        subtitle = QLabel(
            "Загрузите файл «КМ для поставщика» (.xlsx), "
            "выберите точку и подтвердите импорт."
        )
        if self.to_server:
            subtitle.setText("Сначала загрузите Excel на сервер. Чтобы выдать коды, затем выберите партию и нажмите «Назначить посту».")
        subtitle.setAlignment(Qt.AlignCenter)
        subtitle.setObjectName("caption")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        root.addSpacing(6)

        # ---------- Выбор файла ----------
        file_card = QFrame()
        file_card.setObjectName("card")
        fv = QVBoxLayout(file_card)
        fv.setContentsMargins(16, 12, 16, 12)
        fv.setSpacing(8)

        fv.addWidget(QLabel("Файл .xlsx:"))

        file_row = QHBoxLayout()
        file_row.setSpacing(8)

        self.file_input = QLabel("(файл не выбран)")
        self.file_input.setObjectName("codeDetail")
        self.file_input.setTextFormat(Qt.PlainText)
        self.file_input.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        file_row.addWidget(self.file_input, stretch=1)

        self.btn_choose = QPushButton("📁 Выбрать файл")
        self.btn_choose.setProperty("primary", True)
        self.btn_choose.clicked.connect(self._choose_file)
        file_row.addWidget(self.btn_choose)

        fv.addLayout(file_row)
        root.addWidget(file_card)

        # ---------- Выбор точки ----------
        self.point_combo = None
        if not self.to_server:
            point_card = QFrame()
            point_card.setObjectName("card")
            pv = QHBoxLayout(point_card)
            pv.setContentsMargins(16, 12, 16, 12)
            pv.setSpacing(12)

            pv.addWidget(QLabel("Точка (линия):"))

            self.point_combo = QComboBox()
            self.point_combo.setMinimumWidth(240)
            for p in self.store.points:
                self.point_combo.addItem(
                    f"{p['id']} — {p['name']}", p["id"]
                )
            # По умолчанию — текущая точка
            idx = self.point_combo.findData(self.store.current_point)
            if idx >= 0:
                self.point_combo.setCurrentIndex(idx)
            pv.addWidget(self.point_combo)

            pv.addStretch(1)
            root.addWidget(point_card)

        # ---------- Сводка ----------
        self.summary_label = QLabel("Выберите файл для предпросмотра")
        self.summary_label.setObjectName("caption")
        self.summary_label.setTextFormat(Qt.PlainText)
        self.summary_label.setContentsMargins(4, 4, 4, 4)
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        # ---------- Таблица GTIN ----------
        self.gtin_table = QTableWidget(0, 3)
        self.gtin_table.setHorizontalHeaderLabels(
            ["GTIN", "Артикул", "Кодов"]
        )
        hh = self.gtin_table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        hh.setSectionResizeMode(1, QHeaderView.Stretch)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.gtin_table.verticalHeader().setVisible(False)
        self.gtin_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.gtin_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.gtin_table.setShowGrid(False)
        root.addWidget(self.gtin_table, stretch=1)

        # ---------- Лог импорта ----------
        self.result_log = QTextEdit()
        self.result_log.setReadOnly(True)
        self.result_log.setFixedHeight(80)
        self.result_log.hide()
        root.addWidget(self.result_log)

        # ---------- Кнопки ----------
        buttons = QHBoxLayout()
        buttons.setSpacing(10)

        self.btn_cancel = QPushButton("Отмена")
        self.btn_cancel.setMinimumHeight(40)
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self.reject)

        self.btn_import = QPushButton("✅ Импортировать")
        self.btn_import.setProperty("primary", True)
        self.btn_import.setMinimumHeight(40)
        self.btn_import.setEnabled(False)
        self.btn_import.setDefault(True)
        self.btn_import.clicked.connect(self._do_import)

        buttons.addWidget(self.btn_cancel, stretch=1)
        buttons.addWidget(self.btn_import, stretch=2)
        root.addLayout(buttons)

    # ------------------------------------------------------------------
    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Выберите файл Excel",
            "",
            "Excel и CSV (*.xlsx *.xlsm *.csv)"
        )
        if not path:
            return

        self._load_preview(path)

    # ------------------------------------------------------------------
    def _load_preview(self, path: str):
        """Загрузить и распарсить файл, показать предпросмотр."""
        from cz_import import MixedOrdersError, resolve_import_order
        from supplier_import import MappingDialog, mapped_rows, workbook_has_marking_codes

        self._parsed_rows = []
        self._catalog_products = {}
        self._rejected_rows = 0
        self._file_path = self._order_name = None
        self.file_input.setText(Path(path).name)
        self.summary_label.setText("Файл ещё не готов к импорту")
        self.gtin_table.setRowCount(0)
        self.result_log.clear()
        self.result_log.hide()
        self.btn_import.setEnabled(False)
        try:
            if self.to_server and Path(path).suffix.lower() != ".csv":
                types = ["Коды маркировки", "Данные товаров по GTIN"]
                index = 0 if workbook_has_marking_codes(path) else 1
                kind, ok = QInputDialog.getItem(self, "Загрузка Excel", "Что содержится в файле", types, index, False)
                if not ok:
                    return
                if kind == types[1]:
                    from product_catalog import parse_catalog

                    self._catalog_products = parse_catalog(path)
                    if not self._catalog_products:
                        raise ValueError("В Excel не найден столбец Barcode, ШК или GTIN с данными товаров.")
                    self._file_path = path
                    self.summary_label.setText(f"Данные товаров · {len(self._catalog_products)} GTIN\nФайл: {Path(path).name}")
                    self.btn_import.setEnabled(True)
                    return
            dialog = MappingDialog(self, path)
            if dialog.exec() != QDialog.Accepted:
                return
            rows, rejected = mapped_rows(path, *dialog.mapping, preserve_columns=self.to_server)
            order_name = resolve_import_order((row.get("order") for row in rows), Path(path).stem)
        except MixedOrdersError as exc:
            self.summary_label.setText(str(exc))
            QMessageBox.warning(self, "Импорт отменён", str(exc))
            return
        except Exception as exc:
            self.summary_label.setText("Не удалось прочитать файл")
            QMessageBox.critical(self, "Ошибка чтения файла", str(exc))
            return

        if not rows:
            self.summary_label.setText("⚠ Файл пуст или не распознан")
            return

        self._parsed_rows = rows
        self._rejected_rows = rejected
        self._file_path = path
        self._order_name = order_name

        # Группировка по GTIN
        gtins = {}
        for r in rows:
            g = r["gtin"]
            if g not in gtins:
                gtins[g] = {"count": 0, "article": r.get("article") or "—"}
            gtins[g]["count"] += 1

        # Заполняем таблицу
        t = self.gtin_table
        t.setRowCount(0)
        for g, info in sorted(gtins.items()):
            r = t.rowCount()
            t.insertRow(r)
            t.setItem(r, 0, _cell(g, mono=True))
            t.setItem(r, 1, _cell(info["article"]))
            t.setItem(r, 2, _cell(info["count"], mono=True))

        # Сводка
        destination = ("Назначение: только SQL Server" if self.to_server
                       else f"Точка импорта: {self.point_combo.currentData()}")
        self.summary_label.setText(
            f"Заказ: {self._order_name}\n"
            f"GTIN: {len(gtins)}   ·   Всего кодов: {len(rows)}\n"
            f"Файл: {Path(path).name}\nПропущено при чтении: {self._rejected_rows}\n"
            f"{destination}"
        )

        self.btn_import.setEnabled(True)
        log.info("Предпросмотр загружен: %s GTIN, %s кодов",
                 len(gtins), len(rows))

    # ------------------------------------------------------------------
    def _do_import(self):
        if not self._file_path or self._uploading:
            return
        if self.to_server and getattr(self, "_catalog_products", None):
            self._upload_server()
            return
        if not self._parsed_rows:
            return

        if self.to_server:
            self._upload_server()
            return
        point = self.point_combo.currentData()
        if not point:
            QMessageBox.warning(self, "Ошибка", "Не выбрана точка")
            return

        # Подтверждение
        reply = QMessageBox.question(
            self, "Подтвердите импорт",
            f"Импортировать {len(self._parsed_rows)} кодов\n"
            f"на точку {point}?\n\n"
            f"Заказ: {self._order_name}",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        # Импорт
        result = self.store.import_codes_from_file(
            self._file_path,
            point=point,
            user=self.store.current_operator,
            parsed_rows=self._parsed_rows,
        )

        if not result["ok"]:
            QMessageBox.critical(self, "Ошибка импорта", result["info"])
            return

        # Показываем лог
        self.result_log.show()
        log_lines = [result["info"]]
        if result.get("errors"):
            log_lines.append("")
            log_lines.append("Ошибки:")
            for e in result["errors"][:20]:
                log_lines.append(f"  {e}")
            if len(result["errors"]) > 20:
                log_lines.append(f"  ...и ещё {len(result['errors']) - 20}")
        self.result_log.setPlainText("\n".join(log_lines))

        # Toast-подобное сообщение
        QMessageBox.information(
            self, "Импорт завершён",
            f"Добавлено: {result['added']}\n"
            f"Пропущено (дубли): {result['skipped']}\n"
            f"Ошибок: {len(result['errors'])}\n\n"
            f"Точка: {point}\n"
            f"Заказ: {result['order']}"
        )

        log.info("Импорт выполнен: %s", result["info"])
        self.accept()

    def reject(self):
        if not self._uploading:
            super().reject()

    def closeEvent(self, event):
        if self._uploading:
            event.ignore()
        else:
            super().closeEvent(event)

    def _upload_server(self):
        from sync import upload_supplier_batch

        products = self._catalog_products
        message = (f"Записать данные {len(products)} товаров в SQL Server?" if products else
                   f"Записать в SQL Server {len(self._parsed_rows)} кодов?\n\n"
                   f"Партия: {self._order_name}\nКоды не будут отправлены на посты.")
        reply = QMessageBox.question(
            self, "Загрузить Excel на сервер", message,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
        )
        if reply != QMessageBox.Yes:
            return

        self._uploading = True
        for widget in (self.btn_import, self.btn_choose, self.btn_cancel):
            widget.setEnabled(False)
        self.summary_label.setText("Запись данных в SQL Server…")

        def upload():
            try:
                if products:
                    from mssql import MSSQLManager, load_mssql_config

                    manager = MSSQLManager(load_mssql_config(self.store))
                    count = manager.import_supplier_catalog(products, Path(self._file_path).name)
                    self.server_import_finished.emit({"products": count}, "")
                    return
                result = upload_supplier_batch(
                    self.store, self._parsed_rows, title=self._order_name,
                    source_name=Path(self._file_path).name, rejected=self._rejected_rows,
                )
                self.server_import_finished.emit(result, "")
            except Exception as exc:
                log.exception("Ошибка загрузки партии на сервер")
                self.server_import_finished.emit(None, str(exc))

        Thread(target=upload, daemon=True).start()

    def _on_server_import_finished(self, result, error):
        self._uploading = False
        for widget in (self.btn_import, self.btn_choose, self.btn_cancel):
            widget.setEnabled(True)
        if error:
            self.summary_label.setText("Данные не загружены в SQL Server")
            QMessageBox.critical(self, "Ошибка SQL Server", error)
            return

        if "products" in result:
            QMessageBox.information(self, "Импорт завершён", f"Записано товаров: {result['products']}")
            self.accept()
            return
        info = (f"SQL Server · {self._order_name}\n"
                f"Добавлено: {result['added']}\nДубликаты: {result['skipped']}\n"
                f"Пропущено при чтении: {self._rejected_rows}")
        if result.get("duplicate_batch"):
            info += "\n\nЭта партия уже была загружена, новой партии нет. Если она скрыта, проверьте архив."
        elif not result["added"]:
            info += "\n\nЭти коды уже есть на сервере, новой партии нет."
        if result["batch_id"] is not None:
            info += f"\nНомер партии на сервере: {result['batch_id']}"
        if result["added"]:
            info += "\nДля выдачи кодов выберите партию и нажмите «Назначить посту»."
        QMessageBox.information(self, "Импорт завершён", info)
        self.accept()

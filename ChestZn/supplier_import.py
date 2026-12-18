"""Предпросмотр и сопоставление столбцов файлов поставщиков."""
import csv
import io
import re
from datetime import date, datetime
from itertools import islice
from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QMessageBox,
    QSpinBox, QTableWidget, QTableWidgetItem, QVBoxLayout, QAbstractItemView,
)


def _sheets(path):
    if Path(path).suffix.lower() == ".csv":
        return [""]
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        return book.sheetnames
    finally:
        book.close()


def _rows(path, sheet):
    if Path(path).suffix.lower() == ".csv":
        data = Path(path).read_bytes()
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("cp1251")
        try:
            dialect = csv.Sniffer().sniff(text[:8192], delimiters=";,\t")
        except csv.Error:
            from importer import _detect_delimiter
            yield from csv.reader(io.StringIO(text, newline=""), delimiter=_detect_delimiter(text.partition("\n")[0]))
        else:
            yield from csv.reader(io.StringIO(text, newline=""), dialect)
        return
    from openpyxl import load_workbook
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        for row in book[sheet].iter_rows():
            values = []
            for cell in row:
                value = cell.value
                number_format = cell.number_format or ""
                if type(value) is int and value >= 0 and re.fullmatch(r"0{2,}", number_format):
                    value = str(value).zfill(len(number_format))
                values.append(value)
            yield tuple(values)
    finally:
        book.close()


def _text(value):
    if isinstance(value, (date, datetime)):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value).strip()


def marking_code(value):
    if not isinstance(value, str):
        return "", {}
    raw = re.sub(r"_x001d_", "\x1d", value.strip("\r\n"), flags=re.IGNORECASE)
    raw = raw.removeprefix("]d2")
    if not re.match(r"^01[0-9]{14}21[^\x1d\r\n]+", raw):
        return "", {}
    from cz_import import parse_cz_code
    return raw, parse_cz_code(raw)


def _suggest_code(sample, width):
    candidates = [
        index for index in range(width)
        if any(marking_code(row[index])[1] for row in sample if index < len(row))
    ]
    return candidates[0] if len(candidates) == 1 else None


def workbook_has_marking_codes(path):
    for sheet in _sheets(path):
        rows = islice(_rows(path, sheet), 100)
        if any(marking_code(cell)[1] for row in rows for cell in row):
            return True
    return False


def mapped_rows(path, sheet, header, code_column, key_column, fields, *, preserve_columns=False):
    """Вернуть только строки с валидным выбранным кодом/ключом, сохраняя GS."""
    records, rejected = [], 0
    tail = islice(_rows(path, sheet), header - 1, None)
    headings = next(tail, ())
    for row in tail:
        if not any(_text(value) for value in row):
            continue
        def value(index):
            return row[index] if index is not None and index < len(row) else None
        selected = {key: _text(value(index)) for index, key in fields.items() if key}
        external = _text(value(key_column))
        if code_column is not None:
            code, parsed = marking_code(value(code_column))
            if not parsed.get("sn"):
                rejected += 1
                continue
            record = dict(parsed, code=code, external_key=external,
                          article=selected.get("article") or selected.get("model"),
                          order=selected.get("order"), label_fields=selected)
            if preserve_columns:
                record["source_fields"] = [
                    {"column": i + 1, "name": _text(value_header), "key": fields.get(i, ""), "value": _text(value(i))}
                    for i, value_header in enumerate(headings) if i not in (code_column, key_column)
                ]
            records.append(record)
        elif external:
            records.append({"external_key": external, "label_fields": selected})
        else:
            rejected += 1
    return records, rejected


class MappingDialog(QDialog):
    def __init__(self, parent, path, *, catalog=False):
        super().__init__(parent)
        self.path = path
        self.catalog = catalog
        self.setWindowTitle("Сопоставление столбцов файла")
        self.resize(850, 520)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.sheet = QComboBox()
        for name in _sheets(path):
            self.sheet.addItem(name or "CSV", name)
        form.addRow("Лист", self.sheet)
        self.header = QSpinBox()
        self.header.setRange(0, 10000)
        first = next(_rows(self.path, self.sheet.currentData()), ())
        self.header.setValue(0 if not catalog and any(marking_code(cell)[1] for cell in first) else 1)
        self.header.setSpecialValueText("Без заголовков")
        form.addRow("Строка заголовков", self.header)
        self.code = QComboBox()
        self.key = QComboBox()
        self.key_type = QComboBox()
        self.key_type.addItem("GTIN", "gtin")
        self.key_type.addItem("Внешний штрихкод производителя", "external")
        if catalog:
            form.addRow("Сопоставить товары по", self.key_type)
        else:
            form.addRow("Код маркировки", self.code)
        form.addRow("Столбец ключа" if catalog else "Внешний штрихкод (если есть)", self.key)
        self.catalog_defaults = {}
        if catalog:
            for name, label in (("importer", "Импортёр по умолчанию"), ("exp_date", "Срок годности по умолчанию")):
                entry = QLineEdit()
                self.catalog_defaults[name] = entry
                form.addRow(label, entry)
        layout.addWidget(QLabel("Укажите имена полей шаблона. Пустые имена пропускаются."))
        self.preview = QTableWidget()
        self.preview.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        layout.addWidget(self.preview)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Ok).setText("Применить сопоставление")
        self.standard_catalog = False
        if catalog and Path(path).suffix.lower() != ".csv":
            standard = self.buttons.addButton("По заголовкам на всех листах", QDialogButtonBox.ActionRole)
            standard.clicked.connect(self._accept_standard_catalog)
        layout.addWidget(self.buttons)
        self.buttons.accepted.connect(self._accept_mapping)
        self.buttons.rejected.connect(self.reject)
        self.sheet.currentIndexChanged.connect(self._refresh)
        self.header.valueChanged.connect(self._refresh)
        self._refresh()

    def _refresh(self):
        from product_catalog import ALIASES, normalize_field_key
        from PySide6.QtCore import Qt
        header = self.header.value()
        items = list(islice(_rows(self.path, self.sheet.currentData()), max(0, header - 1), max(0, header - 1) + 25))
        labels = items.pop(0) if header and items else ()
        width = max((len(row) for row in [labels, *items]), default=0)
        self.preview.setRowCount(1 + min(7, len(items)))
        self.preview.setColumnCount(width)
        self.preview.setVerticalHeaderLabels(["Поле шаблона", *[str(i + 1) for i in range(min(7, len(items)))]])
        self.code.clear()
        self.key.clear()
        self.code.addItem("Выберите столбец", None)
        self.key.addItem("Выберите столбец" if self.catalog else "Нет", None)
        found_key = None
        names = []
        aliases = dict(ALIASES, состав="composition", заказ="order", партия="order")
        for index in range(width):
            name = _text(labels[index]) if index < len(labels) else ""
            caption = f"{index + 1} · {name}" if name else f"Столбец {index + 1}"
            self.code.addItem(caption, index)
            self.key.addItem(caption, index)
            if aliases.get(name.lower()) == "gtin" and found_key is None:
                found_key = index
            key = aliases.get(name.lower(), normalize_field_key(name))
            if key in ("gtin", "код_маркировки", "code", "shk", "sn", "serial"):
                key = ""
            original, number = key, 2
            while key and key in names:
                key = f"{original}_{number}"
                number += 1
            names.append(key)
            self.preview.setItem(0, index, QTableWidgetItem(key))
            for row_index, row in enumerate(items[:7], 1):
                item = QTableWidgetItem(_text(row[index]) if index < len(row) else "")
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
                self.preview.setItem(row_index, index, item)
        self.preview.setHorizontalHeaderLabels([self.code.itemText(i + 1) for i in range(width)])
        suggested = _suggest_code(items, width)
        if suggested is not None:
            self.code.setCurrentIndex(self.code.findData(suggested))
            self.preview.item(0, suggested).setText("")
        if self.catalog and found_key is not None:
            self.key.setCurrentIndex(self.key.findData(found_key))

    def _accept_standard_catalog(self):
        self.standard_catalog = True
        self.accept()

    def _accept_mapping(self):
        from product_catalog import normalize_field_key
        code, key = self.code.currentData(), self.key.currentData()
        if (self.catalog and key is None) or (not self.catalog and code is None):
            message = ("Выберите столбец с ключом." if self.catalog else
                       "Выберите столбец с кодами маркировки. Для файла с данными товаров используйте импорт каталога.")
            QMessageBox.warning(self, "Сопоставление", message)
            return
        if code is not None and code == key:
            QMessageBox.warning(self, "Сопоставление", "Код маркировки и внешний штрихкод должны быть в разных столбцах.")
            return
        fields = {
            i: normalize_field_key(self.preview.item(0, i).text())
            for i in range(self.preview.columnCount()) if i not in (code, key)
        }
        values = [name for name in fields.values() if name]
        if len(set(values)) != len(values):
            QMessageBox.warning(self, "Сопоставление", "Имена полей должны быть уникальными.")
            return
        if set(values) & {"gtin", "code", "sn", "serial", "shk"}:
            QMessageBox.warning(self, "Сопоставление", "GTIN, ШК и серийный номер заполняются из данных кода.")
            return
        self.mapping = (self.sheet.currentData(), self.header.value(), code, key, fields)
        self.accept()

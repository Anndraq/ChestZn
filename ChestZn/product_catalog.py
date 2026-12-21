"""Данные товаров из Excel, связанные с кодами ЧЗ по нормализованному GTIN."""
import json
import re
from datetime import date, datetime

ALIASES = {
    'barcode':'gtin', 'шк':'gtin', 'gtin':'gtin', 'штрихкод':'gtin',
    'art':'model', 'артикул':'model', 'model':'name_ru',
    'наименование':'name_ru', 'наименование товара':'name_ru', 'название':'name_ru',
    'size':'size', 'размер':'size', 'color':'color', 'цвет':'color',
    'импортер':'importer', 'импортёр':'importer', 'срок годности':'exp_date',
}

def normalize_field_key(value):
    """Одинаково приводит заголовок Excel и имя поля в редакторе шаблона."""
    text = str(value or '').strip().lower()
    text = re.sub(r'[^\w]+', '_', text, flags=re.UNICODE).strip('_')
    return text

def excel_cell_value(cell):
    """Keep only leading zeros explicitly declared by a simple numeric mask."""
    value = cell.value
    if (type(value) is int or type(value) is float and value.is_integer()) and value >= 0:
        mask = cell.number_format or ""
        if re.fullmatch(r"0{2,}", mask):
            return str(int(value)).zfill(len(mask))
    return value


def unique_field_keys(keys):
    """Give repeated headers unused keys without stealing explicit suffixes."""
    reserved = set(keys)
    used = set()
    for key in keys:
        if not key:
            yield ""
            continue
        candidate, index = key, 2
        while candidate in used:
            candidate = f"{key}_{index}"
            index += 1
            while candidate in reserved:
                candidate = f"{key}_{index}"
                index += 1
        used.add(candidate)
        yield candidate


def normalize_gtin(value):
    if isinstance(value, float) and value.is_integer(): value = int(value)
    value = str(value or '').strip()
    return value.zfill(14) if value.isdigit() and len(value) in (8,12,13,14) else ''

def ensure_table(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS product_catalog (gtin TEXT PRIMARY KEY, fields_json TEXT NOT NULL)')

def save_fields(conn, gtin, fields):
    gtin = normalize_gtin(gtin)
    if not gtin: return
    ensure_table(conn)
    old = conn.execute('SELECT fields_json FROM product_catalog WHERE gtin=?',(gtin,)).fetchone()
    merged = json.loads(old[0]) if old else {}
    merged.update({k:str(v).strip() for k,v in fields.items() if v is not None and str(v).strip()})
    conn.execute('INSERT OR REPLACE INTO product_catalog VALUES (?,?)',(gtin,json.dumps(merged,ensure_ascii=False)))

def load_fields(gtin):
    import db
    with db.get_conn() as conn:
        ensure_table(conn)
        row = conn.execute('SELECT fields_json FROM product_catalog WHERE gtin=?',(normalize_gtin(gtin),)).fetchone()
    return json.loads(row[0]) if row else {}

def parse_catalog(path):
    import openpyxl
    wb = openpyxl.load_workbook(path,read_only=True,data_only=True)
    products = {}
    try:
        for ws in wb:
            columns = None
            for index,cells in enumerate(ws.iter_rows(),1):
                row = [excel_cell_value(cell) for cell in cells]
                if columns is None:
                    headers = [str(c or '').strip().lower() for c in row]
                    base_keys = [ALIASES.get(h, normalize_field_key(h)) for h in headers]
                    keys = list(unique_field_keys(base_keys))
                    if index <= 30 and 'gtin' in keys:
                        columns = keys
                    continue
                fields = {}
                for key,value in zip(columns,row):
                    if not key or value is None: continue
                    if isinstance(value,(date,datetime)): value=value.strftime('%d.%m.%Y')
                    elif isinstance(value,float) and value.is_integer(): value=int(value)
                    text = str(value).strip()
                    if text:
                        fields.setdefault(key, text)
                gtin=normalize_gtin(fields.pop('gtin',''))
                if gtin:
                    # Для каждого поля оставляем первое непустое значение в порядке листов и строк.
                    target=products.setdefault(gtin,{})
                    for key,value in fields.items(): target.setdefault(key,value)
    finally: wb.close()
    return products

def import_catalog(path, defaults=None):
    import db
    products=parse_catalog(path)
    if not products: raise ValueError('Не найден столбец Barcode, ШК или GTIN с данными товаров')
    with db.get_conn() as conn:
        for gtin,fields in products.items():
            save_fields(conn,gtin,dict(defaults or {},**fields))
    return len(products)

def enrich_codes(codes):
    cache={}
    for item in codes:
        if not isinstance(item,dict): continue
        gtin=normalize_gtin(item.get('gtin'))
        if gtin not in cache: cache[gtin]=load_fields(gtin)
        if cache[gtin]: item['label_fields']=dict(cache[gtin],**item.get('label_fields',{}))

def import_selected_catalog(parent, path):
    from PySide6.QtWidgets import QDialog, QMessageBox
    from supplier_import import MappingDialog, mapped_rows
    import db

    try:
        dialog = MappingDialog(parent, path, catalog=True)
        if dialog.exec() != QDialog.Accepted:
            return 0
        defaults = {name: entry.text() for name, entry in dialog.catalog_defaults.items()}
        if dialog.standard_catalog:
            count = import_catalog(path, defaults)
            QMessageBox.information(parent, "Данные товаров", f"Загружено товаров: {count}.")
            return count
        records, skipped = mapped_rows(path, *dialog.mapping)
        imported = set()
        with db.get_conn() as conn:
            links = dict(conn.execute("SELECT foreign_gtin,cz_gtin FROM gtin_map")) if dialog.key_type.currentData() == "external" else None
            for row in records:
                source_key = row["external_key"]
                gtin = normalize_gtin(links.get(source_key)) if links is not None else normalize_gtin(source_key)
                if not gtin:
                    skipped += 1
                    continue
                fields = {key: value for key, value in row["label_fields"].items() if value}
                save_fields(conn, gtin, dict(defaults, **fields))
                imported.add(gtin)
        QMessageBox.information(parent, "Данные товаров",
                                f"Загружено товаров: {len(imported)}. Строк пропущено: {skipped}.")
        return len(imported)
    except Exception as exc:
        QMessageBox.warning(parent, "Ошибка импорта", str(exc))
        return 0


def import_dialog(parent):
    from PySide6.QtWidgets import QFileDialog
    path, _ = QFileDialog.getOpenFileName(parent, "Данные товаров из файла", "", "Excel и CSV (*.xlsx *.xlsm *.csv)")
    return import_selected_catalog(parent, path) if path else 0

"""
Парсер файлов ЦРПТ (.xlsx) для импорта кодов «Честного знака».

Формат файла «КМ для поставщика»:
  Лист 1 «Лист_1»:
    A: Ключ
    B: GTIN
    C: Артикул
    D: Размер
    E: Цвет
    F: Код маркировки
    G: Длина ключа
    H: Заказ

Код маркировки имеет структуру GS1:
  01<GTIN(14)>21<SN><GS>91<verify><GS>92<crypto>

где <GS> — символ \x1d (Group Separator).
В Excel он показан как _x001D_ или похожим escape.
"""
import re
from pathlib import Path

try:
    import openpyxl
    _HAS_OPENPYXL = True
except ImportError:
    _HAS_OPENPYXL = False


# ==========================================================
# Парсер кода ЧЗ
# ==========================================================
class MixedOrdersError(ValueError):
    """One supplier import may contain only one order."""


def resolve_import_order(orders, fallback):
    """Ignore blank cells; preserve the only nonblank order, or use the file name."""
    names = set()
    for value in orders:
        name = str(value).strip() if value is not None else ""
        if name:
            names.add(name)
            if len(names) > 1:
                raise MixedOrdersError(
                    "В файле несколько заказов. Разделите его: один заказ в каждом файле."
                )
    return next(iter(names), fallback)


def parse_cz_code(raw: str) -> dict:
    """
    Разобрать код ЧЗ.
    Возвращает {gtin, sn, verify, crypto} или пустые поля.

    Поддерживает разделители:
    - \x1d (реальный GS)
    - _x001D_ (escape от Excel)
    - просто склеенные AI (без разделителей)
    """
    empty = {"gtin": None, "sn": None, "verify": None, "crypto": None}
    if not raw:
        return empty
    text = re.sub(r"_x001d_", "\x1d", str(raw), flags=re.IGNORECASE)
    text = text.strip(" \t\r\n").removeprefix("]d2").lstrip("\x1d")
    if text.startswith("(01)"):
        m = re.match(r"^\(01\)([0-9]{14})\(21\)(.+?)(?=\(91\)|\(92\)|$)", text)
        if m:
            gtin, sn = m.groups()
            return dict(empty, gtin=gtin, sn=sn if _valid_serial(sn) else None)
        return empty

    m = re.fullmatch(r"01([0-9]{14})(?:21(.*))?", text, re.DOTALL)
    if not m:
        return empty
    gtin, body = m.groups()
    sn, separator, tail = (body or "").partition("\x1d")
    verify = crypto = None
    if separator:
        first, inner_sep, second = tail.partition("\x1d")
        if inner_sep and first.startswith("91") and second.startswith("92"):
            # Both boundaries are explicit: any 91/92 digits in the fields are literal.
            verify, crypto = first[2:] or None, second[2:] or None
        elif not inner_sep and first.startswith("91"):
            # Known export with only the first GS (apparel, four-character field 91).
            packed_tail = re.fullmatch(r"91(.{4})92(.+)", first)
            if packed_tail:
                verify, crypto = packed_tail.groups()
        elif not inner_sep and first.startswith("92"):
            # Known export with only the second GS and fixed serial/field lengths.
            packed_head = re.fullmatch(r"(.{13})91(.{4})", sn)
            if packed_head:
                sn, verify = packed_head.groups()
            crypto = first[2:] or None
    elif not _valid_serial(sn):
        # A complete short (21) is a serial, even if it contains digits 91/92.
        # An undelimited tail is recognized only for the known fixed-length export.
        packed = re.fullmatch(r"(.{13})91(.{4})92(.+)", sn)
        if packed:
            sn, verify, crypto = packed.groups()

    if not _valid_serial(sn):
        return dict(empty, gtin=gtin)
    return {"gtin": gtin, "sn": sn, "verify": verify, "crypto": crypto}


def _valid_serial(value):
    return bool(value.strip()) and len(value) <= 20 and all(ord(char) >= 32 for char in value)


# ==========================================================
# Парсер xlsx
# ==========================================================
def _find_header_row(ws) -> tuple:
    """
    Найти строку заголовков.
    Возвращает (row_index, {имя_колонки: индекс}).
    """
    expected = {"gtin", "код маркировки", "артикул", "заказ"}
    for i, row in enumerate(ws.iter_rows(min_row=1, max_row=10,
                                          values_only=True), start=1):
        if not row:
            continue
        headers = {}
        for j, cell in enumerate(row):
            if cell is None:
                continue
            key = str(cell).strip().lower()
            headers[key] = j
        # Если есть GTIN и Код маркировки — считаем это заголовком
        if "gtin" in headers and "код маркировки" in headers:
            return i, headers
    return None, None


def parse_xlsx(path: str) -> list:
    """
    Прочитать xlsx от ЦРПТ (Лист 1).
    Возвращает список словарей:
      {gtin, code, sn, article, size, color, order, raw}
    """
    if not _HAS_OPENPYXL:
        raise RuntimeError(
            "Не установлен openpyxl.\n"
            "Выполните: pip install openpyxl"
        )

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Файл не найден: {path}")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)

    # Выбираем первый лист (обычно «Лист_1»)
    ws = None
    for name in wb.sheetnames:
        if name.lower().startswith("лист"):
            ws = wb[name]
            break
    if ws is None:
        ws = wb[wb.sheetnames[0]]

    header_idx, headers = _find_header_row(ws)
    if header_idx is None:
        wb.close()
        raise ValueError(
            "Не найдены заголовки «GTIN» и «Код маркировки» на первом листе"
        )

    # Индексы колонок
    col = {
        "gtin":   headers.get("gtin"),
        "code":   headers.get("код маркировки"),
        "article": headers.get("артикул"),
        "size":   headers.get("размер"),
        "color":  headers.get("цвет"),
        "order":  headers.get("заказ"),
        "key":    headers.get("ключ"),
    }

    rows, orders = [], []
    for row in ws.iter_rows(min_row=header_idx + 1, values_only=True):
        if not row or not any(row):
            continue

        def get(name):
            idx = col.get(name)
            if idx is None or idx >= len(row):
                return None
            return row[idx]

        raw_code = get("code")
        if not raw_code:
            continue

        order = get("order")
        orders.append(order)
        raw_code = str(raw_code).strip()
        parsed = parse_cz_code(raw_code)

        gtin = parsed["gtin"]
        if not gtin or not parsed["sn"]:
            continue

        rows.append({
            "gtin":    gtin,
            "code":    raw_code,
            "sn":      parsed["sn"] or "—",
            "verify":  parsed["verify"],
            "crypto":  parsed["crypto"],
            "article": str(get("article") or "").strip() or None,
            "size":    str(get("size") or "").strip() or None,
            "color":   str(get("color") or "").strip() or None,
            "order":   (str(order).strip() or None) if order is not None else None,
        })

    wb.close()

    # Check all marking rows, even ones skipped for an invalid code.
    resolve_import_order(orders, p.stem)

    return rows


# ==========================================================
# CLI для проверки
# ==========================================================
if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("Использование: python cz_import.py <файл.xlsx>")
        sys.exit(1)

    try:
        data = parse_xlsx(sys.argv[1])
    except Exception as e:
        print(f"Ошибка: {e}")
        sys.exit(1)

    print(f"Прочитано строк: {len(data)}")

    # Группировка по GTIN
    from collections import Counter
    gtins = Counter(r["gtin"] for r in data)
    print(f"Уникальных GTIN: {len(gtins)}")
    for g, c in gtins.most_common():
        print(f"  {g}: {c}")

    # Заказы
    orders = set(r["order"] for r in data if r["order"])
    print(f"Заказы: {', '.join(orders)}")

    # Пример первой строки
    if data:
        r = data[0]
        print()
        print("Пример первой строки:")
        print(f"  GTIN:    {r['gtin']}")
        print(f"  SN:      {r['sn']}")
        print(f"  Артикул: {r['article']}")
        print(f"  Размер:  {r['size']}")
        print(f"  Цвет:    {r['color']}")
        print(f"  Заказ:   {r['order']}")
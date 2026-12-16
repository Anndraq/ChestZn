"""Локальный учёт палет, связанных с напечатанными товарными DataMatrix."""
import json
from secrets import randbelow

import db


def batch_key(point, name, package_id, gtin):
    return ("package:" + package_id) if package_id else "legacy:" + json.dumps([point, name, gtin], ensure_ascii=False)


def configure(key, name, capacity, config):
    from print_jobs import printer_target

    if capacity < 1 or not printer_target(config):
        raise ValueError("Укажите количество товаров и принтер палет.")
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM pallet_batches WHERE batch_key=?", (key,)).fetchone()
        if current:
            if current["closed_at"]:
                raise ValueError("Эта партия уже закрыта.")
            group = current_pallet(conn, key)
            if group:
                raise ValueError("Закончите текущий паллет, чтобы изменить настройки следующего.")
            conn.execute("UPDATE pallet_batches SET capacity=?, printer_json=? WHERE batch_key=?",
                         (capacity, json.dumps(config), key))
        else:
            while True:
                prefix = f"{randbelow(10**12):012d}"
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO pallet_batches(batch_key, name, prefix, capacity, printer_json) "
                    "VALUES (?,?,?,?,?)", (key, name, prefix, capacity, json.dumps(config)),
                )
                if cursor.rowcount:
                    break


def current_pallet(conn, key):
    return conn.execute(
        "SELECT p.*, (SELECT COUNT(*) FROM pallet_contents AS c WHERE c.pallet_code=p.code) AS quantity "
        "FROM pallets AS p WHERE p.batch_key=? AND p.label_job_id IS NULL",
        (key,),
    ).fetchone()


def batch_state(key):
    with db.get_conn() as conn:
        batch = conn.execute("SELECT * FROM pallet_batches WHERE batch_key=?", (key,)).fetchone()
        if not batch:
            return None
        group = current_pallet(conn, key)
        pending = _pending(conn, key)
        return dict(batch, quantity=group["quantity"] if group else 0,
                    pallet_code=group["code"] if group else None, pending=pending)


def _pending(conn, key):
    return conn.execute(
        "SELECT COUNT(*) FROM scan_events WHERE pallet_batch_key=? AND is_copy=0 "
        "AND status IN ('queued','printing','failed','uncertain')", (key,),
    ).fetchone()[0]


def add_printed_product(conn, job):
    """Вызывать из транзакции подтверждения товарной печати."""
    key = job["pallet_batch_key"]
    if not key:
        return
    batch = conn.execute("SELECT * FROM pallet_batches WHERE batch_key=?", (key,)).fetchone()
    if not batch:
        return
    group = current_pallet(conn, key)
    if group is None:
        sequence = conn.execute(
            "SELECT COALESCE(MAX(number),0)+1 FROM pallets WHERE batch_key=?", (key,),
        ).fetchone()[0]
        code = f"90{batch['prefix']}{sequence:06d}"
        conn.execute(
            "INSERT INTO pallets(code,batch_key,number,capacity) VALUES (?,?,?,?)",
            (code, key, sequence, batch["capacity"]),
        )
        group = current_pallet(conn, key)
    conn.execute("INSERT INTO pallet_contents(pallet_code,event_id) VALUES (?,?)", (group["code"], job["id"]))
    if group["quantity"] + 1 >= group["capacity"]:
        _seal(conn, batch, group, group["quantity"] + 1, job["point_id"])


def _seal(conn, batch, group, quantity, point):
    from print_jobs import enqueue

    job_id = "pallet:" + group["code"]
    config = json.loads(batch["printer_json"])
    config["group_label"] = {"number": group["number"], "quantity": quantity, "batch": batch["name"]}
    event = {"id": job_id, "scanner": "Палет", "operator": "", "batch_name": batch["name"],
             "package_id": "", "config": config}
    result = {"point": point, "code": group["code"], "gtin": "", "sn": group["code"], "barcode": group["code"]}
    enqueue(conn, event, result, is_copy=True)
    conn.execute("UPDATE pallets SET label_job_id=? WHERE code=?", (job_id, group["code"]))


def finish_pallet(key, point, *, close_batch=False, expected=None):
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        batch = conn.execute("SELECT * FROM pallet_batches WHERE batch_key=?", (key,)).fetchone()
        if not batch or batch["closed_at"]:
            raise ValueError("Нет открытой партии с учётом палет.")
        if _pending(conn, key):
            raise ValueError("Сначала завершите товарные задания в «Заданиях печати».")
        group = current_pallet(conn, key)
        actual = (group["code"], group["quantity"]) if group else (None, 0)
        if expected is not None and actual != expected:
            raise ValueError("Состав палета изменился. Проверьте количество и подтвердите ещё раз.")
        if group:
            _seal(conn, batch, group, group["quantity"], point)
        if close_batch:
            conn.execute("UPDATE pallet_batches SET closed_at=datetime('now','localtime') WHERE batch_key=?", (key,))
        return group["quantity"] if group else 0


def history(search=""):
    search = search.removeprefix("]C0")
    with db.get_conn() as conn:
        pattern = f"%{search}%"
        return [dict(row) for row in conn.execute(
            "SELECT p.code, p.number, b.name, b.closed_at, COALESCE(j.status,'open') AS status, "
            "(SELECT COUNT(*) FROM pallet_contents WHERE pallet_code=p.code) AS quantity "
            "FROM pallets p JOIN pallet_batches b ON b.batch_key=p.batch_key "
            "LEFT JOIN scan_events j ON j.id=p.label_job_id "
            "WHERE p.code LIKE ? OR b.name LIKE ? OR EXISTS "
            "(SELECT 1 FROM pallet_contents c JOIN scan_events s ON s.id=c.event_id "
            "WHERE c.pallet_code=p.code AND (s.sn LIKE ? OR s.cz_code LIKE ?)) ORDER BY p.rowid DESC",
            (pattern, pattern, pattern, pattern),
        )]


def is_pallet_code(code):
    return len(code) == 20 and code.startswith("90") and code.isascii() and code.isdigit()


def lookup(code):
    if not is_pallet_code(code):
        return None
    with db.get_conn() as conn:
        return conn.execute(
            "SELECT p.number, b.name FROM pallets p JOIN pallet_batches b ON b.batch_key=p.batch_key WHERE p.code=?",
            (code,),
        ).fetchone()


def contents(code):
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT s.sn,s.cz_code,s.scanner_id,s.printer_id,s.operator,s.printed_at "
            "FROM pallet_contents c JOIN scan_events s ON s.id=c.event_id "
            "WHERE c.pallet_code=? ORDER BY c.rowid", (code,),
        )]


# Code 128: widths of alternating bars and spaces, indexed by codeword.
_CODE128 = """
212222 222122 222221 121223 121322 131222 122213 122312 132212 221213
221312 231212 112232 122132 122231 113222 123122 123221 223211 221132
221231 213212 223112 312131 311222 321122 321221 312212 322112 322211
212123 212321 232121 111323 131123 131321 112313 132113 132311 211313
231113 231311 112133 112331 132131 113123 113321 133121 313121 211331
231131 213113 213311 213131 311123 311321 331121 312113 312311 332111
314111 221411 431111 111224 111422 121124 121421 141122 141221 112214
112412 122114 122411 142112 142211 241211 221114 413111 241112 134111
111242 121142 121241 114212 124112 124211 411212 421112 421211 212141
214121 412121 111143 111341 131141 114113 114311 411113 411311 113141
114131 311141 411131 211412 211214 211232 2331112
""".split()


def label_image(code, section, label):
    from PySide6.QtCore import Qt, QRect
    from PySide6.QtGui import QImage, QPainter, QFont, QFontMetrics

    if not code.isascii() or not code.isdigit() or len(code) % 2:
        raise ValueError("Некорректный номер палета.")
    digits = [int(code[i:i+2]) for i in range(0, len(code), 2)]
    checksum = (105 + sum(index * value for index, value in enumerate(digits, 1))) % 103
    patterns = [_CODE128[item] for item in [105, *digits, checksum, 106]]
    dpi = section["dpi"]
    width = round(section["w"] * dpi / 25.4)
    height = round(section["h"] * dpi / 25.4)
    units = sum(int(bar) for pattern in patterns for bar in pattern)
    module = width // (units + 20)
    if module < 2 or height < 130:
        raise ValueError("Выберите этикетку большего размера для штрихкода палета.")
    image = QImage(width, height, QImage.Format_RGB32)
    image.fill(Qt.white)
    painter = QPainter(image)
    try:
        font = QFont()
        font.setPixelSize(max(16, round(dpi / 10)))
        painter.setFont(font)
        x = (width - units * module) // 2
        top = int(height * 0.31)
        for pattern in patterns:
            for index, bar in enumerate(pattern):
                bar_width = int(bar) * module
                if index % 2 == 0:
                    painter.fillRect(x, top, bar_width, int(height * 0.36), Qt.black)
                x += bar_width
        heading = f"Палета №{label['number']} · {label['quantity']} шт."
        order = QFontMetrics(font).elidedText(label["batch"], Qt.ElideRight, width - 12)
        for text, y in ((heading, 0), (order, int(height * 0.14)), (code, int(height * 0.68))):
            painter.drawText(QRect(0, y, width, int(height * 0.15)), Qt.AlignCenter, text)
    finally:
        painter.end()
    return image

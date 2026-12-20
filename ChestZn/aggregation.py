"""Локальный учёт палет, связанных с напечатанными товарными DataMatrix."""
import json
from secrets import randbelow

import db


def batch_key(point, name, package_id, gtin):
    return ("package:" + package_id) if package_id else "legacy:" + json.dumps([point, name, gtin], ensure_ascii=False)


def _profile(conn, point):
    if not point:
        return None
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("pallet_label:" + point,)).fetchone()
    return json.loads(row[0]) if row else None


def label_profile(point):
    with db.get_conn() as conn:
        return _profile(conn, point)


def save_label_profile(point, config):
    from print_jobs import printer_target

    if not point or not printer_target(config):
        raise ValueError("Сначала выберите точку и принтер палетных этикеток.")
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO meta(key,value) VALUES (?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            ("pallet_label:" + point, json.dumps(config, ensure_ascii=False)),
        )


_PALLET_HIGHWATER_PREFIX = "pallet_highwater:"


def _reserve_pallet_number(conn, key, prefix):
    """Allocate above existing and restored high-water marks, in the print transaction."""
    meta_key = _PALLET_HIGHWATER_PREFIX + prefix
    row = conn.execute("SELECT value FROM meta WHERE key=?", (meta_key,)).fetchone()
    restored = int(row[0]) if row else 0
    in_history = conn.execute(
        "SELECT COALESCE(MAX(number),0) FROM pallets WHERE batch_key=?", (key,),
    ).fetchone()[0]
    number = max(restored, in_history) + 1
    conn.execute(
        "INSERT INTO meta(key,value) VALUES (?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (meta_key, str(number)),
    )
    return number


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
                # A restored snapshot may not contain the order that previously used this prefix.
                if conn.execute("SELECT 1 FROM meta WHERE key=?", (_PALLET_HIGHWATER_PREFIX + prefix,)).fetchone():
                    continue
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
        sequence = _reserve_pallet_number(conn, key, batch["prefix"])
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
    config = _profile(conn, point) or json.loads(batch["printer_json"])
    config["group_label"] = {
        "number": group["number"], "quantity": quantity, "batch": batch["name"],
        "show_order": config.get("show_order", True),
        "show_barcode": config.get("show_barcode", True),
        "dedicated": bool(config.get("dedicated")),
    }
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


def reopen_batch(key):
    """Продолжить партию со следующего палета, сохранив закрытые палеты."""
    with db.get_conn() as conn:
        updated = conn.execute(
            "UPDATE pallet_batches SET closed_at=NULL WHERE batch_key=? AND closed_at IS NOT NULL",
            (key,),
        )
        if not updated.rowcount:
            raise ValueError("Выбранная партия уже открыта или не найдена.")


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
    """Одна растровая этикетка для предпросмотра и всех поддерживаемых принтеров."""
    from PySide6.QtCore import Qt, QRect
    from PySide6.QtGui import QImage, QPainter, QFont, QFontMetrics

    if not code.isascii() or not code.isdigit() or len(code) % 2:
        raise ValueError("Некорректный номер палета.")
    dpi = int(section["dpi"])
    width = round(float(section["w"]) * dpi / 25.4)
    height = round(float(section["h"]) * dpi / 25.4)
    if dpi <= 0 or min(width, height) <= 0 or width * height > 24_000_000:
        raise ValueError("Недопустимый размер или разрешение этикетки палета.")

    # Бар с целым числом точек на модуль; не меньше десяти модулей тишины с каждой стороны.
    show_barcode = label.get("show_barcode", True)
    patterns = []
    if show_barcode:
        digits = [int(code[i:i + 2]) for i in range(0, len(code), 2)]
        checksum = (105 + sum(i * n for i, n in enumerate(digits, 1))) % 103
        patterns = [_CODE128[i] for i in [105, *digits, checksum, 106]]
        units = sum(int(n) for pattern in patterns for n in pattern)
        module = width // (units + 20)
        if module < 2:
            raise ValueError("Этикетка слишком узкая для штрихкода палета.")

    order = str(label.get("batch") or "").strip() if label.get("show_order", True) else ""
    lines = [
        (f"Палет №{label['number']} собран.", 4.8, True),
        (f"Количество — {label['quantity']} штук.", 4.0, False),
    ]
    if order:
        lines.append((f"Заказ: {order}", 3.0, False))
    padding = max(2, round(dpi * .8 / 25.4))
    gap = max(1, round(dpi * .4 / 25.4))
    blocks = len(lines) + (2 if patterns else 0)
    usable_height = height - 2 * padding - (blocks - 1) * gap
    bar_height = max(round(dpi * 7 / 25.4), round(usable_height * .35)) if patterns else 0
    weights = [line[1] for line in lines] + ([2.8] if patterns else [])
    text_height = usable_height - bar_height
    text_width = width - 2 * padding
    if text_height <= 0 or text_width <= 0:
        raise ValueError("Этикетка палета слишком мала для выбранных полей.")

    image = QImage(width, height, QImage.Format_RGB32)
    if image.isNull():
        raise ValueError("Не удалось создать изображение этикетки палета.")
    image.fill(Qt.white)
    painter = QPainter(image)
    try:
        painter.setPen(Qt.black)
        y = padding
        def draw_line(text, mm, bold=False, shorten=False):
            nonlocal y
            line_height = int(text_height * mm / sum(weights))
            font = QFont()
            font.setBold(bold)
            min_px = max(9, round(dpi * 1.5 / 25.4))
            max_px = max(min_px, min(line_height, round(dpi * mm / 25.4)))
            for px in range(max_px, min_px - 1, -1):
                font.setPixelSize(px)
                metrics = QFontMetrics(font, image)
                if metrics.height() <= line_height and (shorten or metrics.horizontalAdvance(text) <= text_width):
                    if shorten:
                        text = metrics.elidedText(text, Qt.ElideRight, text_width)
                    painter.setFont(font)
                    painter.drawText(QRect(padding, y, text_width, line_height), Qt.AlignCenter, text)
                    y += line_height + gap
                    return
            raise ValueError("Этикетка палета слишком мала: текст не помещается. Увеличьте размер.")

        for i, (text, mm, bold) in enumerate(lines):
            draw_line(text, mm, bold, shorten=(i == 2))
        if patterns:
            x = (width - units * module) // 2
            for pattern in patterns:
                for i, n in enumerate(pattern):
                    bar_width = int(n) * module
                    if i % 2 == 0:
                        painter.fillRect(x, y, bar_width, bar_height, Qt.black)
                    x += bar_width
            y += bar_height + gap
            draw_line(code, weights[-1])
    finally:
        painter.end()
    return image

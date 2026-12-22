"""Сканеры и закреплённые принтеры Dotmark.

COM, Bluetooth SPP и TCP передают каждый считанный штрихкод с ID события и поста.
Клавиатурный USB-HID использует поле оператора. Резерв кода и задание печати
сохраняются в одной транзакции; очереди разных принтеров исполняются независимо.
"""

import sys
import time
import re
import json
import os
import socket
from copy import copy
from tempfile import NamedTemporaryFile
import logging
import threading
from uuid import uuid4
import print_jobs
import scan_reporting
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

logger = logging.getLogger("Dotmark.Engine")

try:
    from PySide6.QtCore import QObject, QThread, Signal, QRunnable, QThreadPool, Slot, QTimer, QEvent, Qt
    from PySide6.QtWidgets import QApplication, QMessageBox, QLineEdit, QWidget
    PYSIDE_AVAILABLE = True
except ImportError:
    PYSIDE_AVAILABLE = False
    QApplication = None
    QMessageBox = None
    QLineEdit = None
    QWidget = None
    QEvent = None
    Qt = None
    class QObject:
        def __init__(self, parent=None):
            self._parent = parent
        def parent(self):
            return getattr(self, "_parent", None)
    class Signal:
        def __init__(self, *types): self._callbacks = []
        def connect(self, cb): self._callbacks.append(cb)
        def emit(self, *args):
            for cb in self._callbacks:
                try: cb(*args)
                except Exception as e: logger.error("Signal callback error: %s", e)
    def Slot(*types):
        return lambda f: f
    class QThread(threading.Thread):
        def __init__(self, parent=None):
            super().__init__()
            self.daemon = True
    class QRunnable: pass
    class QThreadPool:
        @staticmethod
        def globalInstance(): return QThreadPool()
        def start(self, runnable):
            t = threading.Thread(target=runnable.run, daemon=True)
            t.start()
    class QTimer:
        def __init__(self, parent=None): pass
        def setSingleShot(self, val): pass
        def setInterval(self, ms): pass
        def start(self, *args): pass
        def stop(self): pass
        @property
        def timeout(self): return Signal()
        @staticmethod
        def singleShot(ms, cb):
            cb()

try:
    import serial
    SERIAL_AVAILABLE = True
except ImportError:
    serial = None
    SERIAL_AVAILABLE = False


# Глобальное состояние маршрутизатора и резолвера ШК -> ЧЗ
_LAST_ACTIVE_SCANNER_KEY: Optional[str] = None
_PRINT_ROUTER_INSTALLED: bool = False
_BARCODE_RESOLVER_INSTALLED: bool = False
_GLOBAL_EVENT_FILTER_INSTALLED: bool = False
_GLOBAL_EVENT_FILTER_OBJ: Optional[Any] = None
_ENGINE_INSTANCE: Optional["WorkstationEngine"] = None
_DB_CLAIM_LOCK = threading.Lock()

_LAST_SCAN_ERROR_INFO: Optional[str] = None
_LAST_SCAN_ERROR_CODE: Optional[str] = None
_LAST_SCAN_ERROR_TS: float = 0.0
_LAST_ERROR_DIALOG_TS: float = 0.0

# Константа тестовой печати из AdminWindow (разрешена без списания из пула)
_ADMIN_TEST_PRINT_MARKER = "SN00000001\x1d91TEST\x1d92SAMPLE01"


def _local_device_config() -> Path:
    return Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "devices_config.json"


def _resolve_config_path(config_path: str = "devices_config.json") -> Path:
    """Use settings for this Windows profile, not a repository sample."""
    path = Path(config_path)
    return path if path != Path("devices_config.json") else _local_device_config()


def load_scanner_bindings(config_path: str = "devices_config.json") -> Dict[str, str]:
    path = _resolve_config_path(config_path)
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    bindings = {
        str(pair["scanner_port"]).strip().upper(): str(pair.get("printer_name") or "").strip()
        for pair in (data.get("pairs") or []) if pair.get("scanner_port")
    }
    bindings.update({
        str(key).strip().upper(): str(printer or "").strip()
        for key, printer in (data.get("bindings") or {}).items()
    })
    return bindings


def load_device_config() -> Dict[str, Any]:
    path = _resolve_config_path()
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _write_device_config(data) -> None:
    target = _local_device_config()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            json.dump(data, tmp, ensure_ascii=False, indent=2)
        tmp_path.replace(target)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def save_hid_scanner(scanner_key: str) -> str:
    data = load_device_config()
    devices = data.setdefault("hid_scanners", {})
    if scanner_key not in devices:
        devices[scanner_key] = f"USB-HID сканер {len(devices) + 1}"
        _write_device_config(data)
    return devices[scanner_key]


def forget_hid_scanner(scanner_key: str) -> None:
    data = load_device_config()
    for section in ("hid_scanners", "bindings", "bindings_operators"):
        (data.get(section) or {}).pop(scanner_key, None)
    _write_device_config(data)


def _printer_identities(config):
    """Identify the Windows queue and, when configured, the TCP destination."""
    names = set()
    name = str(config.get("printer_name") or config.get("name") or "").strip().casefold()
    if name:
        names.add(("queue", name))
    ip = str(config.get("printer_ip") or config.get("ip") or "").strip().casefold()
    if ip:
        port = config.get("printer_port") or config.get("port") or 9100
        names.add(("tcp", ip.strip("[]"), str(port).strip()))
    return names


def _configured_printer_routes(data):
    routes = {}
    for pair in data.get("pairs") or []:
        key = str(pair.get("scanner_port") or "").strip().upper()
        if key:
            routes[key] = dict(pair)
    for key, value in (data.get("bindings") or {}).items():
        key = str(key).strip().upper()
        name = str(value or "").strip()
        route = routes.get(key, {})
        if name.casefold() != str(route.get("printer_name") or "").strip().casefold() or not name:
            routes[key] = dict(route, printer_name=name, printer_ip="")
    return routes


def _printer_conflicts(routes, config, scanner_key=None):
    key = str(scanner_key or "").strip().upper()
    identities = _printer_identities(config)
    return sorted(scanner for scanner, route in routes.items()
                  if scanner != key and identities & _printer_identities(route))


def _conflict_message(config, conflicts):
    device = config.get("printer_name") or config.get("name") or config.get("printer_ip") or config.get("ip")
    return f"Принтер «{device}» уже привязан к другому посту: {', '.join(conflicts)}."


_DEVICE_BINDINGS_LOCK = threading.Lock()


def save_scanner_binding(scanner_key: str, printer_name: str) -> None:
    """Записать изменение одной пары, сохранив другие настройки постов."""
    scanner_key = scanner_key.strip().upper()
    printer_name = printer_name.strip()
    with _DEVICE_BINDINGS_LOCK:
        data = load_device_config()
        candidate = {"printer_name": printer_name}
        conflicts = set(_printer_conflicts(_configured_printer_routes(data), candidate, scanner_key))
        if _ENGINE_INSTANCE is not None:
            conflicts.update(_ENGINE_INSTANCE.printer_binding_conflicts(candidate, scanner_key))
        conflicts = sorted(conflicts)
        if printer_name and conflicts:
            raise ValueError(_conflict_message({"printer_name": printer_name}, conflicts))
        bindings = {
            str(key).strip().upper(): value for key, value in (data.get("bindings") or {}).items()
        }
        # Пустое значение хранит явное снятие привязки, в том числе для старых пар.
        bindings[scanner_key] = printer_name
        data["bindings"] = bindings
        _write_device_config(data)


def find_windows_printer(name: str) -> Optional[Dict[str, Any]]:
    """Найти конкретную очередь Windows по имени без подстановки соседнего принтера."""
    from device_discovery import detect_local_printers
    return next((
        printer for printer in detect_local_printers(connected_only=False)
        if str(printer.get("name") or "").strip().casefold() == name.casefold()
    ), None)


# ---------------------------------------------------------------------------
# 1. ЯДРО СРАВНЕНИЯ И СВЯЗЫВАНИЯ ШК -> ЧЕСТНЫЙ ЗНАК
# ---------------------------------------------------------------------------

def clean_scanned_barcode(raw_barcode: str) -> str:
    """
    Очищает сырую строку от сканера от переводов строк, пробелов по краям
    и AIM-префиксов сканера (]d2, ]C1, ]E0, ]Q3), сохраняя внутренние разделители GS (\\x1d).
    """
    if not raw_barcode:
        return ""
    s = str(raw_barcode).strip("\r\n\t ")
    if len(s) > 3 and s.startswith("]") and s[1:3] in ("d2", "d1", "C0", "C1", "E0", "E4", "I1", "Q3"):
        s = s[3:]
    s = s.replace("_x001D_", "\x1d").lstrip("\x1d")
    return s.strip()


def extract_gtin_candidates(raw_barcode: str) -> Dict[str, Any]:
    """
    Извлекает все возможные варианты GTIN и серийного номера (SN) из отсканированного ШК:
    - Линейные ШК товара: EAN-13 (13 цифр), GTIN-14 / ITF-14 (14 цифр), UPC-A (12 цифр), EAN-8 (8 цифр)
    - Скобочный GS1: (01)04607012345678(21)SN...
    - Бесскобочный GS1 / DataMatrix: 010460701234567821SN...
    - Произвольные внешние ШК / артикулы (для поиска в таблице gtin_map)
    НИКОГДА не подставляет фейковый демо-GTIN 04600123456782!
    """
    s = clean_scanned_barcode(raw_barcode)
    if not s or s.startswith("__UNKNOWN_SHK__:"):
        return {
            "clean": s,
            "candidates": [],
            "stripped_digits": [],
            "extracted_sn": None,
            "is_gs1": False,
        }

    candidates: List[str] = []
    extracted_sn: Optional[str] = None
    is_gs1 = False

    def _add_gtin_variants(g: str):
        g = g.strip()
        if not g:
            return
        if g not in candidates:
            candidates.append(g)
        if g.isdigit():
            g14 = g.zfill(14) if len(g) <= 14 else g
            if g14 not in candidates:
                candidates.append(g14)
            if len(g14) == 14 and g14.startswith("0"):
                g13 = g14[1:]
                if g13 not in candidates:
                    candidates.append(g13)
            g_no_zero = g.lstrip("0")
            if g_no_zero and g_no_zero not in candidates:
                candidates.append(g_no_zero)

    # 1. Скобочный формат GS1: (01)04607012345678(21)SN... или (01)4607012345678...
    m_bracket = re.search(r"\(01\)\s*(\d{8,14})(?:\s*\(21\)\s*([^\(\x1d\r\n]+))?", s)
    if m_bracket:
        is_gs1 = True
        _add_gtin_variants(m_bracket.group(1))
        if m_bracket.group(2):
            extracted_sn = m_bracket.group(2).strip()

    # 2. Бесскобочный формат GS1 DataMatrix: 01 + 14 цифр GTIN + 21 + SN
    if not is_gs1 and len(s) >= 18 and s.startswith("01") and s[2:16].isdigit() and s[16:18] == "21":
        is_gs1 = True
        _add_gtin_variants(s[2:16])
        rest = s[18:]
        sn_part = rest.split("\x1d")[0]
        if "\x1d" not in rest and len(sn_part) > 13:
            m_tail = re.match(r"^(.{6,20}?)(?:91[A-Za-z0-9]{4}|93[A-Za-z0-9]{4})", sn_part)
            if m_tail:
                sn_part = m_tail.group(1)
        extracted_sn = sn_part.strip()

    # 3. Бесскобочный GS1 с AI 01 в начале строки
    if not is_gs1:
        m01 = re.match(r"^01(\d{14})(?:21([^\x1d\r\n]+))?", s)
        if m01:
            is_gs1 = True
            _add_gtin_variants(m01.group(1))
            if m01.group(2):
                extracted_sn = m01.group(2).strip()

    # 4. Линейный цифровой ШК товара (EAN-13, GTIN-14, UPC-A, EAN-8)
    if s.isdigit() and 8 <= len(s) <= 14:
        _add_gtin_variants(s)

    # 5. Если в строке есть 13 или 14 цифр подряд
    if not candidates:
        m_digits = re.search(r"(\d{13,14})", s)
        if m_digits:
            _add_gtin_variants(m_digits.group(1))

    # 6. Всегда добавляем саму очищенную строку (для точного совпадения в gtin_map или pool_codes)
    if s not in candidates:
        candidates.append(s)

    stripped_digits: List[str] = []
    for c in candidates:
        if c.isdigit():
            st = c.lstrip("0")
            if st and st not in stripped_digits:
                stripped_digits.append(st)

    return {
        "clean": s,
        "candidates": candidates,
        "stripped_digits": stripped_digits,
        "extracted_sn": extracted_sn,
        "is_gs1": is_gs1,
    }


_SQLITE_INDEXES_CREATED = False


def _ensure_fast_sqlite_indexes(conn):
    """Готовит индексы для поиска кодов и внешних штрихкодов с ведущими нулями."""
    global _SQLITE_INDEXES_CREATED
    if _SQLITE_INDEXES_CREATED:
        return
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_codes_gtin_used ON pool_codes(gtin, used, assigned_point)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_free_gtin_package "
                     "ON pool_codes(LTRIM(TRIM(gtin), '0'), package_id) WHERE used = 0")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_codes_code ON pool_codes(code)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_gtin_map_normalized "
                     "ON gtin_map(LTRIM(TRIM(foreign_gtin), '0'))")
        _SQLITE_INDEXES_CREATED = True
    except Exception as exc:
        logger.warning("Не удалось создать индексы для сканирования: %s", exc)


_TABLE_COLUMNS_CACHE: Dict[str, List[str]] = {}


def _get_table_columns(conn, table_name: str) -> List[str]:
    """Мгновенное получение списка колонок таблицы SQLite с кэшированием в памяти."""
    if table_name in _TABLE_COLUMNS_CACHE:
        return _TABLE_COLUMNS_CACHE[table_name]
    try:
        rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        cols = [
            (r["name"] if isinstance(r, dict) or hasattr(r, "keys") else r[1])
            for r in rows
        ]
        if cols:
            _TABLE_COLUMNS_CACHE[table_name] = cols
        return cols
    except Exception:
        return []


def _gtin_filter(column, candidates, stripped_digits):
    """Одинаковое сравнение внешнего ШК и GTIN. Для цифр достаточно индекса без ведущих нулей."""
    parts = []
    params = []
    if any(not c.isdigit() or not c.lstrip("0") for c in candidates):
        placeholders = ",".join("?" for _ in candidates)
        parts.append(f"TRIM({column}) IN ({placeholders})")
        params.extend(candidates)
    if stripped_digits:
        placeholders = ",".join("?" for _ in stripped_digits)
        parts.append(f"LTRIM(TRIM({column}), '0') IN ({placeholders})")
        params.extend(stripped_digits)
    return "(" + " OR ".join(parts) + ")", params


def _lookup_mapped_gtins_in_conn(conn, candidates: List[str], stripped_digits: List[str], store: Any = None) -> List[str]:
    """Привязка в текущей транзакции приоритетнее снимка Store до синхронизации."""
    mapped: List[str] = []
    if not candidates:
        return mapped

    col_names = _get_table_columns(conn, "gtin_map")
    if len(col_names) >= 2:
        src_col = None
        dst_col = None
        for c in col_names:
            cl = c.lower()
            if cl in ("foreign_gtin", "ext_gtin", "source_gtin", "barcode", "shk", "ean", "foreign_barcode", "in_gtin"):
                src_col = c
            elif cl in ("gtin", "ru_gtin", "target_gtin", "cz_gtin", "local_gtin", "rus_gtin", "out_gtin"):
                dst_col = c

        if not src_col or not dst_col:
            non_id_cols = [c for c in col_names if c.lower() not in ("id", "created_at", "updated_at", "note", "name", "product_name")]
            if len(non_id_cols) >= 2:
                src_col = src_col or non_id_cols[0]
                dst_col = dst_col or non_id_cols[1]
            else:
                return mapped

        where, params = _gtin_filter(f"[{src_col}]", candidates, stripped_digits)
        for row in conn.execute(f"SELECT [{dst_col}] FROM gtin_map WHERE {where}", params):
            value = str(row[0] or "").strip()
            if value and value not in mapped:
                mapped.append(value)
        if mapped:
            return mapped

    gmap = getattr(store, "gtin_map", None)
    if isinstance(gmap, dict):
        for candidate in candidates:
            value = str(gmap.get(candidate) or "").strip()
            if value and value not in mapped:
                mapped.append(value)
        if not mapped and stripped_digits:
            normalized = set(stripped_digits)
            for key, value in gmap.items():
                text = str(key).strip()
                if text.isdigit() and text.lstrip("0") in normalized and value:
                    value = str(value).strip()
                    if value and value not in mapped:
                        mapped.append(value)
    return mapped


def _match_barcode_against_all_cz_in_python(
    conn,
    candidates: List[str],
    stripped_digits: List[str],
    id_expr: str,
    sn_expr: str,
    pt_expr: str,
    point: Optional[str],
    scope_sql: str = "",
    scope_params: tuple = (),
) -> Tuple[int, int, Optional[str], Optional[Dict[str, Any]]]:
    """Поиск по старым кодам без надёжного GTIN; кандидатов подтверждает GS1-парсер."""
    cand_set = {c.strip() for c in candidates if c.strip()}
    strip_set = {s.strip() for s in stripped_digits if s.strip()}
    if not cand_set and not strip_set:
        return 0, 0, None, None

    # Это только предварительный фильтр. Для строк с GS берём буквальную
    # часть, чтобы SQLite не пропустил код с Excel-экранированием _x001D_.
    tokens = cand_set | strip_set
    needles = {max(token.split("\x1d"), key=len) for token in tokens}
    condition = "1"
    params = []
    if "" not in needles and len(needles) <= 32:
        necessary = []
        for needle in sorted(needles, key=lambda s: (len(s), s)):
            if not any(shorter in needle for shorter in necessary):
                necessary.append(needle)
        condition = " OR ".join("instr(code, ?) > 0 OR instr(gtin, ?) > 0" for _ in necessary)
        for needle in necessary:
            params.extend((needle, needle))

    # Не отсекаем строки до точной проверки. В памяти храним только выбранный
    # код: свой пост, затем неназначенный, затем остальные; в каждой группе FIFO.
    rows = conn.execute(
        f"SELECT {id_expr}, code, gtin, {sn_expr}, used, {pt_expr}, rowid AS pool_row_order "
        f"FROM pool_codes WHERE ({condition}){scope_sql}",
        (*params, *scope_params),
    )

    total_matching = free_count = 0
    matched_gtin: Optional[str] = None
    first_row_order = None
    best_key = None
    best_row: Optional[Dict[str, Any]] = None

    for r in rows:
        if hasattr(r, "keys"):
            r_dict = dict(r)
            row_order = r_dict.pop("pool_row_order")
        else:
            r_dict = {
                "id": r[0], "code": r[1], "gtin": r[2], "sn": r[3], "used": r[4], "assigned_point": r[5],
            }
            row_order = r[6]
        code_val = str(r_dict.get("code") or "").strip()
        gtin_val = str(r_dict.get("gtin") or "").strip()
        gtin_strip = gtin_val.lstrip("0") if gtin_val.isdigit() else ""

        is_match = gtin_val in cand_set or gtin_strip in strip_set
        if not is_match and code_val:
            if code_val in cand_set:
                is_match = True
            else:
                code_parsed = extract_gtin_candidates(code_val)
                is_match = not cand_set.isdisjoint(code_parsed["candidates"]) or not strip_set.isdisjoint(
                    code_parsed["stripped_digits"]
                )
        if not is_match:
            continue

        total_matching += 1
        if first_row_order is None or row_order < first_row_order:
            first_row_order = row_order
            matched_gtin = gtin_val or code_val[:16]
        if int(r_dict.get("used") or 0) == 0:
            free_count += 1
            ap = str(r_dict.get("assigned_point") or "").strip()
            priority = 0 if point and ap == point else 1 if not ap else 2
            key = (priority, row_order)
            if best_key is None or key < best_key:
                best_key = key
                best_row = r_dict

    return total_matching, free_count, matched_gtin, best_row


def resolve_and_claim_cz_code(
    raw_barcode: str,
    store: Any = None,
    point: Optional[str] = None,
    claim: bool = True,
    allow_already_claimed: bool = False,
    align_point_for_operator: bool = True,
    scan_event: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Главный резолвер «Отсканированный ШК -> Код Честного Знака (DataMatrix)».
    Сравнивает отсканированный ШК со всеми кодами ЧЗ в базе данных (pool_codes и gtin_map).
    Если связать ШК и ЧЗ невозможно — возвращает ошибку UNKNOWN_BARCODE («Неизвестный ШК...»).
    """
    global _LAST_SCAN_ERROR_INFO, _LAST_SCAN_ERROR_CODE, _LAST_SCAN_ERROR_TS

    clean_raw = clean_scanned_barcode(raw_barcode)
    if not clean_raw or clean_raw.startswith("__UNKNOWN_SHK__:"):
        orig_bc = clean_raw.replace("__UNKNOWN_SHK__:", "") or "пусто"
        err_msg = f"Неизвестный ШК ({orig_bc}): связанный код Честного Знака не найден в базе"
        _LAST_SCAN_ERROR_INFO = err_msg
        _LAST_SCAN_ERROR_CODE = "UNKNOWN_BARCODE"
        _LAST_SCAN_ERROR_TS = time.time()
        return {
            "ok": False,
            "error_code": "UNKNOWN_BARCODE",
            "info": err_msg,
            "barcode": raw_barcode,
        }

    parsed = extract_gtin_candidates(clean_raw)
    clean_str = parsed["clean"]
    short_display = (clean_str[:32] + "…") if len(clean_str) > 32 else (clean_str or "пусто")

    if not point and store is not None:
        point = getattr(store, "current_point", None)
    if not point and _ENGINE_INSTANCE is not None and _ENGINE_INSTANCE.store is not None:
        point = getattr(_ENGINE_INSTANCE.store, "current_point", None)

    if claim and not point:
        return {"ok": False, "error_code": "NO_POINT",
                "info": "Назначьте этому ПК точку перед расходованием кода.", "barcode": raw_barcode}

    try:
        import db
    except ImportError:
        return {
            "ok": False,
            "error_code": "DB_UNAVAILABLE",
            "info": f"База данных ЧЗ недоступна ({short_display})",
            "barcode": raw_barcode,
        }

    candidates = list(parsed["candidates"])
    stripped_digits = list(parsed["stripped_digits"])

    with _DB_CLAIM_LOCK:
        try:
            with db.get_conn() as conn:
                _ensure_fast_sqlite_indexes(conn)
                if claim or (align_point_for_operator and point):
                    conn.execute("BEGIN IMMEDIATE")
                if scan_event and conn.execute(
                    "SELECT 1 FROM scan_events WHERE id = ?", (scan_event["id"],)
                ).fetchone():
                    return {"ok": True, "duplicate": True}

                if scan_event and scan_event["batch_name"]:
                    from aggregation import batch_key
                    key = batch_key(point, scan_event["batch_name"], scan_event["package_id"], scan_event["batch_gtin"])
                    tracking = conn.execute("SELECT closed_at FROM pallet_batches WHERE batch_key=?", (key,)).fetchone()
                    if tracking:
                        if tracking["closed_at"]:
                            return {"ok": False, "error_code": "BATCH_CLOSED", "info": "Партия уже закрыта."}
                        scan_event["pallet_batch_key"] = key

                scope_sql = ""
                scope_params = []
                if scan_event:
                    if scan_event["package_id"]:
                        scope_sql += " AND package_id = ?"
                        scope_params.append(scan_event["package_id"])
                    elif scan_event["batch_name"]:
                        scope_sql += " AND import_batch = ?"
                        scope_params.append(scan_event["batch_name"])
                    if not scan_event["package_id"] and scan_event["batch_name"] and scan_event["batch_gtin"]:
                        scope_sql += " AND LTRIM(TRIM(gtin), '0') = ?"
                        scope_params.append(scan_event["batch_gtin"].lstrip("0"))

                pool_cols = _get_table_columns(conn, "pool_codes")
                pool_cols_lower = {c.lower(): c for c in pool_cols}
                has_id = "id" in pool_cols_lower
                has_assigned_point = "assigned_point" in pool_cols_lower
                has_used_point = "used_point" in pool_cols_lower
                has_sn = "sn" in pool_cols_lower
                has_printed = "printed" in pool_cols_lower

                id_expr = "id" if has_id else "rowid AS id"
                sn_expr = "sn" if has_sn else "'' AS sn"
                pt_expr = "assigned_point" if has_assigned_point else "'' AS assigned_point"
                pr_expr = "printed" if has_printed else "0 AS printed"

                # ШАГ 1: Проверяем, не передан ли уже точный полный код ЧЗ (pool_codes.code)
                exact_variants = [clean_str]
                if raw_barcode and str(raw_barcode).strip("\r\n") not in exact_variants:
                    exact_variants.append(str(raw_barcode).strip("\r\n"))

                ph_exact = ",".join(["?"] * len(exact_variants))
                exact_row = conn.execute(
                    f"SELECT {id_expr}, code, gtin, {sn_expr}, used, {pr_expr}, {pt_expr} "
                    f"FROM pool_codes WHERE code IN ({ph_exact}){scope_sql} LIMIT 1",
                    (*exact_variants, *scope_params)
                ).fetchone()

                if exact_row is None and scan_event and scope_params and conn.execute(
                    f"SELECT 1 FROM pool_codes WHERE code IN ({ph_exact}) LIMIT 1", tuple(exact_variants),
                ).fetchone():
                    return {"ok": False, "error_code": "CODE_WRONG_BATCH",
                            "info": "Этот код маркировки относится к другой партии."}
                if exact_row is not None:
                    r_dict = dict(exact_row) if hasattr(exact_row, "keys") else {
                        "id": exact_row[0], "code": exact_row[1], "gtin": exact_row[2],
                        "sn": exact_row[3], "used": exact_row[4], "printed": exact_row[5],
                        "assigned_point": exact_row[6]
                    }
                    if allow_already_claimed:
                        if r_dict.get("used", 0) == 0 and claim:
                            if has_used_point:
                                conn.execute(
                                    "UPDATE pool_codes SET used = 1, used_point = COALESCE(?, used_point) WHERE code = ?",
                                    (point, r_dict["code"])
                                )
                            else:
                                conn.execute("UPDATE pool_codes SET used = 1 WHERE code = ?", (r_dict["code"],))
                        _LAST_SCAN_ERROR_INFO = None
                        return {
                            "ok": True,
                            "id": r_dict["id"],
                            "code": r_dict["code"],
                            "gtin": r_dict["gtin"],
                            "sn": r_dict.get("sn") or "",
                            "point": point or r_dict.get("assigned_point") or "",
                            "barcode": raw_barcode,
                            "already_in_pool": True,
                            "info": f"Код ЧЗ подтверждён (GTIN {r_dict['gtin']})",
                        }

                    if r_dict.get("used", 0) == 0:
                        use_pt = point or r_dict.get("assigned_point") or ""
                        if claim:
                            if has_used_point:
                                conn.execute(
                                    "UPDATE pool_codes SET used = 1, used_point = ? WHERE code = ?",
                                    (use_pt, r_dict["code"])
                                )
                            else:
                                conn.execute("UPDATE pool_codes SET used = 1 WHERE code = ?", (r_dict["code"],))
                        elif align_point_for_operator and point and has_assigned_point and r_dict.get("assigned_point") != point:
                            conn.execute(
                                "UPDATE pool_codes SET assigned_point = ? WHERE code = ?",
                                (point, r_dict["code"])
                            )
                        _LAST_SCAN_ERROR_INFO = None
                        result = {
                            "ok": True,
                            "id": r_dict["id"],
                            "code": r_dict["code"],
                            "gtin": r_dict["gtin"],
                            "sn": r_dict.get("sn") or "",
                            "point": use_pt,
                            "barcode": raw_barcode,
                            "info": f"Связан с ЧЗ (GTIN {r_dict['gtin']}, SN {r_dict.get('sn')})",
                        }
                        if scan_event:
                            print_jobs.enqueue(conn, scan_event, result)
                        return result
                    else:
                        if scan_event:
                            return {"ok": False, "error_code": "CODE_ALREADY_USED",
                                    "info": "Этот код маркировки уже выдан."}
                        g_from_row = str(r_dict.get("gtin") or "").strip()
                        if g_from_row and g_from_row not in candidates:
                            candidates.insert(0, g_from_row)
                            if g_from_row.isdigit() and g_from_row.lstrip("0") not in stripped_digits:
                                stripped_digits.insert(0, g_from_row.lstrip("0"))

                # ШАГ 2: Ищем маппинг внешнего ШК -> GTIN ЧЗ в таблице gtin_map и store.gtin_map
                mapped_gtins = _lookup_mapped_gtins_in_conn(conn, candidates, stripped_digits, store=store)
                for mg in reversed(mapped_gtins):
                    mg_parsed = extract_gtin_candidates(mg)
                    for c in reversed(mg_parsed["candidates"]):
                        if c not in candidates:
                            candidates.insert(0, c)
                    for sd in reversed(mg_parsed["stripped_digits"]):
                        if sd not in stripped_digits:
                            stripped_digits.insert(0, sd)

                if not candidates:
                    err_msg = f"Неизвестный ШК ({short_display}): не удалось связать ШК и Честный Знак"
                    _LAST_SCAN_ERROR_INFO = err_msg
                    _LAST_SCAN_ERROR_CODE = "UNKNOWN_BARCODE"
                    _LAST_SCAN_ERROR_TS = time.time()
                    return {
                        "ok": False,
                        "error_code": "UNKNOWN_BARCODE",
                        "info": err_msg,
                        "barcode": raw_barcode,
                    }

                # ШАГ 3: Быстрый SQL-поиск по колонке gtin в pool_codes
                where_expr, sql_params = _gtin_filter("gtin", candidates, stripped_digits)
                where_expr += scope_sql
                sql_params.extend(scope_params)

                # Для успешного скана нужен один код. Остаток считаем только для текста отказа.
                select_sql = (
                    f"SELECT {id_expr}, code, gtin, {sn_expr}, {pt_expr} "
                    f"FROM pool_codes WHERE used = 0 AND {where_expr} "
                )
                if has_assigned_point:
                    select_sql += (
                        "ORDER BY CASE WHEN assigned_point = ? THEN 0 "
                        "WHEN assigned_point IS NULL OR assigned_point = '' THEN 1 ELSE 2 END, rowid "
                    )
                params = (*sql_params, point or "") if has_assigned_point else sql_params
                free_row = conn.execute(select_sql + "LIMIT 1", params).fetchone()
                if free_row is not None:
                    f_dict = dict(free_row) if hasattr(free_row, "keys") else dict(
                        zip(("id", "code", "gtin", "sn", "assigned_point"), free_row)
                    )
                else:
                    total_cnt, matched_gtin = conn.execute(
                        f"SELECT COUNT(*), MIN(gtin) FROM pool_codes WHERE {where_expr}", sql_params
                    ).fetchone()
                    f_dict = None
                    if not total_cnt:
                        # Старые записи могут содержать GTIN только в самом коде ЧЗ.
                        total_cnt, _, matched_gtin, f_dict = _match_barcode_against_all_cz_in_python(
                            conn, candidates, stripped_digits, id_expr, sn_expr, pt_expr, point,
                            scope_sql, tuple(scope_params),
                        )
                    if f_dict is None:
                        if total_cnt:
                            error = "NO_FREE_CODES"
                            err_msg = (f"Нет свободных кодов ЧЗ для ШК {short_display} "
                                       f"(GTIN {matched_gtin}: все {total_cnt} кодов использованы)")
                        else:
                            error = "UNKNOWN_BARCODE"
                            err_msg = f"Неизвестный ШК ({short_display}): связанный код Честного Знака не найден в базе"
                        _LAST_SCAN_ERROR_INFO = err_msg
                        _LAST_SCAN_ERROR_CODE = error
                        _LAST_SCAN_ERROR_TS = time.time()
                        logger.warning("[CZResolver] %s", err_msg)
                        result = {"ok": False, "error_code": error, "info": err_msg, "barcode": raw_barcode}
                        if total_cnt:
                            result["gtin"] = matched_gtin
                        return result

                use_pt = point or f_dict.get("assigned_point") or ""
                if claim:
                    if has_used_point:
                        conn.execute(
                            "UPDATE pool_codes SET used = 1, used_point = ? WHERE code = ?",
                            (use_pt, f_dict["code"])
                        )
                    else:
                        conn.execute(
                            "UPDATE pool_codes SET used = 1 WHERE code = ?",
                            (f_dict["code"],)
                        )
                    logger.info(
                        "[CZResolver] ШК «%s» успешно связан с кодом ЧЗ (GTIN=%s, SN=%s)",
                        short_display, f_dict["gtin"], f_dict.get("sn")
                    )
                elif align_point_for_operator and point and has_assigned_point and f_dict.get("assigned_point") != point:
                    conn.execute(
                        "UPDATE pool_codes SET assigned_point = ? WHERE code = ?",
                        (point, f_dict["code"])
                    )
                _LAST_SCAN_ERROR_INFO = None
                _LAST_SCAN_ERROR_CODE = None
                result = {
                    "ok": True,
                    "id": f_dict["id"],
                    "code": f_dict["code"],
                    "gtin": f_dict["gtin"],
                    "sn": f_dict.get("sn") or "",
                    "point": use_pt,
                    "barcode": raw_barcode,
                    "info": f"Связан с ЧЗ (GTIN {f_dict['gtin']}, SN {f_dict.get('sn')})",
                }
                if scan_event:
                    print_jobs.enqueue(conn, scan_event, result)
                return result

        except Exception as e:
            logger.exception("Ошибка БД при связывании ШК %s с ЧЗ: %s", short_display, e)
            return {
                "ok": False,
                "error_code": "DB_ERROR",
                "info": f"Ошибка БД при проверке ШК ({short_display}): {e}",
                "barcode": raw_barcode,
            }


# ---------------------------------------------------------------------------
# 2. ГАРАНТИРОВАННЫЙ ПОКАЗ УВЕДОМЛЕНИЙ И ОШИБОК ОПЕРАТОРУ (Карточка + Toast + QMessageBox)
# ---------------------------------------------------------------------------

def update_operator_printer_badge(op_win=None):
    """
    Делегирует обновление плашек принтера, сканера и баннера в единый метод OperatorWindow._refresh_header_route(),
    чтобы во всём приложении был строго один согласованный стиль без мигания.
    """
    if op_win is None:
        op_win = _find_operator_window()
    if op_win is None:
        return

    try:
        if hasattr(op_win, "_refresh_header_route"):
            op_win._refresh_header_route()
    except Exception as e:
        logger.debug("update_operator_printer_badge: %s", e)

def _find_operator_window():
    """
    Находит активный экземпляр OperatorWindow среди всех виджетов приложения.
    """
    if _ENGINE_INSTANCE is not None:
        op_win = (
            _ENGINE_INSTANCE.parent()
            if hasattr(_ENGINE_INSTANCE, "parent") and callable(_ENGINE_INSTANCE.parent)
            else getattr(_ENGINE_INSTANCE, "_parent_ref", None)
        )
        if op_win is not None:
            return op_win

    if PYSIDE_AVAILABLE and QApplication is not None and QApplication.instance() is not None:
        try:
            for w in QApplication.allWidgets():
                if type(w).__name__ == "OperatorWindow" and w.isVisible():
                    return w
            for w in QApplication.allWidgets():
                if type(w).__name__ == "OperatorWindow":
                    return w
            active_w = QApplication.activeWindow()
            if active_w is not None:
                return active_w
            for w in QApplication.topLevelWidgets():
                if w.isVisible():
                    return w
        except Exception:
            pass
    return None


def _notify_operator_ui(message: str, level: str = "err", show_dialog: bool = False):
    """
    Потокобезопасный вывод уведомления (карточка результата + Toast + QMessageBox) в окно оператора.
    """
    if _ENGINE_INSTANCE is not None and PYSIDE_AVAILABLE:
        try:
            _ENGINE_INSTANCE.ui_notification.emit(message, level, show_dialog)
            return
        except Exception:
            pass
    _show_operator_feedback_direct(message, level, show_dialog)


def _show_operator_feedback_direct(message: str, level: str = "err", show_dialog: bool = False):
    """
    Отображает уведомление:
    1. На главной карточке результата OperatorWindow (_show_result).
    2. Во всплывающем Toast.
    3. При ошибке — в модальном предупреждении QMessageBox.
    """
    global _LAST_ERROR_DIALOG_TS
    if not PYSIDE_AVAILABLE or QApplication is None or QApplication.instance() is None:
        return

    op_win = _find_operator_window()

    # 1. Обновляем главную карточку результата в OperatorWindow (_show_result) при ошибке
    if op_win is not None and level in ("err", "error", "warn", "warning"):
        try:
            if hasattr(op_win, "_show_result"):
                orig_sr = getattr(op_win, "_orig_show_result", op_win._show_result)
                title = "Неизвестный ШК" if "Неизвестный ШК" in message else "Нет свободных кодов ЧЗ"
                orig_sr("error", message=title, sub=message)
        except Exception as e:
            logger.debug("Ошибка вызова _show_result: %s", e)

    # 2. Показываем сообщение во всех доступных Toast-виджетах
    try:
        candidates = []
        if op_win is not None:
            candidates.append(op_win)
            if op_win.window() is not None and op_win.window() not in candidates:
                candidates.append(op_win.window())
        for w in QApplication.allWidgets():
            if hasattr(w, "toast") and w.isVisible() and w not in candidates:
                candidates.append(w)

        for target_w in candidates:
            toast = getattr(target_w, "toast", None)
            if toast is None:
                try:
                    from toast import Toast
                    toast = Toast(target_w)
                    setattr(target_w, "toast", toast)
                except Exception:
                    toast = None
            if toast is not None:
                if hasattr(toast, "show_message"):
                    fn = getattr(toast, "_orig_show_message", toast.show_message)
                    fn(message, level)
                elif hasattr(toast, "show_msg"):
                    toast.show_msg(message, kind="error" if level in ("err", "error") else "success")
    except Exception as e:
        logger.debug("Ошибка показа Toast: %s", e)

    # 3. Если произошла ошибка связывания ШК и ЧЗ — выводим окно предупреждения QMessageBox
    if show_dialog and level in ("err", "error", "warn", "warning") and QMessageBox is not None:
        now = time.time()
        if (now - _LAST_ERROR_DIALOG_TS) >= 1.2:
            _LAST_ERROR_DIALOG_TS = now

            def _open_msgbox():
                try:
                    parent_w = _find_operator_window()
                    title = "Неизвестный ШК" if "Неизвестный ШК" in message else "Ошибка сканирования ШК"
                    QMessageBox.warning(parent_w, title, message)
                    # Возвращаем фокус обратно в поле сканирования после закрытия окна ошибки!
                    if parent_w is not None and hasattr(parent_w, "scan_input"):
                        parent_w.scan_input.setFocus()
                except Exception as ex:
                    logger.debug("Ошибка показа QMessageBox: %s", ex)

            QTimer.singleShot(10, _open_msgbox)


# ---------------------------------------------------------------------------
# 3. ВЫБОР ПРИВЯЗАННОГО ПРИНТЕРА И ПЕРЕХВАТ СОБЫТИЙ СКАНЕРА В OPERATORWINDOW
# ---------------------------------------------------------------------------

def resolve_bound_printer_for_scan(
    scanner_hint: Optional[str] = None,
    config_path: str = "devices_config.json"
) -> Optional[str]:
    """
    Определяет точное имя принтера Windows, привязанного старшим смены к сканеру:
    1. Из файла devices_config.json (поиск и в папке проекта ChestZn/, и в рабочей папке).
    2. Из таблиц scanners / printers в Store (если привязка задана в дереве Админ -> Устройства).
    """
    p = _resolve_config_path(config_path)
    bindings: Dict[str, str] = {}
    if p.exists():
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            bindings = data.get("bindings") or {}
        except Exception as e:
            logger.error("Ошибка чтения %s при выборе принтера: %s", p, e)

    if scanner_hint:
        key = str(scanner_hint).strip().upper()
        for scanner, printer_name in bindings.items():
            if scanner.strip().upper() == key:
                return printer_name or None
        pair = _ENGINE_INSTANCE.get_scanner_pair(key) if _ENGINE_INSTANCE is not None else None
        return (pair.printer_name or None) if pair else None

    if bindings:
        key = str(_LAST_ACTIVE_SCANNER_KEY or "").strip().upper()
        for scanner, printer_name in bindings.items():
            if scanner.strip().upper() == key and printer_name:
                return printer_name

        op_win = _find_operator_window()
        if op_win is not None:
            for attr in ("_current_scanner", "current_scanner", "active_scanner"):
                sc_obj = getattr(op_win, attr, None)
                if isinstance(sc_obj, dict):
                    com_p = (sc_obj.get("com_port") or "").strip()
                    sc_name = (sc_obj.get("name") or "").strip()
                    for k_cand in (com_p, sc_name):
                        if k_cand and k_cand in bindings and bindings[k_cand]:
                            return bindings[k_cand]

        candidate_pr = ""
        if "USB-HID" in bindings and bindings["USB-HID"]:
            candidate_pr = bindings["USB-HID"]
        elif bindings:
            for s_key, pr_name in bindings.items():
                if pr_name:
                    candidate_pr = pr_name
                    break

        if candidate_pr:
            try:
                from device_discovery import get_currently_connected_printer
                live = get_currently_connected_printer(preferred_name=candidate_pr, force_refresh=False)
                if live and live.get("connected"):
                    return live["name"]
                return None
            except Exception:
                pass

    # Резервная проверка привязок в базе данных Store (таблицы scanners / printers)
    resolved_target = None
    store_ref = _ENGINE_INSTANCE.store if _ENGINE_INSTANCE is not None else None
    if store_ref is not None and hasattr(store_ref, "list_computers"):
        try:
            for comp in store_ref.list_computers():
                printers = {pr["id"]: pr["name"] for pr in store_ref.list_printers_for_computer(comp["id"])}
                for sc in store_ref.list_scanners_for_computer(comp["id"]):
                    if sc.get("enabled", True) and sc.get("printer_id") in printers:
                        resolved_target = printers[sc["printer_id"]]
                        break
        except Exception:
            pass

    # ДИНАМИЧЕСКАЯ ПРОВЕРКА РЕАЛЬНОГО ПОДКЛЮЧЕНИЯ:
    # 1. Не запоминает старый отключённый принтер.
    # 2. Если привязанный принтер отключён, но подключён другой — подтягивает подключённый!
    # 3. Если ни один принтер не подключён — возвращает None!
    try:
        from device_discovery import get_currently_connected_printer
        live_pr = get_currently_connected_printer(preferred_name=resolved_target or "", force_refresh=False)
        if live_pr and live_pr.get("connected"):
            return live_pr["name"]
    except Exception:
        pass

    return None


class _GlobalScanEventFilter(QObject):
    """
    Глобальный фильтр событий клавиатуры для OperatorWindow:
    1. Если оператор сканирует USB-HID сканером, когда поле scan_input потеряло фокус —
       автоматически перехватывает символы сканера, ставит фокус в scan_input и вводит их туда!
    2. Если USB-HID сканер настроен БЕЗ отправки Enter в конце штрихкода —
       через 300 мс после завершения быстрого ввода штрихкода (от 8 символов) автоматически
       запускает do_scan()!
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self._auto_timer = QTimer(self) if PYSIDE_AVAILABLE else None
        if self._auto_timer is not None:
            self._auto_timer.setSingleShot(True)
            self._auto_timer.setInterval(300)
            self._auto_timer.timeout.connect(self._on_auto_submit_timeout)
        self._first_char_ts = 0.0
        self._last_char_ts = 0.0
        self._burst_count = 0

    def _is_operator_window_active(self) -> Tuple[bool, Optional[Any], Optional[Any]]:
        if not PYSIDE_AVAILABLE or QApplication is None:
            return False, None, None
        op_win = _find_operator_window()
        if op_win is None or not op_win.isVisible():
            return False, None, None
        if QApplication.activeModalWidget() is not None:
            return False, None, None
        if QApplication.activeWindow() != op_win.window() or QApplication.applicationState() != Qt.ApplicationActive:
            return False, None, None
        raw_input = getattr(op_win, "hid_scanners", None)
        if raw_input and (raw_input.enabled or raw_input.enrolled):
            return False, None, None
        scan_input = getattr(op_win, "scan_input", None) or getattr(op_win, "input_code", None)
        return True, op_win, scan_input

    def _on_auto_submit_timeout(self):
        ok, op_win, scan_input = self._is_operator_window_active()
        if not ok or scan_input is None or op_win is None:
            return
        text = scan_input.text().strip()
        # Если в поле ввода быстро пришло >= 8 символов от сканера (пачка символов быстрее 60 мс на символ),
        # а Enter сканер не прислал — автоматически вызываем do_scan()!
        if len(text) >= 8 and self._burst_count >= 6:
            logger.info("[GlobalScanFilter] Автозапуск do_scan по завершению пачки символов сканера: %s", text)
            self._burst_count = 0
            if hasattr(op_win, "do_scan"):
                op_win.do_scan(mode="auto", scanner_key="USB-HID")

    def eventFilter(self, obj, event):
        if not PYSIDE_AVAILABLE or QEvent is None:
            return False
        try:
            if event.type() == QEvent.KeyPress:
                ok, op_win, scan_input = self._is_operator_window_active()
                if not ok or op_win is None or scan_input is None:
                    return False

                key = event.key()
                text_ch = event.text() or ""
                now = time.time()

                # Отслеживаем скорость поступления символов (сканер шлёт символы с интервалом < 50 мс)
                if (now - self._last_char_ts) < 0.08:
                    self._burst_count += 1
                else:
                    self._burst_count = 1
                    self._first_char_ts = now
                self._last_char_ts = now

                # Если фокус сейчас НЕ в поле scan_input (например, на кнопке или окне)
                focus_w = QApplication.focusWidget()
                if focus_w is not scan_input and not isinstance(focus_w, QLineEdit):
                    if key in (Qt.Key_Return, Qt.Key_Enter):
                        if scan_input.text().strip() and hasattr(op_win, "do_scan"):
                            scan_input.setFocus()
                            op_win.do_scan(mode="auto", scanner_key="USB-HID")
                            return True
                    elif text_ch and text_ch.isprintable() and key not in (Qt.Key_F2, Qt.Key_F5, Qt.Key_F9, Qt.Key_Escape):
                        scan_input.setFocus()
                        scan_input.setText(scan_input.text() + text_ch)
                        if self._auto_timer is not None:
                            self._auto_timer.start()
                        return True

                # Если фокус уже в поле scan_input — перезапускаем таймер автоотправки (на случай сканера без Enter)
                if obj is scan_input:
                    if key in (Qt.Key_Return, Qt.Key_Enter):
                        if self._auto_timer is not None:
                            self._auto_timer.stop()
                        is_hid_scan = self._burst_count >= 6 and len(scan_input.text().strip()) >= 8
                        self._burst_count = 0
                        if is_hid_scan:
                            op_win.do_scan(mode="auto", scanner_key="USB-HID")
                            return True
                    elif text_ch and text_ch.isprintable():
                        if self._auto_timer is not None:
                            self._auto_timer.start()

        except Exception as e:
            logger.debug("Ошибка в _GlobalScanEventFilter: %s", e)
        return False


def install_global_scan_event_filter():
    """Устанавливает глобальный фильтр перехвата сканирований USB-HID на QApplication."""
    global _GLOBAL_EVENT_FILTER_INSTALLED, _GLOBAL_EVENT_FILTER_OBJ
    if _GLOBAL_EVENT_FILTER_INSTALLED or not PYSIDE_AVAILABLE or QApplication is None:
        return
    app = QApplication.instance()
    if app is not None:
        _GLOBAL_EVENT_FILTER_OBJ = _GlobalScanEventFilter(app)
        app.installEventFilter(_GLOBAL_EVENT_FILTER_OBJ)
        _GLOBAL_EVENT_FILTER_INSTALLED = True
        logger.info("Глобальный перехватчик USB-HID сканирований установлен на QApplication")


# ---------------------------------------------------------------------------
# 4. ПЕРЕХВАТЧИК ПАРСЕРА ШК, STORE.TAKE_CODE И МАРШРУТИЗАТОР ПЕЧАТИ
# ---------------------------------------------------------------------------

def install_barcode_resolver_hooks():
    """
    Устанавливает перехватчик на функцию parse_foreign_barcode в модулях store и operator_window:
    Убирает подстановку демо-GTIN "04600123456782" из store.py и сравнивает реальный ШК со всеми ЧЗ в базе.
    """
    global _BARCODE_RESOLVER_INSTALLED
    if _BARCODE_RESOLVER_INSTALLED:
        return

    orig_parse = None
    target_modules = []

    for mod_name in ("store", "operator_window", "barcode", "__main__"):
        mod = sys.modules.get(mod_name)
        if mod is None and mod_name in ("store", "barcode"):
            try:
                mod = __import__(mod_name)
            except ImportError:
                mod = None
        if mod is not None and hasattr(mod, "parse_foreign_barcode"):
            target_modules.append(mod)
            if orig_parse is None:
                orig_parse = getattr(mod, "_orig_parse_foreign_barcode", getattr(mod, "parse_foreign_barcode"))

    for mod in list(sys.modules.values()):
        if mod is not None and hasattr(mod, "parse_foreign_barcode") and mod not in target_modules:
            target_modules.append(mod)
            if orig_parse is None:
                orig_parse = getattr(mod, "_orig_parse_foreign_barcode", getattr(mod, "parse_foreign_barcode"))

    if orig_parse is None:
        return

    def patched_parse_foreign_barcode(raw: str, *args, **kwargs):
        global _LAST_SCAN_ERROR_INFO, _LAST_SCAN_ERROR_CODE, _LAST_SCAN_ERROR_TS
        clean_s = clean_scanned_barcode(raw)
        short_s = (clean_s[:32] + "…") if len(clean_s) > 32 else (clean_s or "пусто")

        try:
            base_res = orig_parse(raw, *args, **kwargs)
        except Exception:
            base_res = None

        if not clean_s:
            return base_res

        store_ref = _ENGINE_INSTANCE.store if _ENGINE_INSTANCE is not None else None
        check = resolve_and_claim_cz_code(
            clean_s,
            store=store_ref,
            claim=False,
            align_point_for_operator=True
        )


        # ЕСЛИ ОТСКАНИРОВАННЫЙ ШК НЕ СВЯЗАН НИ С ОДНИМ КОДОМ ЧЗ (ИЛИ НЕТ СВОБОДНЫХ КОДОВ):
        # Блокируем подстановку фейкового дефолта 04600123456782!
        if not check.get("ok"):
            err_text = check.get("info") or f"Неизвестный ШК ({short_s}): не удалось связать ШК и Честный Знак"
            _LAST_SCAN_ERROR_INFO = err_text
            _LAST_SCAN_ERROR_CODE = check.get("error_code", "UNKNOWN_BARCODE")
            _LAST_SCAN_ERROR_TS = time.time()

            if isinstance(base_res, dict):
                res_err = dict(base_res)
                res_err["ok"] = False
                res_err["gtin"] = f"__UNKNOWN_SHK__:{clean_s}"
                res_err["name"] = f"Неизвестный ШК ({short_s})"
                for k in ("info", "error", "message", "reason"):
                    res_err[k] = err_text
                return res_err

            return {
                "ok": False,
                "type": "UNKNOWN",
                "gtin": f"__UNKNOWN_SHK__:{clean_s}",
                "serial": "—",
                "sn": "—",
                "error": err_text,
                "info": err_text,
            }

        # СВЯЗАННЫЙ СВОБОДНЫЙ КОД ЧЗ НАЙДЕН В БАЗЕ!
        _LAST_SCAN_ERROR_INFO = None
        _LAST_SCAN_ERROR_CODE = None
        db_gtin = str(check["gtin"]).strip()
        parsed_cand = extract_gtin_candidates(clean_s)
        clean_sn = str(check.get("sn") or parsed_cand.get("extracted_sn") or "").strip()

        if isinstance(base_res, dict):
            res_copy = dict(base_res)
            res_copy["ok"] = True
            res_copy["gtin"] = db_gtin
            res_copy["serial"] = clean_sn
            res_copy["sn"] = clean_sn
            return res_copy

        return {
            "ok": True,
            "type": "GS1-128" if parsed_cand["is_gs1"] else "EAN-13",
            "gtin": db_gtin,
            "serial": clean_sn,
            "sn": clean_sn,
            "lot": "—",
            "exp": "—",
            "country": "",
            "name": f"Товар (GTIN {db_gtin})",
            "model": db_gtin,
            "importer": "—",
        }

    for mod in target_modules:
        try:
            if not hasattr(mod, "_orig_parse_foreign_barcode"):
                setattr(mod, "_orig_parse_foreign_barcode", orig_parse)
            setattr(mod, "parse_foreign_barcode", patched_parse_foreign_barcode)
        except Exception:
            pass

    _BARCODE_RESOLVER_INSTALLED = True
    logger.info("Глобальный резолвер ШК -> ЧЗ (parse_foreign_barcode) установлен в %d модулях", len(target_modules))




# ---------------------------------------------------------------------------
# 4.1. ОПЕРАТОРЫ СМЕНЫ (ФИО + PIN + ШТРИХКОД-БЭЙДЖ OP-XXXX)
# ---------------------------------------------------------------------------
def _hash_pin(pin: str) -> str:
    import hashlib
    return hashlib.sha256(("dotmark_pin:" + str(pin or "").strip()).encode("utf-8")).hexdigest()


def ensure_operators_table() -> None:
    try:
        import db
        with db.get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS operators (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    full_name TEXT NOT NULL,
                    pin_hash TEXT NOT NULL,
                    badge_code TEXT UNIQUE,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
    except Exception as e:
        logger.debug("ensure_operators_table: %s", e)


def list_operators(active_only: bool = True) -> List[Dict[str, Any]]:
    ensure_operators_table()
    try:
        import db
        with db.get_conn() as conn:
            q = "SELECT id, full_name, badge_code, active, created_at FROM operators"
            if active_only:
                q += " WHERE active = 1"
            q += " ORDER BY full_name ASC"
            return [dict(r) for r in conn.execute(q).fetchall()]
    except Exception:
        return []


def add_operator(full_name: str, pin: str) -> Dict[str, Any]:
    ensure_operators_table()
    name = str(full_name or "").strip()
    pin_s = str(pin or "").strip()
    if not name:
        return {"ok": False, "info": "Укажите ФИО оператора."}
    if len(pin_s) < 4:
        return {"ok": False, "info": "PIN-код должен содержать минимум 4 символа."}
    try:
        import db
        from datetime import datetime
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with db.get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO operators (full_name, pin_hash, active, created_at) VALUES (?, ?, 1, ?)",
                (name, _hash_pin(pin_s), now),
            )
            op_id = cur.lastrowid
            badge = f"OP-{int(op_id):04d}"
            conn.execute("UPDATE operators SET badge_code = ? WHERE id = ?", (badge, op_id))
            conn.commit()
        return {"ok": True, "id": op_id, "full_name": name, "badge_code": badge}
    except Exception as e:
        return {"ok": False, "info": str(e)}


def verify_operator_pin(operator_id: int, pin: str) -> Dict[str, Any]:
    ensure_operators_table()
    try:
        import db
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT id, full_name, pin_hash, badge_code, active FROM operators WHERE id = ?",
                (int(operator_id),),
            ).fetchone()
        if not row or not row["active"]:
            return {"ok": False, "info": "Оператор не найден или отключён."}
        if row["pin_hash"] != _hash_pin(pin):
            return {"ok": False, "info": "Неверный PIN-код."}
        return {"ok": True, "id": row["id"], "full_name": row["full_name"], "badge_code": row["badge_code"]}
    except Exception as e:
        return {"ok": False, "info": str(e)}


def find_operator_by_badge(badge_code: str) -> Optional[Dict[str, Any]]:
    code = str(badge_code or "").strip().upper()
    if not code.startswith("OP-"):
        return None
    ensure_operators_table()
    try:
        import db
        with db.get_conn() as conn:
            row = conn.execute(
                "SELECT id, full_name, badge_code FROM operators WHERE UPPER(badge_code) = ? AND active = 1",
                (code,),
            ).fetchone()
        return dict(row) if row else None
    except Exception:
        return None


def reset_operator_pin(operator_id: int, new_pin: str) -> Dict[str, Any]:
    pin_s = str(new_pin or "").strip()
    if len(pin_s) < 4:
        return {"ok": False, "info": "Новый PIN должен быть не короче 4 символов."}
    ensure_operators_table()
    try:
        import db
        with db.get_conn() as conn:
            conn.execute("UPDATE operators SET pin_hash = ? WHERE id = ?", (_hash_pin(pin_s), int(operator_id)))
            conn.commit()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "info": str(e)}


def delete_operator(operator_id: int) -> Dict[str, Any]:
    ensure_operators_table()
    try:
        import db
        with db.get_conn() as conn:
            conn.execute("DELETE FROM operators WHERE id = ?", (int(operator_id),))
            conn.commit()
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "info": str(e)}


def get_last_active_scanner_label(mode: str = "auto", scanner_key: Optional[str] = None) -> str:
    """Возвращает человекочитаемое имя активного сканера/поста для отчётности."""
    if str(mode or "").lower() == "manual":
        return "Ручной ввод"
    key = str(scanner_key or _LAST_ACTIVE_SCANNER_KEY or "").strip()
    if key:
        try:
            p = _resolve_config_path("devices_config.json")
            if p.exists():
                data = json.loads(p.read_text(encoding="utf-8"))
                for item in (data.get("pairs") or []):
                    sp = str(item.get("scanner_port") or "").strip()
                    if sp and sp.lower() == key.lower():
                        nm = str(item.get("name") or "").strip()
                        return f"{nm} ({sp})" if nm and sp not in nm else (nm or sp)
        except Exception:
            pass
        return key
    try:
        from device_discovery import detect_local_scanners
        scs = detect_local_scanners(connected_only=True, force_refresh=False) or []
        if scs:
            nm = str(scs[0].get("name") or "USB-HID").strip()
            dev = str(scs[0].get("device") or "").strip()
            return f"{nm} ({dev})" if dev and dev not in nm and len(dev) < 16 else nm
    except Exception:
        pass
    return ""


def record_scanner_stat(
    scanner_name: str,
    printer_name: str = "",
    point_id: str = "",
    gtin: str = "",
    sn: str = "",
    status: str = "",
    operator_name: str = "",
) -> None:
    """Record only a known point, device, and outcome."""
    if not point_id or not scanner_name or not status:
        return
    try:
        import db
        from datetime import datetime
        now = datetime.now()
        with db.get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scanner_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    point_id TEXT NOT NULL,
                    scanner_name TEXT NOT NULL,
                    printer_name TEXT DEFAULT '',
                    gtin TEXT DEFAULT '',
                    sn TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    operator_name TEXT DEFAULT ''
                )
                """
            )
            try:
                conn.execute("ALTER TABLE scanner_stats ADD COLUMN operator_name TEXT DEFAULT ''")
            except Exception:
                pass
            conn.execute(
                "INSERT INTO scanner_stats (ts, date_str, point_id, scanner_name, printer_name, gtin, sn, status, operator_name) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    now.strftime("%Y-%m-%d %H:%M:%S"),
                    now.strftime("%Y-%m-%d"),
                    str(point_id),
                    str(scanner_name),
                    str(printer_name or ""),
                    str(gtin or ""),
                    str(sn or ""),
                    str(status),
                    str(operator_name or ""),
                ),
            )
            conn.commit()
    except Exception as e:
        logger.debug("record_scanner_stat: %s", e)


def install_global_print_router(config_path: str = "devices_config.json"):
    """
    Устанавливает перехватчик на функции print_code, get_printer_for_point и parse_foreign_barcode
    во всех модулях проекта (store, operator_window, printer, barcode).
    """
    global _PRINT_ROUTER_INSTALLED
    install_barcode_resolver_hooks()
    install_global_scan_event_filter()

    if _PRINT_ROUTER_INSTALLED:
        return

    try:
        import printer as printer_mod
    except ImportError:
        return

    orig_print_code = getattr(printer_mod, "_orig_print_code", printer_mod.print_code)
    orig_get_printer_for_point = getattr(
        printer_mod, "_orig_get_printer_for_point",
        getattr(printer_mod, "get_printer_for_point", None)
    )
    detect_lang_fn = getattr(printer_mod, "detect_language", lambda name: "auto")

    def routed_print_code(code: str, cfg: Optional[Dict[str, Any]] = None, *args, **kwargs):
        cfg_copy = dict(cfg or {})
        code_str = str(code or "") if cfg_copy.get("_verified_cz_code") else str(code or "").strip()

        is_admin_test = (_ADMIN_TEST_PRINT_MARKER in code_str) or bool(cfg_copy.get("_is_test_print"))
        already_verified_cz = bool(cfg_copy.pop("_verified_cz_code", False))
        fixed_printer = bool(cfg_copy.pop("_fixed_printer", False))
        engine = _ENGINE_INSTANCE
        if engine is not None:
            if engine._shutdown_started is not None and not already_verified_cz:
                return {"ok": False, "error_code": "SHUTTING_DOWN", "info": "Dotmark завершает работу."}
            hint = str(cfg_copy.get("_scanner_key") or cfg_copy.get("com_port") or "").strip().upper()
            _, route, error = (engine.print_readiness(hint) if hint not in ("", "РУЧНОЙ ВВОД")
                                else engine._print_readiness_for_target(cfg_copy))
            if error:
                return {"ok": False, "error_code": "PRINTER_ROUTE", "info": error}
            if print_jobs.printer_target(cfg_copy) and print_jobs.printer_target(cfg_copy) != print_jobs.printer_target(route):
                return {"ok": False, "error_code": "PRINTER_ROUTE", "info": "Этот принтер не закреплён за выбранным постом."}
            cfg_copy.update(route)
            cfg_copy.update(name=route.get("printer_name", ""), ip=route.get("printer_ip", ""),
                            port=route.get("printer_port", 9100), lang=route.get("printer_lang", "auto"))
            fixed_printer = True
        if fixed_printer and not (cfg_copy.get("printer_ip") or cfg_copy.get("ip")):
            target = str(cfg_copy.get("printer_name") or cfg_copy.get("name") or "").strip()
            device = find_windows_printer(target) if target else None
            if not device or not device.get("online"):
                return {"ok": False, "error_code": "PRINTER_OFFLINE",
                        "info": f"Назначенный принтер недоступен: {target or 'не выбран'}"}

        claimed_here = False
        resolved_info: Optional[Dict[str, Any]] = None
        store_ref = _ENGINE_INSTANCE.store if _ENGINE_INSTANCE is not None else None

        if not is_admin_test and not already_verified_cz:
            resolved_info = resolve_and_claim_cz_code(
                code_str,
                store=store_ref,
                claim=True,
                allow_already_claimed=True
            )
            err_code = resolved_info.get("error_code")
            if not resolved_info.get("ok"):
                err_msg = resolved_info.get("info") or f"Неизвестный ШК ({code_str}): не удалось связать с ЧЗ"
                logger.warning("[PrintRouter] Печать заблокирована: %s", err_msg)
                _notify_operator_ui(err_msg, "err", show_dialog=True)
                return {
                    "ok": False,
                    "info": err_msg,
                    "error_code": err_code or "CODE_CHECK_FAILED",
                }

            if resolved_info.get("ok") and resolved_info.get("code") and resolved_info["code"] != code_str:
                logger.info(
                    "[PrintRouter] ШК «%s» заменён на связанный код ЧЗ (GTIN %s, SN %s)",
                    code_str[:30], resolved_info.get("gtin"), resolved_info.get("sn")
                )
                code_str = resolved_info["code"]
                claimed_here = not resolved_info.get("already_in_pool", False)

        scanner_hint = cfg_copy.get("_scanner_key") or cfg_copy.get("com_port")
        bound_printer = None if fixed_printer else resolve_bound_printer_for_scan(
            scanner_hint=scanner_hint, config_path=config_path
        )

        if bound_printer:
            lang = detect_lang_fn(bound_printer)
            cfg_copy["printer_name"] = bound_printer
            cfg_copy["name"] = bound_printer
            cfg_copy["printer_ip"] = ""
            cfg_copy["ip"] = ""
            if not cfg_copy.get("printer_lang") or cfg_copy.get("printer_lang") in ("zpl", "tspl", "ezpl"):
                cfg_copy["printer_lang"] = lang
                cfg_copy["lang"] = lang

            logger.info(
                "[PrintRouter] Печать кода ЧЗ направлена строго на назначенный принтер: «%s» (язык: %s)",
                bound_printer, cfg_copy.get("printer_lang")
            )

        if store_ref is not None and "_store" not in cfg_copy:
            cfg_copy["_store"] = store_ref
        if resolved_info:
            cfg_copy.setdefault("gtin", resolved_info.get("gtin", ""))
            cfg_copy.setdefault("sn", resolved_info.get("sn", ""))
            cfg_copy.setdefault("shk", resolved_info.get("barcode", ""))
        res = orig_print_code(code_str, cfg_copy, *args, **kwargs)
        ok = res.get("ok", False) if isinstance(res, dict) else bool(res)

        if ok and claimed_here and resolved_info:
            try:
                if store_ref is not None and hasattr(store_ref, "mark_printed"):
                    store_ref.mark_printed(code_str, point=resolved_info.get("point"))
                else:
                    import db
                    with db.get_conn() as conn:
                        conn.execute("UPDATE pool_codes SET printed = 1 WHERE code = ?", (code_str,))
                        conn.commit()
            except Exception as e:
                logger.debug("Ошибка отметки printed=1 для кода ЧЗ: %s", e)

        return res

    def routed_get_printer_for_point(cfg: Dict[str, Any], point: str, *args, **kwargs):
        res = orig_get_printer_for_point(cfg, point, *args, **kwargs) if orig_get_printer_for_point else dict(cfg or {})
        res_copy = dict(res or {})
        bound_printer = resolve_bound_printer_for_scan(config_path=config_path)
        if bound_printer:
            lang = detect_lang_fn(bound_printer)
            res_copy["printer_name"] = bound_printer
            res_copy["name"] = bound_printer
            res_copy["printer_ip"] = ""
            res_copy["ip"] = ""
            res_copy["printer_lang"] = lang
            res_copy["lang"] = lang
        return res_copy

    printer_mod._orig_print_code = orig_print_code
    printer_mod.print_code = routed_print_code
    if orig_get_printer_for_point:
        printer_mod._orig_get_printer_for_point = orig_get_printer_for_point
        printer_mod.get_printer_for_point = routed_get_printer_for_point

    for mod in list(sys.modules.values()):
        if mod is not None:
            if hasattr(mod, "print_code"):
                try:
                    setattr(mod, "print_code", routed_print_code)
                except Exception:
                    pass
            if hasattr(mod, "get_printer_for_point") and orig_get_printer_for_point:
                try:
                    setattr(mod, "get_printer_for_point", routed_get_printer_for_point)
                except Exception:
                    pass

    _PRINT_ROUTER_INSTALLED = True
    logger.info("Глобальный маршрутизатор печати (PrintRouter) успешно установлен")


# ---------------------------------------------------------------------------
# 5. МОДЕЛЬ ДАННЫХ ПАРЫ ОБОРУДОВАНИЯ
# ---------------------------------------------------------------------------

class DevicePairConfig:
    """Конфигурация одной независимой рабочей пары: Сканер + Принтер"""
    def __init__(
        self,
        pair_id: int,
        name: str,
        scanner_type: str,     # 'usb-com', 'bt-spp', 'tcp', 'usb-hid'
        scanner_port: str,     # 'COM3', 'USB-HID', '192.168.1.101', etc.
        printer_name: str,     # Windows printer name
        printer_ip: str = "",  # RAW TCP IP (if network printer)
        printer_port: int = 9100,
        printer_lang: str = "auto",
        label_w: float = 58.0,
        label_h: float = 40.0,
        dpi: int = 203,
        enabled: bool = True,
        operator_name: str = "",
        operator_id: int = 0
    ):
        self.pair_id = pair_id
        self.name = name
        self.scanner_type = scanner_type
        self.scanner_port = scanner_port
        self.printer_name = printer_name
        self.printer_ip = printer_ip
        self.printer_port = printer_port
        self.printer_lang = printer_lang
        self.label_w = label_w
        self.label_h = label_h
        self.dpi = dpi
        self.enabled = enabled
        self.operator_name = str(operator_name or "").strip()
        self.operator_id = int(operator_id or 0)

        self.scans_count = 0
        self.prints_count = 0
        self.errors_count = 0
        self.last_barcode = ""
        self.last_status = "Ожидание сканирования"
        self.scanner_online = None
        self.last_active_time = 0.0


# ---------------------------------------------------------------------------
# 6. ПОТОК ЧТЕНИЯ СКАНЕРА (_ScannerWorkerThread)
# ---------------------------------------------------------------------------

def _tcp_scanner_endpoint(host, port=9100):
    host = str(host or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host or ""):
        raise ValueError("Укажите IPv4-адрес или имя TCP-сканера.")
    port = int(port)
    if not 1 <= port <= 65535:
        raise ValueError("Порт TCP-сканера должен быть от 1 до 65535.")
    return host, port


class _ScannerWorkerThread(QThread):
    """
    Выделенный фоновый поток непрерывного чтения конкретного сканера.
    Поддерживает сканеры как с суффиксом CR/LF, так и без суффикса (по таймауту 80 мс).
    """
    barcode_received = Signal(int, str, str)  # pair_id, barcode_text, event_id
    status_changed = Signal(int, str, bool)  # pair_id, status_text, is_alive

    def __init__(self, pair_cfg: DevicePairConfig, parent=None):
        super().__init__(parent)
        self.pair_cfg = pair_cfg
        self.pair_id = pair_cfg.pair_id
        self._running = True
        self._stop_requested = threading.Event()

    def request_stop(self):
        self._running = False
        self._stop_requested.set()

    def run(self):
        stype = self.pair_cfg.scanner_type.lower()
        if stype in ("usb-com", "bt-spp", "com") and self.pair_cfg.scanner_port.upper().startswith("COM"):
            self._run_serial_loop()
        elif stype == "tcp":
            self._run_tcp_loop()
        else:
            self.status_changed.emit(self.pair_id, "USB-HID (обработка через PrintRouter)", True)

    def _run_serial_loop(self):
        if not SERIAL_AVAILABLE:
            self.status_changed.emit(self.pair_id, "Ошибка: pyserial не установлен", False)
            return

        port_name = self.pair_cfg.scanner_port
        buffer = bytearray()
        last_rx_time = 0.0

        while self._running:
            ser = None
            try:
                self.status_changed.emit(self.pair_id, f"Подключение к {port_name}...", False)
                ser = serial.Serial(
                    port=port_name,
                    baudrate=9600,
                    timeout=0.05,
                    write_timeout=0.5
                )
                self.status_changed.emit(self.pair_id, f"В сети ({port_name})", True)

                while self._running:
                    chunk = ser.read(128)
                    now = time.time()
                    if chunk:
                        buffer.extend(chunk)
                        last_rx_time = now
                        while b'\r' in buffer or b'\n' in buffer:
                            pos_cr = buffer.find(b'\r')
                            pos_lf = buffer.find(b'\n')

                            pos = pos_cr if pos_cr != -1 else pos_lf
                            if pos_cr != -1 and pos_lf != -1:
                                pos = min(pos_cr, pos_lf)

                            line_raw = buffer[:pos]
                            if pos + 1 < len(buffer) and buffer[pos:pos+2] in (b'\r\n', b'\n\r'):
                                buffer = buffer[pos+2:]
                            else:
                                buffer = buffer[pos+1:]

                            code_str = line_raw.decode("utf-8", errors="replace").strip()
                            if code_str:
                                self._dispatch_barcode(code_str)
                    elif buffer and (now - last_rx_time) >= 0.08:
                        code_str = bytes(buffer).decode("utf-8", errors="replace").strip()
                        buffer.clear()
                        if code_str:
                            self._dispatch_barcode(code_str)

                    self._stop_requested.wait(0.01)

            except Exception as e:
                if self._running:
                    err_s = str(e).lower()
                    if "access is denied" in err_s or "permission" in err_s or "отказано в доступе" in err_s:
                        status = f"Порт {port_name} занят или недоступен. Повтор подключения…"
                    else:
                        status = f"Сбой порта {port_name}: {e}"
                    self.status_changed.emit(self.pair_id, status, False)
            finally:
                if ser and getattr(ser, "is_open", False):
                    try:
                        ser.close()
                    except Exception:
                        pass
            buffer.clear()
            self._stop_requested.wait(2.0)

    def _run_tcp_loop(self):
        endpoint = self.pair_cfg.scanner_port.strip()
        host, sep, port = endpoint.rpartition(":")
        try:
            host, port = _tcp_scanner_endpoint(host if sep else endpoint, port if sep else 9100)
        except (TypeError, ValueError) as exc:
            self.status_changed.emit(self.pair_id, f"Ошибка настройки TCP: {exc}", False)
            return

        while self._running:
            sock = None
            try:
                self.status_changed.emit(self.pair_id, f"Подключение к {host}:{port}...", False)
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(3.0)
                sock.connect((host, port))
                sock.settimeout(1.0)
                self.status_changed.emit(self.pair_id, f"В сети ({host})", True)

                buf = b""
                while self._running:
                    try:
                        data = sock.recv(1024)
                    except socket.timeout:
                        if buf.strip():
                            self._dispatch_barcode(buf.decode("utf-8", errors="replace").strip())
                        buf = b""
                        continue
                    if not data:
                        if buf.strip():
                            self._dispatch_barcode(buf.decode("utf-8", errors="replace").strip())
                        self.status_changed.emit(self.pair_id, f"Соединение с {host}:{port} закрыто", False)
                        self._stop_requested.wait(0.5)
                        break
                    *frames, buf = re.split(br"[\r\n]+", buf + data)
                    for frame in frames:
                        if frame.strip():
                            self._dispatch_barcode(frame.decode("utf-8", errors="replace").strip())
            except Exception as e:
                if self._running:
                    self.status_changed.emit(self.pair_id, f"Ошибка TCP {host}: {e}", False)
                    self._stop_requested.wait(3.0)
            finally:
                if sock:
                    sock.close()

    def _dispatch_barcode(self, raw_code: str):
        # Один завершённый кадр — одно событие. Одинаковый ШК бывает на разных товарах.
        if not self._stop_requested.is_set():
            self.barcode_received.emit(self.pair_id, raw_code, uuid4().hex)


class _PrintJobTask(QRunnable):
    def __init__(self, job, finished, route_error="", check_route=None, *, completion=None, defer_completion=None):
        super().__init__()
        self.job = job
        self.finished = finished
        self.route_error = route_error
        self.check_route = check_route
        self.completion = completion
        self.defer_completion = defer_completion

    def _send(self):
        from printer import print_code

        job = self.job
        send_started = False
        try:
            config = json.loads(job["print_config"])
            config.update(
                _fixed_printer=True, _verified_cz_code=True, gtin=job["gtin"], sn=job["sn"],
                shk=config.get("shk") or job["barcode"], _scanner_key=job["scanner_id"],
            )
            route_error = self.route_error or (self.check_route(job) if self.check_route else "")
            if route_error:
                return False, route_error, False, True
            if config.get("group_label"):
                from printer import print_pallet_label
                device = find_windows_printer(config["printer_name"]) if config.get("printer_name") else None
                if not config.get("printer_ip") and not (device and device.get("online")):
                    return False, "Принтер палет недоступен.", False, True
                send_started = True
                result = print_pallet_label(job["cz_code"], config)
            else:
                config["_history_job_id"] = job["id"]
                config["_history_exact_copy"] = bool(config.get("_original_job_id"))
                send_started = True
                result = print_code(job["cz_code"], config)
            uncertain = bool(result.get("uncertain"))
            # Only explicit pre-transport failures prove it is safe to move the same code.
            known_unsent = not uncertain and result.get("error_code") in (
                "PRINTER_OFFLINE", "PRINTER_ROUTE", "NET_ERROR",
            )
            return bool(result.get("ok")), str(result.get("info") or ""), uncertain, known_unsent
        except Exception as exc:
            logger.exception("Ошибка отправки задания печати %s", job["id"])
            return False, str(exc), send_started, not send_started

    def run(self):
        # A retry of the database write starts here with the captured result.
        # The transport is only called on the first attempt.
        outcome = self.completion if self.completion is not None else self._send()
        success, message, uncertain, known_unsent = outcome
        try:
            if uncertain:
                updated = print_jobs.mark_uncertain(self.job["id"], message)
            elif known_unsent:
                updated = print_jobs.finish(self.job["id"], success, message, known_unsent=True)
            else:
                updated = print_jobs.finish(self.job["id"], success, message)
        except Exception:
            logger.exception("Не удалось сохранить результат печати %s", self.job["id"])
            if self.defer_completion:
                self.defer_completion(self.job, outcome)
            return
        if updated:
            self.finished.emit(updated)


# ---------------------------------------------------------------------------
# 8. ЦЕНТРАЛЬНЫЙ ДИСПЕТЧЕР (WorkstationEngine)
# ---------------------------------------------------------------------------

class WorkstationEngine(QObject):
    """
    Ядро управления N параллельными парами оборудования на одном компьютере.
    """
    pair_updated = Signal(int, dict)                    # pair_id, stats_dict
    code_processed = Signal(int, str, str)              # pair_id, barcode, status
    ui_notification = Signal(str, str, bool)            # message, level, show_dialog
    print_job_finished = Signal(dict)

    def __init__(self, store_instance=None, parent=None):
        super().__init__(parent)
        global _ENGINE_INSTANCE
        _ENGINE_INSTANCE = self
        self._parent_ref = parent
        self.store = store_instance
        self.pairs: Dict[int, DevicePairConfig] = {}
        self.threads: Dict[int, _ScannerWorkerThread] = {}
        self._shutdown_started = None
        self._shutdown_warning = ""
        self._completion_lock = threading.Lock()
        self._pending_completions = {}
        self.thread_pool = QThreadPool(self)
        self.thread_pool.setMaxThreadCount(max(10, self.thread_pool.maxThreadCount()))

        self.ui_notification.connect(self._on_ui_notification)
        self.print_job_finished.connect(self._on_print_job_finished)

        self._attach_store_and_operator_hooks()
        install_global_print_router()

        if PYSIDE_AVAILABLE:
            self._printer_watcher_timer = QTimer(self)
            self._printer_watcher_timer.setInterval(5000)
            self._printer_watcher_timer.timeout.connect(self._check_live_printer_tick)
            self._printer_watcher_timer.start()
            print_jobs.recover_interrupted()
            self._print_queue_timer = QTimer(self)
            self._print_queue_timer.setInterval(1000)
            self._print_queue_timer.timeout.connect(self.pump_print_queue)
            self._print_queue_timer.start()

    def _attach_store_and_operator_hooks(self):
        """
        Интегрирует связывание ШК->ЧЗ напрямую в методы Store (take_code, process_scan)
        и в методы OperatorWindow (_show_result, toast), чтобы при любом сканировании
        карточка результата, печать и окна ошибок работали синхронно.
        """
        install_barcode_resolver_hooks()
        install_global_scan_event_filter()

        if self.store is not None:
            def _store_get_free_code(barcode: str, scanner_id: Optional[int] = None, point: Optional[str] = None) -> Optional[str]:
                res = resolve_and_claim_cz_code(barcode, store=self.store, point=point, claim=True)
                return res.get("code") if res.get("ok") else None

            self.store.get_free_code_for_barcode = _store_get_free_code
            self.store.resolve_and_claim_cz_code = lambda barcode, point=None, claim=True: resolve_and_claim_cz_code(
                barcode, store=self.store, point=point, claim=claim
            )

            # Перехватываем Store.take_code(gtin, point=None), чтобы он находил связанный ЧЗ
            # для 13/14-значных ШК, кодов из gtin_map и отклонял __UNKNOWN_SHK__
            if hasattr(self.store, "take_code") and not hasattr(self.store, "_orig_take_code"):
                orig_take_code = self.store.take_code

                def _hooked_take_code(gtin: str, point: Optional[str] = None, *args, **kwargs):
                    gtin_str = str(gtin or "").strip()
                    if not gtin_str or gtin_str.startswith("__UNKNOWN_SHK__:"):
                        return None
                    res = resolve_and_claim_cz_code(
                        gtin_str,
                        store=self.store,
                        point=point or getattr(self.store, "current_point", None),
                        claim=True
                    )
                    if res.get("ok"):
                        return {
                            "id": res.get("id", 0),
                            "gtin": res["gtin"],
                            "code": res["code"],
                            "sn": res.get("sn", ""),
                            "used": True,
                            "point": res.get("point") or point or getattr(self.store, "current_point", ""),
                        }
                    return None

                self.store._orig_take_code = orig_take_code
                self.store.take_code = _hooked_take_code

            # Перехватываем Store.process_scan(foreign_code, point=None, ...), чтобы в словарь ответа
            # всегда добавлялись ключи status ('ok' | 'error') и message с точным текстом «Неизвестный ШК...»
            if hasattr(self.store, "process_scan") and not hasattr(self.store, "_orig_process_scan"):
                orig_process_scan = self.store.process_scan

                def _hooked_process_scan(foreign_code: str, *args, **kwargs):
                    res = orig_process_scan(foreign_code, *args, **kwargs)
                    if isinstance(res, dict):
                        cz_obj = res.get("cz")
                        if cz_obj:
                            res.setdefault("status", "ok")
                            res.setdefault("code", cz_obj.get("code"))
                        else:
                            res["status"] = "error"
                            clean_bc = clean_scanned_barcode(foreign_code)
                            err_msg = _LAST_SCAN_ERROR_INFO or f"Неизвестный ШК ({clean_bc}): не удалось связать ШК и Честный Знак"
                            res["message"] = err_msg
                            res["info"] = err_msg
                            _notify_operator_ui(err_msg, "err", show_dialog=False)
                    return res

                self.store._orig_process_scan = orig_process_scan
                self.store.process_scan = _hooked_process_scan

        op_win = _find_operator_window()
        if op_win is not None:
            # Перехватываем _show_result в OperatorWindow, чтобы при ошибке неизвестного ШК
            # на главной карточке окна оператора отображался точный заголовок «Неизвестный ШК»
            if hasattr(op_win, "_show_result") and not hasattr(op_win, "_orig_show_result"):
                orig_show_result = op_win._show_result

                def _hooked_show_result(state: str, *args, **kwargs):
                    if state == "error" and _LAST_SCAN_ERROR_INFO and (time.time() - _LAST_SCAN_ERROR_TS) < 2.0:
                        if _LAST_SCAN_ERROR_CODE == "UNKNOWN_BARCODE":
                            kwargs["message"] = "Неизвестный ШК — не связан с ЧЗ"
                            kwargs["sub"] = _LAST_SCAN_ERROR_INFO
                        elif _LAST_SCAN_ERROR_CODE == "NO_FREE_CODES":
                            kwargs["message"] = "Нет свободных кодов ЧЗ"
                            kwargs["sub"] = _LAST_SCAN_ERROR_INFO
                    return orig_show_result(state, *args, **kwargs)

                op_win._orig_show_result = orig_show_result
                op_win._show_result = _hooked_show_result

            toast = getattr(op_win, "toast", None)
            if toast is not None and hasattr(toast, "show_message") and not hasattr(toast, "_orig_show_message"):
                orig_show = toast.show_message

                def _hooked_show_message(msg: str, kind: str = "ok", *args, **kwargs):
                    global _LAST_SCAN_ERROR_INFO
                    if kind in ("err", "warn", "error", "warning") and _LAST_SCAN_ERROR_INFO:
                        if (time.time() - _LAST_SCAN_ERROR_TS) < 2.0:
                            msg = _LAST_SCAN_ERROR_INFO
                            kind = "err"
                    return orig_show(msg, kind, *args, **kwargs)

                toast._orig_show_message = orig_show
                toast.show_message = _hooked_show_message

            # Устанавливаем начальный фокус в поле ввода сканера
            scan_in = getattr(op_win, "scan_input", None) or getattr(op_win, "input_code", None)
            if scan_in is not None:
                try:
                    scan_in.setFocus()
                except Exception:
                    pass

    @Slot(str, str, bool)
    def _on_ui_notification(self, message: str, level: str, show_dialog: bool):
        _show_operator_feedback_direct(message, level, show_dialog)

    def register_pair(self, pair_cfg: DevicePairConfig):
        """Регистрация независимой пары 'Сканер -> Принтер'"""
        self.pairs[pair_cfg.pair_id] = pair_cfg
        logger.info("Зарегистрирована рабочая пара #%d: [%s -> %s]",
                    pair_cfg.pair_id, pair_cfg.scanner_port, pair_cfg.printer_name)

    def load_pairs_from_config(self, config_path: str = "devices_config.json") -> int:
        """
        Автоматическая загрузка привязок 'Сканер -> Принтер', выбранных старшим смены
        в админ-панели (из файла devices_config.json и таблиц Store).
        """
        self._attach_store_and_operator_hooks()
        install_global_print_router(config_path=config_path)

        p = _resolve_config_path(config_path)
        bindings = {}
        hid_scanners = {}
        operators = None
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                bindings = data.get("bindings") or {}
                hid_scanners = data.get("hid_scanners") or {}
                if "bindings_operators" in data:
                    operators = {str(key).strip().upper(): value for key, value in
                                 (data.get("bindings_operators") or {}).items()}
                cfg_pairs = data.get("pairs", [])
                if cfg_pairs:
                    self.pairs.clear()
                    for item in cfg_pairs:
                        cfg = DevicePairConfig(
                            pair_id=int(item.get("pair_id", len(self.pairs) + 1)),
                            name=item.get("name", f"Пост #{len(self.pairs) + 1}"),
                            scanner_type=item.get("scanner_type", "usb-com"),
                            scanner_port=item.get("scanner_port", ""),
                            printer_name=item.get("printer_name", ""),
                            printer_ip=item.get("printer_ip", ""),
                            printer_port=int(item.get("printer_port", 9100)),
                            printer_lang=item.get("printer_lang", "auto"),
                            label_w=float(item.get("label_w", 58.0)),
                            label_h=float(item.get("label_h", 40.0)),
                            dpi=int(item.get("dpi", 203)),
                            enabled=bool(item.get("enabled", True)),
                            operator_name=str(item.get("operator_name") or (data.get("bindings_operators") or {}).get(item.get("scanner_port", ""), {}).get("operator_name", "")),
                            operator_id=int(item.get("operator_id") or (data.get("bindings_operators") or {}).get(item.get("scanner_port", ""), {}).get("operator_id", 0) or 0),
                        )
                        self.register_pair(cfg)
            except Exception as e:
                logger.error("Ошибка загрузки пар из %s: %s", p, e)

        # Подгружаем активные COM/TCP-сканеры этого ПК, настроенные в дереве устройств.
        if self.store is not None and hasattr(self.store, "list_computers"):
            try:
                existing_ports = {pair.scanner_port.upper() for pair in self.pairs.values() if pair.scanner_port}
                identity = getattr(self.store, "local_point", None)
                if identity is not None:
                    local_id = identity.computer_id
                    comp = self.store.get_computer(local_id) if local_id else None
                    computers = [comp] if comp else []
                else:
                    computers = self.store.list_computers()
                for comp in computers:
                    printers = {pr["id"]: pr for pr in self.store.list_printers_for_computer(comp["id"])}
                    for sc in self.store.list_scanners_for_computer(comp["id"]):
                        if not sc.get("enabled", True):
                            continue
                        scanner_type = str(sc.get("connect_type") or "usb-com").strip().lower()
                        endpoint = str(sc.get("com_port") or "").strip()
                        if scanner_type == "tcp":
                            try:
                                host, port = _tcp_scanner_endpoint(sc.get("ip"), sc.get("port") or 9100)
                            except (TypeError, ValueError):
                                logger.warning("Некорректно настроен TCP-сканер %s", sc.get("name") or "")
                                continue
                            endpoint = f"{host}:{port}"
                        route = printers.get(sc.get("printer_id"), {})
                        if endpoint and endpoint.upper() not in existing_ports:
                            pid = max(self.pairs, default=0) + 1
                            self.register_pair(DevicePairConfig(
                                pair_id=pid,
                                name=sc.get("name", f"Пост #{pid}"),
                                scanner_type=scanner_type,
                                scanner_port=endpoint,
                                printer_name=route.get("name") or "",
                                printer_ip=route.get("ip") or "",
                                printer_port=route.get("port") or 9100,
                                printer_lang=route.get("lang") or "auto",
                                enabled=True
                            ))
                            existing_ports.add(endpoint.upper())
            except Exception as e:
                logger.debug("Ошибка чтения сканеров из Store: %s", e)

        for key, name in hid_scanners.items():
            self.register_hid_scanner(key, name)
        for scanner_key, printer_name in bindings.items():
            self._set_pair_printer(scanner_key, printer_name or "")
        if operators is not None:
            for pair in self.pairs.values():
                operator = operators.get(pair.scanner_port.strip().upper()) or {}
                pair.operator_name = str(operator.get("operator_name") or "")
                pair.operator_id = int(operator.get("operator_id") or 0)
        logger.info("Активно %d рабочих пар сканер->принтер", len(self.pairs))
        return len(self.pairs)

    def printer_routes(self):
        """Raw configured routes, including offline and explicitly unbound posts."""
        return {
            pair.scanner_port.strip().upper(): {
                "printer_name": pair.printer_name, "printer_ip": pair.printer_ip,
                "printer_port": pair.printer_port, "printer_lang": pair.printer_lang,
                "label_width_mm": pair.label_w, "label_height_mm": pair.label_h,
                "dpi": pair.dpi, "enabled": pair.enabled, "_fixed_printer": True,
            } for pair in self.pairs.values() if pair.scanner_port.strip()
        }

    def printer_binding_conflicts(self, config, scanner_key=None):
        return _printer_conflicts(self.printer_routes(), config, scanner_key)

    def printer_route(self, scanner_key):
        key = str(scanner_key or "").strip().upper()
        routes = self.printer_routes()
        if key == "USB-HID" and not routes:
            return {}  # legacy standalone, no configured scanner-to-printer pairs
        route = dict(routes.get(key) or {}, _fixed_printer=True)
        if route.get("enabled") is False:
            route["_route_error"] = f"Пост {key} отключён."
        elif not print_jobs.printer_target(route):
            route["_route_error"] = f"Для сканера {key} не назначен принтер."
        else:
            conflicts = _printer_conflicts(routes, route, key)
            if conflicts:
                route["_route_error"] = _conflict_message(route, conflicts)
        return route

    def print_readiness(self, scanner_key=None):
        """Resolve one real post; never infer a worker from an admin account or a printer."""
        identity = getattr(self.store, "local_point", None)
        if identity is not None and not identity.point_id:
            return "", {}, "Назначьте этому ПК точку в разделе «Точки и ПК»."
        if scanner_key is None:
            routes = self.printer_routes()
            ready = [self.print_readiness(key) for key in routes]
            allowed = [result for result in ready if not result[2]]
            if len(allowed) == 1:
                return allowed[0]
            if len(allowed) > 1:
                return "", {}, "Готовы несколько постов. Используйте сканер нужного поста."
            if len(ready) == 1:
                return ready[0]
            return "", {}, "Назначьте оператора и привяжите сканер к принтеру в настройках поста."

        key = str(scanner_key).strip().upper()
        route = self.printer_route(key)
        if route.get("_route_error"):
            return key, route, route["_route_error"]
        pair = self.get_scanner_pair(key)
        if not pair or not print_jobs.printer_target(route):
            return key, route, "Привяжите сканер к принтеру в настройках поста."
        operator_id = pair.operator_id
        if operator_id:
            try:
                import db
                with db.get_conn() as conn:
                    row = conn.execute(
                        "SELECT full_name FROM operators WHERE id=? AND active=1", (operator_id,)
                    ).fetchone()
                if row and str(row["full_name"] or "").strip():
                    return key, dict(route, _operator_id=operator_id, _operator_name=row["full_name"]), ""
            except Exception as exc:
                logger.debug("Не удалось проверить оператора поста %s: %s", key, exc)
        return key, route, f"Назначьте оператора поста {key} в «Операторы постов»."

    def _print_readiness_for_target(self, config):
        target = print_jobs.printer_target(config)
        if not target:
            return self.print_readiness()
        matches = [key for key, route in self.printer_routes().items() if print_jobs.printer_target(route) == target]
        if len(matches) != 1:
            return "", {}, "Этот принтер должен быть привязан ровно к одному сканеру с назначенным оператором."
        return self.print_readiness(matches[0])

    def pallet_readiness(self, config=None):
        # The pallet printer belongs to the point, not to an individual scanner.
        if config is not None and not print_jobs.printer_target(config):
            return "Назначьте принтер в «Принтер и этикетка палет»."
        if not any(not self.print_readiness(key)[2] for key in self.printer_routes()):
            return "Для печати этикетки палеты нужен хотя бы один пост с оператором и привязанным принтером."
        if config and (config.get("dedicated") or (config.get("group_label") or {}).get("dedicated")):
            conflicts = self.printer_binding_conflicts(config)
            if conflicts:
                return _conflict_message(config, conflicts)
        return ""

    def job_print_error(self, job):
        return self._print_dispatch_error(job)

    def _print_dispatch_error(self, job):
        point = job.get("point_id")
        if point and point != getattr(self.store, "current_point", None):
            return "Задание относится к другой точке. Проверьте назначение этого ПК."
        try:
            config = json.loads(job["print_config"])
        except (ValueError, TypeError):
            return "Не удалось прочитать принтер сохранённого задания."
        if not isinstance(config, dict):
            return "Не удалось прочитать принтер сохранённого задания."
        if config.get("group_label"):
            return self.pallet_readiness(config)
        key = str(job["scanner_id"] or "").strip().upper()
        if key in ("", "РУЧНОЙ ВВОД"):
            _, route, error = self._print_readiness_for_target(config)
        else:
            _, route, error = self.print_readiness(key)
        if error:
            return error
        if config.get("_original_job_id") and not print_jobs.scanner_matches(job):
            return "Изменился сканер исходного поста. Копия не отправлена."
        if config.get("_original_job_id") and route.get("_operator_id") != job.get("operator_id"):
            return "Оператор исходного поста изменился. Копия не отправлена."
        if print_jobs.printer_target(route) != job["printer_id"]:
            return "Принтер поста изменился. Старое задание не отправлено на другой принтер."
        return ""

    def get_scanner_pair(self, scanner_key: str) -> Optional[DevicePairConfig]:
        key = scanner_key.strip().upper()
        return next((pair for pair in self.pairs.values() if pair.scanner_port.strip().upper() == key), None)

    def register_hid_scanner(self, key, name):
        pair = self.get_scanner_pair(key)
        if pair is None:
            pair = DevicePairConfig(max(self.pairs, default=0) + 1, name, "usb-hid", key, "")
            self.register_pair(pair)
        return pair

    def _set_pair_printer(self, scanner_key: str, printer_name: str) -> Optional[DevicePairConfig]:
        key = scanner_key.strip().upper()
        pair = self.get_scanner_pair(key)
        if pair is None:
            is_hid = key.startswith("USB-HID")
            if not (is_hid or re.fullmatch(r"COM\d+", key)):
                return None
            pair_id = max(self.pairs, default=0) + 1
            pair = DevicePairConfig(pair_id, f"Пост {key}", "usb-hid" if is_hid else "usb-com", key, printer_name)
            self.register_pair(pair)
        elif pair.printer_name.strip().casefold() != printer_name.strip().casefold() or not printer_name:
            pair.printer_name = printer_name
            pair.printer_ip = ""
            pair.printer_lang = "auto"
        return pair

    def update_printer_binding(self, scanner_key: str, printer_name: str) -> None:
        """Переключить только выбранную пару; действующие читатели портов продолжают работу."""
        config = {"printer_name": printer_name}
        conflicts = self.printer_binding_conflicts(config, scanner_key)
        if printer_name and conflicts:
            raise ValueError(_conflict_message(config, conflicts))
        pair = self._set_pair_printer(scanner_key, printer_name)
        if pair is not None:
            if pair.enabled and pair.scanner_type != "usb-hid" and pair.pair_id not in self.threads:
                self._start_scanner_thread(pair)
            self._notify_pair_update(pair.pair_id)

    def _start_scanner_thread(self, pair: DevicePairConfig) -> None:
        thread = _ScannerWorkerThread(pair, self)
        thread.barcode_received.connect(self.handle_incoming_scan)
        thread.status_changed.connect(self._on_scanner_status_changed)
        self.threads[pair.pair_id] = thread
        thread.start()

    def _check_live_printer_tick(self):
        """Периодический опрос физического подключения принтера (каждые 2 сек) для авто-разблокировки сканирования."""
        try:
            update_operator_printer_badge()
        except Exception:
            pass

    def start_all(self):
        """
        Запуск изолированных потоков для всех активных сканеров.
        """
        if self._shutdown_started is not None:
            return
        self.stop_all()
        self.load_pairs_from_config("devices_config.json")
        for cfg in self.pairs.values():
            if cfg.enabled and cfg.scanner_type != "usb-hid":
                self._start_scanner_thread(cfg)
        try:
            update_operator_printer_badge()
        except Exception:
            pass

    def _request_scanner_stop(self):
        for thread in self.threads.values():
            thread.request_stop()

    def _release_scanner_threads(self):
        for thread in self.threads.values():
            thread.deleteLater()
        self.threads.clear()

    def stop_all(self):
        """При замене конфигурации дождаться освобождения устройства старым потоком."""
        self._request_scanner_stop()
        for thread in self.threads.values():
            thread.wait()
        self._release_scanner_threads()

    def begin_shutdown(self):
        """Остановить приём новых заданий, не блокируя поток интерфейса."""
        if self._shutdown_started is not None:
            return
        self._shutdown_started = time.monotonic()
        for name in ("_print_queue_timer", "_printer_watcher_timer"):
            timer = getattr(self, name, None)
            if timer is not None:
                timer.stop()
        self._request_scanner_stop()

    def shutdown_ready(self):
        """Qt may close the window only after scanner and print workers have exited."""
        global _ENGINE_INSTANCE
        if self._shutdown_started is None:
            return False
        retry_allowed = time.monotonic() - self._shutdown_started < 8
        if retry_allowed:
            self._retry_print_completions()
        if any(not thread.isFinished() for thread in self.threads.values()) or self.thread_pool.activeThreadCount():
            return False
        with self._completion_lock:
            unsaved = len(self._pending_completions)
        if unsaved and retry_allowed:
            return False
        if unsaved:
            self._shutdown_warning = (
                f"Не удалось сохранить результат {unsaved} заданий печати. При следующем запуске "
                "проверьте физические этикетки и очередь в «Заданиях печати». Повтора без проверки не будет."
            )
            logger.error("%s", self._shutdown_warning)
        self._release_scanner_threads()
        if _ENGINE_INSTANCE is self:
            _ENGINE_INSTANCE = None
        return True

    def shutdown_warning(self):
        return self._shutdown_warning

    @Slot(int, str, str)
    def handle_incoming_scan(self, pair_id: int, scanned_barcode: str, event_id=None):
        """Поставить скан отдельного COM/TCP-поста в очередь без общего поля ввода."""
        if self._shutdown_started is not None:
            return
        pair = self.pairs.get(pair_id)
        if not pair:
            return

        # Проверка: не отсканирован ли персональный бэйдж оператора (OP-XXXX)
        op_badge = find_operator_by_badge(scanned_barcode)
        if op_badge is not None:
            pair.operator_name = op_badge["full_name"]
            pair.operator_id = int(op_badge["id"])
            pair.last_status = f"👤 Вошёл оператор: {pair.operator_name}"
            pair.last_active_time = time.time()
            try:
                cfg_p = _resolve_config_path("devices_config.json")
                cfg_d = json.loads(cfg_p.read_text(encoding="utf-8")) if cfg_p.exists() else {}
                b_ops = dict(cfg_d.get("bindings_operators") or {})
                b_ops[pair.scanner_port] = {"operator_id": pair.operator_id, "operator_name": pair.operator_name}
                cfg_d["bindings_operators"] = b_ops
                cfg_p.write_text(json.dumps(cfg_d, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            self._notify_pair_update(pair_id)
            _notify_operator_ui(f"Пост {pair.name}: вошёл {pair.operator_name}", "ok", show_dialog=False)
            return

        config = {
            "printer_name": pair.printer_name, "printer_ip": pair.printer_ip,
            "printer_port": pair.printer_port, "printer_lang": pair.printer_lang,
            "label_width_mm": pair.label_w, "label_height_mm": pair.label_h, "dpi": pair.dpi, "copies": 1,
        }
        outcome = self.submit_scan(
            scanned_barcode, pair.scanner_port, config, event_id=event_id,
            operator=pair.operator_name or pair.name, operator_id=pair.operator_id or None,
        )
        if outcome.get("duplicate"):
            return
        if outcome.get("pallet"):
            pair.last_status = outcome["info"]
            self._notify_pair_update(pair_id)
            return
        pair.scans_count += 1
        pair.last_barcode = scanned_barcode
        pair.last_active_time = time.time()
        if outcome.get("ok"):
            pair.last_status = "Этикетка в очереди печати"
        else:
            pair.errors_count += 1
            pair.last_status = outcome.get("info") or "Ошибка сканирования"
            self.code_processed.emit(pair_id, scanned_barcode, outcome.get("error_code", "ERROR"))
        self._notify_pair_update(pair_id)

    def submit_scan(self, barcode, scanner_key, config, *, event_id=None, operator=None, operator_id=None):
        from aggregation import is_pallet_code, lookup
        code = clean_scanned_barcode(barcode)
        if re.fullmatch(r"OP-[0-9]+", code, re.IGNORECASE):
            return {"ok": False, "error_code": "OPERATOR_BADGE", "info": "Бэйдж не является кодом товара."}
        if is_pallet_code(code):
            pallet = lookup(code)
            if pallet is None:
                return {"ok": False, "error_code": "PALLET_NOT_FOUND", "info": "Палет с этим кодом не найден."}
            return {"ok": True, "pallet": True, "pallet_code": code,
                    "info": f"Палета №{pallet['number']} · {pallet['name']}"}
        if isinstance(self, WorkstationEngine):
            if self._shutdown_started is not None:
                return {"ok": False, "error_code": "SHUTTING_DOWN", "info": "Dotmark завершает работу."}
            identity = getattr(self.store, "local_point", None)
            if identity is not None and not identity.point_id:
                return {"ok": False, "error_code": "NO_POINT",
                        "info": "Назначьте этому ПК точку в разделе «Точки и ПК»."}
            key = str(scanner_key or "").strip().upper()
            scanner_key, route, error = self.print_readiness(None if key == "РУЧНОЙ ВВОД" else key)
            if error:
                return {"ok": False, "error_code": "PRINTER_ROUTE", "info": error}
            config = dict(config, **route)
            config.update(name=route.get("printer_name", ""), ip=route.get("printer_ip", ""),
                          port=route.get("printer_port", 9100), lang=route.get("printer_lang", "auto"))
            operator_id, operator = route["_operator_id"], route["_operator_name"]
        point = getattr(self.store, "current_point", None) or ""
        import db
        from sync import assigned_gtin_templates, uses_assigned_orders

        with db.get_conn() as conn:
            settings = dict(conn.execute(
                "SELECT key,value FROM meta WHERE key IN ("
                "'active_batch_name','active_batch_template_code','active_batch_gtin','active_package_id',"
                "'assigned_order_revision','assigned_package_id','assigned_gtin_templates',"
                "'assigned_template_source','assigned_template_error')"
            ).fetchall())
        setting = settings.get
        batch_name = setting("active_batch_name") or ""
        package = setting("active_package_id") or ""
        requires_order = uses_assigned_orders(self.store)
        variants = assigned_gtin_templates(setting("assigned_gtin_templates")) if requires_order else None
        assignment_rejection = None
        if requires_order and (
            not setting("assigned_order_revision") or not package or package != setting("assigned_package_id")
        ):
            assignment_rejection = {
                "ok": False, "error_code": "NO_ASSIGNED_ORDER", "info": "Ожидание партии от старшего смены",
            }
            # Не записываем отказ в историю уже снятой или не той партии.
            batch_name = package = ""
        elif requires_order and (setting("assigned_template_source") != "master-catalog"
                                 or not setting("active_batch_template_code") or variants is None):
            assignment_rejection = {
                "ok": False, "error_code": "NO_ASSIGNED_TEMPLATE",
                "info": setting("assigned_template_error") or "Дождитесь проверки шаблона заказа с Мастер-ПК",
            }
        if assignment_rejection is not None and (
            not code or code.startswith("__UNKNOWN_SHK__:") or re.fullmatch(r"OP-[0-9]+", code, re.IGNORECASE)
        ):
            return assignment_rejection
        printer_config = dict(config)
        if batch_name:
            printer_config["template_code"] = setting("active_batch_template_code") or ""
        # Snapshot the post's operator; a later shift change can't rewrite this scan.
        event = {
            "id": event_id or uuid4().hex,
            "scanner": scanner_key,
            "scanner_uid": scan_reporting.scanner_identity(scanner_key),
            "operator": operator or getattr(self.store, "current_operator", ""),
            "operator_id": operator_id,
            "batch_name": batch_name,
            "batch_gtin": setting("active_batch_gtin") or "",
            "package_id": package if batch_name else "",
            "gtin_templates": variants,
            "config": printer_config,
        }
        if assignment_rejection is not None:
            outcome = assignment_rejection
        elif print_jobs.printer_target(config):
            outcome = resolve_and_claim_cz_code(
                barcode, store=self.store, point=point, claim=True, scan_event=event,
            )
        else:
            outcome = {"ok": False, "info": "Назначьте принтер для этого сканера",
                       "error_code": "NO_PRINTER_BINDING"}
        if outcome.get("ok"):
            self.pump_print_queue()
        elif outcome.get("error_code") not in ("DB_ERROR", "DB_UNAVAILABLE"):
            try:
                recorded = scan_reporting.record_rejected(event, point, barcode, outcome.get("info"))
            except Exception:
                if assignment_rejection is None:
                    raise
                logger.exception("Не удалось записать отказ скана до назначения партии или шаблона")
                return outcome
            if not recorded:
                return {"ok": True, "duplicate": True}
        return outcome

    def enqueue_reprints(self, items, config, *, scanner_key=None):
        import db

        if self._shutdown_started is not None:
            return 0
        key, route, error = (self.print_readiness(scanner_key) if scanner_key
                             else self._print_readiness_for_target(config))
        if (error or print_jobs.printer_target(config) != print_jobs.printer_target(route)
                or config.get("_operator_id", route["_operator_id"]) != route["_operator_id"]):
            return 0
        config = dict(config, **route)
        config.update(name=route.get("printer_name", ""), ip=route.get("printer_ip", ""),
                      port=route.get("printer_port", 9100), lang=route.get("printer_lang", "auto"))
        point = getattr(self.store, "current_point", None)
        if not point or not items or any(item.get("point_id") != point for item in items):
            return 0
        with db.get_conn() as conn:
            for item in items:
                event = {
                    "id": uuid4().hex, "scanner": key, "scanner_uid": scan_reporting.scanner_identity(key),
                    "operator": route["_operator_name"], "operator_id": route["_operator_id"],
                    "batch_name": item.get("batch_name") or "", "package_id": item.get("package_id") or "",
                    "config": dict(config, template_code=item.get("template_code") or ""),
                }
                print_jobs.enqueue(conn, event, dict(item, point=point), is_copy=True)
        self.pump_print_queue()
        return len(items)

    def replacement_route_for_job(self, job):
        if self._shutdown_started is not None or not print_jobs.is_known_unsent(job):
            return {}, ""
        point = job["point_id"]
        if not point or point != getattr(self.store, "current_point", None):
            return {}, "Задание относится к другой точке. Проверьте назначение этого ПК."
        config = json.loads(job["print_config"])
        if config.get("group_label"):
            from aggregation import label_profile
            try:
                route = label_profile(point)
            except (TypeError, ValueError):
                return {}, "Не удалось загрузить настройку принтера палет."
            error = self.pallet_readiness(route) if route else "Назначьте новый принтер палет."
        else:
            _, route, error = self.print_readiness(job["scanner_id"])
        if error:
            return {}, error
        target = print_jobs.printer_target(route)
        if not target or target == job["printer_id"]:
            return {}, ""
        return route, ""

    def _defer_print_completion(self, job, outcome):
        # Owned by this live engine, not inferred from a PID. Keep the outcome even
        # if SQLite briefly cannot record it. Do not put the job back in the send queue.
        with self._completion_lock:
            self._pending_completions[job["id"]] = (job, outcome, time.monotonic() + 1)

    def _retry_print_completions(self):
        now = time.monotonic()
        with self._completion_lock:
            due = [key for key, entry in self._pending_completions.items() if entry[2] <= now]
            entries = [self._pending_completions.pop(key) for key in due]
        for job, outcome, _ in entries:
            self.thread_pool.start(_PrintJobTask(job, self.print_job_finished, completion=outcome,
                                                 defer_completion=self._defer_print_completion))

    def is_saving_print_result(self, job_id):
        with self._completion_lock:
            return job_id in self._pending_completions

    @Slot()
    def pump_print_queue(self):
        if self._shutdown_started is not None:
            return
        try:
            self._retry_print_completions()
            for printer_id in print_jobs.ready_printers():
                job = print_jobs.take_next(printer_id)
                if job:
                    # A task waiting for a free thread may outlive a change of operator or binding.
                    self.thread_pool.start(_PrintJobTask(job, self.print_job_finished,
                                                         check_route=self.job_print_error,
                                                         defer_completion=self._defer_print_completion))
        except Exception:
            logger.exception("Не удалось запустить очередь печати")

    @Slot(dict)
    def _on_print_job_finished(self, job):
        pair = self.get_scanner_pair(job["scanner_id"])
        success = job["status"] == "printed"
        config = json.loads(job["print_config"])
        printer_name = config.get("printer_name") or config.get("printer_ip") or config.get("name") or config.get("ip")
        if pair and not job["is_copy"]:
            if success:
                pair.prints_count += 1
                pair.last_status = f"Принято на печать · {printer_name}"
            else:
                pair.errors_count += 1
                pair.last_status = f"Ошибка печати: {job['error']}"
            self._notify_pair_update(pair.pair_id)
            self.code_processed.emit(pair.pair_id, job["barcode"], job["status"])
        if not job["is_copy"]:
            record_scanner_stat(
                scanner_name=job["scanner_id"], printer_name=printer_name, point_id=job["point_id"],
                gtin=job["gtin"], sn=job["sn"], status="ok" if success else "error",
                operator_name=job["operator"],
            )
            if self.store is not None:
                try:
                    self.store.log(
                        "Печать этикетки ЧЗ" if success else "Ошибка печати ЧЗ",
                        point=job["point_id"], operator=job["operator"], gtin=job["gtin"], sn=job["sn"],
                        result=str(printer_name) if success else job["error"],
                    )
                except Exception:
                    logger.exception("Не удалось записать результат задания %s в журнал", job["id"])
        self.pump_print_queue()

    def _on_scanner_status_changed(self, pair_id: int, text: str, is_alive: bool):
        if self._shutdown_started is not None:
            return
        pair = self.pairs.get(pair_id)
        if pair:
            pair.scanner_online = bool(is_alive)
            pair.last_status = text
            self._notify_pair_update(pair_id)

    def _notify_pair_update(self, pair_id: int):
        pair = self.pairs.get(pair_id)
        if not pair:
            return
        data = {
            "pair_id": pair.pair_id,
            "name": pair.name,
            "scanner": pair.scanner_port,
            "printer": pair.printer_name,
            "scans": pair.scans_count,
            "prints": pair.prints_count,
            "errors": pair.errors_count,
            "status": pair.last_status,
            "last_barcode": pair.last_barcode
        }
        self.pair_updated.emit(pair_id, data)
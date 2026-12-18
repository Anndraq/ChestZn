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
    """Предпочесть настройки этого ПК, сохранив чтение старых файлов."""
    path = Path(config_path)
    if path != Path("devices_config.json"):
        return path
    local = _local_device_config()
    for candidate in (local, path, Path(__file__).resolve().parent / path, Path.cwd() / "ChestZn" / path):
        if candidate.is_file():
            return candidate
    return local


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


def save_scanner_binding(scanner_key: str, printer_name: str) -> None:
    """Записать изменение одной пары, сохранив другие настройки постов."""
    data = load_device_config()
    scanner_key = scanner_key.strip().upper()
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
    """Создаёт индексы SQLite и включает WAL-режим для мгновенного поиска ШК -> ДМ (< 1 мс)."""
    global _SQLITE_INDEXES_CREATED
    if _SQLITE_INDEXES_CREATED:
        return
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_codes_gtin_used ON pool_codes(gtin, used, assigned_point)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_codes_code ON pool_codes(code)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_gtin_map_fg ON gtin_map(foreign_gtin)")
        _SQLITE_INDEXES_CREATED = True
    except Exception:
        pass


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


def _lookup_mapped_gtins_in_conn(conn, candidates: List[str], stripped_digits: List[str], store: Any = None) -> List[str]:
    """
    Ищет сопоставленные российские GTIN ЧЗ в памяти Store (store.gtin_map) и в таблице gtin_map БД.
    """
    mapped: List[str] = []
    if not candidates:
        return mapped

    # 1. Проверяем словарь gtin_map в экземпляре Store (если загружен)
    if store is not None and hasattr(store, "gtin_map") and isinstance(getattr(store, "gtin_map", None), dict):
        gmap = store.gtin_map
        for c in candidates:
            if c in gmap and gmap[c]:
                val = str(gmap[c]).strip()
                if val and val not in mapped:
                    mapped.append(val)
        for k, v in gmap.items():
            k_str = str(k).strip()
            if k_str.isdigit() and k_str.lstrip("0") in stripped_digits and v:
                val = str(v).strip()
                if val and val not in mapped:
                    mapped.append(val)

    # 2. Проверяем таблицу gtin_map в SQLite
    try:
        col_names = _get_table_columns(conn, "gtin_map")
        if len(col_names) < 2:
            return mapped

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

        placeholders = ",".join(["?"] * len(candidates))
        params: List[Any] = list(candidates)
        where_clauses = [f"TRIM([{src_col}]) IN ({placeholders})"]

        if stripped_digits:
            ph_strip = ",".join(["?"] * len(stripped_digits))
            where_clauses.append(f"LTRIM(TRIM([{src_col}]), '0') IN ({ph_strip})")
            params.extend(stripped_digits)

        sql = f"SELECT [{dst_col}] AS target_gtin FROM gtin_map WHERE " + " OR ".join(where_clauses)
        rows = conn.execute(sql, tuple(params)).fetchall()
        for r in rows:
            val = (r["target_gtin"] if isinstance(r, dict) or hasattr(r, "keys") else r[0])
            if val:
                val_str = str(val).strip()
                if val_str and val_str not in mapped:
                    mapped.append(val_str)
    except Exception as e:
        logger.debug("Ошибка проверки таблицы gtin_map: %s", e)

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
    """
    Быстрое целевое сравнение отсканированного ШК с кодами ЧЗ в pool_codes:
    вместо выгрузки всех 100 000+ строк в Python выполняет быстрый SQL-фильтр по подстрокам кандидатов.
    """
    cand_set = {c.strip() for c in candidates if c.strip()}
    strip_set = {s.strip() for s in stripped_digits if s.strip()}

    like_clauses: List[str] = []
    like_params: List[str] = []
    for token in sorted(cand_set.union(strip_set), key=len, reverse=True):
        if len(token) >= 8:
            like_clauses.append("code LIKE ?")
            like_params.append(f"%{token}%")
            like_clauses.append("gtin LIKE ?")
            like_params.append(f"%{token}%")

    condition = " OR ".join(like_clauses[:16]) or "1"
    rows = conn.execute(
        f"SELECT {id_expr}, code, gtin, {sn_expr}, used, {pt_expr} "
        f"FROM pool_codes WHERE ({condition}){scope_sql} LIMIT 2000",
        (*like_params[:16], *scope_params),
    ).fetchall()

    total_matching = 0
    free_rows: List[Dict[str, Any]] = []
    matched_gtin: Optional[str] = None

    for r in rows:
        r_dict = dict(r) if hasattr(r, "keys") else {
            "id": r[0], "code": r[1], "gtin": r[2], "sn": r[3], "used": r[4], "assigned_point": r[5]
        }
        code_val = str(r_dict.get("code") or "").strip()
        gtin_val = str(r_dict.get("gtin") or "").strip()
        gtin_strip = gtin_val.lstrip("0") if gtin_val.isdigit() else ""

        is_match = False
        if gtin_val and (gtin_val in cand_set or (gtin_strip and gtin_strip in strip_set)):
            is_match = True
        if not is_match and code_val:
            if code_val in cand_set:
                is_match = True
            else:
                code_parsed = extract_gtin_candidates(code_val)
                if cand_set.intersection(code_parsed["candidates"]) or (
                    strip_set and strip_set.intersection(code_parsed["stripped_digits"])
                ):
                    is_match = True

        if is_match:
            total_matching += 1
            if not matched_gtin:
                matched_gtin = gtin_val or code_val[:16]
            if int(r_dict.get("used") or 0) == 0:
                free_rows.append(r_dict)

    if not free_rows:
        return total_matching, 0, matched_gtin, None

    def _sort_key(item: Dict[str, Any]) -> int:
        ap = str(item.get("assigned_point") or "").strip()
        if point and ap == point:
            return 0
        if not ap:
            return 1
        return 2

    free_rows.sort(key=_sort_key)
    return total_matching, len(free_rows), matched_gtin, free_rows[0]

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
                            "point": point or r_dict.get("assigned_point") or "T-01",
                            "barcode": raw_barcode,
                            "already_in_pool": True,
                            "info": f"Код ЧЗ подтверждён (GTIN {r_dict['gtin']})",
                        }

                    if r_dict.get("used", 0) == 0:
                        use_pt = point or r_dict.get("assigned_point") or "T-01"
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
                ph_cand = ",".join(["?"] * len(candidates))
                where_parts = [f"TRIM(gtin) IN ({ph_cand})"]
                sql_params: List[Any] = list(candidates)

                if stripped_digits:
                    ph_strip = ",".join(["?"] * len(stripped_digits))
                    where_parts.append(f"LTRIM(TRIM(gtin), '0') IN ({ph_strip})")
                    sql_params.extend(stripped_digits)

                where_expr = "(" + " OR ".join(where_parts) + ")" + scope_sql
                sql_params.extend(scope_params)

                stat_row = conn.execute(
                    f"SELECT COUNT(*) AS total_cnt, "
                    f"       SUM(CASE WHEN used = 0 THEN 1 ELSE 0 END) AS free_cnt, "
                    f"       MIN(gtin) AS sample_gtin "
                    f"FROM pool_codes WHERE {where_expr}",
                    tuple(sql_params)
                ).fetchone()

                total_cnt = int((stat_row["total_cnt"] if hasattr(stat_row, "keys") else stat_row[0]) or 0) if stat_row else 0
                free_cnt = int((stat_row["free_cnt"] if hasattr(stat_row, "keys") else stat_row[1]) or 0) if stat_row else 0
                matched_gtin = (stat_row["sample_gtin"] if hasattr(stat_row, "keys") else stat_row[2]) if stat_row else None

                f_dict: Optional[Dict[str, Any]] = None

                if total_cnt > 0 and free_cnt > 0:
                    if has_assigned_point:
                        select_sql = (
                            f"SELECT {id_expr}, code, gtin, {sn_expr}, assigned_point "
                            f"FROM pool_codes "
                            f"WHERE used = 0 AND {where_expr} "
                            f"ORDER BY "
                            f"  CASE "
                            f"    WHEN assigned_point = ? THEN 0 "
                            f"    WHEN assigned_point IS NULL OR assigned_point = '' THEN 1 "
                            f"    ELSE 2 "
                            f"  END, "
                            f"  rowid ASC "
                            f"LIMIT 1"
                        )
                        free_row = conn.execute(select_sql, tuple(sql_params) + (point or "",)).fetchone()
                    else:
                        select_sql = (
                            f"SELECT {id_expr}, code, gtin, {sn_expr}, '' AS assigned_point "
                            f"FROM pool_codes "
                            f"WHERE used = 0 AND {where_expr} "
                            f"LIMIT 1"
                        )
                        free_row = conn.execute(select_sql, tuple(sql_params)).fetchone()

                    if free_row is not None:
                        f_dict = dict(free_row) if hasattr(free_row, "keys") else {
                            "id": free_row[0],
                            "code": free_row[1],
                            "gtin": free_row[2],
                            "sn": free_row[3],
                            "assigned_point": free_row[4],
                        }

                # ШАГ 4: Если по колонке gtin совпадений не нашлось — сравниваем ШК со ВСЕМИ кодами ЧЗ (pool_codes.code)
                if total_cnt == 0:
                    total_cnt, free_cnt, matched_gtin, f_dict = _match_barcode_against_all_cz_in_python(
                        conn, candidates, stripped_digits, id_expr, sn_expr, pt_expr, point,
                        scope_sql, tuple(scope_params),
                    )

                if total_cnt == 0:
                    err_msg = f"Неизвестный ШК ({short_display}): связанный код Честного Знака не найден в базе"
                    _LAST_SCAN_ERROR_INFO = err_msg
                    _LAST_SCAN_ERROR_CODE = "UNKNOWN_BARCODE"
                    _LAST_SCAN_ERROR_TS = time.time()
                    logger.warning("[CZResolver] %s", err_msg)
                    return {
                        "ok": False,
                        "error_code": "UNKNOWN_BARCODE",
                        "info": err_msg,
                        "barcode": raw_barcode,
                    }

                if free_cnt <= 0 or f_dict is None:
                    err_msg = f"Нет свободных кодов ЧЗ для ШК {short_display} (GTIN {matched_gtin}: все {total_cnt} кодов использованы)"
                    _LAST_SCAN_ERROR_INFO = err_msg
                    _LAST_SCAN_ERROR_CODE = "NO_FREE_CODES"
                    _LAST_SCAN_ERROR_TS = time.time()
                    logger.warning("[CZResolver] %s", err_msg)
                    return {
                        "ok": False,
                        "error_code": "NO_FREE_CODES",
                        "info": err_msg,
                        "gtin": matched_gtin,
                        "barcode": raw_barcode,
                    }

                use_pt = point or f_dict.get("assigned_point") or "T-01"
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
    toast_shown = False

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
                    toast_shown = True
                elif hasattr(toast, "show_msg"):
                    toast.show_msg(message, kind="error" if level in ("err", "error") else "success")
                    toast_shown = True
    except Exception as e:
        logger.debug("Ошибка показа Toast: %s", e)

    # 3. Если произошла ошибка связывания ШК и ЧЗ — выводим окно предупреждения QMessageBox
    if (show_dialog or not toast_shown) and level in ("err", "error", "warn", "warning") and QMessageBox is not None:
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
        active_win = QApplication.activeWindow()
        if active_win is not None and type(active_win).__name__ in (
            "AdminWindow", "SQLServerConfigDialog", "AssignPrinterDialog", "QMessageBox"
        ):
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

        if not check.get("ok") and check.get("error_code") in ("DB_ERROR", "DB_UNAVAILABLE"):
            return base_res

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
        db_sn = str(check.get("sn") or "SN000001").strip()
        parsed_cand = extract_gtin_candidates(clean_s)
        raw_sn = parsed_cand.get("extracted_sn") or db_sn or f"SN{int(time.time() * 1000) % 1000000:06d}"
        clean_sn = re.sub(r"[^A-Za-z0-9\-_]", "", raw_sn)[:20] or "SN000001"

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
            "country": "RU",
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
    return "USB-HID (Основной)"


def record_scanner_stat(
    scanner_name: str,
    printer_name: str = "",
    point_id: str = "T-01",
    gtin: str = "",
    sn: str = "",
    status: str = "ok",
    operator_name: str = "",
) -> None:
    """Сохраняет факт сканирования/печати в таблицу scanner_stats для отчёта по сканерам."""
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
                    str(point_id or "T-01"),
                    str(scanner_name or "USB-HID (Основной)"),
                    str(printer_name or ""),
                    str(gtin or ""),
                    str(sn or ""),
                    str(status or "ok"),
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
        code_str = str(code or "").strip()

        is_admin_test = (_ADMIN_TEST_PRINT_MARKER in code_str) or bool(cfg_copy.get("_is_test_print"))
        already_verified_cz = bool(cfg_copy.pop("_verified_cz_code", False))
        fixed_printer = bool(cfg_copy.pop("_fixed_printer", False))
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
            if not resolved_info.get("ok") and err_code in ("UNKNOWN_BARCODE", "NO_FREE_CODES"):
                err_msg = resolved_info.get("info") or f"Неизвестный ШК ({code_str}): не удалось связать с ЧЗ"
                logger.warning("[PrintRouter] Печать заблокирована: %s", err_msg)
                _notify_operator_ui(err_msg, "err", show_dialog=True)
                return {
                    "ok": False,
                    "info": err_msg,
                    "error_code": err_code,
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
        self.last_active_time = 0.0


# ---------------------------------------------------------------------------
# 6. ПОТОК ЧТЕНИЯ СКАНЕРА (_ScannerWorkerThread)
# ---------------------------------------------------------------------------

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

    def stop(self):
        self._running = False
        self._stop_requested.set()
        if hasattr(self, "wait"):
            self.wait(1000)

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

                    time.sleep(0.01)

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
        host = self.pair_cfg.scanner_port
        port = 9100
        if ":" in host:
            parts = host.split(":")
            host = parts[0]
            port = int(parts[1])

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
                        break
                    *frames, buf = re.split(br"[\r\n]+", buf + data)
                    for frame in frames:
                        if frame.strip():
                            self._dispatch_barcode(frame.decode("utf-8", errors="replace").strip())
            except Exception as e:
                if self._running:
                    self.status_changed.emit(self.pair_id, f"Ошибка TCP {host}: {e}", False)
                    time.sleep(3.0)
            finally:
                if sock:
                    sock.close()

    def _dispatch_barcode(self, raw_code: str):
        # Один завершённый кадр — одно событие. Одинаковый ШК бывает на разных товарах.
        self.barcode_received.emit(self.pair_id, raw_code, uuid4().hex)


class _PrintJobTask(QRunnable):
    def __init__(self, job, finished):
        super().__init__()
        self.job = job
        self.finished = finished

    def run(self):
        from printer import print_code

        job = self.job
        try:
            config = json.loads(job["print_config"])
            config.update(
                _fixed_printer=True, _verified_cz_code=True, gtin=job["gtin"], sn=job["sn"],
                shk=config.get("shk") or job["barcode"],
            )
            if config.get("group_label"):
                from printer import print_pallet_label
                device = find_windows_printer(config["printer_name"]) if config.get("printer_name") else None
                if not config.get("printer_ip") and not (device and device.get("online")):
                    result = {"ok": False, "info": "Принтер палет недоступен."}
                else:
                    result = print_pallet_label(job["cz_code"], config)
            else:
                result = print_code(job["cz_code"], config)
            success = bool(result.get("ok"))
            message = str(result.get("info") or "")
        except Exception as exc:
            logger.exception("Ошибка отправки задания печати %s", job["id"])
            success, message = False, str(exc)
        try:
            updated = print_jobs.finish(job["id"], success, message)
        except Exception:
            logger.exception("Не удалось сохранить результат печати %s", job["id"])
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
                            "point": res.get("point") or point or getattr(self.store, "current_point", "T-01"),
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
                            _notify_operator_ui(err_msg, "err", show_dialog=True)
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
        operators = {}
        if p.exists():
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                bindings = data.get("bindings") or {}
                hid_scanners = data.get("hid_scanners") or {}
                operators = data.get("bindings_operators") or {}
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

        # Дополнительно подгружаем активные COM-сканеры из базы Store, если они были настроены в дереве Устройств
        if self.store is not None and hasattr(self.store, "list_computers"):
            try:
                existing_ports = {pair.scanner_port.upper() for pair in self.pairs.values() if pair.scanner_port}
                for comp in self.store.list_computers():
                    printers = {pr["id"]: pr["name"] for pr in self.store.list_printers_for_computer(comp["id"])}
                    for sc in self.store.list_scanners_for_computer(comp["id"]):
                        com_p = (sc.get("com_port") or "").strip()
                        pr_name = printers.get(sc.get("printer_id"), "")
                        if sc.get("enabled", True) and com_p and com_p.upper() not in existing_ports:
                            pid = len(self.pairs) + 1
                            self.register_pair(DevicePairConfig(
                                pair_id=pid,
                                name=sc.get("name", f"Пост #{pid}"),
                                scanner_type=sc.get("connect_type", "usb-com"),
                                scanner_port=com_p,
                                printer_name=pr_name,
                                enabled=True
                            ))
                            existing_ports.add(com_p.upper())
            except Exception as e:
                logger.debug("Ошибка чтения сканеров из Store: %s", e)

        for key, name in hid_scanners.items():
            pair = self.register_hid_scanner(key, name)
            operator = operators.get(key) or {}
            pair.operator_name = str(operator.get("operator_name") or "")
            pair.operator_id = int(operator.get("operator_id") or 0)
        for scanner_key, printer_name in bindings.items():
            self._set_pair_printer(scanner_key, printer_name or "")
        logger.info("Активно %d рабочих пар сканер->принтер", len(self.pairs))
        return len(self.pairs)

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
            if not (re.fullmatch(r"COM\d+", key) and printer_name):
                return None
            pair_id = max(self.pairs, default=0) + 1
            pair = DevicePairConfig(pair_id, f"Пост {key}", "usb-com", key, printer_name)
            self.register_pair(pair)
        elif pair.printer_name != printer_name:
            pair.printer_name = printer_name
            pair.printer_ip = ""
            pair.printer_lang = "auto"
        return pair

    def update_printer_binding(self, scanner_key: str, printer_name: str) -> None:
        """Переключить только выбранную пару; действующие читатели портов продолжают работу."""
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
        self.load_pairs_from_config("devices_config.json")
        self.stop_all()

        for cfg in self.pairs.values():
            if cfg.enabled and cfg.scanner_type != "usb-hid":
                self._start_scanner_thread(cfg)
        try:
            update_operator_printer_badge()
        except Exception:
            pass

    def stop_all(self):
        """Корректная остановка всех потоков оборудования"""
        for pair_id, th in self.threads.items():
            th.stop()
        self.threads.clear()
        logger.info("Все потоки оборудования остановлены")

    @Slot(int, str, str)
    def handle_incoming_scan(self, pair_id: int, scanned_barcode: str, event_id=None):
        """Поставить скан отдельного COM/TCP-поста в очередь без общего поля ввода."""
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
            operator=pair.operator_name or pair.name,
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

    def submit_scan(self, barcode, scanner_key, config, *, event_id=None, operator=None):
        from aggregation import is_pallet_code, lookup
        code = clean_scanned_barcode(barcode)
        if is_pallet_code(code):
            pallet = lookup(code)
            if pallet is None:
                return {"ok": False, "error_code": "PALLET_NOT_FOUND", "info": "Палет с этим кодом не найден."}
            return {"ok": True, "pallet": True, "pallet_code": code,
                    "info": f"Палета №{pallet['number']} · {pallet['name']}"}
        point = getattr(self.store, "current_point", None) or "T-01"
        import db
        from sync import uses_assigned_orders

        with db.get_conn() as conn:
            settings = dict(conn.execute(
                "SELECT key,value FROM meta WHERE key IN ("
                "'active_batch_name','active_batch_template_code','active_batch_gtin','active_package_id',"
                "'assigned_order_revision','assigned_package_id')"
            ).fetchall())
        setting = settings.get
        batch_name = setting("active_batch_name") or ""
        package = setting("active_package_id") or ""
        if uses_assigned_orders(self.store) and (
            not setting("assigned_order_revision") or not package or package != setting("assigned_package_id")
        ):
            return {"ok": False, "error_code": "NO_ASSIGNED_ORDER",
                    "info": "Ожидание партии от старшего смены"}
        if uses_assigned_orders(self.store) and not setting("active_batch_template_code"):
            return {"ok": False, "error_code": "NO_ASSIGNED_TEMPLATE",
                    "info": "Старшему смены нужно назначить партию с шаблоном этикетки"}
        printer_config = dict(config)
        if batch_name:
            printer_config.setdefault("product_name", batch_name)
            printer_config["template_code"] = setting("active_batch_template_code") or ""
        event = {
            "id": event_id or uuid4().hex,
            "scanner": scanner_key,
            "scanner_uid": scan_reporting.scanner_identity(scanner_key),
            "operator": operator or getattr(self.store, "current_operator", ""),
            "batch_name": batch_name,
            "batch_gtin": setting("active_batch_gtin") or "",
            "package_id": (setting("active_package_id") or "") if batch_name else "",
            "config": printer_config,
        }
        if print_jobs.printer_target(config):
            outcome = resolve_and_claim_cz_code(
                barcode, store=self.store, point=point, claim=True, scan_event=event,
            )
        else:
            outcome = {"ok": False, "info": "Назначьте принтер для этого сканера",
                       "error_code": "NO_PRINTER_BINDING"}
        if outcome.get("ok"):
            self.pump_print_queue()
        elif outcome.get("error_code") not in ("DB_ERROR", "DB_UNAVAILABLE"):
            if not scan_reporting.record_rejected(event, point, barcode, outcome.get("info")):
                return {"ok": True, "duplicate": True}
        return outcome

    def enqueue_reprints(self, items, config):
        import db

        if not print_jobs.printer_target(config):
            return 0
        point = getattr(self.store, "current_point", None) or "T-01"
        with db.get_conn() as conn:
            for item in items:
                event = {
                    "id": uuid4().hex, "scanner": item.get("scanner_id") or "Ручной ввод",
                    "operator": getattr(self.store, "current_operator", ""),
                    "batch_name": item.get("batch_name") or "", "package_id": item.get("package_id") or "",
                    "config": dict(config, template_code=item.get("template_code") or "",
                                   product_name=item.get("batch_name") or ""),
                }
                print_jobs.enqueue(conn, event, dict(item, point=point), is_copy=True)
        self.pump_print_queue()
        return len(items)

    @Slot()
    def pump_print_queue(self):
        try:
            for printer_id in print_jobs.ready_printers():
                job = print_jobs.take_next(printer_id)
                if job:
                    self.thread_pool.start(_PrintJobTask(job, self.print_job_finished))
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
                pair.last_status = f"Напечатано на {printer_name}"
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
        pair = self.pairs.get(pair_id)
        if pair:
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
"""
Dotmark — Модуль управления печатью, динамического определения принтеров и генерации макетов по шаблонам (printer.py)

Ключевая логика:
1. Автоматически подтягивает активный шаблон этикетки из БД (`templates` + привязки `bindings` по префиксу GTIN
   или шаблон со статусом `⭐ По умолчанию` из вкладки «Шаблоны»).
2. Ширина (`w`), высота (`h`), разрешение (`dpi`) и координаты всех элементов (`dataMatrix` и текстовых полей)
   берутся напрямую из выбранного шаблона.
3. Поддерживает два полноценных конвейера печати по макету шаблона:
   - Команды термопринтеров ZPL / TSPL / EZPL: формирует `SIZE w mm, h mm` / `^PW` / `^LL`, вычисляет координаты
     в точках с учётом `dpi`, генерирует нативный GS1 DataMatrix (`^BX` / `DMATRIX`) или точный графический битмап
     матрицы ECC200 (`BITMAP` / `^GFA`) и выводит все текстовые поля шаблона с переносом строк.
   - Графическая печать через драйвер Windows (`windows` / `auto` GDI): рендерит макет шаблона один-в-один как
     в виджете предпросмотра (`LabelPreviewWidget`) в нужном `DPI` (включая DataMatrix, кириллицу «Русификатора»,
     жирный/курсивный шрифт, межстрочный интервал и перенос слов) и отправляет страницу через `QPrinter` / `QPainter`
     (либо сохраняет/передаёт битмап в спулер).
4. Проверяет реальное физическое подключение принтера перед печатью и поддерживает как локальные очереди
   Windows Spooler (`win32print`), так и прямую сетевую отправку по TCP/IP (порт 9100).
"""

import os
import re
import json
import socket
import logging
import math
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple

from logger import get_logger
log = get_logger("printer")

# Файл конфигурации принтеров в %APPDATA%\ChestZn\printer_config.json
CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
CONFIG_FILE = CONFIG_DIR / "printer_config.json"

DEFAULT_CONFIG: Dict[str, Any] = {
    "printer_name": "",
    "printer_ip": "",
    "printer_port": 9100,
    "printer_lang": "auto",
    "label_width_mm": 58,
    "label_height_mm": 40,
    "dpi": 203,
    "copies": 1,
    "printers": {},
}

_PRINTER_CFG_CACHE: Optional[Dict[str, Any]] = None
_PRINTER_CFG_MTIME: float = -1.0


def load_config(force_reload: bool = False) -> Dict[str, Any]:
    """Мгновенно возвращает конфигурацию принтеров из кэша в памяти (перечитывает с диска только при изменении файла)."""
    global _PRINTER_CFG_CACHE, _PRINTER_CFG_MTIME
    if not CONFIG_FILE.exists():
        _PRINTER_CFG_CACHE = dict(DEFAULT_CONFIG)
        _PRINTER_CFG_MTIME = 0.0
        return dict(_PRINTER_CFG_CACHE)
    try:
        mtime = CONFIG_FILE.stat().st_mtime
        if not force_reload and _PRINTER_CFG_CACHE is not None and mtime == _PRINTER_CFG_MTIME:
            return dict(_PRINTER_CFG_CACHE)
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            merged = dict(DEFAULT_CONFIG)
            if isinstance(data, dict):
                merged.update(data)
            _PRINTER_CFG_CACHE = merged
            _PRINTER_CFG_MTIME = mtime
            return dict(merged)
    except Exception as e:
        log.error("Ошибка загрузки %s: %s", CONFIG_FILE, e)
        return dict(DEFAULT_CONFIG)


def save_config(cfg: Dict[str, Any]) -> bool:
    """Сохраняет конфигурацию принтеров в JSON и мгновенно обновляет кэш в памяти."""
    global _PRINTER_CFG_CACHE, _PRINTER_CFG_MTIME
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        merged = dict(DEFAULT_CONFIG)
        merged.update(cfg)
        _PRINTER_CFG_CACHE = merged
        try:
            _PRINTER_CFG_MTIME = CONFIG_FILE.stat().st_mtime
        except Exception:
            _PRINTER_CFG_MTIME = 0.0
        return True
    except Exception as e:
        log.error("Ошибка сохранения %s: %s", CONFIG_FILE, e)
        return False


def detect_point(cfg: Optional[Dict[str, Any]] = None, store=None, *args, **kwargs) -> str:
    """Читает назначенную рабочую точку; без назначения возвращает пустое значение."""
    if store is not None:
        try:
            pt = getattr(store, "current_point", None)
            if pt and str(pt).strip():
                return str(pt).strip()
            if hasattr(store, "get_setting"):
                val = store.get_setting("worker_point_id") or store.get_setting("current_point")
                if val and str(val).strip():
                    return str(val).strip()
        except Exception:
            pass

    if cfg is None:
        cfg = load_config()

    if isinstance(cfg, dict):
        for k in ("current_point", "point", "point_id", "station_id"):
            val = cfg.get(k)
            if val and str(val).strip():
                return str(val).strip()

    try:
        app_cfg_p = CONFIG_DIR / "config.json"
        if app_cfg_p.exists():
            app_cfg = json.loads(app_cfg_p.read_text(encoding="utf-8"))
            for k in ("worker_point_id", "current_point", "point"):
                val = app_cfg.get(k)
                if val and str(val).strip():
                    return str(val).strip()
    except Exception:
        pass

    return ""


def detect_language(name: str) -> str:
    """Определить язык управления принтером (zpl, tspl, ezpl, windows)."""
    low = (name or "").lower()
    if any(k in low for k in ["zebra", "zpl", "zd420", "zd421", "zt230", "zt410"]):
        return "zpl"
    if any(k in low for k in ["tsc", "tspl", "xprinter", "gprinter", "te200", "te210", "da200", "atol", "атол"]):
        return "tspl"
    if any(k in low for k in ["godex", "ezpl", "g500", "g300", "rt700"]):
        return "ezpl"
    return "windows"


def autodetect(cfg: Optional[Dict[str, Any]] = None, save: bool = False, *args, **kwargs) -> Dict[str, Any]:
    """Автоматическое обнаружение физически подключенного принтера и точки."""
    if cfg is None:
        cfg = load_config()

    res = dict(cfg or {})
    curr_point = detect_point(res)
    res["point"] = curr_point

    try:
        from device_discovery import get_currently_connected_printer
        live = get_currently_connected_printer(force_refresh=False)
        if live and live.get("connected"):
            pr_name = live["name"]
            pr_lang = live.get("lang") or detect_language(pr_name)
            res["suggested"] = pr_name
            res["printer"] = pr_name
            res["printer_name"] = pr_name
            res["name"] = pr_name
            res["printer_lang"] = pr_lang
            res["lang"] = pr_lang
            res["connected"] = True
            res["online"] = True
            res["ok"] = True
            res["status_text"] = f"🟢 {pr_name}"
            if save:
                save_config(res)
        else:
            res["suggested"] = ""
            res["printer"] = ""
            res["printer_name"] = ""
            res["name"] = ""
            res["connected"] = False
            res["online"] = False
            res["ok"] = False
            res["status_text"] = "🔴 Принтер отключён"
    except Exception as e:
        log.debug("autodetect: %s", e)
        res["suggested"] = ""
        res["printer"] = ""
        res["printer_name"] = ""
        res["name"] = ""
        res["connected"] = False
        res["online"] = False
        res["ok"] = False
        res["status_text"] = "🔴 Принтер отключён"

    res.setdefault("suggested", "")
    res.setdefault("printer", "")
    res.setdefault("printer_name", "")
    res.setdefault("ok", False)
    res.setdefault("connected", False)
    return res


autodetect_printer = autodetect
detect_printer = autodetect


def list_printers() -> List[Dict[str, Any]]:
    """Список принтеров с актуальным статусом физического подключения."""
    try:
        from device_discovery import detect_local_printers
        return detect_local_printers(connected_only=False, force_refresh=False)
    except Exception:
        import platform
        if platform.system() == "Windows":
            try:
                import win32print
                res = []
                flags = win32print.PRINTER_ENUM_LOCAL | win32print.PRINTER_ENUM_CONNECTIONS
                for p in win32print.EnumPrinters(flags, None, 2):
                    res.append({
                        "name": p.get("pPrinterName", ""),
                        "port": p.get("pPortName", ""),
                        "online": False,
                        "status_text": "Статус неизвестен",
                    })
                return res
            except Exception:
                pass
        return []


def default_printer() -> str:
    """Вернуть имя принтера по умолчанию в Windows."""
    try:
        import win32print
        return win32print.GetDefaultPrinter() or ""
    except Exception:
        return ""


def get_printer_for_point(cfg: Optional[Dict[str, Any]], point: str, *args, **kwargs) -> Dict[str, Any]:
    """Определяет принтер для точки с живой проверкой физического подключения."""
    if cfg is None:
        cfg = load_config()

    saved_point_pr = ""
    point_settings = cfg.get("printers", {}).get(point, {})
    if isinstance(point_settings, dict):
        saved_point_pr = point_settings.get("printer_name", "").strip()
    if not saved_point_pr:
        saved_point_pr = cfg.get("printer_name", "").strip()

    connected_info: Optional[Dict[str, Any]] = None
    try:
        from device_discovery import get_currently_connected_printer
        connected_info = get_currently_connected_printer(
            preferred_name=saved_point_pr,
            force_refresh=False
        )
    except Exception as e:
        log.debug("Ошибка get_currently_connected_printer: %s", e)

    res = dict(cfg)
    if isinstance(point_settings, dict):
        res.update(point_settings)

    # Подтягиваем размеры и DPI из активного шаблона, чтобы они всегда были актуальными
    tpl_spec = get_active_template_spec()
    if tpl_spec:
        res["label_width_mm"] = float(tpl_spec.get("w") or 58)
        res["label_height_mm"] = float(tpl_spec.get("h") or 40)
        res["dpi"] = int(tpl_spec.get("dpi") or 203)
        res["template_name"] = tpl_spec.get("template_name", "По умолчанию")

    if connected_info and connected_info.get("connected"):
        live_name = connected_info["name"]
        saved_lang = str(res.get("printer_lang") or "auto").lower()
        live_lang = saved_lang if saved_lang not in ("", "auto") else (connected_info.get("lang") or detect_language(live_name))
        res["printer_name"] = live_name
        res["name"] = live_name
        res["printer_lang"] = live_lang
        res["lang"] = live_lang
        res["connected"] = True
        res["online"] = True
        res["status_text"] = f"🟢 {live_name}"
    else:
        res["printer_name"] = ""
        res["name"] = ""
        res["connected"] = False
        res["online"] = False
        res["status_text"] = "🔴 Принтер отключён"
        if saved_point_pr:
            res["last_saved_name"] = saved_point_pr

    return res


def set_printer_for_point(
    cfg: Dict[str, Any],
    point: str,
    printer_name_or_dict: Any,
    printer_lang: str = "auto"
) -> Dict[str, Any]:
    """Сохранить привязку принтера к точке (поддерживает и строку имени, и полный словарь настроек)."""
    if "printers" not in cfg or not isinstance(cfg.get("printers"), dict):
        cfg["printers"] = {}

    if isinstance(printer_name_or_dict, dict):
        cfg["printers"][point] = dict(printer_name_or_dict)
    else:
        cfg["printers"][point] = {
            "printer_name": str(printer_name_or_dict or "").strip(),
            "printer_lang": str(printer_lang or "auto").strip(),
        }
    save_config(cfg)
    return cfg


# ==============================================================================
# ЗАГРУЗКА АКТИВНОГО ШАБЛОНА ИЗ БД И ПОДСТАНОВКА ПОЛЕЙ ТОВАРА
# ==============================================================================

DEFAULT_TEMPLATE_FALLBACK: Dict[str, Any] = {
    "w": 58.0,
    "h": 40.0,
    "dpi": 203,
    "fields": [
        {"name": "dataMatrix", "label": "", "required": True, "font_size": 0, "size": 20.0, "x": 16, "y": 44},
        {"name": "name_ru", "label": "", "required": True, "font_size": 10, "bold": True, "x": 16, "y": 10, "width": 420, "height": 30},
        {"name": "gtin", "label": "GTIN", "required": True, "font_size": 9, "x": 188, "y": 54},
        {"name": "serial", "label": "SN", "required": True, "font_size": 9, "x": 188, "y": 82},
    ],
}


def resolve_template_for_gtin(gtin: str = "", store: Any = None, template_code: str = "") -> Dict[str, Any]:
    if template_code:
        import db

        with db.get_conn() as conn:
            row = conn.execute("SELECT name, config_json FROM label_templates WHERE code=?", (template_code,)).fetchone()
        if row is None:
            raise ValueError(f"Шаблон партии «{template_code}» не найден")
        return {"code": template_code, "name": row[0], "config": json.loads(row[1] or "{}")}
    return {"code": "default", "name": "Стандартный 58×40", "config": {"combined": DEFAULT_TEMPLATE_FALLBACK}}


def get_active_template_spec(gtin: str = "", store: Any = None, tab_override: str = "", template_code: str = "") -> Dict[str, Any]:
    """Возвращает единственный макет этикетки."""
    tpl = resolve_template_for_gtin(gtin=gtin, store=store, template_code=template_code)
    cfg = tpl.get("config") or {}
    primary_sec = cfg.get("combined") or {}

    w_mm = float(primary_sec.get("w") or 58.0)
    h_mm = float(primary_sec.get("h") or 40.0)
    dpi = int(primary_sec.get("dpi") or 203)
    fields = list(primary_sec.get("fields") or [])
    if not fields:
        raise ValueError(f"Макет «{tpl['name']}» пуст")

    return {
        "template_code": tpl.get("code", "default"),
        "template_name": tpl.get("name", "По умолчанию"),
        "print_mode": "combined",
        "w": w_mm,
        "h": h_mm,
        "dpi": dpi,
        "fields": fields,
    }


class _InvalidMarkingCode(ValueError):
    pass


def _marking_identity(code: str) -> Tuple[str, str]:
    """Use the identity in the supplied DataMatrix, not settings or template fields."""
    from cz_import import parse_cz_code

    raw = str(code or "").strip(" \t\r\n").lstrip("\x1d")
    if raw.startswith("(01)"):
        # Human-readable GS1: recognize field delimiters, not ordinary punctuation in (21).
        match = re.match(r"^\(01\)([0-9]{14})\(21\)(.+?)(?=\(91\)|\(92\)|$)", raw)
        gtin, sn = match.groups() if match else ("", "")
    else:
        parsed = parse_cz_code(raw)
        gtin, sn = parsed.get("gtin") or "", parsed.get("sn") or ""
    if not re.fullmatch(r"[0-9]{14}", gtin) or not sn.strip() or len(sn) > 20 or any(ord(ch) < 32 for ch in sn):
        raise _InvalidMarkingCode("В коде маркировки отсутствует или повреждён GTIN либо серийный номер. Этикетка не отправлена.")
    return gtin, sn


def resolve_label_field_values(
    code: str, cfg: Optional[Dict[str, Any]] = None, *, identity: Optional[Tuple[str, str]] = None,
) -> Dict[str, str]:
    """Collect fields for this code and queued job only, independent of the screen's active order."""
    import db
    from label_text_layout import label_field_values
    from product_catalog import load_fields

    cfg = cfg or {}
    gtin, sn = identity if identity is not None else _marking_identity(code)
    shk = str(cfg.get("barcode") or cfg.get("shk") or "").strip()
    with db.get_conn() as conn:
        record = conn.execute("SELECT label_fields FROM pool_codes WHERE code=?", (code,)).fetchone()
        if not shk:
            mapping = conn.execute(
                "SELECT foreign_gtin FROM gtin_map WHERE cz_gtin=? OR LTRIM(cz_gtin, '0')=? LIMIT 1",
                (gtin, gtin.lstrip("0")),
            ).fetchone()
            if mapping:
                shk = str(mapping[0] or "").strip()

    fields = load_fields(gtin)
    if record and record[0]:
        fields.update(json.loads(record[0]))
    return label_field_values(gtin=gtin, sn=sn, shk=shk, product_fields=fields, defaults=cfg)



def _matches_marking(identity, gtin, sn):
    # Older pools can store the same GTIN without leading zeroes.
    from product_catalog import normalize_gtin
    return identity == (normalize_gtin(gtin), sn)


def is_valid_label_snapshot(snapshot, code, gtin, sn, template_code=None):
    """A history snapshot belongs to exactly one original marking code."""
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        return False
    try:
        actual = _marking_identity(code)
        if not _matches_marking(actual, gtin, sn):
            return False
        gtin = actual[0]
        if (snapshot.get("code"), snapshot.get("gtin"), snapshot.get("sn")) != (code, gtin, sn):
            return False
        template = snapshot["template"]
        values = snapshot["fields"]
        return (
            isinstance(template, dict)
            and bool(template.get("template_code"))
            and (not template_code or template["template_code"] == template_code)
            and isinstance(template.get("template_code"), str)
            and isinstance(template.get("template_name"), str)
            and all(math.isfinite(float(template[k])) and float(template[k]) > 0 for k in ("w", "h", "dpi"))
            and isinstance(template.get("fields"), list)
            and bool(template["fields"])
            and all(isinstance(f, dict) and isinstance(f.get("name"), str) for f in template["fields"])
            and isinstance(values, dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in values.items())
            and (values.get("gtin"), values.get("sn"), values.get("serial")) == (gtin, sn, sn)
            and snapshot.get("language") in ("windows", "zpl", "tspl", "ezpl")
            and isinstance(snapshot.get("wysiwyg_bitmap"), bool)
        )
    except (ValueError, TypeError, KeyError, OverflowError):
        return False


def _label_snapshot(code, identity, template, fields, language, bitmap):
    return {
        "version": 1, "code": code, "gtin": identity[0], "sn": identity[1],
        "template": template, "fields": fields, "language": language,
        "wysiwyg_bitmap": bitmap,
    }


def _save_label_snapshot(job_id, code, identity, snapshot, previous):
    """Durably capture the label before transport; never modify a stale job."""
    import db

    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT print_config,gtin,sn FROM scan_events WHERE id=? AND status='printing' AND cz_code=?",
            (job_id, code),
        ).fetchone()
        if job is None or not _matches_marking(identity, job[1], job[2]):
            raise ValueError("Сохранённое задание больше не соответствует коду маркировки.")
        original = json.loads(job[0])
        if (not isinstance(original, dict) or original.get("_label_snapshot") != previous
                or original.get("group_label")):
            raise ValueError("Сохранённое задание изменилось перед печатью.")
        conn.execute(
            "UPDATE scan_events SET print_config=json_set(print_config,'$._label_snapshot',json(?)) WHERE id=?",
            (json.dumps(snapshot, ensure_ascii=False, allow_nan=False), job_id),
        )


def legacy_history_snapshot(job, config):
    """Conservatively reconstruct from the stored code, order fields and explicit template.

    The original layout was not archived in older releases. A caller must disclose
    that reconstruction uses today's saved layout, not claim pixel-for-pixel identity.
    Never look up current catalogue fields or borrow an active order.
    """
    import db
    from datetime import datetime
    from string import Formatter
    from label_text_layout import label_field_values

    code = job.get("cz_code")
    identity = _marking_identity(code)
    if not _matches_marking(identity, job.get("gtin"), job.get("sn")) or not config.get("template_code"):
        raise ValueError("Нет исходного кода маркировки или шаблона.")
    with db.get_conn() as conn:
        record = conn.execute(
            "SELECT gtin,sn,label_fields FROM pool_codes WHERE code=?", (code,),
        ).fetchone()
    if not record or not _matches_marking(identity, record[0], record[1]):
        raise ValueError("Исходная запись товара недоступна.")
    try:
        product = json.loads(record[2]) if record[2] else {}
    except (ValueError, TypeError) as exc:
        raise ValueError("Повреждены сохранённые данные товара.") from exc
    if not isinstance(product, dict):
        raise ValueError("Повреждены сохранённые данные товара.")
    template = get_active_template_spec(gtin=identity[0], template_code=config["template_code"])
    if template.get("template_code") != config["template_code"]:
        raise ValueError("Исходный шаблон не найден.")
    # The original print time, not today's date.
    try:
        stamp = datetime.fromisoformat(str(job["printed_at"]))
    except (ValueError, TypeError) as exc:
        raise ValueError("У старого задания не записано корректное время печати.") from exc
    barcode = config.get("barcode") or config.get("shk") or job.get("barcode") or ""
    defaults = {k: v for k, v in config.items() if not k.startswith("_")}
    fields = label_field_values(gtin=identity[0], sn=identity[1], shk=barcode,
                                product_fields=product, defaults=defaults, now=stamp)
    for field in template["fields"]:
        name = str(field.get("name") or "").strip().lower()
        if name == "datamatrix" or field.get("static_text"):
            continue
        if name and str(fields.get(name) or "").strip():
            continue
        caption = str(field.get("label") or "")
        references = [ref for _, ref, _, _ in Formatter().parse(caption) if ref is not None]
        if not references or any(not str(fields.get(ref) or "").strip() for ref in references):
            raise ValueError("Не удалось восстановить поле этикетки из исходных данных товара.")
    printer_name = str(config.get("printer_name") or config.get("name") or "").strip()
    printer_ip = str(config.get("printer_ip") or config.get("ip") or "").strip()
    language = _configured_language(config, printer_name, printer_ip)
    bitmap = bool(config.get("wysiwyg_bitmap", True)) or any(
        field.get("rotation") or field.get("exact_dm_size") for field in template["fields"]
    )
    snapshot = _label_snapshot(code, identity, template, fields, language, bitmap)
    if not is_valid_label_snapshot(snapshot, code, *identity):
        raise ValueError("Невозможно безопасно восстановить исходную этикетку.")
    return snapshot


def _format_field_text(f: Dict[str, Any], field_values: Dict[str, str]) -> str:
    from label_text_layout import format_field_text
    return format_field_text(f, field_values)


# ==============================================================================
# ГЕНЕРАЦИЯ КОМАНД ТЕРМОПРИНТЕРОВ (ZPL / TSPL / EZPL) ПО МАКЕТУ ШАБЛОНА
# ==============================================================================

def _matrix_to_bitmap_bytes(matrix: List[List[int]], target_dots: int, invert_for_tspl: bool = True) -> Tuple[int, int, bytes]:
    """
    Масштабирует битовую матрицу DataMatrix ECC200 до точного размера `target_dots` в точках принтера
    (кратного 8 по ширине для байтового выравнивания) и упаковывает в монохромный битмап:
    - для TSPL `BITMAP`: `0` = чёрная точка (печать), `1` = белая точка (фон);
    - для ZPL `^GFA`: `1` = чёрная точка, `0` = белая точка.
    Это гарантирует 100% читаемость GS1 DataMatrix с криптохвостом на любой прошивке принтера.
    """
    rows = len(matrix)
    cols = len(matrix[0]) if rows else 0
    if rows == 0 or cols == 0:
        return 0, 0, b""

    scale = max(2, round(target_dots / rows))
    actual_h = rows * scale
    raw_w = cols * scale
    width_bytes = (raw_w + 7) // 8
    actual_w = width_bytes * 8

    out = bytearray(width_bytes * actual_h)
    if invert_for_tspl:
        # В TSPL BITMAP бит 1 = белый (не жечь), бит 0 = чёрный (жечь точку)
        for i in range(len(out)):
            out[i] = 0xFF
        for r_idx, row in enumerate(matrix):
            for c_idx, val in enumerate(row):
                if val:
                    y0 = r_idx * scale
                    x0 = c_idx * scale
                    for dy in range(scale):
                        row_offset = (y0 + dy) * width_bytes
                        for dx in range(scale):
                            px = x0 + dx
                            out[row_offset + (px >> 3)] &= ~(1 << (7 - (px & 7)))
    else:
        # В ZPL ^GFA бит 1 = чёрный, бит 0 = белый
        for r_idx, row in enumerate(matrix):
            for c_idx, val in enumerate(row):
                if val:
                    y0 = r_idx * scale
                    x0 = c_idx * scale
                    for dy in range(scale):
                        row_offset = (y0 + dy) * width_bytes
                        for dx in range(scale):
                            px = x0 + dx
                            out[row_offset + (px >> 3)] |= (1 << (7 - (px & 7)))

    return width_bytes, actual_h, bytes(out)


def build_zpl_from_template(
    code: str,
    section: Dict[str, Any],
    field_values: Dict[str, str],
    copies: int = 1
) -> bytes:
    """
    Формирует команды языка ZPL II (Zebra) строго по координатам и размерам из шаблона:
    `^PW` (ширина в точках), `^LL` (высота в точках), `^CI28` (UTF-8 для кириллицы),
    `^BX` + `^GFA` для GS1 DataMatrix и `^FO` / `^A0N` / `^FB` для текстовых полей.
    """
    from barcode import encode_gs1_datamatrix_matrix, _normalize_gs1_raw

    w_mm = float(section.get("w") or 58.0)
    h_mm = float(section.get("h") or 40.0)
    dpi = int(section.get("dpi") or 203)
    fields = section.get("fields") or []

    w_dots = max(80, int(round(w_mm / 25.4 * dpi)))
    h_dots = max(80, int(round(h_mm / 25.4 * dpi)))

    lines: List[str] = [
        "^XA",
        "^CI28",
        f"^PW{w_dots}",
        f"^LL{h_dots}",
        "^LH0,0",
    ]

    norm_code = _normalize_gs1_raw(code).lstrip("\x1d")
    zpl_gs1 = "_1" + norm_code.replace("\x1d", "_1")

    for f in fields:
        fname = str(f.get("name") or "").strip()
        x_dots = max(0, int(f.get("x", 16)))
        y_dots = max(0, int(f.get("y", 16)))

        if fname == "dataMatrix":
            size_mm = float(f.get("size") or 19.0)
            size_dots = max(24, int(round(size_mm / 25.4 * dpi)))
            matrix = encode_gs1_datamatrix_matrix(code)
            mod_rows = max(18, len(matrix))
            module_h = max(3, round(size_dots / mod_rows))
            lines.append(f"^FO{x_dots},{y_dots}^BXN,{module_h},200,,,,_^FD{zpl_gs1}^FS")
        else:
            text_val = _format_field_text(f, field_values)
            if not text_val:
                continue
            font_pt = max(6, int(f.get("font_size") or 10))
            font_dots = max(14, int(round(font_pt * dpi / 72.0)))
            box_w = int(f.get("width") or max(80, w_dots - x_dots - 8))
            safe_txt = text_val.replace("^", " ").replace("~", " ")
            lines.append(f"^FO{x_dots},{y_dots}^A0N,{font_dots},{font_dots}^FB{box_w},3,2,L,0^FD{safe_txt}^FS")

    lines.append(f"^PQ{max(1, int(copies or 1))},0,1,Y")
    lines.append("^XZ")
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def build_tspl_from_template(
    code: str,
    section: Dict[str, Any],
    field_values: Dict[str, str],
    copies: int = 1
) -> bytes:
    """
    Формирует команды языка TSPL / TSPL2 (TSC, Xprinter, Gprinter, АТОЛ) по макету шаблона:
    `SIZE w mm, h mm`, `CLS`, точный битмап матрицы ECC200 (`BITMAP x,y,width_bytes,height,0,<raw>`)
    + `DMATRIX` и текстовые поля `TEXT`.
    """
    from barcode import encode_gs1_datamatrix_matrix

    w_mm = float(section.get("w") or 58.0)
    h_mm = float(section.get("h") or 40.0)
    dpi = int(section.get("dpi") or 203)
    fields = section.get("fields") or []
    w_dots = max(80, int(round(w_mm / 25.4 * dpi)))

    out = bytearray()
    header = (
        f"SIZE {int(round(w_mm))} mm, {int(round(h_mm))} mm\r\n"
        f"GAP 2 mm, 0 mm\r\n"
        f"DIRECTION 1\r\n"
        f"CODEPAGE UTF-8\r\n"
        f"CLS\r\n"
    )
    out.extend(header.encode("utf-8"))

    for f in fields:
        fname = str(f.get("name") or "").strip()
        x_dots = max(0, int(f.get("x", 16)))
        y_dots = max(0, int(f.get("y", 16)))

        if fname == "dataMatrix":
            size_mm = float(f.get("size") or 19.0)
            size_dots = max(24, int(round(size_mm / 25.4 * dpi)))
            matrix = encode_gs1_datamatrix_matrix(code)
            w_bytes, actual_h, bmp_data = _matrix_to_bitmap_bytes(matrix, size_dots, invert_for_tspl=True)
            if w_bytes > 0 and actual_h > 0:
                cmd_head = f"BITMAP {x_dots},{y_dots},{w_bytes},{actual_h},0,".encode("ascii")
                out.extend(cmd_head)
                out.extend(bmp_data)
                out.extend(b"\r\n")
        else:
            text_val = _format_field_text(f, field_values)
            if not text_val:
                continue
            font_pt = max(6, int(f.get("font_size") or 10))
            mul = 2 if font_pt >= 14 else 1
            box_w = int(f.get("width") or max(80, w_dots - x_dots - 8))
            approx_char_w = 12 * mul
            max_chars = max(10, box_w // approx_char_w)

            # Перенос длинных строк по ширине рамки из шаблона
            words = text_val.split()
            lines_wrapped: List[str] = []
            cur_l = ""
            for w_word in words:
                cand = f"{cur_l} {w_word}".strip()
                if len(cand) <= max_chars or not cur_l:
                    cur_l = cand
                else:
                    lines_wrapped.append(cur_l)
                    cur_l = w_word
            if cur_l:
                lines_wrapped.append(cur_l)

            line_step = 24 * mul + 4
            for idx_l, l_str in enumerate(lines_wrapped[:4]):
                safe_t = l_str.replace('"', "'")
                cy = y_dots + idx_l * line_step
                out.extend(f'TEXT {x_dots},{cy},"3",0,{mul},{mul},"{safe_t}"\r\n'.encode("utf-8"))

    out.extend(f"PRINT {max(1, int(copies or 1))},1\r\n".encode("ascii"))
    return bytes(out)


def build_ezpl_from_template(
    code: str,
    section: Dict[str, Any],
    field_values: Dict[str, str],
    copies: int = 1
) -> bytes:
    """GoDEX EZPL pattern rows: MSB first, one bit per dot, no firmware fonts.

    Each Q pattern is exactly one row. This avoids ambiguities between a top
    and bottom anchor across firmware generations, and does not assume a
    one-byte graphic-mode width. Source: EZPL Programmer's Manual, Q pattern.
    """
    image = render_template_section_to_qimage(code, section, field_values)
    stride, height, pixels, zero_white = _qimage_to_mono_raster(image)
    if not zero_white:
        pixels = bytes(b ^ 255 for b in pixels)
    w, h = (float(section.get(k) or default) for k, default in (("w", 58), ("h", 40)))
    header = f"^Q{h:g},2\r^W{w:g}\r^H10\r^P{max(1, int(copies))}\r^S4\r^R0\r^L\r".encode("ascii")
    out = bytearray(header)
    for y in range(height):
        row = bytearray(pixels[y * stride:(y + 1) * stride])
        if image.width() % 8:
            row[-1] &= (255 << (8 - image.width() % 8)) & 255
        if any(row):
            out.extend(f"Q0,{y},{stride},1\r".encode("ascii"))
            out.extend(row)
            out.extend(b"\r")
    return bytes(out) + b"E\r"


# ==============================================================================
# ГРАФИЧЕСКИЙ РЕНДЕРИНГ МАКЕТА 1-В-1 КАК НА ПРЕДПРОСМОТРЕ (ДЛЯ WINDOWS ДРАЙВЕРА)
# ==============================================================================

def render_template_section_to_qimage(
    code: str,
    section: Dict[str, Any],
    field_values: Dict[str, str],
):
    """
    Рендерит этикетку в `QImage` с физическим разрешением `dpi` из шаблона
    один-в-один как на холсте `LabelPreviewWidget`:
    - точные миллиметровые размеры `w × h` в точках `dpi`;
    - чёткий матричный `DataMatrix` без размытия (`Qt.FastTransformation`);
    - все текстовые поля («Наименование», «GTIN», «SN», «Русификатор») с жирным/курсивным
      начертанием, межстрочным интервалом и переносом строк внутри рамки.
    """
    from PySide6.QtCore import Qt, QRect
    from PySide6.QtGui import QImage, QPainter, QColor, QTransform
    from label_text_layout import draw_text_frame, field_frame, label_size_dots, text_bounds
    from barcode import render_datamatrix_image

    if section.get("group_label"):
        from aggregation import label_image
        return label_image(code, section, section["group_label"])

    w_mm = float(section.get("w") or 58.0)
    h_mm = float(section.get("h") or 40.0)
    dpi = int(section.get("dpi") or 203)
    fields = section.get("fields") or []

    w_dots, h_dots = label_size_dots(w_mm, h_mm, dpi)
    sm_dots = max(2, int(round(1.0 / 25.4 * dpi)))

    img = QImage(w_dots, h_dots, QImage.Format_RGB32)
    img.fill(QColor(255, 255, 255))

    left_px = sm_dots
    right_px = w_dots - sm_dots
    top_px = sm_dots
    bottom_px = h_dots - sm_dots

    # Prepare and validate every required element before painting the raster.
    symbols = []
    text_frames = []
    for f in fields:
        if f.get("name") != "dataMatrix":
            continue
        x_dots = int(f.get("x", 16))
        y_dots = int(f.get("y", 16))
        size_mm = float(f.get("size") or 19.0)
        size_dots = int(round(size_mm / 25.4 * dpi))
        if not (16 <= size_dots <= min(right_px - left_px, bottom_px - top_px)):
            raise ValueError(f"DataMatrix {size_mm:g}×{size_mm:g} мм не помещается на этикетке с полями. Измените размер кода или этикетки.")

        ssz = size_dots
        sx = max(left_px, min(x_dots, max(left_px, right_px - ssz)))
        sy = max(top_px, min(y_dots, max(top_px, bottom_px - ssz)))

        symbol = render_datamatrix_image(code, size=ssz, min_module_px=2 if f.get("exact_dm_size") else 1)
        angle = int(f.get("rotation") or 0) % 360
        if angle:
            symbol = symbol.transformed(QTransform().rotate(angle), Qt.FastTransformation)
        symbols.append((QRect(sx, sy, ssz, ssz), symbol))

    # Preserve the same text fit rules as the label editor.
    bounds = text_bounds(w_dots, h_dots, dpi)
    for f in fields:
        if f.get("name") == "dataMatrix":
            continue
        text_str = _format_field_text(f, field_values)
        if not text_str:
            continue

        frame = field_frame(text_str, f, bounds, dpi)
        if not frame.fits:
            raise ValueError(f"Текст поля «{f.get('label') or f.get('name')}» не помещается в рамку даже при 6 pt. Увеличьте рамку в шаблоне.")
        text_frames.append(frame)

    if img.isNull():
        raise ValueError("Не удалось выделить изображение для этикетки.")
    painter = QPainter(img)
    try:
        painter.setRenderHint(QPainter.Antialiasing, False)
        painter.setRenderHint(QPainter.TextAntialiasing, True)
        for rect, symbol in symbols:
            painter.drawImage(rect, symbol)
        for frame in text_frames:
            draw_text_frame(painter, frame, QColor(0, 0, 0))
    finally:
        painter.end()
    return img


def _qimage_to_mono_raster(img) -> Tuple[int, int, bytes, bool]:
    """Конвертирует QImage в 1-битный монохромный растр (bytes_per_row, height, raw_bytes, zero_is_white)."""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    mono = img.convertToFormat(QImage.Format_Mono, Qt.ThresholdDither | Qt.AvoidDither)
    w = mono.width()
    h = mono.height()
    bpr = (w + 7) // 8
    out = bytearray()
    for y in range(h):
        ptr = mono.constScanLine(y)
        out.extend(bytes(ptr[:bpr]))
    c0 = mono.color(0) & 0xFFFFFF
    zero_is_white = (c0 == 0xFFFFFF)
    return bpr, h, bytes(out), zero_is_white


def build_wysiwyg_zpl_from_template(
    code: str,
    section: Dict[str, Any],
    field_values: Dict[str, str],
    copies: int = 1,
) -> bytes:
    """Рендерит макет 1-в-1 в QImage и упаковывает в ZPL ^GFA (полная поддержка кириллицы и шрифтов)."""
    img = render_template_section_to_qimage(code, section, field_values)
    bpr, h, raw, zero_is_white = _qimage_to_mono_raster(img)
    total_bytes = bpr * h
    if not zero_is_white:
        raw = bytes(b ^ 0xFF for b in raw)
    hex_data = raw.hex().upper()
    w_dots = img.width()
    zpl = (
        f"^XA\n"
        f"^CI28\n"
        f"^PW{w_dots}\n"
        f"^LL{h}\n"
        f"^FO0,0^GFA,{total_bytes},{total_bytes},{bpr},{hex_data}^FS\n"
        f"^PQ{max(1, int(copies))},0,1,Y\n"
        f"^XZ\n"
    )
    return zpl.encode("utf-8")


def build_wysiwyg_tspl_from_template(
    code: str,
    section: Dict[str, Any],
    field_values: Dict[str, str],
    copies: int = 1,
) -> bytes:
    """Рендерит макет 1-в-1 в QImage и упаковывает в TSPL BITMAP (полная поддержка кириллицы и шрифтов)."""
    img = render_template_section_to_qimage(code, section, field_values)
    bpr, h, raw, zero_is_white = _qimage_to_mono_raster(img)
    if zero_is_white:
        raw = bytes(b ^ 0xFF for b in raw)
    w_mm = float(section.get("w") or 58.0)
    h_mm = float(section.get("h") or 40.0)
    header = (
        f"SIZE {w_mm:.1f} mm, {h_mm:.1f} mm\r\n"
        f"GAP 2 mm, 0 mm\r\n"
        f"DIRECTION 1\r\n"
        f"CLS\r\n"
        f"BITMAP 0,0,{bpr},{h},0,"
    ).encode("ascii")
    footer = f"\r\nPRINT {max(1, int(copies))},1\r\n".encode("ascii")
    return header + raw + footer


def _gdi_exact_origin(section, field_values, printable_mm):
    """Protect both glyph boxes and the entire mark (including its quiet zone).

    Hardware margins are relative to the page; GDI's viewport starts at the
    printable origin. Never shrink a label with a user-selected physical size.
    """
    from PySide6.QtCore import QRectF
    from label_text_layout import field_frame, label_size_dots, text_bounds
    fields = section.get("fields", ())
    if not any(f.get("rotation") or f.get("exact_dm_size") for f in fields):
        return None
    dpi = int(section.get("dpi") or 203)
    w, h = float(section.get("w") or 58), float(section.get("h") or 40)
    bounds = text_bounds(*label_size_dots(w, h, dpi), dpi)
    # Qt/driver rounds physical geometry to the nearest device pixel.
    tol = 12.7 / dpi
    available = printable_mm.adjusted(-tol, -tol, tol, tol)
    for f in fields:
        if f.get("name") == "dataMatrix":
            side = round(float(f.get("size") or 19) * dpi / 25.4)
            x = max(bounds.x(), min(int(f.get("x", 16)), bounds.right() + 1 - side))
            y = max(bounds.y(), min(int(f.get("y", 16)), bounds.bottom() + 1 - side))
            dims = (x, y, side, side)
        else:
            text = _format_field_text(f, field_values)
            if not text:
                continue
            dims = field_frame(text, f, bounds, dpi).rect.getRect()
        box = QRectF(*(d * 25.4 / dpi for d in dims))
        if not available.contains(box):
            raise ValueError("Поля макета выходят за печатную область драйвера. "
                             "Выберите правильный носитель или переместите поля. Масштаб не уменьшен.")
    return printable_mm.x(), printable_mm.y()


def _print_sections_via_windows_gdi(
    printer_name: str,
    code: str,
    sections: List[Dict[str, Any]],
    field_values: Dict[str, str],
    copies: int = 1,
) -> Dict[str, Any]:
    """
    Отправляет срендеренный макет этикетки (1 или 2 секции при раздельном режиме «ЧЗ + Русификатор»)
    через системный драйвер принтера Windows (`QPrinter` + `QPainter`) с точным размером страницы в мм.
    """
    from PySide6.QtCore import QSizeF, QRectF
    from PySide6.QtGui import QPageSize, QPageLayout, QPainter
    from PySide6.QtPrintSupport import QPrinter

    try:
        if not sections:
            raise ValueError("Макет этикетки пуст.")
        pages = [render_template_section_to_qimage(code, sec, field_values) for sec in sections]
        if any(page.isNull() for page in pages):
            raise ValueError("Не удалось построить страницу этикетки.")
    except (TypeError, ValueError, RuntimeError, MemoryError) as exc:
        return {"ok": False, "error_code": "LABEL_RENDER_ERROR", "info": f"Этикетка не отправлена: {exc}"}

    first_sec = sections[0]
    w_mm = float(first_sec.get("w") or 58.0)
    h_mm = float(first_sec.get("h") or 40.0)
    dpi = int(first_sec.get("dpi") or 203)

    qprinter = QPrinter(QPrinter.HighResolution)
    qprinter.setPrinterName(printer_name)
    qprinter.setDocName("Dotmark Label")
    qprinter.setResolution(dpi)
    qprinter.setCopyCount(max(1, int(copies or 1)))
    qprinter.setFullPage(False)

    page_size = QPageSize(QSizeF(w_mm, h_mm), QPageSize.Millimeter, f"{int(w_mm)}x{int(h_mm)}mm", QPageSize.ExactMatch)
    qprinter.setPageSize(page_size)
    # Драйвер сообщает аппаратные поля; начало координат — печатная область.
    layout = qprinter.pageLayout()
    layout.setUnits(QPageLayout.Millimeter)
    qprinter.setPageMargins(layout.minimumMargins(), QPageLayout.Millimeter)

    if not qprinter.isValid():
        return {
            "ok": False,
            "info": f"Принтер «{printer_name}» недоступен для графической печати Windows.",
            "error_code": "PRINTER_INVALID",
        }

    origins = []
    try:
        for sec in sections:
            sw, sh = float(sec.get("w") or w_mm), float(sec.get("h") or h_mm)
            if len(sections) > 1:
                qprinter.setPageSize(QPageSize(QSizeF(sw, sh), QPageSize.Millimeter, "Dotmark", QPageSize.ExactMatch))
                qprinter.setPageMargins(qprinter.pageLayout().minimumMargins(), QPageLayout.Millimeter)
            area = qprinter.pageLayout().paintRect(QPageLayout.Millimeter)
            origins.append(_gdi_exact_origin(sec, field_values, area))
        if len(sections) > 1:
            qprinter.setPageSize(page_size)
            qprinter.setPageMargins(layout.minimumMargins(), QPageLayout.Millimeter)
    except (ValueError, RuntimeError) as exc:
        return {"ok": False, "error_code": "PAGE_SIZE_ERROR", "info": str(exc)}

    painter = QPainter()
    if not painter.begin(qprinter):
        return {
            "ok": False,
            "info": f"Не удалось открыть задание печати на принтере «{printer_name}».",
            "error_code": "SPOOLER_ERROR",
        }

    try:
        for idx, (sec, img) in enumerate(zip(sections, pages)):
            if idx > 0:
                sec_w = float(sec.get("w") or w_mm)
                sec_h = float(sec.get("h") or h_mm)
                if abs(sec_w - w_mm) > 0.5 or abs(sec_h - h_mm) > 0.5:
                    qprinter.setPageSize(
                        QPageSize(QSizeF(sec_w, sec_h), QPageSize.Millimeter, f"{int(sec_w)}x{int(sec_h)}mm", QPageSize.ExactMatch)
                    )
                layout = qprinter.pageLayout()
                layout.setUnits(QPageLayout.Millimeter)
                qprinter.setPageMargins(layout.minimumMargins(), QPageLayout.Millimeter)
                if not qprinter.newPage():
                    return {"ok": False, "uncertain": True, "info": "Не удалось создать страницу печати", "error_code": "SPOOLER_ERROR"}

            painter.setRenderHint(QPainter.SmoothPixmapTransform, False)
            target_rect = painter.viewport()
            sec_w_mm = float(sec.get("w") or w_mm)
            sec_h_mm = float(sec.get("h") or h_mm)
            # Масштаб в миллиметрах определяется драйвером, DPI шаблона влияет
            # только на разрешение исходного изображения. Уменьшение — равномерное.
            phys_w = sec_w_mm / 25.4 * qprinter.logicalDpiX()
            phys_h = sec_h_mm / 25.4 * qprinter.logicalDpiY()
            scale = min(1.0, target_rect.width() / phys_w, target_rect.height() / phys_h)
            if scale <= 0:
                return {"ok": False, "uncertain": True, "info": "У принтера нет доступной области печати", "error_code": "PAGE_SIZE_ERROR"}
            draw_rect = QRectF(0, 0, phys_w * scale, phys_h * scale)
            if origins[idx] is not None:
                mx, my = origins[idx]
                draw_rect = QRectF(-mx * qprinter.logicalDpiX() / 25.4, -my * qprinter.logicalDpiY() / 25.4,
                                   phys_w, phys_h)
            painter.drawImage(draw_rect, img, QRectF(img.rect()))
    except Exception as exc:
        return {"ok": False, "uncertain": True, "info": f"Не удалось завершить задание печати: {exc}"}
    finally:
        accepted = painter.end()
    if not accepted:
        return {"ok": False, "uncertain": True, "info": "Драйвер не подтвердил приём задания печати."}

    return {
        "ok": True,
        "info": f"Этикетка ({int(w_mm)}×{int(h_mm)} мм, {dpi} DPI) принята на печать · {printer_name}",
    }


def _send_raw_bytes_to_printer(pr_name: str, pr_ip: str, pr_port: int, raw_payload: bytes) -> Dict[str, Any]:
    """Отправляет сформированные байты команд ZPL / TSPL / EZPL по TCP/IP или через Windows Spooler."""
    if pr_ip and pr_ip != "—":
        sending = False
        try:
            with socket.create_connection((pr_ip, int(pr_port or 9100)), timeout=2.5) as sock:
                sending = True
                sock.sendall(raw_payload)
            return {"ok": True, "info": f"Отправлено по сети {pr_ip}:{pr_port}"}
        except OSError as exc:
            return {"ok": False, "uncertain": sending, "error_code": "NET_ERROR",
                    "info": f"Ошибка сетевой печати ({pr_ip}:{pr_port}): {exc}"}

    import platform
    if platform.system() != "Windows":
        return {"ok": False, "info": f"Печать через Windows Spooler недоступна на этой ОС ({pr_name})"}

    import win32print
    h = win32print.OpenPrinter(pr_name)
    try:
        info2 = win32print.GetPrinter(h, 2)
        attrs = info2.get("Attributes", 0)
        st = info2.get("Status", 0)
        if (attrs & getattr(win32print, "PRINTER_ATTRIBUTE_WORK_OFFLINE", 0)) or (st & win32print.PRINTER_STATUS_OFFLINE):
            return {
                "ok": False,
                "info": f"Принтер «{pr_name}» находится в статусе «Отключен» в Windows.",
                "error_code": "PRINTER_OFFLINE",
            }

        win32print.StartDocPrinter(h, 1, ("Dotmark Label", None, "RAW"))
        try:
            win32print.StartPagePrinter(h)
            written = win32print.WritePrinter(h, raw_payload)
            if written != len(raw_payload):
                raise OSError(f"Очередь приняла {written} из {len(raw_payload)} байт")
            win32print.EndPagePrinter(h)
            win32print.EndDocPrinter(h)
        except Exception as exc:
            try:
                win32print.AbortPrinter(h)
            except Exception as abort_error:
                log.warning("Не удалось отменить задание печати: %s", abort_error)
            return {"ok": False, "uncertain": True, "info": f"Проверьте очередь принтера «{pr_name}». {exc}"}
        return {"ok": True, "info": f"Отправлено на принтер «{pr_name}»"}
    finally:
        win32print.ClosePrinter(h)


def _configured_language(cfg, name, ip):
    lang = str(cfg.get("printer_lang") or cfg.get("lang") or "auto").strip().lower()
    if lang == "auto":
        return detect_language(name) if name else ("tspl" if ip else "windows")
    return "windows" if lang == "gdi" else lang


def _windows_raw_conflict():
    return {"ok": False, "error_code": "INVALID_PRINTER_ROUTE",
            "info": "\u0414\u043b\u044f \u0440\u0435\u0436\u0438\u043c\u0430 Windows \u0432\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043e\u0447\u0435\u0440\u0435\u0434\u044c \u043f\u0440\u0438\u043d\u0442\u0435\u0440\u0430 \u0438 \u0443\u0431\u0435\u0440\u0438\u0442\u0435 IP-\u0430\u0434\u0440\u0435\u0441 \u043f\u0440\u044f\u043c\u043e\u0439 \u043f\u0435\u0447\u0430\u0442\u0438."}


def print_pallet_label(code, cfg):
    """Отправить общую этикетку через ту же очередь и транспорт принтера."""
    name = str(cfg.get("printer_name") or "").strip()
    ip = str(cfg.get("printer_ip") or "").strip()
    section = {"w": float(cfg.get("label_width_mm") or 58), "h": float(cfg.get("label_height_mm") or 40),
               "dpi": int(cfg.get("dpi") or 203), "group_label": cfg["group_label"]}
    lang = _configured_language(cfg, name, ip)
    if lang == "windows" and ip:
        return _windows_raw_conflict()
    if lang == "windows" and name and not ip:
        return _print_sections_via_windows_gdi(name, code, [section], {})
    if lang not in ("zpl", "tspl", "ezpl"):
        return {"ok": False, "info": "Для этого режима используйте принтер с драйвером Windows."}
    builder = {"zpl": build_wysiwyg_zpl_from_template, "tspl": build_wysiwyg_tspl_from_template, "ezpl": build_ezpl_from_template}[lang]
    return _send_raw_bytes_to_printer(name, ip, int(cfg.get("printer_port") or 9100), builder(code, section, {}))


def print_code(code: str, cfg: Optional[Dict[str, Any]] = None, *args, **kwargs) -> Dict[str, Any]:
    """
    Печать настоящей этикетки строго по активному макету из вкладки «Шаблоны»:
    1. Проверяет реальное физическое подключение принтера.
    2. Загружает из БД шаблон, выбранный при назначении партии.
    3. Берёт из шаблона ширину (`w`), высоту (`h`), `dpi` и список полей (`fields`).
    4. Для режимов `zpl` / `tspl` / `ezpl` генерирует нативные команды принтера по координатам шаблона;
       для режима `windows` (и `auto` на обычных/GDI принтерах) рендерит макет 1-в-1 как на предпросмотре
       и отправляет через драйвер Windows (`QPrinter`).
    """
    try:
        identity = _marking_identity(code)
    except _InvalidMarkingCode as exc:
        return {"ok": False, "info": str(exc), "error_code": "INVALID_MARKING_CODE"}

    if cfg is None:
        cfg = load_config()

    pr_name = (cfg.get("printer_name") or cfg.get("name") or "").strip()
    pr_ip = (cfg.get("printer_ip") or cfg.get("ip") or "").strip()
    if pr_ip and _configured_language(cfg, pr_name, pr_ip) == "windows":
        return _windows_raw_conflict()
    pr_port = int(cfg.get("printer_port") or cfg.get("port") or 9100)
    is_conn = cfg.get("connected", True) and cfg.get("online", True)

    if (not is_conn or not pr_name) and not pr_ip:
        if cfg.get("_fixed_printer"):
            return {
                "ok": False, "error_code": "PRINTER_OFFLINE",
                "info": f"Назначенный принтер недоступен: {pr_name or 'не выбран'}.",
            }
        try:
            from device_discovery import get_currently_connected_printer
            live = get_currently_connected_printer(preferred_name=pr_name, force_refresh=False)
            if live and live.get("connected"):
                pr_name = live["name"]
                is_conn = True
                cfg["printer_name"] = pr_name
            else:
                return {
                    "ok": False,
                    "info": "Печать невозможна: принтер отключён или выключен. Подключите принтер к ПК и включите питание.",
                    "error_code": "PRINTER_OFFLINE",
                }
        except Exception:
            if not pr_name:
                return {
                    "ok": False,
                    "info": "Печать невозможна: принтер не подключён.",
                    "error_code": "PRINTER_OFFLINE",
                }

    try:
        # 1. Подготавливаем значения полей этикетки (GTIN, SN, ШК, Наименование товара)
        previous_snapshot = cfg.get("_label_snapshot")
        lang = _configured_language(cfg, pr_name, pr_ip)
        if lang not in ("windows", "zpl", "ezpl"):
            lang = "tspl"
        if previous_snapshot is not None:
            if not is_valid_label_snapshot(previous_snapshot, code, *identity, cfg.get("template_code")):
                raise ValueError("Сохранённый снимок этикетки повреждён или относится к другому коду.")
            if cfg.get("_history_exact_copy") and previous_snapshot["language"] != lang:
                raise ValueError("Изменился язык команд исходного принтера.")
            field_values = previous_snapshot["fields"]
            tpl_spec = previous_snapshot["template"]
            use_wysiwyg = previous_snapshot["wysiwyg_bitmap"]
        else:
            field_values = resolve_label_field_values(
                code, {k: v for k, v in cfg.items() if not k.startswith("_history_")}, identity=identity,
            )
            gtin_val = field_values.get("gtin", "")
            tpl_spec = get_active_template_spec(gtin=gtin_val, store=cfg.get("_store"), template_code=str(cfg.get("template_code") or ""))
            use_wysiwyg = bool(cfg.get("wysiwyg_bitmap", True)) or any(
                field.get("rotation") or field.get("exact_dm_size") for field in tpl_spec["fields"]
            )
        primary_section = {
            "w": tpl_spec["w"], "h": tpl_spec["h"], "dpi": tpl_spec["dpi"], "fields": tpl_spec["fields"],
        }
        sections = [primary_section]
        copies = max(1, int(cfg.get("copies") or 1))
        if cfg.get("_history_job_id"):
            snapshot = _label_snapshot(code, identity, tpl_spec, field_values, lang, use_wysiwyg)
            if not is_valid_label_snapshot(snapshot, code, *identity):
                raise ValueError("Не удалось сохранить точные данные этикетки.")
            _save_label_snapshot(cfg["_history_job_id"], code, identity, snapshot, previous_snapshot)

        # 3. Если выбран режим Windows-драйвера (или auto определил GDI-принтер) и печать локальная:
        #    рендерим макет 1-в-1 как в LabelPreviewWidget и отправляем через QPrinter
        if lang == "windows":
            res_gdi = _print_sections_via_windows_gdi(
                printer_name=pr_name,
                code=code,
                sections=sections,
                field_values=field_values,
                copies=copies,
            )
            if res_gdi.get("ok"):
                res_gdi["template_name"] = tpl_spec.get("template_name")
                return res_gdi
            # Обычный Windows-принтер не понимает команды термопринтера.
            return res_gdi

        # 4. Для термопринтеров в режимах ZPL / TSPL / EZPL формируем команды принтера:
        #    для ZPL и TSPL по умолчанию используем WYSIWYG-битмап 1-в-1 (гарантирует кириллицу и точные отступы)
        payload_parts: List[bytes] = []
        for sec in sections:
            if lang == "zpl":
                if use_wysiwyg:
                    payload_parts.append(build_wysiwyg_zpl_from_template(code, sec, field_values, copies=copies))
                else:
                    payload_parts.append(build_zpl_from_template(code, sec, field_values, copies=copies))
            elif lang == "ezpl":
                payload_parts.append(build_ezpl_from_template(code, sec, field_values, copies=copies))
            else:
                if use_wysiwyg:
                    payload_parts.append(build_wysiwyg_tspl_from_template(code, sec, field_values, copies=copies))
                else:
                    payload_parts.append(build_tspl_from_template(code, sec, field_values, copies=copies))

        full_payload = b"".join(payload_parts)
        res_raw = _send_raw_bytes_to_printer(pr_name, pr_ip, pr_port, full_payload)
        if res_raw.get("ok"):
            res_raw["info"] = (
                f"{res_raw['info']} · Шаблон «{tpl_spec.get('template_name')}» "
                f"({int(tpl_spec['w'])}×{int(tpl_spec['h'])} мм, {tpl_spec['dpi']} DPI, {lang.upper()})"
            )
        return res_raw

    except Exception as e:
        log.error("Ошибка печати на %s: %s", pr_name, e)
        return {"ok": False, "info": f"Сбой отправки на принтер: {e}"}

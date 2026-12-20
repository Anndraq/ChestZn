"""
Неблокирующая проверка состояния приложения при запуске и в реальном времени (startup_check.py).
Оптимизировано:
- Статические проверки (ключ шифрования, БД, Ghostscript) кэшируются в памяти и не запускают
  дочерние процессы (gswin64c) повторно в фоновом цикле.
- Проверки принтера и сканера мгновенно (< 0.1 мс) читают асинхронный кэш device_discovery
  без блокировки главного потока Qt UI.
"""
import os
import shutil
from contextlib import closing
from pathlib import Path
from typing import Optional, Dict, Any

import db
import crypto

CRITICAL = "critical"      # блокирует запуск
WARNING  = "warning"       # можно продолжать

_CACHED_KEY_CHECK: Optional[Dict[str, Any]] = None
_CACHED_DB_CHECK: Optional[Dict[str, Any]] = None
_CACHED_GS_CHECK: Optional[Dict[str, Any]] = None


def check_encryption_key(force: bool = False) -> dict:
    """Проверить, что ключ шифрования есть и подходит к БД (кэшируется после первой успешной проверки)."""
    global _CACHED_KEY_CHECK
    if _CACHED_KEY_CHECK is not None and not force and _CACHED_KEY_CHECK.get("status") == "ok":
        return _CACHED_KEY_CHECK

    key_file = crypto.KEY_FILE
    db_file  = crypto.DB_FILE

    if not key_file.exists() and not db_file.exists():
        res = {
            "name": "Ключ шифрования",
            "status": "ok",
            "severity": None,
            "message": "Будет создан при первом запуске",
            "hint": "",
        }
        _CACHED_KEY_CHECK = res
        return res

    if not key_file.exists() and db_file.exists():
        return {
            "name": "Ключ шифрования",
            "status": "error",
            "severity": CRITICAL,
            "message": "Файл ключа отсутствует, но БД существует",
            "hint": f"Файл ключа: {key_file}\n"
                    f"Файл БД: {db_file}\n\n"
                    f"Восстановите .keyfile из резервной копии.\n"
                    f"НЕ удаляйте БД — данные ещё можно восстановить.",
            "doc": "database.md",
            "url_label": "Как восстановить ключ",
        }

    try:
        key = crypto.load_key()
    except getattr(crypto, "DPAPIUnavailableError", ()):
        return {
            "name": "Ключ шифрования",
            "status": "error",
            "severity": CRITICAL,
            "message": "Защита Windows для ключа недоступна",
            "hint": "Запустите Dotmark в исходном профиле Windows. Не удаляйте базу и .keyfile; "
                    "если ошибка повторяется, передайте журнал администратору.",
            "doc": "database.md",
        }
    except crypto.KeyCorruptedError as e:
        return {
            "name": "Ключ шифрования",
            "status": "error",
            "severity": CRITICAL,
            "message": "Файл ключа повреждён",
            "hint": f"Файл: {key_file}\n\n{e}",
            "doc": "database.md",
        }

    if key is None:
        return {
            "name": "Ключ шифрования",
            "status": "error",
            "severity": CRITICAL,
            "message": "Не удалось загрузить ключ",
            "hint": f"Файл: {key_file}\n\nВосстановите .keyfile из резервной копии.",
            "doc": "database.md",
        }

    if db_file.exists():
        if not crypto.key_matches_db(key):
            return {
                "name": "Ключ шифрования",
                "status": "error",
                "severity": CRITICAL,
                "message": "Ключ не подходит к базе данных",
                "hint": f"Файл ключа: {key_file}\nФайл БД: {db_file}\n\n"
                        f"Ключ был скопирован с другого компьютера или база данных создана с другим ключом.",
                "doc": "database.md",
            }

    res = {
        "name": "Ключ шифрования",
        "status": "ok",
        "severity": None,
        "message": "Загружен и подходит к БД",
        "hint": "",
    }
    _CACHED_KEY_CHECK = res
    return res


def check_database(force: bool = False) -> dict:
    """Проверить, что БД открывается и доступна (кэшируется после первой успешной проверки)."""
    global _CACHED_DB_CHECK
    if _CACHED_DB_CHECK is not None and not force and _CACHED_DB_CHECK.get("status") == "ok":
        return _CACHED_DB_CHECK

    try:
        db_path = db.DB_FILE
        if not db_path.exists():
            res = {
                "name": "База данных",
                "status": "ok",
                "severity": None,
                "message": "Будет создана при первом запуске",
                "hint": "",
            }
            _CACHED_DB_CHECK = res
            return res

        with closing(db.connect_database(db_path)) as conn:
            conn.execute("SELECT 1").fetchone()

        res = {
            "name": "База данных",
            "status": "ok",
            "severity": None,
            "message": "Доступна",
            "hint": "",
        }
        _CACHED_DB_CHECK = res
        return res
    except Exception as e:
        return {
            "name": "База данных",
            "status": "error",
            "severity": CRITICAL,
            "message": f"Не удалось открыть: {type(e).__name__}",
            "hint": f"{e}\n\nВозможные причины:\n• ключ шифрования не подходит;\n• файл БД повреждён;\n• нет прав на папку %APPDATA%\\ChestZn.\n\nОбратитесь к администратору.",
            "doc": "database.md",
            "requires_admin": True,
        }


def _connected_devices_message(connected, *, scanner=False):
    labels = []
    for device in connected:
        name = str(device.get("name") or ("Сканер ШК" if scanner else "Принтер"))
        if scanner:
            connection = str(device.get("connect_type") or "")
            identifier = str(device.get("scanner_uid") or "")
            hint = identifier[-6:] if identifier.startswith("HID:") else ""
            suffix = " · ".join(filter(None, (connection, hint)))
        else:
            suffix = str(device.get("port") or "").strip()
            if suffix == "—":
                suffix = ""
        labels.append(f"• {name}" + (f" · {suffix}" if suffix else ""))
    return f"Подключено: {len(labels)}\n" + "\n".join(labels)


def check_printer(force_refresh: bool = False) -> dict:
    """Мгновенная неблокирующая проверка принтера через кэш device_discovery."""
    try:
        from device_discovery import detect_local_printers
        from printer import load_config

        connected = detect_local_printers(connected_only=True, force_refresh=force_refresh)
        if connected:
            return {
                "name": "Принтер",
                "status": "ok",
                "severity": None,
                "message": _connected_devices_message(connected),
                "hint": "",
            }

        cfg = load_config()
        saved_name = cfg.get("printer_name", "").strip()
        hint_text = "Принтер отключён от питания или USB." if saved_name else "Подключите USB-кабель и включите питание."

        return {
            "name": "Принтер",
            "status": "warning",
            "severity": WARNING,
            "message": "Подключённые принтеры не обнаружены",
            "hint": hint_text,
            "doc": "printer.md",
        }
    except Exception as e:
        return {
            "name": "Принтер",
            "status": "warning",
            "severity": WARNING,
            "message": "Не подключён",
            "hint": str(e),
            "doc": "printer.md",
        }


def check_scanner(force_refresh: bool = False) -> dict:
    """Мгновенная неблокирующая проверка сканера через кэш device_discovery."""
    try:
        from device_discovery import detect_local_scanners
        scanners = detect_local_scanners(connected_only=True, force_refresh=force_refresh)
        if scanners:
            return {
                "name": "Сканер",
                "status": "ok",
                "severity": None,
                "message": _connected_devices_message(scanners, scanner=True),
                "hint": "",
            }

        return {
            "name": "Сканер",
            "status": "warning",
            "severity": WARNING,
            "message": "Не подключён (сканер не обнаружен)",
            "hint": "Убедитесь, что сканер подключён и настроен. Нераспознанный COM-порт сам по себе не считается сканером.",
            "doc": "problems.md",
        }
    except Exception as e:
        return {
            "name": "Сканер",
            "status": "warning",
            "severity": WARNING,
            "message": "Не подключён",
            "hint": str(e),
            "doc": "problems.md",
        }


def find_ghostscript_console() -> Optional[str]:
    """Match installer checks: Ghostscript registry entries, standard folders, PATH."""
    if os.name != "nt":
        return shutil.which("gs")

    def console_in(folder):
        for name in ("gswin64c.exe", "gswin32c.exe"):
            candidate = folder / name
            if candidate.is_file():
                return str(candidate)
        return None

    import winreg

    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            for key_path in (r"Software\GPL Ghostscript", r"Software\Artifex Ghostscript"):
                access = winreg.KEY_READ | view
                try:
                    with winreg.OpenKey(hive, key_path, 0, access) as root:
                        for index in range(winreg.QueryInfoKey(root)[0]):
                            version = winreg.EnumKey(root, index)
                            try:
                                with winreg.OpenKey(root, version, 0, access) as key:
                                    dll, _ = winreg.QueryValueEx(key, "GS_DLL")
                                gs = console_in(Path(str(dll).strip().strip('"')).parent)
                                if gs:
                                    return gs
                            except OSError:
                                continue
                except OSError:
                    continue

    dirs = [os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)")]
    for base in dict.fromkeys(value for value in dirs if value):
        try:
            for version in sorted((Path(base) / "gs").glob("gs*"), reverse=True):
                gs = console_in(version / "bin")
                if gs:
                    return gs
        except OSError:
            continue
    for value in os.environ.get("PATH", "").split(os.pathsep):
        value = value.strip().strip('"')
        if value and Path(value).is_absolute():
            gs = console_in(Path(value))
            if gs:
                return gs
    return None


def check_ghostscript(force: bool = False) -> dict:
    """Проверка наличия Ghostscript (результат кэшируется в памяти, чтобы не вызывать subprocess повторно)."""
    global _CACHED_GS_CHECK
    if _CACHED_GS_CHECK is not None and not force:
        return _CACHED_GS_CHECK

    gs = find_ghostscript_console()

    if gs:
        _CACHED_GS_CHECK = {
            "name": "Ghostscript",
            "status": "ok",
            "severity": None,
            "message": f"Найден ({Path(gs).name})",
            "hint": gs,
        }
    else:
        _CACHED_GS_CHECK = {
            "name": "Ghostscript",
            "status": "warning",
            "severity": WARNING,
            "message": "Не найден",
            "hint": "Необязательный компонент для PostScript/EPS. Штатные этикетки и GS1 DataMatrix работают без него.",
            "doc": "install-gs.md",
            "url": "https://www.ghostscript.com/releases/gsdnld.html",
            "url_label": "Скачать Ghostscript",
        }
    return _CACHED_GS_CHECK


def check_all(force_refresh: bool = False) -> list:
    """Вернуть список результатов всех проверок (< 0.1 мс из кэша в штатном режиме)."""
    if force_refresh:
        from device_discovery import _refresh_all_caches_sync
        _refresh_all_caches_sync()
    return [
        check_encryption_key(force=force_refresh),
        check_database(force=force_refresh),
        check_printer(),
        check_scanner(),
        check_ghostscript(force=force_refresh),
    ]


def has_critical(problems: list) -> bool:
    return any(p.get("severity") == CRITICAL for p in problems)


def has_warnings(problems: list) -> bool:
    return any(p.get("severity") == WARNING for p in problems)


def has_any_problems(problems: list) -> bool:
    return any(p.get("status") != "ok" for p in problems)
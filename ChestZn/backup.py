"""
Резервное копирование SQLite базы данных Dotmark.
- Автоматическое создание бэкапа: раз в 2 недели (14 дней = 336 часов).
- Автоматическое удаление старых бэкапов: раз в полгода (удаляются бэкапы старше 6 месяцев = 180 дней).
"""
import os
from contextlib import closing
from tempfile import TemporaryDirectory
from time import monotonic
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List

import db
from logger import get_logger
log = get_logger("backup")


def get_app_dir() -> Path:
    if hasattr(db, "APP_DIR") and getattr(db, "APP_DIR"):
        return Path(getattr(db, "APP_DIR"))
    return Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"


def get_db_path() -> Path:
    """Надёжно определяет путь к активной базе данных Dotmark."""
    return Path(db.DB_FILE)


APP_DIR = get_app_dir()
BACKUP_DIR = APP_DIR / "backups"
MAX_BACKUPS = 50
AUTO_BACKUP_INTERVAL_DAYS = 14
AUTO_BACKUP_INTERVAL_HOURS = AUTO_BACKUP_INTERVAL_DAYS * 24  # 336 часов (2 недели)
BACKUP_RETENTION_DAYS = 180  # 6 месяцев (полгода)


def ensure_backup_dir() -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    return BACKUP_DIR


def make_backup_path(prefix: str = "chestzn") -> Path:
    ensure_backup_dir()
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")
    return BACKUP_DIR / f"{prefix}_{stamp}.db"


def _check_snapshot(conn):
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise ValueError("Повреждённая резервная копия")
    conn.execute("SELECT code, gtin, used FROM pool_codes LIMIT 0")
    conn.execute("SELECT key, value FROM meta LIMIT 0")


def _copy_database(source, target):
    # sqlite3.backup повторяет BUSY/LOCKED без ограничения даже при заданном timeout соединения.
    deadline = monotonic() + 10

    def check_lock(status, remaining, total):
        # Python 3.9's sqlite3 wrapper does not export the SQLite result codes.
        if status in (getattr(sqlite3, "SQLITE_BUSY", 5), getattr(sqlite3, "SQLITE_LOCKED", 6)) and monotonic() >= deadline:
            raise TimeoutError("База занята. Остановите сканирование и печать и повторите попытку.")

    source.backup(target, progress=check_lock)


def _save_snapshot(source, target):
    """SQLite включает подтверждённые записи WAL в снимок даже при активных читателях."""
    with TemporaryDirectory(dir=target.parent) as folder:
        snapshot = Path(folder) / "snapshot.db"
        with closing(db.connect_database(snapshot)) as dest:
            _copy_database(source, dest)
        with closing(db.connect_database(snapshot)) as check:
            _check_snapshot(check)
        snapshot.rename(target)


def create_backup(is_auto: bool = False) -> Dict[str, Any]:
    """
    Создать бэкап работающей БД через sqlite3.backup().
    После создания автоматически проверяет и удаляет бэкапы старше 6 месяцев (180 дней).
    Возвращает {ok, path, name, size_kb, deleted_old, info}.
    """
    db_file = get_db_path()
    if not db_file.exists():
        log.warning("Бэкап не создан: файл БД не найден (%s)", db_file)
        return {"ok": False, "info": f"Файл БД не найден ({db_file.name})"}

    prefix = "chestzn_auto" if is_auto else "chestzn"
    try:
        target = make_backup_path(prefix=prefix)
        with closing(db.connect_database(db_file)) as source:
            _save_snapshot(source, target)

        size_kb = max(1, target.stat().st_size // 1024)
        kind_label = "Автобэкап (раз в 2 недели)" if is_auto else "Бэкап"
        log.info("%s создан: %s (%s КБ)", kind_label, target.name, size_kb)

        cleanup_res = cleanup_old_backups(max_age_days=BACKUP_RETENTION_DAYS)
        deleted_old = cleanup_res.get("deleted_count", 0)

        try:
            with db.get_conn() as conn:
                conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_auto_backup', ?)",
                             (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),))
        except Exception as exc:
            log.warning("Не удалось сохранить время копирования: %s", exc)

        extra_msg = f" · удалено старых (>6 мес.): {deleted_old}" if deleted_old > 0 else ""
        return {
            "ok": True,
            "path": str(target),
            "name": target.name,
            "size_kb": size_kb,
            "deleted_old": deleted_old,
            "info": f"Создан {target.name} ({size_kb} КБ){extra_msg}",
        }
    except Exception as e:
        log.error("Ошибка бэкапа: %s", e)
        return {"ok": False, "info": str(e)}


def list_backups() -> List[Dict[str, Any]]:
    """Список всех файлов бэкапов, отсортированный от самых новых к старым."""
    ensure_backup_dir()
    files = []
    now = datetime.now()
    for p in BACKUP_DIR.glob("chestzn_*.db"):
        try:
            stat = p.stat()
            mtime = datetime.fromtimestamp(stat.st_mtime)
            age_days = max(0, (now - mtime).days)
            files.append({
                "name": p.name,
                "path": str(p),
                "size_kb": max(1, stat.st_size // 1024),
                "mtime": mtime,
                "age_days": age_days,
            })
        except Exception:
            pass
    files.sort(key=lambda f: f["mtime"], reverse=True)
    return files


def cleanup_old_backups(max_age_days: int = BACKUP_RETENTION_DAYS) -> Dict[str, Any]:
    """
    Автоматически удаляет бэкапы, которым уже исполнилось 6 месяцев (max_age_days = 180 дней) и более,
    а также ограничивает общее число файлов при превышении MAX_BACKUPS.
    Всегда оставляет как минимум 1 самый свежий бэкап.
    """
    files = list_backups()
    if len(files) <= 1:
        return {"ok": True, "deleted_count": 0, "deleted_names": [], "info": "Удаление не требуется"}

    cutoff = datetime.now() - timedelta(days=max_age_days)
    deleted_names = []

    for idx, f in enumerate(files[1:], start=1):
        should_delete_by_age = f["mtime"] <= cutoff
        should_delete_by_count = idx >= MAX_BACKUPS
        if should_delete_by_age or should_delete_by_count:
            try:
                Path(f["path"]).unlink(missing_ok=True)
                deleted_names.append(f["name"])
            except Exception as e:
                log.warning("Не удалось удалить старый бэкап %s: %s", f["name"], e)

    if deleted_names:
        log.info("Автоудаление старых бэкапов (>%s дн.): удалено %s шт.", max_age_days, len(deleted_names))
        try:
            if hasattr(db, "get_conn"):
                with db.get_conn() as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_backup_cleanup', ?)",
                        (f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} (удалено: {len(deleted_names)})",)
                    )
                    conn.commit()
        except Exception:
            pass

    return {
        "ok": True,
        "deleted_count": len(deleted_names),
        "deleted_names": deleted_names,
        "info": f"Удалено бэкапов старше {max_age_days} дн. (6 мес.): {len(deleted_names)}",
    }


def last_backup_time() -> Optional[datetime]:
    """Время создания самого свежего бэкапа или None."""
    files = list_backups()
    if not files:
        return None
    return files[0]["mtime"]



def purge_old_db_records(retention_days: int = BACKUP_RETENTION_DAYS) -> Dict[str, Any]:
    """
    Удаляет из БД архивные записи старше retention_days (по умолчанию 180 дней):
    - scanner_stats старше cutoff_date
    - коды pool_codes (used=1 AND printed=1), напечатанные до cutoff_ts
      (свободные коды used=0 никогда не удаляются)
    """
    cutoff_dt = datetime.now() - timedelta(days=int(retention_days or BACKUP_RETENTION_DAYS))
    cutoff_date = cutoff_dt.strftime("%Y-%m-%d")
    cutoff_ts = cutoff_dt.strftime("%Y-%m-%d %H:%M:%S")
    deleted_stats = 0
    deleted_codes = 0
    try:
        if hasattr(db, "get_conn"):
            with db.get_conn() as conn:
                has_st = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='scanner_stats'"
                ).fetchone()
                if has_st is not None:
                    cur1 = conn.execute("DELETE FROM scanner_stats WHERE date_str < ?", (cutoff_date,))
                    deleted_stats = int(cur1.rowcount or 0)
                has_pool = conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='pool_codes'"
                ).fetchone()
                if has_pool is not None:
                    cols = {
                        (r[1] if isinstance(r, (list, tuple)) else r["name"])
                        for r in conn.execute("PRAGMA table_info(pool_codes)").fetchall()
                    }
                    if "printed_at" in cols:
                        cur2 = conn.execute(
                            "DELETE FROM pool_codes WHERE used = 1 AND printed = 1 AND printed_at != '' AND printed_at < ?",
                            (cutoff_ts,),
                        )
                        deleted_codes = int(cur2.rowcount or 0)
                conn.commit()
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except Exception:
                    pass
    except Exception as e:
        log.warning("Ошибка очистки старых записей БД (>%s дн.): %s", retention_days, e)
        return {"ok": False, "deleted_stats": 0, "deleted_codes": 0, "info": str(e)}

    return {
        "ok": True,
        "deleted_stats": deleted_stats,
        "deleted_codes": deleted_codes,
        "info": f"Очищено старше {retention_days} дн.: статистика сканеров {deleted_stats}, архивных кодов {deleted_codes}",
    }


def auto_backup_if_needed(
    interval_days: int = AUTO_BACKUP_INTERVAL_DAYS,
    retention_days: int = BACKUP_RETENTION_DAYS,
) -> Optional[Dict[str, Any]]:
    """
    Проверяет:
    1. Есть ли бэкапы старше 6 месяцев (180 дней) — если есть, удаляет их.
    2. Прошло ли 2 недели (14 дней) с момента последнего бэкапа — если прошло (или бэкапов нет),
       автоматически создаёт новый бэкап.
    """
    try:
        cleanup_old_backups(max_age_days=retention_days)
    except Exception as e:
        log.warning("Ошибка плановой очистки старых бэкапов: %s", e)

    last = last_backup_time()
    if last is not None:
        age_days = (datetime.now() - last).total_seconds() / 86400
        if age_days < float(interval_days):
            return None

    result = create_backup(is_auto=True)
    if result["ok"]:
        # Устаревшие записи должны попасть в проверенный снимок перед очисткой.
        purge_old_db_records(retention_days=retention_days)
    return result


def restore_backup(backup_path: str) -> Dict[str, Any]:
    """
    Восстановить БД из выбранного бэкапа.
    Текущая БД предварительно сохраняется как chestzn_before_restore_*.db.
    """
    src_path = Path(backup_path)
    if not src_path.is_file():
        log.error("Восстановление: файл не найден (%s)", backup_path)
        return {"ok": False, "info": "Файл бэкапа не найден"}

    target_db = get_db_path()
    try:
        if not target_db.is_file() or src_path.samefile(target_db):
            raise ValueError("Выберите отдельную копию для восстановления текущей базы.")
        with closing(db.connect_database(src_path)) as source:
            _check_snapshot(source)
            with closing(db.connect_database(target_db)) as live:
                safety = make_backup_path("chestzn_before_restore")
                _save_snapshot(live, safety)
                log.info("Текущая БД сохранена перед восстановлением: %s", safety.name)
                # SQLite выполняет замену транзакционно, без удаления открытых WAL/SHM.
                _copy_database(source, live)
        size_kb = max(1, target_db.stat().st_size // 1024)
        log.info("БД восстановлена из %s (%s КБ)", src_path.name, size_kb)
        return {
            "ok": True,
            "info": f"Восстановлено из {src_path.name} ({size_kb} КБ). Перезапустите приложение.",
        }
    except Exception as e:
        log.error("Ошибка восстановления: %s", e)
        return {"ok": False, "info": str(e)}
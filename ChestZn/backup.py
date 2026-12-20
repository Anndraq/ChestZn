"""
Резервное копирование SQLite базы данных Dotmark.
- Автоматическое создание бэкапа: раз в 2 недели (14 дней = 336 часов).
- Автоматическое удаление старых бэкапов: раз в полгода (удаляются бэкапы старше 6 месяцев = 180 дней).
"""
import os
import threading
from uuid import UUID, uuid4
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

_RESTORE_REQUEST_KEY = "staged_restore_request"
_RESTORE_RECEIPT_KEY = "last_applied_restore_request"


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


def _save_snapshot(source, target, *, restore_request=None):
    """SQLite включает подтверждённые записи WAL в снимок даже при активных читателях."""
    with TemporaryDirectory(dir=target.parent) as folder:
        snapshot = Path(folder) / "snapshot.db"
        with closing(db.connect_database(snapshot)) as dest:
            _copy_database(source, dest)
            if restore_request is not None:
                dest.execute(
                    "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                    (_RESTORE_REQUEST_KEY, restore_request),
                )
                dest.commit()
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


# The lock is shared by all Dotmark processes for this profile for their full
# lifetime. The lock file is never deleted: Windows releases the OS lock on exit.
_PROFILE_LOCK = None
_PROFILE_LOCK_GUARD = threading.Lock()


def acquire_profile_lock() -> bool:
    global _PROFILE_LOCK
    with _PROFILE_LOCK_GUARD:
        if _PROFILE_LOCK is not None:
            return True
        handle = None
        try:
            APP_DIR.mkdir(parents=True, exist_ok=True)
            handle = (APP_DIR / ".dotmark-instance.lock").open("a+b")
            handle.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _PROFILE_LOCK = handle
            return True
        except OSError as exc:
            if handle is not None:
                handle.close()
            log.warning("Не удалось заблокировать профиль для этого экземпляра: %s", exc)
            return False


def _pending_restore() -> Path:
    return APP_DIR / ".pending-restore.db"


def stage_restore(backup_path: str) -> Dict[str, Any]:
    """Validate a separate snapshot. Do not modify the working database."""
    try:
        if _PROFILE_LOCK is None:
            raise RuntimeError("Профиль не заблокирован для этого экземпляра Dotmark.")
        source_path = Path(backup_path)
        live = get_db_path()
        pending = _pending_restore()
        if pending.exists():
            raise ValueError("Восстановление уже подготовлено. Закройте Dotmark и запустите заново.")
        if not source_path.is_file() or not live.is_file() or source_path.samefile(live):
            raise ValueError("Выберите отдельную резервную копию действующей базы.")
        with closing(db.connect_database(source_path)) as source:
            _check_snapshot(source)
            _save_snapshot(source, pending, restore_request=uuid4().hex)
        return {"ok": True, "info": "Копия проверена. Изменения вступят в силу при следующем запуске Dotmark."}
    except Exception as exc:
        log.error("Ошибка подготовки восстановления: %s", exc)
        return {"ok": False, "info": str(exc)}


# Compatibility for the previous UI entry point. The live DB is never replaced here.
restore_backup = stage_restore


def cancel_staged_restore() -> Dict[str, Any]:
    try:
        if _PROFILE_LOCK is None:
            raise RuntimeError("Профиль не заблокирован для этого экземпляра Dotmark.")
        pending = _pending_restore()
        if not pending.exists():
            return {"ok": True, "info": "Подготовленной заявки на восстановление нет."}
        committed = None
        try:
            with closing(db.connect_database(pending, read_only=True)) as staged:
                request = _restore_request(staged)
            with closing(db.connect_database(get_db_path(), read_only=True)) as live:
                committed = _meta_value(live, _RESTORE_RECEIPT_KEY) == request
        except Exception as exc:
            log.warning("Не удалось проверить квитанцию отменяемой заявки: %s", exc)
        if committed:
            return _clean_committed_restore(
                pending, "База уже восстановлена. Удаление заявки не возвращает прежнее состояние базы."
            )
        pending.unlink(missing_ok=True)
        message = ("Подготовленное восстановление отменено. Текущая база не изменена."
                   if committed is False else
                   "Заявка удалена. Эта операция не меняет текущую базу и не отменяет ранее выполненное восстановление.")
        return {"ok": True, "info": message}
    except Exception as exc:
        return {"ok": False, "info": str(exc)}


def _meta_value(conn, key):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else ""


def _restore_request(conn):
    value = _meta_value(conn, _RESTORE_REQUEST_KEY)
    if not isinstance(value, str) or not value:
        raise ValueError("У подготовленной копии нет идентификатора заявки. Подготовьте её заново.")
    if UUID(value).hex != value:
        raise ValueError("Идентификатор заявки повреждён. Подготовьте копию заново.")
    return value


def _clean_committed_restore(pending, message):
    try:
        pending.unlink(missing_ok=True)
    except OSError as exc:
        log.warning("База восстановлена, но не удалось убрать файл заявки: %s", exc)
        message += " Файл заявки остался, но база повторно не восстановится. Очистка будет повторена при запуске."
    return {"ok": True, "info": message}


def _revision(conn):
    try:
        return max(0, int(_meta_value(conn, "scan_summary_revision") or 0))
    except ValueError:
        return 0


def _review_restored_queue(conn):
    columns = {r[1] for r in conn.execute("PRAGMA table_info(scan_events)")}
    if not {"status", "print_config", "print_pid", "error"} <= columns:
        return 0
    return conn.execute(
        "UPDATE scan_events SET status='uncertain', print_pid=NULL, error=? "
        "WHERE status IN ('queued','printing') AND print_config IS NOT NULL",
        ("Восстановлено из копии. Сверьте этикетку и очередь принтера перед подтверждением или повтором.",),
    ).rowcount


def _keep_claimed_codes(restored, live):
    """Quarantine used codes, including jobs newer than the backup and later imports."""
    restored.execute("CREATE TABLE IF NOT EXISTS restore_code_holds (code TEXT PRIMARY KEY)")
    source = live
    restored.executemany(
        "INSERT OR IGNORE INTO restore_code_holds(code) VALUES (?)",
        source.execute("SELECT code FROM pool_codes WHERE used=1 OR printed=1"),
    )
    if source.execute("PRAGMA table_info(restore_code_holds)").fetchone():
        restored.executemany(
            "INSERT OR IGNORE INTO restore_code_holds(code) VALUES (?)",
            source.execute("SELECT code FROM restore_code_holds"),
        )
    cols = {row[1] for row in source.execute("PRAGMA table_info(scan_events)")}
    if {"cz_code", "is_copy", "status", "print_config"} <= cols:
        restored.executemany(
            "INSERT OR IGNORE INTO restore_code_holds(code) VALUES (?)",
            source.execute(
                "SELECT DISTINCT cz_code FROM scan_events WHERE is_copy=0 AND cz_code IS NOT NULL "
                "AND cz_code <> '' AND print_config IS NOT NULL "
                "AND status IN ('queued','printing','printed','failed','uncertain')"
            ),
        )
    restored.execute("UPDATE pool_codes SET used=1 WHERE used=0 AND code IN (SELECT code FROM restore_code_holds)")
    # Codes absent in an older backup can arrive again on a subsequent import.
    for name, operation in (("insert", "INSERT"), ("update", "UPDATE OF used,code")):
        restored.execute(
            f"CREATE TRIGGER IF NOT EXISTS restore_hold_{name} AFTER {operation} ON pool_codes "
            "WHEN NEW.used=0 AND EXISTS(SELECT 1 FROM restore_code_holds WHERE code=NEW.code) "
            "BEGIN UPDATE pool_codes SET used=1 WHERE id=NEW.id; END"
        )


def _has_table(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _require_no_sync_delivery_loss(restored, live, *, worker):
    """Refuse rather than discard current unacknowledged durable writes."""
    if _has_table(live, "sync_report_outbox"):
        has_restored_outbox = _has_table(restored, "sync_report_outbox")
        for delivery in live.execute("SELECT route,batch,payload,pending_ids FROM sync_report_outbox"):
            old = restored.execute(
                "SELECT route,batch,payload,pending_ids FROM sync_report_outbox WHERE route=?",
                (delivery[0],),
            ).fetchone() if has_restored_outbox else None
            if old is None or tuple(old) != tuple(delivery):
                raise ValueError(
                    "На рабочем ПК есть ещё не подтверждённый Мастер-ПК отчёт, которого нет в выбранной копии. "
                    "Текущая база не изменена. Дождитесь синхронизации или выберите свежую копию."
                )
    if _has_table(live, "code_history"):
        has_restored_history = _has_table(restored, "code_history")
        for event in live.execute(
            "SELECT seq,code,job_id,event,status FROM code_history "
            "WHERE sent=0 AND (? OR batch_id IS NOT NULL)", (int(worker),),
        ):
            old = restored.execute(
                "SELECT seq,code,job_id,event,status FROM code_history WHERE seq=? AND sent=0", (event[0],),
            ).fetchone() if has_restored_history else None
            if old is None or tuple(old) != tuple(event):
                raise ValueError(
                    "В выбранной копии нет текущих неподтверждённых событий по кодам. "
                    "Текущая база не изменена. Дождитесь отправки истории или выберите свежую копию."
                )


def _preserve_pallet_identity(restored, live):
    """A rollback must not reopen a sealed pallet or reuse its barcode prefix/number."""
    if _has_table(live, "pallets"):
        if _has_table(restored, "pallets"):
            restored.execute("CREATE TEMP TABLE live_sealed_pallets(code TEXT PRIMARY KEY, job TEXT NOT NULL)")
            restored.executemany(
                "INSERT INTO live_sealed_pallets(code,job) VALUES (?,?)",
                live.execute("SELECT code,label_job_id FROM pallets WHERE label_job_id IS NOT NULL"),
            )
            mismatch = restored.execute(
                "SELECT sealed.code FROM live_sealed_pallets sealed LEFT JOIN pallets p ON p.code=sealed.code "
                "WHERE p.label_job_id IS NULL OR p.label_job_id <> sealed.job LIMIT 1"
            ).fetchone()
        else:
            mismatch = live.execute("SELECT code FROM pallets WHERE label_job_id IS NOT NULL LIMIT 1").fetchone()
        if mismatch:
            raise ValueError(
                f"В копии отсутствует закрытие палета {mismatch[0]}. Чтобы не создать палет повторно, "
                "восстановление не выполнено. Текущая база не изменена. Выберите более свежую копию."
            )

    maxima = {}
    prefix_key = "pallet_highwater:"

    def remember(prefix, value):
        if not isinstance(prefix, str) or len(prefix) != 12 or not prefix.isascii() or not prefix.isdigit():
            return
        try:
            number = int(value)
        except (TypeError, ValueError, OverflowError):
            return
        if number > 0:
            maxima[prefix] = max(number, maxima.get(prefix, 0))

    for conn in (live, restored):
        for key, number in conn.execute("SELECT key,value FROM meta WHERE key GLOB 'pallet_highwater:*'"):
            remember(key[len(prefix_key):], number)
        if _has_table(conn, "pallets") and _has_table(conn, "pallet_batches"):
            for prefix, number in conn.execute(
                "SELECT b.prefix, MAX(p.number) FROM pallet_batches b JOIN pallets p ON p.batch_key=b.batch_key "
                "GROUP BY b.prefix"
            ):
                remember(prefix, number)
    restored.executemany(
        "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
        ((prefix_key + prefix, number) for prefix, number in maxima.items()),
    )


def apply_staged_restore() -> Optional[Dict[str, Any]]:
    """Apply the snapshot only during a cold startup, before Store and workers exist."""
    pending = _pending_restore()
    applied_message = None
    try:
        if not pending.exists():
            return None
        if _PROFILE_LOCK is None or db._DB_INITIALIZED:
            raise RuntimeError("Восстановление допускается только при запуске до начала работы с базой.")
        current_path = get_db_path()
        if not current_path.is_file():
            raise ValueError("Текущая база не найдена. Не отменяйте восстановление, обратитесь в поддержку.")
        # Open and close both before removing the staged file on Windows.
        with closing(db.connect_database(pending, read_only=True)) as staged:
            request = _restore_request(staged)
        with closing(db.connect_database(current_path, read_only=True)) as live:
            already_applied = _meta_value(live, _RESTORE_RECEIPT_KEY) == request
        if already_applied:
            return _clean_committed_restore(pending, "Резервная копия уже была восстановлена. Повторного отката нет.")
        with TemporaryDirectory(dir=APP_DIR) as directory:
            reviewed = Path(directory) / "restore-reviewed.db"
            with closing(db.connect_database(pending, read_only=True)) as staged:
                _check_snapshot(staged)
                if _restore_request(staged) != request:
                    raise ValueError("Заявка на восстановление изменилась. Попробуйте заново.")
                _save_snapshot(staged, reviewed)
            with closing(db.connect_database(current_path)) as live, closing(db.connect_database(reviewed)) as restored:
                live_node = _meta_value(live, "node_id")
                if live_node and live_node != _meta_value(restored, "node_id"):
                    raise ValueError("Копия не принадлежит этому рабочему профилю Dotmark.")
                from types import SimpleNamespace
                import sync
                role = sync.get_pc_role(SimpleNamespace(get_setting=lambda key: _meta_value(live, key)))
                _require_no_sync_delivery_loss(restored, live, worker=role == "worker")
                with restored:
                    _preserve_pallet_identity(restored, live)
                    _keep_claimed_codes(restored, live)
                    review = _review_restored_queue(restored)
                    # Persist the receipt in the reviewed DB, then commit it in the same SQLite backup as the data.
                    restored.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                                     (_RESTORE_RECEIPT_KEY, request))
                    # Available in the synchronization changeset; safe monotonic fallback.
                    previous = _revision(live)
                    sequences = dict(live.execute(
                        "SELECT name,seq FROM sqlite_sequence WHERE name IN ('code_history','scanner_stats')"
                    ))
                    refresh_sync = getattr(sync, "refresh_restored_sync_identity", None)
                    if refresh_sync is None:
                        restored.executemany(
                            "INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)",
                            (("scan_summary_revision", max(previous, _revision(restored))),
                             ("assigned_order_revision", "")),
                        )
                    else:
                        refresh_sync(restored, previous_summary_revision=previous,
                                     previous_code_history_seq=int(sequences.get("code_history") or 0),
                                     previous_scanner_stats_seq=int(sequences.get("scanner_stats") or 0))
                _check_snapshot(restored)
                safety = make_backup_path("chestzn_before_restore")
                _save_snapshot(live, safety)
                _copy_database(restored, live)
                applied_message = (
                    f"База восстановлена. Предыдущее состояние сохранено в {safety.name}. "
                    f"Заданий для ручной проверки: {review}. Ранее занятые коды не выдаются повторно."
                )
        return _clean_committed_restore(pending, applied_message)
    except Exception as exc:
        if applied_message is not None:
            log.warning("После восстановления не удалось завершить очистку: %s", exc)
            return _clean_committed_restore(pending, applied_message)
        log.error("Не удалось применить восстановление: %s", exc)
        return {"ok": False, "info": str(exc)}

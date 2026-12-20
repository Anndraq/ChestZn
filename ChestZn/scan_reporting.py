"""Учёт событий сканирования и сводки текущей смены по компьютерам."""
import csv
import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

import db


def scanner_identity(scanner_key):
    if scanner_key.upper().startswith("COM"):
        from device_discovery import detect_local_scanners
        for scanner in detect_local_scanners():
            if str(scanner.get("device") or "").upper() == scanner_key.upper():
                return scanner.get("scanner_uid") or scanner_key
    return scanner_key


def record_rejected(event, point, barcode, reason):
    with db.get_conn() as conn:
        node = db.get_node_id(conn)
        row = conn.execute(
            "INSERT OR IGNORE INTO scan_events "
            "(id, node_id, computer_id, scanner_id, scanner_uid, point_id, operator, operator_id, "
            "barcode, batch_name, package_id, status, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected', ?)",
            (event["id"], node, node, event["scanner"], event.get("scanner_uid"), point, event["operator"],
             event.get("operator_id"), barcode, event["batch_name"], event["package_id"], reason),
        )
        if row.rowcount:
            conn.execute("UPDATE counters SET scans=scans+1, errors=errors+1 WHERE id=1")
            batch = re.fullmatch(r"assigned_([0-9]+)_[0-9a-f]{32}\.json", event["package_id"])
            if batch:
                conn.execute(
                    "INSERT INTO code_history(code,job_id,event,status,point,scanner,operator,detail,batch_id) "
                    "VALUES (?,?,'rejected','rejected',?,?,?,?,?)",
                    (barcode, event["id"], point, event["scanner"], event["operator"], reason, int(batch[1])),
                )
        return bool(row.rowcount)


def local_snapshot(pc_name, *, publish=False):
    with db.get_conn() as conn:
        if publish:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO meta(key,value) VALUES ('scan_summary_revision','1') "
                "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1"
            )
        node_id = db.get_node_id(conn)
        settings = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN ('scan_summary_revision','scan_shift_rowid')"
        ).fetchall())
        start = settings.get("scan_shift_rowid")
        rows = conn.execute(
            "SELECT point_id, scanner_id, COALESCE(scanner_uid,scanner_id) AS device_id, MAX(rowid) AS latest_row, "
            "COUNT(*) AS scans, SUM(status='printed') AS prints, SUM(attempt_errors + "
            "CASE WHEN status IN ('uncertain','rejected') OR (status='failed' AND attempt_errors=0) "
            "THEN 1 ELSE 0 END) AS errors FROM scan_events "
            "WHERE node_id=? AND is_copy=0 AND scanner_id IS NOT NULL "
            "AND (print_config IS NOT NULL OR status='rejected') "
            "AND ((? IS NULL AND scanned_at >= date('now','localtime')) OR rowid > CAST(? AS INTEGER)) "
            "GROUP BY point_id, COALESCE(scanner_uid,scanner_id) ORDER BY point_id, scanner_id",
            (node_id, start, start),
        ).fetchall()
    from workstation_engine import load_device_config
    try:
        enrolled = load_device_config().get("hid_scanners") or {}
    except (OSError, ValueError):
        enrolled = {}
    result = [dict(row, scanner_id=enrolled.get(row["scanner_id"], row["scanner_id"])) for row in rows]
    snapshot = {"node_id": node_id, "pc_name": pc_name, "revision": int(settings.get("scan_summary_revision", 0)),
                "rows": result}
    if publish:
        snapshot.update(_published_operator_summary(node_id))
    return snapshot


def save_remote(snapshot):
    if not isinstance(snapshot, dict):
        return
    node = snapshot.get("node_id")
    revision = snapshot.get("revision")
    if not isinstance(node, str) or not node or type(revision) is not int or revision < 1:
        return
    if not isinstance(snapshot.get("rows"), list):
        return
    rows = []
    for row in snapshot["rows"]:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("point_id", "scanner_id")):
            return
        if not all(type(row.get(k)) is int and row[k] >= 0 for k in ("scans", "prints", "errors")):
            return
        clean = {key: row[key] for key in ("point_id", "scanner_id", "scans", "prints", "errors")}
        clean["device_id"] = str(row.get("device_id") or clean["scanner_id"])
        rows.append(clean)
    operator_report = _validated_operator_summary(snapshot)
    operator_rows, operator_since, snapshot_at = operator_report or (None, None, None)
    with db.get_conn() as conn:
        if node == db.get_node_id(conn):
            return
        conn.execute(
            "INSERT INTO scanner_shift_snapshots "
            "(node_id,pc_name,revision,rows_json,operator_rows_json,operator_since,operator_snapshot_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET "
            "pc_name=excluded.pc_name,revision=excluded.revision,rows_json=excluded.rows_json,"
            "operator_rows_json=COALESCE(excluded.operator_rows_json,scanner_shift_snapshots.operator_rows_json),"
            "operator_since=COALESCE(excluded.operator_since,scanner_shift_snapshots.operator_since),"
            "operator_snapshot_at=COALESCE(excluded.operator_snapshot_at,scanner_shift_snapshots.operator_snapshot_at) "
            "WHERE excluded.revision > scanner_shift_snapshots.revision",
            (node, str(snapshot.get("pc_name") or node), revision, json.dumps(rows, ensure_ascii=False),
             operator_rows, operator_since, snapshot_at),
        )


def dashboard_rows(pc_name, include_remote):
    snapshots = [local_snapshot(pc_name)]
    if include_remote:
        with db.get_conn() as conn:
            for row in conn.execute("SELECT * FROM scanner_shift_snapshots ORDER BY pc_name, node_id"):
                snapshots.append(dict(row, rows=json.loads(row["rows_json"])))
    return [
        dict(row, pc_name=snapshot["pc_name"], node_id=snapshot["node_id"])
        for snapshot in snapshots for row in snapshot["rows"]
    ]

class DashboardMetricsReader:
    """Чтение сводки в одном фоновом потоке; экземпляр не разделяется между потоками."""

    _MAX_SUMMARY_FILE = 2 * 1024 * 1024

    def __init__(self):
        self._shared_files = {}
        self._signature = None
        self._conn = None
        self._metrics = None

    def _import_changed_files(self, folder, *, force=False):
        folder = Path(folder)
        current = {}
        for path in folder.glob("*.json"):
            try:
                st = path.stat()
                if st.st_size > self._MAX_SUMMARY_FILE:
                    continue
                stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
                if not force and self._shared_files.get(path) == stamp:
                    current[path] = stamp
                    continue
                with path.open("r", encoding="utf-8") as file:
                    text = file.read(self._MAX_SUMMARY_FILE + 1)
                if len(text) > self._MAX_SUMMARY_FILE:
                    continue
                snapshot = json.loads(text)
                save_remote(snapshot)
                current[path] = stamp
            except (OSError, ValueError, TypeError):
                # Временную ошибку импорта повторим на следующем тике.
                continue
        self._shared_files = current

    def close(self):
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def read(self, store, *, force=False):
        import sync as sync_mod

        with db.get_conn() as conn:
            same_connection = self._conn is conn
            self._conn = conn
        is_master = sync_mod.get_pc_role(store) == "master"
        pc_name = sync_mod.get_pc_node_name(store)
        if is_master:
            self._import_changed_files(sync_mod.get_sync_folder(store) / "scanner_summaries", force=force)
        else:
            self._shared_files = {}

        with db.get_conn() as conn:
            signature = (conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes,
                         datetime.now().date(), is_master, pc_name)
            same_connection = same_connection and self._conn is conn
            self._conn = conn
        if force or not same_connection or signature != self._signature or self._metrics is None:
            metrics = (store._load_counter(), store.dashboard_point_stats(), dashboard_rows(pc_name, is_master))
            self._metrics = metrics
            self._signature = signature

        counter, stats, scanner_rows = self._metrics
        return {"counter": counter, "stats": stats, "scanner_rows": scanner_rows, "queue": len(store.queue)}


# Снимок по часам синхронизируется вместе с существующей сводкой, без ШК и кодов ЧЗ.
REPORT_DAYS = 14
_REPORT_CAP = 4096
_REPORT_JSON_BYTES = 400_000
_REPORT_CACHE_SEC = 30
_REPORT_TIME_FMT = "%Y-%m-%d %H:%M:%S"
_REPORT_METRICS = ("scans", "accepted", "errors", "retries", "uncertain")
_operator_summary_cache = None


def _fmt(value):
    return value.isoformat(sep=" ", timespec="seconds")


def _parse_report_time(value, *, whole_hour=False):
    if not isinstance(value, str) or len(value) != 19:
        raise ValueError("Недопустимое время отчёта")
    parsed = datetime.strptime(value, _REPORT_TIME_FMT)
    if _fmt(parsed) != value or whole_hour and (parsed.minute or parsed.second):
        raise ValueError("Недопустимое время отчёта")
    return parsed


def _hour_floor(value):
    return value.replace(minute=0, second=0, microsecond=0)


def _operator_rows(conn, node_id, start, end, *, limit=None):
    query = """
        SELECT strftime('%Y-%m-%d %H:00:00',scanned_at) AS hour,
               COALESCE(point_id,'') AS point_id,
               CASE WHEN operator_id > 0 THEN operator_id ELSE 0 END AS operator_id,
               CASE WHEN operator_id > 0 THEN substr(COALESCE(operator,''),1,120) ELSE '' END AS operator,
               COUNT(*) AS scans,
               SUM(status='printed') AS accepted,
               SUM(COALESCE(attempt_errors,0) +
                   CASE WHEN status='rejected' OR (status='failed' AND COALESCE(attempt_errors,0)=0)
                        THEN 1 ELSE 0 END) AS errors,
               SUM(COALESCE(retry_count,0)) AS retries,
               SUM(status='uncertain') AS uncertain
        FROM scan_events
        WHERE node_id=? AND is_copy=0 AND scanner_id IS NOT NULL
          AND id NOT LIKE 'pallet:%' AND (print_config IS NOT NULL OR status='rejected')
          AND scanned_at>=? AND scanned_at<?
        GROUP BY 1,2,3,4 ORDER BY hour DESC, point_id, operator_id, operator
    """
    parameters = [node_id, start, end]
    if limit is not None:
        query += " LIMIT ?"
        parameters.append(limit)
    return [dict(row) for row in conn.execute(query, parameters) if row["hour"] is not None]


def _published_operator_summary(node_id):
    global _operator_summary_cache
    tick = time.monotonic()
    previous = _operator_summary_cache
    if previous is not None and previous[0] == node_id and tick - previous[1] < _REPORT_CACHE_SEC:
        return previous[2]
    now = datetime.now()
    since = _fmt(_hour_floor(now - timedelta(days=REPORT_DAYS)))
    with db.get_conn() as conn:
        rows = _operator_rows(conn, node_id, since, _fmt(_hour_floor(now) + timedelta(hours=1)), limit=_REPORT_CAP+1)
    kept, size = [], 2
    for row in rows:
        row_size = len(json.dumps(row, ensure_ascii=False).encode("utf-8")) + 2
        if len(kept) >= _REPORT_CAP or size + row_size > _REPORT_JSON_BYTES:
            # Не передавать час, для которого не поместились все строки.
            border = row["hour"]
            while kept and kept[-1]["hour"] == border:
                kept.pop()
            since = _fmt(_parse_report_time(border, whole_hour=True) + timedelta(hours=1))
            break
        kept.append(row)
        size += row_size
    report = {"operator_rows": kept, "operator_since": since, "operator_snapshot_at": _fmt(now)}
    _operator_summary_cache = (node_id, tick, report)
    return report


def _validated_operator_summary(snapshot):
    rows = snapshot.get("operator_rows")
    if not isinstance(rows, list) or len(rows) > _REPORT_CAP:
        return None
    try:
        since = snapshot.get("operator_since")
        snapshot_at = snapshot.get("operator_snapshot_at")
        first = _parse_report_time(since, whole_hour=True)
        captured = _parse_report_time(snapshot_at)
        last = _hour_floor(captured)
        if first > last + timedelta(hours=1) or first < last - timedelta(days=REPORT_DAYS):
            return None
        keys = set()
        clean = []
        size = 2
        for row in rows:
            if not isinstance(row, dict):
                return None
            when = _parse_report_time(row.get("hour"), whole_hour=True)
            if not first <= when <= last:
                return None
            point, name, operator_id = row.get("point_id"), row.get("operator"), row.get("operator_id")
            if (not isinstance(point, str) or len(point) > 120 or not isinstance(name, str)
                    or len(name) > 120 or type(operator_id) is not int or not 0 <= operator_id <= 2**63-1):
                return None
            if not all(type(row.get(k)) is int and 0 <= row[k] <= 10**9 for k in _REPORT_METRICS):
                return None
            if row["accepted"] + row["uncertain"] > row["scans"]:
                return None
            name = name if operator_id else ""
            batch_key = (row["hour"], point, operator_id, name)
            if batch_key in keys:
                return None
            keys.add(batch_key)
            item = {key: row[key] for key in ("hour", "point_id", "operator_id", *_REPORT_METRICS)}
            item["operator"] = name
            size += len(json.dumps(item, ensure_ascii=False).encode("utf-8")) + 2
            if size > _REPORT_JSON_BYTES:
                return None
            clean.append(item)
        return json.dumps(clean, ensure_ascii=False), since, snapshot_at
    except (ValueError, TypeError, UnicodeError, OverflowError):
        return None


def operator_report_rows(pc_name, start, end, *, include_remote=True):
    """Итоги за [начало, конец) по местному времени рабочих ПК."""
    start_at = _parse_report_time(start, whole_hour=True)
    end_at = _parse_report_time(end, whole_hour=True)
    if not timedelta() < end_at - start_at <= timedelta(days=REPORT_DAYS):
        raise ValueError(f"Выберите положительный интервал до {REPORT_DAYS} суток")
    now = datetime.now()
    selected = []
    with db.get_conn() as conn:
        node = db.get_node_id(conn)
        selected.extend((node, pc_name, row) for row in _operator_rows(conn, node, start, end))
        remote = conn.execute(
            "SELECT node_id,pc_name,operator_rows_json,operator_since,operator_snapshot_at "
            "FROM scanner_shift_snapshots WHERE node_id<>? ORDER BY pc_name, node_id",
            (node,),
        ).fetchall() if include_remote else []
    notes = []
    if include_remote and not remote:
        notes.append("На мастер-ПК нет полученных сводок с рабочих ПК; включены только локальные записи.")
    for item in remote:
        snapshot = dict(item)
        title = snapshot["pc_name"]
        raw = snapshot["operator_rows_json"]
        if not raw:
            notes.append(f"{title}: сводка по сотрудникам не получена.")
            continue
        try:
            rows = json.loads(raw)
            first = _parse_report_time(snapshot["operator_since"], whole_hour=True)
            captured = _parse_report_time(snapshot["operator_snapshot_at"])
        except (ValueError, TypeError):
            notes.append(f"{title}: сводка по сотрудникам недоступна.")
            continue
        if start_at < first:
            notes.append(f"{title}: сводка доступна с {_fmt(first)}; выбранный период покрыт не полностью.")
        edge = min(end_at, now)
        if captured < edge - timedelta(seconds=90):
            notes.append(f"{title}: снимок от {_fmt(captured)}; более свежие данные могли ещё не поступить.")
        for row in rows:
            if start <= row["hour"] < end:
                selected.append((snapshot["node_id"], title, row))
    totals = {}
    for node, title, row in selected:
        identifier = row["operator_id"]
        key = (node, row["point_id"], identifier)
        if key not in totals or row["hour"] > totals[key]["_name_hour"]:
            metrics = {m: totals[key][m] for m in _REPORT_METRICS} if key in totals else dict.fromkeys(_REPORT_METRICS, 0)
            totals[key] = dict(metrics, point_id=row["point_id"], pc_name=title, node_id=node,
                               operator_id=identifier, operator=(row["operator"] or "Имя не указано") if identifier
                               else "Не атрибутирован", _name_hour=row["hour"])
        for metric in _REPORT_METRICS:
            totals[key][metric] += row[metric]
    result = sorted(totals.values(), key=lambda row: (
        row["point_id"], row["pc_name"], row["operator"].casefold(), row["operator_id"], row["node_id"]
    ))
    for row in result:
        row.pop("_name_hour", None)
    return result, notes


def _excel_text(value):
    # Excel не должен выполнять формулу из имени сотрудника либо имени ПК.
    value = str(value)
    return "'" + value if value.lstrip()[:1] in ("=", "+", "-", "@") or value.startswith(("\t","\r","\n")) else value


def export_operator_report(path, pc_name, start, end, *, include_remote=True):
    rows, notes = operator_report_rows(pc_name, start, end, include_remote=include_remote)
    target = Path(path)
    temporary = None
    try:
        with NamedTemporaryFile("w", dir=target.parent, prefix=".dotmark-report-", suffix=".tmp",
                                encoding="utf-8-sig", newline="", delete=False) as output:
            temporary = Path(output.name)
            writer = csv.writer(output, delimiter=";")
            writer.writerow(("Отчёт по сотрудникам", "Начало включительно", start, "Конец не включается", end))
            writer.writerow(("Точка", "Компьютер", "Узел", "Оператор", "ID на этом ПК", "Сканы", "Принято на печать",
                             "Ошибки", "Повторы", "Требуется проверка"))
            for row in rows:
                writer.writerow([_excel_text(row[key]) for key in ("point_id", "pc_name", "node_id", "operator")] +
                                [row["operator_id"] or "", *(row[m] for m in _REPORT_METRICS)])
            writer.writerow(())
            writer.writerow(("Печать", "Принято принтером или подтверждено вручную; факт выхода этикетки не проверяется автоматически."))
            writer.writerow(("Учёт", "Результаты отнесены ко времени скана. Отдельно созданные копии не входят в итог."))
            writer.writerow(("Без атрибуции", "Сканы без назначения оператора и старые записи без ID; история не переатрибутируется."))
            writer.writerow(("Повторы", "Отдельный счётчик повторов заполняется с момента обновления программы."))
            for note in notes:
                writer.writerow(("Охват", _excel_text(note)))
        temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return len(rows), notes

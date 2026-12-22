"""Сохранённые задания печати. Один активный запрос на очередь принтера."""
import json
import os

import db

_PRINT_FIELDS = (
    "printer_name", "name", "printer_ip", "ip", "printer_port", "port",
    "printer_lang", "lang", "label_width_mm", "label_height_mm", "dpi", "copies",
    "template_code", "product_name", "barcode", "shk", "group_label",
)



STOCK_STATES = {
    "free": "Свободен",
    "reserved": "Выдан посту",
    "queued": "В очереди",
    "printing": "Отправляется",
    "printed": "Печать зарегистрирована",
    "failed": "Ошибка печати",
    "uncertain": "Результат не подтверждён",
    "unknown": "История недоступна",
}
STOCK_EVENTS = {
    "received": "Добавлен в пул", "allocated": "Назначен посту", "queued": "Поставлен в очередь",
    "printing": "Отправка на принтер", "printed": "Принят на печать", "failed": "Ошибка печати",
    "uncertain": "Печать требует проверки", "retry": "Назначена повторная попытка",
    "confirmed": "Оператор подтвердил печать", "legacy": "Состояние до обновления журнала",
}


def record_code_event(conn, job_id, event, status, detail=""):
    """История сохраняется в той же транзакции, что и состояние задания."""
    conn.execute(
        "INSERT INTO code_history(code,job_id,event,status,point,scanner,printer,operator,detail,is_copy,barcode) "
        "SELECT cz_code,id,?,?,point_id,scanner_id,COALESCE("
        "CASE WHEN json_valid(print_config) THEN json_extract(print_config,'$.printer_name') END,"
        "printer_id),operator,?,is_copy,barcode "
        "FROM scan_events WHERE id=? AND cz_code IS NOT NULL AND cz_code<>'' AND id NOT LIKE 'pallet:%'",
        (event, status, detail, job_id),
    )


_LOCAL_STATUS_SQL = """
    SELECT p.*, CASE
        WHEN p.printed=1 THEN 'printed'
        WHEN j.status IN ('queued','printing','printed','failed','uncertain') THEN j.status
        WHEN p.used=0 THEN 'free'
        ELSE 'unknown'
    END AS state
    FROM pool_codes p
    LEFT JOIN scan_events j ON j.rowid=(
        SELECT rowid FROM scan_events
        WHERE cz_code=p.code AND is_copy=0 AND print_config IS NOT NULL ORDER BY rowid DESC LIMIT 1
    )
"""


def local_stock_summary(point=None):
    where = " WHERE p.assigned_point=?" if point else ""
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT gtin,state,COUNT(*) AS total FROM (" + _LOCAL_STATUS_SQL + where + ") "
            "GROUP BY gtin,state ORDER BY gtin", (point,) if point else ()
        )]


def local_stock_codes(gtin, point=None, state=None, search=""):
    where = ["p.gtin=?"]
    params = [gtin]
    if point:
        where.append("p.assigned_point=?")
        params.append(point)
    if search:
        where.append("(instr(lower(p.sn),lower(?))>0 OR instr(lower(p.code),lower(?))>0)")
        params.extend((search, search))
    sql = "SELECT code,sn,assigned_point AS point,state FROM (" + _LOCAL_STATUS_SQL + " WHERE "
    sql += " AND ".join(where) + ")"
    if state:
        sql += " WHERE state=?"
        params.append(state)
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(sql + " ORDER BY id LIMIT 501", params)]


def local_stock_history(code):
    with db.get_conn() as conn:
        pool = conn.execute("SELECT created_at,assigned_point,used,printed,printed_at FROM pool_codes WHERE code=?", (code,)).fetchone()
        if pool is None:
            return []
        events = [dict(ts=pool["created_at"], event="received", point=pool["assigned_point"])]
        recorded = conn.execute(
            "SELECT ts,event,point,scanner,printer,operator,detail,is_copy FROM code_history WHERE code=? ORDER BY seq",
            (code,),
        ).fetchall()
        old = conn.execute(
            "SELECT COALESCE(j.printed_at,j.scanned_at) AS ts,j.status,j.point_id AS point,"
            "j.scanner_id AS scanner,j.printer_id AS printer,j.operator,j.error AS detail,j.is_copy "
            "FROM scan_events j WHERE j.cz_code=? AND j.print_config IS NOT NULL "
            "AND NOT EXISTS (SELECT 1 FROM code_history h WHERE h.code=j.cz_code AND h.job_id=j.id) "
            "ORDER BY j.rowid", (code,),
        ).fetchall()
        events.extend(dict(row,event="legacy",detail=" · ".join(filter(None,(
            STOCK_STATES.get(row["status"]),row["detail"]
        )))) for row in old)
        if not recorded and not old and (pool["used"] or pool["printed"]):
            events.append(dict(ts=pool["printed_at"],event="legacy",point=pool["assigned_point"],
                               detail=STOCK_STATES["printed" if pool["printed"] else "unknown"]))
        events.extend(dict(row) for row in recorded)
        return events


def scanner_matches(job):
    """Check stable hardware IDs when available. Legacy records only have a port."""
    uid = job.get("scanner_uid")
    key = str(job.get("scanner_id") or "").strip().upper()
    if not uid or uid == key:
        return True
    import scan_reporting
    return scan_reporting.scanner_identity(key, fresh=True) == uid


def printer_target(config):
    ip = str(config.get("printer_ip") or config.get("ip") or "").strip().lower()
    if ip:
        return f"tcp:{ip}:{config.get('printer_port') or config.get('port') or 9100}"
    name = str(config.get("printer_name") or config.get("name") or "").strip().casefold()
    return f"windows:{name}" if name else ""


def enqueue(conn, event, result, *, is_copy=False):
    """Вставить задание в той же транзакции, в которой резервируется код."""
    config = {key: event["config"][key] for key in _PRINT_FIELDS if key in event["config"]}
    if not is_copy and "gtin_templates" in event:
        from product_catalog import normalize_gtin
        gtin = normalize_gtin(result["gtin"])
        variants = event["gtin_templates"]
        if gtin and variants is None:
            # Ручная загрузка на этом ПК использует его локальные привязки.
            row = conn.execute(
                "SELECT template_code FROM template_bindings WHERE gtin_prefix=?",
                (gtin,),
            ).fetchone()
            if row:
                config["template_code"] = row[0]
        elif gtin and gtin in variants:
            config["template_code"] = variants[gtin]
    target = printer_target(config)
    if not target:
        raise ValueError("Не выбран принтер для задания")
    node_id = db.get_node_id(conn)
    conn.execute(
        "INSERT INTO scan_events "
        "(id, node_id, computer_id, scanner_id, scanner_uid, printer_id, point_id, operator, "
        "cz_code, gtin, sn, barcode, batch_name, package_id, print_config, status, is_copy, pallet_batch_key, operator_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
        (event["id"], node_id, node_id, event["scanner"], event.get("scanner_uid"), target, result["point"],
         event["operator"], result["code"], result["gtin"], result["sn"], result["barcode"],
         event["batch_name"], event["package_id"], json.dumps(config, ensure_ascii=False), int(is_copy),
         event.get("pallet_batch_key"), event.get("operator_id")),
    )
    record_code_event(conn, event["id"], "queued", "queued")
    if not is_copy:
        conn.execute("UPDATE counters SET scans = scans + 1 WHERE id = 1")


def ready_printers():
    with db.get_conn() as conn:
        return [
            row[0] for row in conn.execute(
                "SELECT DISTINCT candidate.printer_id FROM scan_events AS candidate "
                "WHERE candidate.status = 'queued' AND candidate.print_config IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM scan_events AS busy "
                "WHERE busy.printer_id = candidate.printer_id AND busy.status IN ('printing', 'uncertain'))"
            )
        ]


def take_next(printer_id):
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM scan_events WHERE printer_id = ? AND status = 'queued' "
            "AND print_config IS NOT NULL AND NOT EXISTS (SELECT 1 FROM scan_events "
            "WHERE printer_id = ? AND status IN ('printing', 'uncertain')) "
            "ORDER BY CASE WHEN id LIKE 'pallet:%' THEN 0 ELSE 1 END, rowid LIMIT 1",
            (printer_id, printer_id),
        ).fetchone()
        if row is None:
            return None
        conn.execute(
            "UPDATE scan_events SET status = 'printing', print_pid = ? WHERE id = ?",
            (os.getpid(), row["id"]),
        )
        record_code_event(conn, row["id"], "printing", "printing")
        return dict(row)


def finish(job_id, success, error="", *, confirmed=False, known_unsent=False):
    """Однократно завершить задание, обновив код и итог смены в одной транзакции."""
    previous = "uncertain" if confirmed else "printing"
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM scan_events WHERE id = ? AND status = ? AND print_config IS NOT NULL",
            (job_id, previous),
        ).fetchone()
        if row is None:
            return None
        status = "printed" if success else "failed"
        conn.execute(
            "UPDATE scan_events SET status = ?, error = ?, print_pid = NULL, attempt_errors=attempt_errors+?, "
            "printed_at = CASE WHEN ? THEN datetime('now','localtime') ELSE NULL END, "
            "print_config = CASE WHEN ? AND json_valid(print_config) THEN "
            "json_set(print_config,'$._known_unsent',1) ELSE print_config END "
            "WHERE id = ?",
            (status, None if success else error, int(not success), int(success), int(known_unsent and not success), job_id),
        )
        record_code_event(conn, job_id, "confirmed" if confirmed else status, status, error)
        if success and not row["is_copy"]:
            conn.execute(
                "UPDATE pool_codes SET printed = 1, printed_at = datetime('now','localtime') "
                "WHERE code = ?", (row["cz_code"],),
            )
            conn.execute("UPDATE counters SET prints = prints + 1 WHERE id = 1")
            if row["pallet_batch_key"]:
                from aggregation import add_printed_product
                add_printed_product(conn, row)
        elif not success and (not row["is_copy"] or job_id.startswith("pallet:")):
            # Pallet labels also use is_copy to skip product accounting.
            conn.execute("UPDATE counters SET errors = errors + 1 WHERE id = 1")
        return dict(row, status=status, error=error)


def mark_uncertain(job_id, detail):
    """Остановить очередь этого принтера до проверки результата оператором."""
    with db.get_conn() as conn:
        if conn.execute(
            "UPDATE scan_events SET status='uncertain',print_pid=NULL,error=? "
            "WHERE id=? AND status='printing' AND print_config IS NOT NULL", (detail, job_id),
        ).rowcount:
            record_code_event(conn, job_id, "uncertain", "uncertain", detail)
            return dict(conn.execute("SELECT * FROM scan_events WHERE id=?", (job_id,)).fetchone())


def retry(job_id, *, confirmed_not_printed=False):
    """Неизвестный результат требует проверки этикетки и очереди принтера."""
    previous = "uncertain" if confirmed_not_printed else "failed"
    with db.get_conn() as conn:
        updated = conn.execute(
            "UPDATE scan_events SET status = 'queued', error = NULL, retry_count=retry_count+1, "
            "print_config=json_remove(print_config,'$._known_unsent') "
            "WHERE id = ? AND status = ? AND json_valid(print_config)",
            (job_id, previous),
        ).rowcount == 1
        if updated:
            record_code_event(conn, job_id, "retry", "queued")
        return updated


def is_known_unsent(job):
    if job["status"] != "failed":
        return False
    try:
        config = json.loads(job["print_config"])
    except (TypeError, ValueError):
        return False
    return isinstance(config, dict) and config.get("_known_unsent") == 1


def reroute_unsent(job_id, previous_printer, attempt, route):
    """Keep the same code and audit record; move only a proven unsent attempt."""
    target = printer_target(route)
    if not target or target == previous_printer:
        return False
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM scan_events WHERE id=? AND status='failed' AND printer_id=? AND retry_count=?",
            (job_id, previous_printer, attempt),
        ).fetchone()
        if not row or not is_known_unsent(row):
            return False
        config = json.loads(row["print_config"])
        config.pop("_known_unsent", None)
        for field in ("printer_name", "name", "printer_ip", "ip", "printer_port", "port", "printer_lang", "lang"):
            config.pop(field, None)
            if field in route:
                config[field] = route[field]
        if config.get("group_label") and "dedicated" in route:
            config["group_label"]["dedicated"] = bool(route["dedicated"])
        conn.execute(
            "UPDATE scan_events SET status='queued', printer_id=?, print_config=?, error=NULL, "
            "retry_count=retry_count+1 WHERE id=?",
            (target, json.dumps(config, ensure_ascii=False), job_id),
        )
        record_code_event(conn, job_id, "retry", "queued", f"Принтер изменён: {previous_printer} → {target}")
        return True


def _process_is_running(pid):
    if pid == os.getpid():
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID is gone
        try:
            return kernel.WaitForSingleObject(handle, 0) != 0
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def recover_interrupted():
    """После аварийного завершения потребовать проверки этикетки перед повтором."""
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT print_pid FROM scan_events WHERE status = 'printing' "
            "AND print_config IS NOT NULL AND print_pid IS NOT NULL",
        ).fetchall()
        for row in rows:
            if not _process_is_running(row["print_pid"]):
                jobs = conn.execute(
                    "SELECT id FROM scan_events WHERE status='printing' AND print_pid=? "
                    "AND print_config IS NOT NULL", (row["print_pid"],)
                ).fetchall()
                detail = "Dotmark был закрыт во время отправки. Проверьте, вышла ли этикетка."
                for job in jobs:
                    if conn.execute(
                        "UPDATE scan_events SET status='uncertain',print_pid=NULL,error=? "
                        "WHERE id=? AND status='printing' AND print_pid=?",
                        (detail, job["id"], row["print_pid"]),
                    ).rowcount:
                        record_code_event(conn, job["id"], "uncertain", "uncertain", detail)


def unfinished():
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, scanner_id, scanner_uid, printer_id, point_id, operator_id, sn, barcode, batch_name, "
            "print_config, status, error, retry_count "
            "FROM scan_events WHERE print_config IS NOT NULL "
            "AND status IN ('queued', 'printing', 'failed', 'uncertain') ORDER BY rowid",
        )]

"""Сохранённые задания печати. Один активный запрос на очередь принтера."""
import json
import os

import db

_PRINT_FIELDS = (
    "printer_name", "name", "printer_ip", "ip", "printer_port", "port",
    "printer_lang", "lang", "label_width_mm", "label_height_mm", "dpi", "copies",
    "template_code", "product_name", "barcode", "shk", "group_label",
)


def printer_target(config):
    ip = str(config.get("printer_ip") or config.get("ip") or "").strip().lower()
    if ip:
        return f"tcp:{ip}:{config.get('printer_port') or config.get('port') or 9100}"
    name = str(config.get("printer_name") or config.get("name") or "").strip().casefold()
    return f"windows:{name}" if name else ""


def enqueue(conn, event, result, *, is_copy=False):
    """Вставить задание в той же транзакции, в которой резервируется код."""
    config = {key: event["config"][key] for key in _PRINT_FIELDS if key in event["config"]}
    target = printer_target(config)
    if not target:
        raise ValueError("Не выбран принтер для задания")
    node_id = db.get_node_id(conn)
    conn.execute(
        "INSERT INTO scan_events "
        "(id, node_id, computer_id, scanner_id, scanner_uid, printer_id, point_id, operator, "
        "cz_code, gtin, sn, barcode, batch_name, package_id, print_config, status, is_copy, pallet_batch_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)",
        (event["id"], node_id, node_id, event["scanner"], event.get("scanner_uid"), target, result["point"],
         event["operator"], result["code"], result["gtin"], result["sn"], result["barcode"],
         event["batch_name"], event["package_id"], json.dumps(config, ensure_ascii=False), int(is_copy),
         event.get("pallet_batch_key")),
    )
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
        return dict(row)


def finish(job_id, success, error="", *, confirmed=False):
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
            "printed_at = CASE WHEN ? THEN datetime('now','localtime') ELSE NULL END WHERE id = ?",
            (status, None if success else error, int(not success), int(success), job_id),
        )
        if success and not row["is_copy"]:
            conn.execute(
                "UPDATE pool_codes SET printed = 1, printed_at = datetime('now','localtime') "
                "WHERE code = ?", (row["cz_code"],),
            )
            conn.execute("UPDATE counters SET prints = prints + 1 WHERE id = 1")
            if row["pallet_batch_key"]:
                from aggregation import add_printed_product
                add_printed_product(conn, row)
        elif not success:
            conn.execute("UPDATE counters SET errors = errors + 1 WHERE id = 1")
        return dict(row, status=status, error=error)


def retry(job_id):
    with db.get_conn() as conn:
        return conn.execute(
            "UPDATE scan_events SET status = 'queued', error = NULL "
            "WHERE id = ? AND status IN ('failed', 'uncertain') AND print_config IS NOT NULL",
            (job_id,),
        ).rowcount == 1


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
                conn.execute(
                    "UPDATE scan_events SET status = 'uncertain', print_pid = NULL, error = ? "
                    "WHERE status = 'printing' AND print_pid = ? AND print_config IS NOT NULL",
                    ("Dotmark был закрыт во время отправки. Проверьте, вышла ли этикетка.", row["print_pid"]),
                )


def unfinished():
    with db.get_conn() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id, scanner_id, printer_id, sn, barcode, batch_name, print_config, status, error "
            "FROM scan_events WHERE print_config IS NOT NULL "
            "AND status IN ('queued', 'printing', 'failed', 'uncertain') ORDER BY rowid",
        )]

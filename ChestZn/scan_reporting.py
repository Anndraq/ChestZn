"""Учёт событий сканирования и сводки текущей смены по компьютерам."""
import json
import re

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
            "(id, node_id, computer_id, scanner_id, scanner_uid, point_id, operator, barcode, batch_name, package_id, status, error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'rejected', ?)",
            (event["id"], node, node, event["scanner"], event.get("scanner_uid"), point, event["operator"], barcode,
             event["batch_name"], event["package_id"], reason),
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
    return {"node_id": node_id, "pc_name": pc_name, "revision": int(settings.get("scan_summary_revision", 0)),
            "rows": result}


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
    with db.get_conn() as conn:
        if node == db.get_node_id(conn):
            return
        conn.execute(
            "INSERT INTO scanner_shift_snapshots(node_id, pc_name, revision, rows_json) VALUES (?,?,?,?) "
            "ON CONFLICT(node_id) DO UPDATE SET pc_name=excluded.pc_name, revision=excluded.revision, "
            "rows_json=excluded.rows_json WHERE excluded.revision > scanner_shift_snapshots.revision",
            (node, str(snapshot.get("pc_name") or node), revision, json.dumps(rows, ensure_ascii=False)),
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

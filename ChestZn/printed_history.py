"""Point-local history of originals, separate from failed/uncertain queue recovery."""
import json
from uuid import uuid4

import db
import print_jobs

PAGE_SIZE = 50
_ORIGINAL = """j.point_id=? AND j.node_id=? AND j.is_copy=0 AND j.status='printed'
    AND j.id NOT LIKE 'pallet:%' AND j.cz_code IS NOT NULL AND j.cz_code<>''"""
_WHEN = "COALESCE(j.printed_at,j.scanned_at)"


def operators(point):
    if not point:
        return []
    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT j.operator_id, max(COALESCE(j.operator,'')) AS name FROM scan_events j WHERE " + _ORIGINAL +
            " GROUP BY j.operator_id, CASE WHEN j.operator_id IS NULL THEN COALESCE(j.operator,'') END"
            " ORDER BY name COLLATE NOCASE, j.operator_id", (point, db.get_node_id(conn)),
        )
        return [(r[0], r[1]) for r in rows]


def page(point, employee=None, before=None):
    """Keyset pagination. No label snapshots or other points' history loaded into the table."""
    if not point:
        return [], None
    with db.get_conn() as conn:
        args = [point, db.get_node_id(conn)]
        where = _ORIGINAL
        if employee is not None:
            employee_id, legacy_name = employee
            if employee_id is not None:
                where += " AND j.operator_id=?"
                args.append(employee_id)
            else:
                where += " AND j.operator_id IS NULL AND COALESCE(j.operator,'')=?"
                args.append(legacy_name)
        if before:
            where += " AND (" + _WHEN + ",j.id)<(?,?)"
            args.extend(before)
        rows = [dict(r) for r in conn.execute(
            "SELECT j.id,j.operator,j.operator_id,j.scanner_id,j.printer_id,j.batch_name,j.gtin,j.barcode,j.sn,"
            + _WHEN + " AS stamp, EXISTS(SELECT 1 FROM code_history h WHERE h.job_id=j.id AND h.event='confirmed')"
            " AS confirmed FROM scan_events j WHERE " + where + " ORDER BY "
            + _WHEN + " DESC,j.id DESC LIMIT ?", (*args, PAGE_SIZE + 1),
        )]
        more = len(rows) > PAGE_SIZE
        rows = rows[:PAGE_SIZE]
        return rows, (rows[-1]["stamp"], rows[-1]["id"]) if more else None


def _source(conn, point, job_id):
    row = conn.execute("SELECT j.* FROM scan_events j WHERE j.id=? AND " + _ORIGINAL,
                       (job_id, point, db.get_node_id(conn))).fetchone()
    if row is None:
        raise ValueError("Оригинал больше не доступен на этой точке. Обновите список.")
    return dict(row)


def _active_copy(conn, source_id):
    return conn.execute(
        "SELECT 1 FROM scan_events WHERE print_config IS NOT NULL AND is_copy=1 AND status IN ('queued','printing','uncertain','failed') "
        "AND CASE WHEN json_valid(print_config) THEN json_extract(print_config,'$._original_job_id') END=? LIMIT 1",
        (source_id,),
    ).fetchone()


def prepare(engine, point, view, *, request_id=None):
    """Prepare the exact payload displayed/approved by the operator. Never allocate or send."""
    from printer import is_valid_label_snapshot, legacy_history_snapshot
    if not point or getattr(engine.store, "current_point", None) != point or engine._shutdown_started is not None:
        raise ValueError("Точка изменилась или приложение завершает работу. Откройте историю заново.")
    with db.get_conn() as conn:
        job = _source(conn, point, view["id"])
        if _active_copy(conn, job["id"]):
            raise ValueError("Копия этой этикетки уже в очереди или требует проверки. Откройте «Очередь и ошибки».")
    if any(job[k] != view[k] for k in ("operator","operator_id","scanner_id","printer_id","batch_name","gtin","sn","barcode")):
        raise ValueError("Задание изменилось. Обновите историю.")
    key = str(job["scanner_id"] or "").strip().upper()
    if key in ("", "РУЧНОЙ ВВОД"):
        raise ValueError("У оригинала не указан исходный сканер. Автоматический выбор поста запрещён.")
    if not print_jobs.scanner_matches(job):
        raise ValueError("На исходном порту другой сканер или устройство недоступно.")
    key, route, error = engine.print_readiness(key)
    if error:
        raise ValueError(error)
    try:
        config = json.loads(job["print_config"] or "null")
    except (TypeError, ValueError):
        config = None
    if not isinstance(config, dict) or config.get("group_label") or not job["printer_id"]:
        raise ValueError("У оригинала нет сохранённых параметров печати товарной этикетки.")
    if job["printer_id"] != print_jobs.printer_target(config) or job["printer_id"] != print_jobs.printer_target(route):
        raise ValueError("Исходный принтер не привязан к этому сканеру. На другой принтер копия не уйдёт.")
    if not route.get("_operator_id") or not route.get("_operator_name"):
        raise ValueError("Назначьте оператора исходному сканеру.")
    legacy = "_label_snapshot" not in config
    snapshot = legacy_history_snapshot(job, config) if legacy else config["_label_snapshot"]
    if not is_valid_label_snapshot(snapshot, job["cz_code"], job["gtin"], job["sn"], config.get("template_code")):
        raise ValueError("Не удалось проверить сохранённый макет и данные кода. Копия недоступна.")
    return dict(request_id=request_id or uuid4().hex, job=job, point=point, key=key, target=job["printer_id"],
                operator_id=route["_operator_id"], operator=route["_operator_name"], snapshot=snapshot, legacy=legacy)


def enqueue_confirmed(engine, view, approved):
    """Re-read after the modal confirmation. Insert one independent copy, without modifying the original."""
    current = prepare(engine, approved["point"], view, request_id=approved["request_id"])
    if current != approved:
        raise ValueError("С момента подтверждения изменились оператор, задание или макет. Выберите этикетку заново.")
    job = current["job"]
    config = json.loads(job["print_config"])
    config.update(_original_job_id=job["id"], _label_snapshot=current["snapshot"], copies=1)
    config.pop("_known_unsent", None)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if (_source(conn, approved["point"], job["id"]) != job or _active_copy(conn, job["id"])
                or getattr(engine.store, "current_point", None) != approved["point"]):
            raise ValueError("Точка или задание изменились. Проверьте историю и очередь.")
        if not conn.execute("SELECT 1 FROM operators WHERE active=1 AND id=? AND full_name=?",
                            (current["operator_id"], current["operator"])).fetchone():
            raise ValueError("Оператор больше не активен. Проверьте назначение поста.")
        # A second callback for the same consent must not create another job,
        # even if the first copy has already completed.
        new_id = approved["request_id"]
        if conn.execute("SELECT 1 FROM scan_events WHERE id=?", (new_id,)).fetchone():
            raise ValueError("Эта копия уже зарегистрирована. Проверьте очередь.")
        conn.execute(
            "INSERT INTO scan_events (id,node_id,computer_id,scanner_id,scanner_uid,printer_id,point_id,"
            "operator,operator_id,cz_code,gtin,sn,barcode,batch_name,package_id,assignment_id,print_config,status,is_copy) "
            "SELECT ?,node_id,computer_id,scanner_id,scanner_uid,printer_id,point_id,?,?,cz_code,gtin,sn,barcode,"
            "batch_name,package_id,assignment_id,?,'queued',1 FROM scan_events WHERE id=?",
            (new_id, current["operator"], current["operator_id"], json.dumps(config, ensure_ascii=False), job["id"]),
        )
        print_jobs.record_code_event(conn, new_id, "queued", "queued", "Копия задания " + job["id"])
    engine.pump_print_queue()
    return new_id

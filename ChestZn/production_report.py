"""Event-based production history. No live operator lookup, no guesses about printed paper."""
import csv
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile

import db

LIMIT = 25000
METRICS = ("scans", "accepted", "confirmed", "errors", "uncertain", "retries", "copies", "copy_confirmed")
METRIC_LABELS = ("Сканы", "Принято оригиналов", "Подтверждено вручную (ориг.)", "Ошибки", "События неопределённости", "Попытки повтора", "Принято копий", "Подтверждено копий вручную")
GROUP = ("point", "node_id", "pc_name", "scanner", "printer", "operator", "operator_id")
GROUP_LABELS = ("Точка", "ID ПК", "ПК", "Сканер", "Принтер", "Оператор на момент события", "ID оператора на ПК")
DETAIL = ("ts", *GROUP, "batch", "gtin", "sn", "barcode", "event", "status", "is_copy", "detail")
DETAIL_LABELS = ("Время события", *GROUP_LABELS, "Заказ", "GTIN", "Серийный номер", "Штрихкод", "Событие", "Состояние", "Копия", "Подробности")
EVENTS = {"queued":"В очереди", "printing":"Начата отправка", "printed":"Принято на печать", "confirmed":"Подтверждено вручную", "failed":"Ошибка печати", "rejected":"Скан отклонён", "uncertain":"Требуется проверка", "retry":"Назначен повтор", "legacy":"Старая запись (не входит в итоги)"}
STATE = {"queued":"В очереди", "printing":"Отправляется", "printed":"Зарегистрировано", "failed":"Ошибка", "uncertain":"Не подтверждено", "rejected":"Скан отклонён"}
LOCAL = "Этот ПК: локальная история товарных этикеток. Имя ПК текущее, ID узла берётся из задания; если старого ID нет, поле пусто. Недоступные старые поля не восстанавливаются."
SERVER = ("SQL Server: только доставленные события назначенных партий. Автономные сканы и старые записи "
          "без истории сюда не входят. Если данные с точки не поступили, её итоги неизвестны.")
MEANING = "Период [начало, конец) по местным часам исходного поста; часовые пояса не пересчитываются. По времени события: сканы = постановки оригинала со сканером + отклонённые сканы. Ошибки = отказы скана + неудачные попытки печати. Копии и повторы отдельно. Приём задания принтером не доказывает выход бумаги. Неопределённость — число событий, не остаток очереди."


def period(start, end):
    if not isinstance(start, datetime) or not isinstance(end, datetime) or not start < end:
        raise ValueError("Конец периода должен быть позже начала.")
    return start.replace(microsecond=0), end.replace(microsecond=0)


def local_events(start, end, pc_name):
    start, end = (d.isoformat(sep=" ", timespec="seconds") for d in period(start, end))
    with db.get_conn() as conn:
        node = db.get_node_id(conn)
        # Historic rows retain per-event names even when a route/employee is changed later.
        hist = """SELECT h.seq,h.ts,j.node_id AS node_id,h.point,h.scanner,h.printer,h.operator,j.operator_id,
                         j.batch_name AS batch, COALESCE(j.gtin,p.gtin) AS gtin,COALESCE(j.sn,p.sn) AS sn,
                         COALESCE(h.barcode,j.barcode,CASE WHEN h.event='rejected' THEN h.code END) AS barcode,h.event,h.status,h.is_copy,h.detail
                  FROM code_history h LEFT JOIN scan_events j ON j.id=h.job_id
                  LEFT JOIN pool_codes p ON p.code=h.code
                  WHERE h.ts>=? AND h.ts<?"""
        # Some legacy jobs and rejections without an assigned server order have no history row.
        legacy = """SELECT -j.rowid AS seq,COALESCE(j.printed_at,j.scanned_at) AS ts,j.node_id AS node_id,j.point_id AS point,
                           j.scanner_id AS scanner,j.printer_id AS printer,j.operator,j.operator_id,
                           j.batch_name AS batch,j.gtin,j.sn,j.barcode,
                           CASE WHEN j.status='rejected' THEN 'rejected' ELSE 'legacy' END AS event,
                           j.status,j.is_copy,j.error AS detail
                    FROM scan_events j WHERE j.id NOT LIKE 'pallet:%' AND (j.print_config IS NOT NULL OR j.status='rejected')
                      AND COALESCE(j.printed_at,j.scanned_at)>=? AND COALESCE(j.printed_at,j.scanned_at)<?
                      AND NOT EXISTS(SELECT 1 FROM code_history h WHERE h.job_id=j.id)"""
        rows = [dict(row, pc_name=(pc_name if row["node_id"] == node else "")) for row in conn.execute(
            hist + " UNION ALL " + legacy + " ORDER BY ts DESC,seq DESC LIMIT ?", (start,end,start,end,LIMIT+1))]
    return checked(rows)


def checked(rows):
    if len(rows) > LIMIT:
        raise ValueError(f"Более {LIMIT} событий: сократите период. Неполный отчёт не сформирован.")
    return rows


def grouped(rows):
    totals = defaultdict(lambda: dict.fromkeys(METRICS, 0))
    for item in rows:
        if item["event"] == "legacy":
            continue
        key = tuple(item.get(k) for k in GROUP)
        agg = totals[key]
        event, copy = item["event"], bool(item["is_copy"])
        if event == "rejected" or (event == "queued" and not copy and item.get("scanner")):
            agg["scans"] += 1
        if event == "printed":
            agg["copies" if copy else "accepted"] += 1
        elif event == "confirmed":
            agg["copy_confirmed" if copy else "confirmed"] += 1
        elif event in ("failed", "rejected"):
            agg["errors"] += 1
        elif event == "uncertain":
            agg["uncertain"] += 1
        elif event == "retry":
            agg["retries"] += 1
    return [dict(zip(GROUP,k), **totals[k]) for k in sorted(totals, key=lambda parts: tuple(str(x or "") for x in parts))]


def pretty(key, val):
    if val is None or val == "":
        return "Не указан" if key in ("point","operator","scanner","printer") else ""
    if key == "event": return EVENTS.get(val,val)
    if key == "status": return STATE.get(val,val)
    if key == "is_copy": return "Да" if val else "Нет"
    if isinstance(val, datetime): return val.isoformat(sep=" ", timespec="seconds")
    return val


def export_csv(path, rows, start, end, source, filters=()):
    """Write exactly the displayed filtered snapshot; never regenerate a newer set mid-export."""
    from scan_reporting import _excel_text
    def field(value):
        return _excel_text(value) if isinstance(value,str) else value
    target = Path(path); temp = None
    try:
        with NamedTemporaryFile("w", dir=target.parent, suffix=".tmp", prefix=".dotmark-print-",
                                encoding="utf-8-sig", newline="", delete=False) as out:
            temp = Path(out.name)
            csvout=csv.writer(out, delimiter=";")
            csvout.writerow(("Отчёт по печати", source)); csvout.writerow(("Начало включительно",str(start),"Конец не включается",str(end)))
            csvout.writerow(("Фильтры", *(field(str(f)) for f in filters))); csvout.writerow((MEANING,))
            csvout.writerow((*GROUP_LABELS,*METRIC_LABELS))
            for row in grouped(rows):
                csvout.writerow([field(pretty(k,row.get(k))) for k in (*GROUP,*METRICS)])
            csvout.writerow(()); csvout.writerow(DETAIL_LABELS)
            for row in rows:
                csvout.writerow([field(pretty(k,row.get(k))) for k in DETAIL])
        temp.replace(target)
    finally:
        if temp is not None: temp.unlink(missing_ok=True)

"""Просмотр содержимого БД ChestZn."""
import sys
from itertools import islice
import db


def open_db():
    return db.connect_database(db.DB_FILE, read_only=True)


def show(title: str, rows, limit=None):
    print(f"\n=== {title} ===")
    rows = list(islice(rows, limit) if limit is not None else rows)
    if not rows:
        print("(пусто)")
        return
    for r in rows:
        print(dict(r))


def main():
    table = sys.argv[1] if len(sys.argv) > 1 else "all"
    try:
        conn = open_db()
    except (OSError, RuntimeError) as exc:
        print(f"Не удалось открыть существующую локальную базу: {exc}", file=sys.stderr)
        return 1
    try:
        _show_tables(conn, table)
    finally:
        conn.close()
    return 0


def _show_tables(conn, table):
    if table in ("all", "tables"):
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        print("Таблицы:", [r[0] for r in rows])

    if table in ("all", "counters"):
        show("COUNTERS", conn.execute("SELECT * FROM counters"))

    if table in ("all", "pool"):
        show("POOL (по GTIN)", conn.execute(
            "SELECT gtin, COUNT(*) AS total, "
            "SUM(used) AS used, SUM(printed) AS printed "
            "FROM pool_codes GROUP BY gtin"
        ))

    if table in ("all", "queue"):
        show("QUEUE", conn.execute("SELECT * FROM queue"))

    if table in ("all", "audit"):
        show("AUDIT (последние 20)", conn.execute(
            "SELECT * FROM audit ORDER BY id DESC LIMIT 20"
        ))

    if table in ("all", "gtin"):
        show("GTIN_MAP", conn.execute("SELECT * FROM gtin_map"))


if __name__ == "__main__":
    raise SystemExit(main())
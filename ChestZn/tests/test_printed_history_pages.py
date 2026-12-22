"""Bounded keyset pages, equal timestamps/names, and historical (not today's) operator IDs."""
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


def exercise():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import printed_history as history
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE scan_events(id TEXT PRIMARY KEY, operator_id INTEGER, operator TEXT, point_id TEXT,
        node_id TEXT, is_copy INT, status TEXT, cz_code TEXT, scanned_at TEXT, printed_at TEXT, scanner_id TEXT,
        printer_id TEXT, batch_name TEXT, barcode TEXT, gtin TEXT, sn TEXT);
        CREATE TABLE code_history(job_id TEXT, event TEXT);
    """)

    @contextmanager
    def get_conn():
        yield conn

    def add(key, employee_id, name, point="this-point", node="this-pc", copy=0, status="printed"):
        conn.execute("INSERT INTO scan_events(id,operator_id,operator,point_id,node_id,is_copy,status,cz_code,"
                     "scanned_at) VALUES(?,?,?,?,?,?,?,?,'2026-12-21 08:00:00')",
                     (key, employee_id, name, point, node, copy, status, "synthetic"))

    for i in range(history.PAGE_SIZE * 2 + 1):
        add(f"a:{i:04d}", 12, "Одно имя")
    add("b", 15, "Одно имя")
    add("c", None, "Одно имя")
    add("d", None, None)
    for key, kw in (("point", {"point": "other"}), ("node", {"node": "other"}),
                    ("copy", {"copy": 1}), ("pallet:1", {}), ("pending", {"status": "uncertain"})):
        add(key, 12, "Одно имя", **kw)
    with patch.object(history.db, "get_conn", get_conn), patch.object(history.db, "get_node_id", lambda conn: "this-pc"):
        assert set(history.operators("this-point")) == {(12, "Одно имя"), (15, "Одно имя"), (None, "Одно имя"), (None, "")}
        seen = set()
        cur = None
        for expected in (history.PAGE_SIZE, history.PAGE_SIZE, 1):
            rows, cur = history.page("this-point", (12, "Одно имя"), cur)
            ids = {r["id"] for r in rows}
            assert len(rows) == len(ids) == expected and not (ids & seen)
            seen.update(ids)
            if len(seen) == history.PAGE_SIZE:
                # A newly completed label above the cursor cannot shift or duplicate old pages.
                add("z-new", 12, "Одно имя")
        assert cur is None
        assert seen == {f"a:{i:04d}" for i in range(history.PAGE_SIZE * 2 + 1)}
        for employee, wanted in (((15, "Одно имя"), "b"), ((None, "Одно имя"), "c"), ((None, ""), "d")):
            assert [r["id"] for r in history.page("this-point", employee)[0]] == [wanted]
        assert history.page("") == ([], None)
    conn.close()


class PrintedHistoryPages(unittest.TestCase):
    def test_keyset_pages_and_distinct_operator_ids(self):
        with tempfile.TemporaryDirectory() as profile:
            result = subprocess.run([sys.executable, "-B", __file__, "--exercise"], capture_output=True,
                                    env=dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile),
                                    timeout=30, encoding="utf-8", errors="replace")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    exercise() if "--exercise" in sys.argv else unittest.main()

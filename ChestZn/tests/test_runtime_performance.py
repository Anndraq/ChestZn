"""Performance regressions that preserve audit and report semantics."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class RuntimePerformanceTests(unittest.TestCase):
    def test_lazy_admin_and_indexed_report(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-perf-test-") as profile:
            child = subprocess.run(
                [sys.executable, "-B", __file__, profile], cwd=ROOT,
                env=dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile,
                         QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=60,
            )
            self.assertEqual(child.returncode, 0, child.stdout + child.stderr)


def exercise(profile):
    from datetime import datetime
    from unittest.mock import patch

    sys.path.insert(0, str(ROOT))
    assert Path(os.environ["APPDATA"]).resolve() == profile
    assert Path(os.environ["LOCALAPPDATA"]).resolve() == profile
    import main
    assert "admin_window" not in sys.modules, "Operator startup should not import admin UI"
    import db
    assert db.APP_DIR.resolve().is_relative_to(profile)
    from store import Store

    # Existing fully signed audit must not be recomputed. Old unsigned rows,
    # including NULL and the empty string, must still trigger migration.
    store = Store()
    with db.get_conn() as conn:
        conn.executemany("INSERT INTO audit(time,action,point,operator,result,hmac) VALUES(?,?,?,?,?,?)",
                         [("08:01", "A", "A", "O1", "OK", None),
                          ("08:02", "B", "B", "O2", "Error", ""),
                          ("08:03", "B", None, "", "", "legacy")])
    store.migrate_audit_hmac()
    assert store.verify_audit_chain()["ok"]
    with patch.object(store, "_compute_audit_hmac", side_effect=AssertionError("Signed audit recomputed")):
        store.migrate_audit_hmac()
    assert store.get_audit_filter_values() == dict(points=["A", "B"], operators=["O1", "O2"], results=["Error", "OK"])
    rows,total = store.query_audit({"point":"B"},10)
    assert total == 1 and rows[0]["operator"] == "O2"

    with db.get_conn() as conn:
        plans = {
            "idx_audit_unsigned": "SELECT 1 FROM audit WHERE hmac IS NULL OR hmac='' LIMIT 1",
            "idx_audit_point": "SELECT DISTINCT point FROM audit WHERE point IS NOT NULL AND point!='' ORDER BY point",
            "idx_audit_operator": "SELECT DISTINCT operator FROM audit WHERE operator IS NOT NULL AND operator!='' ORDER BY operator",
            "idx_audit_result": "SELECT DISTINCT result FROM audit WHERE result IS NOT NULL AND result!='' ORDER BY result",
            "idx_scan_events_report_ts": "SELECT id FROM scan_events WHERE (print_config IS NOT NULL OR status='rejected') AND COALESCE(printed_at,scanned_at)>='2026-01-01' AND COALESCE(printed_at,scanned_at)<'2026-01-02'",
        }
        for index, sql in plans.items():
            plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN "+sql))
            assert index in plan, (index, plan)

        # Completion date wins over scan date; rejected scans and old print
        # jobs stay visible, pallet labels and out-of-period rows do not.
        conn.executemany(
            "INSERT INTO scan_events(id,status,print_config,scanned_at,printed_at) VALUES(?,?,?,?,?)",
            [("late","printed","{}","2025-12-31 23:59:59","2026-01-01 00:00:00"),
             ("rejected","rejected",None,"2026-01-01 01:00:00",None),
             ("outside","printed","{}","2026-01-01 00:00:00","2026-01-02 00:00:00"),
             ("pallet:1","printed","{}","2026-01-01 01:00:00",None),
             ("ignored","scanned",None,"2026-01-01 01:00:00",None),
             ("known","printed","{}","2026-01-01 01:00:00",None)],
        )
        conn.execute(
            "INSERT INTO code_history(job_id,code,event,status,ts) VALUES('known','known-code','printed','printed','2026-01-01 01:00:00')"
        )
    from production_report import local_events
    reported = local_events(datetime(2026,1,1),datetime(2026,1,2),"TEST")
    assert [row["event"] for row in reported] == ["printed","rejected","legacy"], reported

    # Old profiles predate the export marker. Opening one must add the
    # column before indexing it, without dropping or duplicating jobs.
    with db.get_conn() as conn:
        conn.execute("DROP INDEX idx_scan_events_export")
        conn.execute("ALTER TABLE scan_events DROP COLUMN exported_at")
    db.close_all_connections()
    for _ in range(2):
        db.init_db(force=True)
        with db.get_conn() as conn:
            assert conn.execute("SELECT COUNT(*) FROM scan_events WHERE exported_at IS NULL").fetchone()[0] == 6
            assert conn.execute("PRAGMA index_info(idx_scan_events_export)").fetchone()[2] == "exported_at"
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert local_events(datetime(2026,1,1),datetime(2026,1,2),"TEST") == reported

    # Exercise the real application tab insertion function without opening
    # external devices, network services, or a production profile.
    from types import SimpleNamespace
    from PySide6.QtWidgets import QApplication, QTabWidget, QWidget
    import admin_window
    app = QApplication([])
    tabs = QTabWidget()
    operator, placeholder = QWidget(), QWidget()
    tabs.addTab(operator,"Operator")
    tabs.addTab(placeholder,"Admin")
    admin = QWidget()
    host = SimpleNamespace(store=store,admin=None,tabs=tabs,_admin_placeholder=placeholder)
    with patch.object(admin_window,"AdminWindow",return_value=admin) as builder:
        main.MainWindow._ensure_admin_tab(host)
        main.MainWindow._ensure_admin_tab(host)
        builder.assert_called_once_with(store)
    assert tabs.count()==2 and tabs.currentWidget() is admin
    tabs.close()
    app.processEvents()
    db.close_all_connections()


if __name__ == "__main__":
    if len(sys.argv)==2:
        exercise(Path(sys.argv[1]).resolve())
    else:
        unittest.main()

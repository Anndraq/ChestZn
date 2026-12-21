"""Synthetic sync regressions for a moved post and partial SQL delivery."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class ReportSweep(unittest.TestCase):
    def _run(self, scenario):
        with tempfile.TemporaryDirectory(prefix="dotmark-cloud-report-") as temp:
            completed = subprocess.run(
                [sys.executable, "-B", __file__, scenario, temp],
                cwd=ROOT, env=dict(os.environ, APPDATA=temp, LOCALAPPDATA=temp,
                                    PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM="offscreen"),
                capture_output=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_remote_scanner_stats_are_not_forwarded_after_changing_roles(self):
        self._run("after_role_change")

    def test_partial_sql_counts_and_scanner_only_report_status(self):
        self._run("partial_sql")

    def test_unconfirmed_managed_print_stays_pending_until_sql_catches_up(self):
        self._run("unconfirmed_managed")

    def test_late_receipt_does_not_acknowledge_another_report(self):
        self._run("late_receipt")


def after_role_change(db, sync, folder):
    remote = {
        "source_seq": 13, "ts": "2026-01-02 03:04:05", "date_str": "2026-01-02",
        "point_id": "P-AUDIT", "scanner_name": "Fixture remote scanner", "status": "ok",
    }
    assert sync._merge_remote_scanner_stats([remote], "P-AUDIT", strict=True, source_node="a" * 32) == 1
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO scanner_stats(ts,date_str,point_id,scanner_name,status) VALUES(?,?,?,?,?)",
            ("2026-01-02 03:04:06", "2026-01-02", "P-AUDIT", "Fixture local scanner", "ok"),
        )

    sent = []
    def request(*args, **kwargs):
        body = kwargs["payload"]
        sent.extend(body["scanner_stats"])
        return {"ok": True, "report_id": body["report_id"]}

    with patch.object(sync, "get_master_address", return_value=("fixture.test", 1)), patch.object(
            sync, "_http_json_request", side_effect=request):
        assert sync.send_report_via_http(None, "P-AUDIT")["ok"]
    names = [row["scanner_name"] for row in sent]
    assert names == ["Fixture local scanner"], names


def partial_sql(db, sync, folder):
    import mssql
    store, manager = Mock(), Mock()
    batch = sync._report_admission(folder, "a" * 32, "P-PRINT", {"printed": [
        {"code": "found", "printed": 1, "printed_at": "2026-01-02 03:04:05"},
        {"code": "missing", "printed": 1, "printed_at": "2026-01-02 03:04:06"},
    ]})
    scan_batch = sync._report_admission(folder, "b" * 32, "P-SCAN", {"scanner_stats": [
        {"point_id": "P-SCAN", "source_seq": 1, "ts": "2026-01-02 03:04:07", "date_str": "2026-01-02",
         "scanner_name": "Fixture scanner", "status": "ok"},
    ]})
    manager.export_supplier_statuses.side_effect = lambda rows, **_: (rows, 0, 0)
    manager.export_code_statuses.return_value = {"updated": 1, "not_found": 1}
    with patch.object(mssql, "MSSQLManager", return_value=manager), patch.object(
            mssql, "load_mssql_config", return_value={}):
        first = sync.import_results_at_master(store, folder)
        assert not first["ok"] and first["total"] == 1, first
        assert batch.exists() and not scan_batch.exists()
        assert "кодов не найдено в SQL Server" in first["info"], first
        store.set_setting.assert_not_called()
        manager.export_code_statuses.return_value = {"updated": 2, "not_found": 0}
        second = sync.import_results_at_master(store, folder)
        assert second["ok"] and second["total"] == 2 and not batch.exists(), second
        assert [call.args[0] for call in store.set_setting.call_args_list] == ["last_import_P-PRINT"]


def unconfirmed_managed(db, sync, folder):
    import mssql
    manager = mssql.MSSQLManager({})
    conn, store = Mock(), Mock()
    central = [None]
    cursor = conn.cursor.return_value

    def execute(query, *args):
        if "OBJECT_ID" in query:
            return Mock(fetchone=lambda: (1,))
        if "SELECT printed_at" in query:
            return Mock(fetchone=lambda: (central[0],))
        raise AssertionError(query)

    cursor.execute.side_effect = execute
    pending = sync._report_admission(folder, "c" * 32, "P-PRINT", {
        "printed": [{"code": "legacy-confirmed-locally", "printed": 1}],
    })
    with patch.object(manager, "connect", return_value=conn), patch.object(
            mssql, "MSSQLManager", return_value=manager), patch.object(mssql, "load_mssql_config", return_value={}):
        first = sync.import_results_at_master(store, folder)
        assert not first["ok"] and first["total"] == 0 and pending.exists(), first
        store.set_setting.assert_not_called()
        central[0] = "2026-01-02 03:04:05"  # separately confirmed by the code-history stream
        second = sync.import_results_at_master(store, folder)
        assert second["ok"] and second["total"] == 1 and not pending.exists(), second


def late_receipt(db, sync, folder):
    def printed(code):
        with db.get_conn() as conn:
            conn.execute("INSERT INTO pool_codes(gtin,code,sn,printed,used_point,printed_at) VALUES(?,?,?,?,?,?)",
                         ("04612345678901", code, "unit", 1, "P-AUDIT", "2026-01-02 03:04:05"))
    printed("first")
    wire = []
    def request(*args, **kwargs):
        data = kwargs["payload"]
        wire.append((sync._sync_json_bytes(data), data["report_id"]))
        report_id = wire[0][1] if len(wire) == 2 else data["report_id"]
        return {"ok": True, "report_id": report_id}
    with patch.object(sync, "get_master_address", return_value=("fixture.test", 1)), patch.object(
            sync, "_http_json_request", side_effect=request):
        first = sync.send_report_via_http(None, "P-AUDIT")
        assert first["ok"], first
        printed("second")
        rejected = sync.send_report_via_http(None, "P-AUDIT")
        assert not rejected["ok"], rejected
        db.close_all_connections()
        retry = sync.send_report_via_http(None, "P-AUDIT")
        assert retry["ok"] and retry["report_id"] != first["report_id"], retry
        assert wire[1] == wire[2]
        idle = sync.send_report_via_http(None, "P-AUDIT")
        assert idle["ok"] and idle["count"] == 0 and len(wire) == 3


if __name__ == "__main__":
    name, profile = sys.argv[1:]
    sys.path.insert(0, str(ROOT))
    import db
    import sync

    assert db.APP_DIR.parent == Path(profile)
    try:
        db.init_db()
        globals()[name](db, sync, Path(profile))
    finally:
        db.close_all_connections()

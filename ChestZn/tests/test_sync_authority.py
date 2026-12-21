"""Checks that sync preserves known points and statuses on an isolated profile."""
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class SyncAuthorityTests(unittest.TestCase):
    def _run(self, name):
        with tempfile.TemporaryDirectory(prefix="dotmark-sync-authority-") as folder:
            result = subprocess.run(
                [sys.executable, "-B", __file__, name, folder], cwd=ROOT,
                env=dict(os.environ, APPDATA=folder, LOCALAPPDATA=folder,
                         PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM="offscreen"),
                capture_output=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_export_only_codes_with_a_known_saved_point(self):
        self._run("export")

    def test_claim_with_explicit_and_saved_point_or_refuse(self):
        self._run("claim")

    def test_refuse_missing_report_point_and_dont_invent_scanner(self):
        self._run("report")

    def test_only_confirmed_prints_reach_sql_and_report_failure(self):
        self._run("sql")

    def test_missing_gtin_is_neither_saved_nor_published(self):
        self._run("missing_gtin")

    def test_empty_http_body_is_not_an_acknowledgement(self):
        self._run("http")


def export(sync, db, profile):
    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO pool_codes(gtin, code, sn, import_batch, assigned_point, point) VALUES (?,?,?,?,?,?)",
            [("04612345678901", name, name, "B", point, legacy)
             for name, point, legacy in [("unassigned", None, None), ("manual", "P-77", None),
                                         ("old", " ", "P-66"), ("explicit-default-id", "T-01", None)]],
        )
        conn.execute("INSERT INTO pool_codes(gtin, code, sn, assigned_point) VALUES(?,?,?,?)",
                     ("04612345678901", "no-batch", "", "P-77"))
        conn.execute("INSERT INTO pool_codes(gtin, code, sn, import_batch, assigned_point) VALUES(?,?,?,?,?)",
                     ("00000000000000", "false-gtin", "", "B", "P-77"))
    store = Mock()
    store.list_import_batches.return_value = [{"name": "B"}]
    assert sync.ensure_packages_from_local_pool(store, profile) == 3
    payload = [json.loads(path.read_text(encoding="utf-8"))
               for path in sync.packages_dir(profile).glob("*.json")]
    by_point = {pkg["point_id"]: [r["code"] for r in pkg["codes"]] for pkg in payload}
    assert by_point == {"P-77": ["manual"], "P-66": ["old"], "T-01": ["explicit-default-id"]}, by_point


def missing_gtin(sync, db, profile):
    bad = [
        {"code": "raw-without-gtin"},
        {"code": "external-barcode-only", "shk": "4612345678901"},
        {"code": "zero-sentinel", "gtin": "00000000000000"},
    ]
    failure = sync.create_named_json_packages_from_records(bad, profile)
    assert not failure["ok"] and failure["skipped_missing_gtin"] == 3, failure
    assert not list(sync.packages_dir(profile).glob("*.json"))
    failure = sync.save_codes_and_shk_links_to_db(None, "R-9", bad)
    assert not failure["ok"] and failure["skipped_missing_gtin"] == 3, failure
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM pool_codes").fetchone()[0] == 0
    good = {"code": "010461234567890121known", "order_id": "real-batch"}
    mixed = sync.create_named_json_packages_from_records(bad + [good], profile)
    assert mixed["ok"] and mixed["total_codes"] == 1 and mixed["skipped_missing_gtin"] == 3, mixed
    assert mixed["packages"][0]["gtin"] == "04612345678901"
    persist = sync.save_codes_and_shk_links_to_db(None, "R-9", bad + [good])
    assert persist["ok"] and persist["added"] == 1 and persist["skipped_missing_gtin"] == 3, persist
    with db.get_conn() as conn:
        assert tuple(conn.execute("SELECT gtin, sn, import_batch FROM pool_codes").fetchone()) == (
            "04612345678901", "known", "real-batch"
        )


def claim(sync, db, profile):
    from store import Store

    store = Store()
    store.points = [{"id": "P-77", "name": "Warehouse"}]
    path = profile / "fixture.json"
    data = {"codes": [{"code": "010461234567890121TEST", "gtin": "04612345678901", "sn": "TEST"}]}
    path.write_text(json.dumps(data), encoding="utf-8")
    reject = sync.claim_and_import_json_package(store, path)
    assert not reject["ok"] and "Синхронизация" in reject["info"], reject
    assert json.loads(path.read_text(encoding="utf-8")) == data
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM pool_codes").fetchone()[0] == 0
    with patch.object(sync, "_http_json_request") as http:
        assert not sync.claim_package_via_http(store, path.name, "")["ok"]
        assert not sync.send_report_via_http(store, "")["ok"]
        http.assert_not_called()
    with patch.object(sync, "save_codes_and_shk_links_to_db", return_value={"ok": False}):
        assert not sync.claim_and_import_json_package(store, path, point_id="P-explicit")["ok"]
    assert json.loads(path.read_text(encoding="utf-8")) == data
    store.set_setting("current_point", "P-77")
    result = sync.claim_and_import_json_package(store, path)
    assert result["ok"] and result["added"] == 1, result
    with db.get_conn() as conn:
        assert conn.execute("SELECT assigned_point FROM pool_codes").fetchone()[0] == "P-77"
    assert sync.claim_and_import_json_package(store, path, point_id="P-explicit")["ok"]
    with db.get_conn() as conn:
        assert conn.execute("SELECT assigned_point FROM pool_codes").fetchone()[0] == "P-explicit"


def report(sync, db, profile):
    for empty in (None, "", " "):
        try:
            sync._http_report_target(profile, empty)
        except sync._SyncRequestError as error:
            assert error.status == 400 and "точка" in str(error)
        else:
            raise AssertionError("missing destination accepted")
    point, path = sync._http_report_target(profile, " R-9 ")
    assert (point, path.name) == ("R-9", "from_R-9.json")
    ts = "2026-01-01 00:00:00"
    rows = [
        dict(ts=ts, scanner_name="COM5", status="error", sn="known-device"),
        dict(ts=ts, point_id="R-4", scanner_name="HID-device", status="ok", sn="own-point"),
        dict(ts=ts, scanner_name="COM2", sn="no-status"),
        dict(ts=ts, status="ok", sn="no-scanner"),
    ]
    assert sync._merge_remote_scanner_stats(rows, point) == 2
    assert sync._merge_remote_scanner_stats(rows, point) == 0
    assert sync._merge_remote_scanner_stats([dict(ts=ts, scanner_name="COM3", status="ok")]) == 0
    with db.get_conn() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT sn, point_id, scanner_name, status FROM scanner_stats ORDER BY id"
        )] == [("known-device", "R-9", "COM5", "error"), ("own-point", "R-4", "HID-device", "ok")]


def sql(sync, db, profile):
    import mssql
    store = Mock()
    manager = Mock()
    manager.export_supplier_statuses.side_effect = lambda rows: (rows, 0, 0)
    manager.export_code_statuses.return_value = {"updated": 3, "not_found": 0}
    path = sync.inbox_path(profile, "R-report")
    sync._write_json(path, {"printed": [
        {"code": "current", "printed": 1},
        {"code": "legacy-flag", "is_printed": True},
        {"code": "legacy-status", "status": "printed"},
        {"code": "reserved", "used": 1, "printed": 0},
        {"code": "unknown"},
    ]})
    sync._write_json(sync.inbox_path(profile, ""), {"printed": [{"code": "no-point", "printed": True}]})
    with patch.object(mssql, "MSSQLManager", return_value=manager), patch.object(mssql, "load_mssql_config", return_value={}):
        partial = sync.import_results_at_master(store, profile)
        assert partial["total"] == 3 and not partial["ok"], partial
        assert "точка не указана" in partial["info"], partial
        assert [row["code"] for row in manager.export_supplier_statuses.call_args.args[0]] == [
            "current", "legacy-flag", "legacy-status"
        ]
        assert store.set_setting.call_args.args[0] == "last_import_R-report"
        store.reset_mock()
        sync._write_json(path, {"printed": [{"code": "recovery-test", "printed": 1}]})
        manager.export_supplier_statuses.side_effect = OSError("fixture SQL unavailable")
        failed = sync.import_results_at_master(store, profile)
        assert not failed["ok"] and failed["total"] == 0, failed
        assert "не удалось завершить отправку в SQL Server" in failed["info"], failed
        store.set_setting.assert_not_called()


def http(sync, db, profile):
    for body, ok in [(b"", False), (b"[]", False), (b'{"ok": true}', True)]:
        with patch.object(sync, "_sync_tls_settings", return_value={}), patch.object(
                sync, "_sync_tls_context"), patch.object(sync, "_open_sync_https", return_value=MagicMock()) as connection:
            connection.return_value.__enter__.return_value.read.return_value = body
            result = sync._http_json_request("fixture", 1, "/api/report")
            assert result["ok"] is ok, result
    with patch.object(sync, "pull_packages_from_mssql_via_master",
                      return_value={"ok": False, "info": "SQL unavailable"}):
        store = Mock()
        assert not sync.export_for_point(store, "P-real", profile)["ok"]
        assert not sync.export_for_all_points(store, profile)["ok"]
        store.set_setting.assert_not_called()


if __name__ == "__main__":
    name, folder = sys.argv[1:]
    sys.path.insert(0, str(ROOT))
    logging.disable(logging.CRITICAL)
    import db
    import sync

    assert db.APP_DIR.parent == Path(folder)
    try:
        db.init_db()
        globals()[name](sync, db, Path(folder))
    finally:
        db.close_all_connections()
        logging.shutdown()

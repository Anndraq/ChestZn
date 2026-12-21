
"""Normal authenticated transport, transactions and recording regressions."""
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
OPENSSL = shutil.which("openssl") or (r"C:\Program Files\Git\usr\bin\openssl.exe" if os.name == "nt" else "")


class SecureSyncTests(unittest.TestCase):
    def _run(self, name):
        with tempfile.TemporaryDirectory(prefix="dotmark-secure-sync-") as folder:
            result = subprocess.run(
                [sys.executable, "-B", __file__, name, folder], cwd=ROOT,
                env=dict(os.environ, APPDATA=folder, LOCALAPPDATA=folder, PYTHONIOENCODING="utf-8",
                         QT_QPA_PLATFORM="offscreen"),
                capture_output=True, encoding="utf-8", timeout=30,
            )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_refused_code_rolls_back_assignment_as_a_unit(self):
        self._run("assignment")

    def test_worker_retains_unacknowledged_history(self):
        self._run("history")

    def test_report_queue_retains_both_workers_during_sql_failure(self):
        self._run("reports")

    def test_exact_bound_and_late_earlier_ids(self):
        self._run("bounded")

    def test_moved_post_does_not_receive_old_sql_order(self):
        self._run("moved_post")

    def test_actual_print_time_and_secure_sql_config(self):
        self._run("sql_config")

    def test_restore_keeps_future_outbox_sequence_monotonic(self):
        self._run("after_restore")

    @unittest.skipUnless(OPENSSL and Path(OPENSSL).is_file(), "OpenSSL CLI for ephemeral ordinary test certificates")
    def test_enrolled_worker_connects_over_verified_tls(self):
        self._run("tls")


def assignment(db, sync, folder):
    from store import Store
    store = Store()
    store.current_point = "P-AUDIT"
    template = {"code": "fixture-template", "name": "Fixture",
                "config": {"combined": {"w": 58, "h": 40, "dpi": 203, "fields": [{"name": "dataMatrix"}]}}}
    package = {"batch_id": 71, "package_title": "Fixture", "revision": "initial",
               "codes": [{"code": "fixture1", "gtin": "04612345678901"}]}
    response = {"ok": True, "template_catalog_current": True, "order": package, "template": template}
    with patch.object(sync, "get_master_address", return_value=("fixture", 1)), patch.object(
            sync, "_http_json_request", return_value=response):
        assert sync.receive_assigned_order(store)
        previous = store.get_setting("active_package_id")
        assert previous and store.get_setting("assigned_order_revision") == "initial"
        package.update(batch_id=72, revision="bad", codes=[
            {"code": "new-valid", "gtin": "04612345678901"}, {"code": "invalid", "gtin": ""}])
        template["name"] = "Must not be written"
        assert sync.receive_assigned_order(store)
        assert store.get_setting("assigned_order_revision") == "initial"
        assert store.get_setting("active_package_id") == previous
        assert not store.get_setting("assigned_template_source")
        assert "GTIN" in store.get_setting("assigned_template_error")
        assert store.get_template("fixture-template")["name"] == "Fixture"
        with db.get_conn() as conn:
            assert [r[0] for r in conn.execute("SELECT code FROM pool_codes")] == ["fixture1"]
        package.update(revision="fixed", codes=[{"code": "new-valid", "gtin": "04612345678901"}])
        assert sync.receive_assigned_order(store)
        assert store.get_setting("assigned_order_revision") == "fixed"


def history(db, sync, folder):
    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO code_history(code,job_id,event,status) VALUES (?,'fixture','printed','printed')",
            [("label-1",), ("label-2",)],
        )
    requests = []
    def report(*args, **kwargs):
        requests.append([row["seq"] for row in kwargs["payload"]["events"]])
        return {"ok": True, "acked_seqs": [1]} if len(requests) == 1 else {"ok": True, "acked_seqs": []}
    with patch.object(sync, "_http_json_request", side_effect=report):
        sync.send_pending_code_history(None, "fixture", 1)
    with db.get_conn() as conn:
        assert [tuple(row) for row in conn.execute("SELECT seq,sent FROM code_history ORDER BY seq")] == [(1, 1), (2, 0)]


def reports(db, sync, folder):
    import mssql
    store, manager = Mock(), Mock()
    ts = "2026-01-02 03:04:05"
    reports = [(node, {"report_id": code[0] * 32, "printed": [{"code": code, "printed": 1, "printed_at": ts}]})
               for node, code in [("a"*32, "a-print-A"), ("b"*32, "b-print-B")]]
    for node, payload in reports:
        sync._report_admission(folder, node, "P-1", payload)
        sync._report_admission(folder, node, "P-1", payload)
    queue = folder / "master" / "inbox" / "pending"
    manager.export_supplier_statuses.side_effect = RuntimeError("synthetic SQL outage")
    with patch.object(mssql, "MSSQLManager", return_value=manager), patch.object(
            mssql, "load_mssql_config", return_value={}):
        before = sync.import_results_at_master(store, folder)
        assert not before["ok"] and len(list(queue.glob("*.json"))) == 2
        store.set_setting.assert_not_called()
        manager.export_supplier_statuses.side_effect = lambda rows, **kwargs: (rows, 0, 0)
        manager.export_code_statuses.return_value = {"updated": 1, "not_found": 0}
        after = sync.import_results_at_master(store, folder)
        assert after["ok"] and after["total"] == 2 and not list(queue.glob("*.json")), after
        recovered = [c.args[2][0] for c in manager.export_code_statuses.call_args_list]
        assert {row["code"] for row in recovered} == {"a-print-A", "b-print-B"}
        assert all(row["printed_at"] == ts for row in recovered)
        assert not list((queue.parent / "processed").glob("*.json"))
        from contextlib import closing
        with closing(sync._report_receipt_db(folder)) as receipts:
            assert receipts.execute("SELECT COUNT(*) FROM receipts").fetchone()[0] == 2
        for node, payload in reports:
            sync._report_admission(folder, node, "P-1", payload)
        assert not list(queue.glob("*.json"))


def sql_config(db, sync, folder):
    import mssql
    ts = "2026-01-02 03:04:05"
    with db.get_conn() as conn:
        conn.execute("INSERT INTO pool_codes(gtin,code,sn,printed,used_point,printed_at) VALUES(?,?,?,?,?,?)",
                     ("04612345678901", "fixture-label", "SN", 1, "P-AUDIT", ts))
    with patch.object(sync, "get_master_address", return_value=("fixture", 1)), patch.object(
            sync, "_http_json_request", side_effect=lambda *args, **kw: {
                "ok": True, "report_id": kw["payload"]["report_id"]
            }) as http:
        assert sync.send_report_via_http(None, "P-AUDIT")["ok"]
    assert http.call_args.kwargs["payload"]["printed"][0]["printed_at"] == ts
    manager = mssql.MSSQLManager({"server": "sql.example", "driver": "Fake ODBC", "database": "fixture"})
    assert "Encrypt=yes;TrustServerCertificate=no" in manager.build_connection_string()
    assert "COALESCE([PrintedAt], ?)" in manager.build_status_update_sql({"printed_at_col": "PrintedAt"}, "dbo.T")
    with patch.object(mssql.platform, "system", return_value="Other"):
        try:
            mssql.save_mssql_config(None, {"auth_type": "sql", "password_encrypted": "temporary-test-value"})
        except RuntimeError:
            pass
        else:
            raise AssertionError("password persisted without OS protection")
    assert not (db.APP_DIR / "mssql_config.json").exists()


def bounded(db, sync, folder):
    with db.get_conn() as conn:
        conn.executemany(
            "INSERT INTO pool_codes(gtin,code,sn,printed,used_point,printed_at) VALUES (?,?,?,?,?,?)",
            [("04612345678901", f"тест-{i}", "serial", int(i > 0), "P-AUDIT", "2026-01-02 03:04:05")
             for i in range(8)],
        )
    wire, accepted = [], []
    def exchange(*args, **kwargs):
        payload = kwargs["payload"]
        encoded = sync._sync_json_bytes(payload)
        assert len(encoded) <= sync._CLIENT_REPORT_BODY_LIMIT, len(encoded)
        wire.append(encoded)
        if len(wire) == 1:
            return {"ok": False, "error": "Temporary fixture failure"}
        accepted.extend(row["code"] for row in payload["printed"])
        return {"ok": True, "report_id": payload["report_id"]}
    with patch.object(sync, "get_master_address", return_value=("fixture", 1)), patch.object(
            sync, "_CLIENT_REPORT_BODY_LIMIT", 500), patch.object(sync, "_http_json_request", side_effect=exchange):
        assert not sync.send_report_via_http(None, "P-AUDIT")["ok"]
        assert sync.send_report_via_http(None, "P-AUDIT")["ok"]
        assert wire[0] == wire[1]
        with db.get_conn() as conn:
            conn.execute("UPDATE pool_codes SET printed=1 WHERE id=1")
        for _ in range(15):
            result = sync.send_report_via_http(None, "P-AUDIT")
            assert result["ok"], result
            if not result.get("report_id"):
                break
        else:
            raise AssertionError("Incremental report never finished")
    assert len(wire) > 3
    assert sorted(accepted) == [f"тест-{idx}" for idx in range(8)], accepted
    assert accepted.index("тест-0") > accepted.index("тест-1"), accepted


def moved_post(db, sync, folder):
    from types import SimpleNamespace
    import mssql
    manager = mssql.MSSQLManager({})
    sql = Mock()
    cursor = sql.cursor.return_value
    cursor.execute.return_value.fetchone.return_value = [1]
    cursor.execute.return_value.fetchall.return_value = [SimpleNamespace(point_id="previous-point", revision="rev1")]
    with patch.object(manager, "connect", return_value=sql):
        result = manager.supplier_order_for_post("a"*32, "rev1", point_id="current-point")
    assert result == {"point_changed": True}, result
    assert "current-point" in cursor.execute.call_args.args
    assert "o.point_id=?" in cursor.execute.call_args.args[0]


def after_restore(db, sync, folder):
    with db.get_conn() as conn:
        sync.refresh_restored_sync_identity(conn, previous_summary_revision=42, previous_code_history_seq=95)
        cursor = conn.execute("INSERT INTO code_history(code,job_id,event,status) VALUES('label','job','queued','queued')")
        assert cursor.lastrowid > 95
        assert conn.execute("SELECT value FROM meta WHERE key='scan_summary_revision'").fetchone()[0] == "43"
        assert not conn.execute("SELECT value FROM meta WHERE key='assigned_template_source'").fetchone()[0]


def tls(db, sync, folder):
    def openssl(*args):
        result = subprocess.run([OPENSSL, *args], cwd=folder, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr.decode(errors="replace")

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=Dotmark Test CA",
            "-keyout", "ca.key", "-out", "ca.pem")
    worker = db.get_node_id()
    for name, extension in (
        ("server", "subjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n"),
        ("worker", f"subjectAltName=URI:urn:dotmark:worker:{worker}\nextendedKeyUsage=clientAuth\n"),
    ):
        (folder / f"{name}.txt").write_text(extension, encoding="utf-8")
        openssl("req", "-newkey", "rsa:2048", "-nodes", "-subj", f"/CN={name}", "-keyout", f"{name}.key",
                "-out", f"{name}.csr")
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
                "-out", f"{name}.pem", "-days", "1", "-extfile", f"{name}.txt")

    def role_config(name):
        return {"ca_file": str(folder / "ca.pem"), "cert_file": str(folder / f"{name}.pem"),
                "key_file": str(folder / f"{name}.key"), "bind_host": "127.0.0.1", "workers": {worker: "P-AUDIT"}}

    mock_store = Mock()
    mock_store.points = [{"id": "P-AUDIT", "name": "Fixture"}]
    mock_store.get_setting.return_value = None
    p = db.APP_DIR / "sync_tls.json"
    p.write_text(json.dumps(role_config("server")), encoding="utf-8")
    with patch.object(sync, "get_sync_folder", return_value=folder / "exchange"):
        assert sync.start_master_http_server(mock_store, port=0)
        try:
            port = sync._HTTP_SERVER.server_address[1]
            p.write_text(json.dumps(role_config("worker")), encoding="utf-8")
            response = sync._http_json_request("127.0.0.1", port, "/api/points")
            assert response == {"ok": True, "points": mock_store.points}, response
            package_dir = sync.packages_dir(folder / "exchange")
            for file_name, point_id in [("visible", "P-AUDIT"), ("elsewhere", "P-OTHER")]:
                sync._write_json(package_dir / f"{file_name}.json", {
                    "point_id": point_id, "package_title": file_name,
                    "codes": [{"code": "fixture-label", "gtin": "04612345678901"}],
                }, enrich=False)
            packages = sync.fetch_packages_via_http(Mock(get_setting=Mock(side_effect={
                "master_host": "127.0.0.1", "master_port": str(port),
            }.get)))
            assert [p["filename"] for p in packages] == ["visible.json"], packages
            assert all("sample_dm" not in p and "path" not in p for p in packages)

            from store import Store
            worker_store = Store()
            worker_store.points = [{"id": "P-AUDIT", "name": "Fixture"}, {"id": "P-OTHER", "name": "Other"}]
            worker_store.set_setting("current_point", "P-AUDIT")
            passed = sync.test_master_connection("127.0.0.1", port, store=worker_store)
            assert passed["ok"] and "P-AUDIT" in passed["info"], passed
            worker_store.set_setting("current_point", "P-OTHER")
            changed = sync.test_master_connection("127.0.0.1", port, store=worker_store)
            assert not changed["ok"] and "сохранённой точки" in changed["info"], changed
        finally:
            sync.stop_master_http_server()


if __name__ == "__main__":
    name, folder = sys.argv[1:]
    sys.path.insert(0, str(ROOT))
    logging.disable(logging.CRITICAL)
    import db
    import sync

    assert db.APP_DIR.parent == Path(folder)
    try:
        db.init_db()
        globals()[name](db, sync, Path(folder))
    finally:
        db.close_all_connections()
        logging.shutdown()

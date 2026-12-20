"""Regression checks against temporary Dotmark profiles, without external services."""
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


class DataIntegrity(unittest.TestCase):
    def _run(self, name):
        with tempfile.TemporaryDirectory(prefix="dotmark-check-") as folder:
            proc = subprocess.run(
                [sys.executable, "-B", __file__, name, folder], cwd=ROOT,
                env=dict(os.environ, APPDATA=folder, LOCALAPPDATA=folder,
                         PYTHONIOENCODING="utf-8", QT_QPA_PLATFORM="offscreen"),
                capture_output=True, encoding="utf-8", timeout=40,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_manual_packages_and_template_sync(self):
        self._run("packages")

    def test_scans_and_uncertain_retry(self):
        self._run("scans")

    def test_restore_reserves_codes_and_requires_manual_queue_review(self):
        self._run("restore_maintenance")

    def test_restore_refuses_to_drop_pending_sync_delivery(self):
        self._run("restore_pending_delivery")

    def test_restore_preserves_sync_source_sequences(self):
        self._run("restore_sync_sequences")

    def test_restore_receipt_and_sealed_pallet_guard(self):
        self._run("restore_receipt_pallet")

    def test_password_recovery_and_protection_report_actual_outcome(self):
        self._run("defensive_profile")

    def test_fresh_database_no_demo_seeds_and_admin_provisioning(self):
        self._run("fresh_profile")

    def test_assigned_templates(self):
        self._run("assignment")

    def test_ignore_order_reply_after_sync_settings_change(self):
        self._run("stale_assignment")

    @unittest.skipUnless(importlib.util.find_spec("sqlcipher3"), "Requires SQLCipher")
    def test_migration_preserves_tables(self):
        self._run("migration")

    def test_local_snapshot_includes_wal_and_rejects_invalid_file(self):
        self._run("snapshots")


def migration(db, profile):
    import sqlite3
    db.APP_DIR.mkdir(exist_ok=True)
    db.get_or_create_key()
    with closing(sqlite3.connect(db.DB_FILE)) as plain:
        plain.executescript(db.SCHEMA)
        plain.execute("INSERT INTO template_bindings(template_code,gtin_prefix) VALUES('coat','04612345678901')")
        plain.execute("CREATE TABLE extra(value TEXT)")
        plain.execute("INSERT INTO extra VALUES('kept')")
        plain.execute("PRAGMA user_version=8")
        plain.commit()
    with patch.object(db, "connect_database", side_effect=RuntimeError("test verification failure")):
        try:
            db.init_db()
        except RuntimeError as exc:
            assert "test verification" in str(exc)
        else:
            raise AssertionError("Failed verification must abort migration")
    with closing(sqlite3.connect(db.DB_FILE)) as original:
        assert original.execute("SELECT value FROM extra").fetchone()[0] == "kept"
    db.init_db()
    assert db.is_encrypted()
    with db.get_conn() as live:
        assert live.execute("SELECT template_code FROM template_bindings").fetchone()[0] == "coat"
        assert live.execute("SELECT value FROM extra").fetchone()[0] == "kept"
        assert live.execute("PRAGMA user_version").fetchone()[0] == 8
    with closing(sqlite3.connect(db.DB_FILE.with_suffix(".db.plain_backup"))) as original:
        assert original.execute("SELECT value FROM extra").fetchone()[0] == "kept"


def snapshots(db, profile):
    import backup

    assert backup.BACKUP_DIR.is_relative_to(profile)
    with patch.object(backup, "create_backup", return_value={"ok": False}), patch.object(
        backup, "purge_old_db_records"
    ) as purge:
        assert not backup.auto_backup_if_needed()["ok"]
        purge.assert_not_called()
    db.init_db()
    with closing(db.connect_database(db.DB_FILE)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM meta").fetchone()
        with db.get_conn() as live:
            live.execute("INSERT INTO meta VALUES ('fixture','first')")
        result = backup.create_backup()
        assert result["ok"], result

    blocked_dir = profile / "backup-path-is-a-file"
    blocked_dir.write_text("not a directory", encoding="utf-8")
    with patch.object(backup, "BACKUP_DIR", blocked_dir):
        failed = backup.create_backup()
        assert not failed["ok"], failed
        assert blocked_dir.name in failed["info"], failed

    with db.get_conn() as live:
        live.execute("UPDATE meta SET value='later' WHERE key='fixture'")
    invalid = profile / "invalid.db"
    invalid.write_bytes(b"not a database" * 300)
    assert backup.acquire_profile_lock()
    assert not backup.stage_restore(invalid)["ok"]
    with db.get_conn() as live:
        assert live.execute("SELECT value FROM meta WHERE key='fixture'").fetchone()[0] == "later"
    assert backup.stage_restore(result["path"])["ok"]
    assert not backup.apply_staged_restore()["ok"]  # online database remains untouched
    db.close_all_connections()
    restored = backup.apply_staged_restore()
    assert restored["ok"], restored
    with db.get_conn() as live:
        assert live.execute("SELECT value FROM meta WHERE key='fixture'").fetchone()[0] == "first"
    safety = next(backup.BACKUP_DIR.glob("chestzn_before_restore_*.db"))
    with closing(db.connect_database(safety)) as saved:
        assert saved.execute("SELECT value FROM meta WHERE key='fixture'").fetchone()[0] == "later"
    db.close_all_connections()
    with db.get_conn() as live:
        assert live.execute("SELECT value FROM meta WHERE key='fixture'").fetchone()[0] == "first"
        live.execute("INSERT INTO pool_codes(gtin,code,sn,used,printed,created_at,printed_at) "
                     "VALUES('04612345678901','old-batch','1',1,1,'2000-01-01',datetime('now','localtime'))")
    assert backup.purge_old_db_records()["deleted_codes"] == 0


def packages(db, profile):
    import sync
    from store import Store

    db.init_db()
    store = Store()
    gtin = "04612345678901"
    assert store.create_template("coat", "Пальто")["ok"]
    catalog = dict(ok=True, templates=[store.get_template("coat")],
                   bindings=[dict(template_code="coat", gtin_prefix=gtin, priority=7)])
    with patch.object(sync, "get_master_address", return_value=("fixture", 1)), patch.object(
        sync, "_http_json_request", return_value=catalog
    ) as http:
        for _ in range(2):
            assert sync.sync_templates_via_http(store)["ok"]
        binding, = store.list_bindings()
        assert (binding["gtin_prefix"], binding["template_code"], binding["priority"]) == (gtin, "coat", 7)
        catalog["bindings"][0]["template_code"] = "missing"
        assert not sync.claim_package_via_http(store, "test.json", "T-01")["ok"]
        assert all(call.args[2] == "/api/templates" for call in http.call_args_list)
    with db.get_conn() as conn:
        conn.executemany("INSERT INTO pool_codes(gtin, code, sn, import_batch, assigned_point, package_id) "
                         "VALUES(?,?,?,?,?,?)", [(gtin, "KM1", "1", "A", "T-01", None),
                                                 (gtin, "KM2", "2", "B", "T-02", None),
                                                 (gtin, "KM3", "3", "A", "T-01", "assigned_1.json")])
        conn.executemany("INSERT INTO gtin_map VALUES(?,?)", [(gtin, gtin), ("EXTERNAL", gtin)])
    folder = profile / "sync"
    assert sync.ensure_packages_from_local_pool(store, folder) == 2
    files = sorted(sync.packages_dir(folder).glob("*.json"))
    assert len(files) == 2
    for path, title, point, code in zip(files, ("A", "B"), ("T-01", "T-02"), ("KM1", "KM2")):
        package = json.loads(path.read_text(encoding="utf-8"))
        assert (package["package_title"], package["point_id"]) == (title, point)
        assert [row["code"] for row in package["codes"]] == [code]
        assert package["gtin_map"] == [{"foreign_gtin": "EXTERNAL", "cz_gtin": gtin}]


def scans(db, profile):
    import print_jobs
    import printer as transport
    from workstation_engine import _PrintJobTask, resolve_and_claim_cz_code

    db.init_db()
    gtin = "04612345678901"
    with db.get_conn() as conn:
        conn.executemany("INSERT INTO pool_codes(gtin, code, sn, assigned_point, package_id) VALUES(?,?,?,?,?)",
                         [(gtin, "other", "1", "T-01", "B"), (gtin, "last", "2", "T-02", "A"),
                          (gtin, "free", "3", None, "A"), ("  " + gtin[1:] + " ", "mine", "4", "T-01", "A")])

    def scan(key, barcode=gtin[1:]):
        event = dict(id=key, batch_name="Demo", package_id="A", batch_gtin="",
                     scanner="COM1", operator="O1", config={"printer_name": "Test"})
        return resolve_and_claim_cz_code(barcode, point="T-01", scan_event=event)

    assert scan("wrong", "other")["error_code"] == "CODE_WRONG_BATCH"
    assert scan("unknown", "4999999999999")["error_code"] == "UNKNOWN_BARCODE"
    assert scan("first")["code"] == "mine"
    assert scan("first")["duplicate"]
    assert scan("second")["code"] == "free"
    assert scan("third")["code"] == "last"
    exhausted = scan("fourth")
    assert exhausted["error_code"] == "NO_FREE_CODES" and "3 кодов" in exhausted["info"]
    printer = "windows:test"
    assert not print_jobs.retry("first")
    job = print_jobs.take_next(printer)
    assert job["id"] == "first"
    assert not print_jobs.retry("first")
    win = Mock(PRINTER_ATTRIBUTE_WORK_OFFLINE=1, PRINTER_STATUS_OFFLINE=2)
    win.GetPrinter.return_value = {"Status": 0, "Attributes": 0}
    win.WritePrinter.return_value = 2
    with patch.dict(sys.modules, win32print=win), patch("platform.system", return_value="Windows"):
        partial = transport._send_raw_bytes_to_printer("Test", "", 9100, b"label")
        win.AbortPrinter.assert_called_once()
        win.EndDocPrinter.assert_not_called()
        win.WritePrinter.return_value = 5
        assert transport._send_raw_bytes_to_printer("Test", "", 9100, b"label")["ok"]
    with patch.object(transport.socket, "create_connection") as network:
        network.return_value.__enter__.return_value.sendall.side_effect = TimeoutError("test")
        assert transport._send_raw_bytes_to_printer("", "fixture", 9100, b"label")["uncertain"]
        network.side_effect = ConnectionRefusedError("test")
        assert not transport._send_raw_bytes_to_printer("", "fixture", 9100, b"label")["uncertain"]
    finished = Mock()
    with patch.object(transport, "print_code", return_value=partial):
        _PrintJobTask(job, finished).run()
    assert finished.emit.call_args.args[0]["status"] == "uncertain"
    assert not print_jobs.retry("first") and print_jobs.take_next(printer) is None
    assert print_jobs.retry("first", confirmed_not_printed=True)
    assert not print_jobs.retry("first", confirmed_not_printed=True)
    assert print_jobs.take_next(printer)["cz_code"] == "mine"
    assert print_jobs.finish("first", True)
    assert not print_jobs.retry("first")
    with db.get_conn() as conn:
        assert conn.execute("SELECT count(*) FROM scan_events").fetchone()[0] == 3
        assert conn.execute("SELECT used FROM pool_codes WHERE code='other'").fetchone()[0] == 0


def assignment(db, profile):
    from types import SimpleNamespace
    import sync
    from store import Store
    from workstation_engine import WorkstationEngine

    db.init_db()
    store = Store()
    store.current_point = "T-01"
    for code in ("base", "size42"):
        assert store.create_template(code, code)["ok"]
    gtins = ("04612345678901", "04612345678902", "04612345678903")
    codes = [dict(gtin=g, shk=g[1:], code="01" + g + "21EXAMPLE", sn="EXAMPLE") for g in gtins]
    codes[1]["shk"] = "COAT-B"
    store.gtin_map["COAT-B"] = gtins[0]  # stale in-memory mapping before synchronisation
    response = dict(ok=True, template_catalog_current=True,
                    order=dict(batch_id=11, revision="r1", package_title="Demo", codes=codes),
                    template=dict(store.get_template("base"), gtin_templates={
                        g: store.get_template("size42") for g in gtins[:2]}))
    engine = SimpleNamespace(store=store, pump_print_queue=lambda: None)
    with patch.object(sync, "uses_assigned_orders", return_value=True), patch.object(
        sync, "_http_json_request", return_value=response
    ) as request:
        with patch.object(sync, "upsert_template_in_db", wraps=sync.upsert_template_in_db) as save:
            assert sync.receive_assigned_order(store)
            assert save.call_count == 2
        store.set_setting("assigned_gtin_templates", "{broken")

        def scan(index):
            return WorkstationEngine.submit_scan(engine, codes[index]["shk"], "COM1", {"printer_name": "Test"},
                                                 operator="O1", event_id=str(index))

        assert scan(-1)["error_code"] == "NO_ASSIGNED_TEMPLATE"
        assert sync.receive_assigned_order(store)
        assert request.call_args.kwargs["payload"]["revision"] == ""
        for i in (1, 0, 2):
            result = scan(i)
            assert result["ok"] and result["gtin"] == gtins[i], result
        with db.get_conn() as conn:
            queued = conn.execute("SELECT print_config FROM scan_events WHERE status='queued' ORDER BY id")
            assert [json.loads(row[0])["template_code"] for row in queued] == ["size42", "size42", "base"]


def restore_maintenance(db, profile):
    import backup
    import print_jobs

    assert backup.acquire_profile_lock()
    # OS lock excludes a separate process with the same temporary APPDATA.
    second = subprocess.run([sys.executable, "-B", "-c",
                             "import backup; raise SystemExit(5 if backup.acquire_profile_lock() else 0)"],
                            cwd=ROOT, timeout=6)
    assert second.returncode == 0
    db.init_db()

    def code_insert(conn, code, used=0, printed=0):
        conn.execute("INSERT INTO pool_codes(gtin,code,sn,used,printed) VALUES ('test-gtin',?,'demo',?,?)",
                     (code, used, printed))

    def enqueue(conn, name):
        print_jobs.enqueue(
            conn, {"id": name, "scanner": "offline-test", "operator": "Test", "batch_name": "A",
                   "package_id": "A", "config": {"printer_name": "Offline fixture"}},
            {"point": "P-TEST", "code": name, "gtin": "", "sn": "", "barcode": ""},
        )

    with db.get_conn() as conn:
        code_insert(conn, "previous-free")
        code_insert(conn, "restore-job", used=1)
        enqueue(conn, "restore-job")
        conn.execute("INSERT INTO meta VALUES ('scan_summary_revision','18')")
    snap = backup.create_backup()
    assert snap["ok"]
    # No hardware/API: simulate confirmations and additional claims at the DB layer.
    current = print_jobs.take_next("windows:offline fixture")
    assert current["id"] == "restore-job" and print_jobs.finish(current["id"], True)
    with db.get_conn() as conn:
        conn.execute("UPDATE pool_codes SET used=1,printed=1 WHERE code='previous-free'")
        code_insert(conn, "after-backup", used=1, printed=1)
        conn.execute("UPDATE meta SET value='80' WHERE key='scan_summary_revision'")
    assert backup.stage_restore(snap["path"])["ok"]
    assert not backup.apply_staged_restore()["ok"]
    assert not print_jobs.ready_printers()
    with db.get_conn() as conn:
        assert conn.execute("SELECT status FROM scan_events").fetchone()[0] == "printed"
    db.close_all_connections()
    result = backup.apply_staged_restore()
    assert result["ok"], result
    assert backup.apply_staged_restore() is None
    assert not print_jobs.ready_printers()
    with db.get_conn() as conn:
        assert conn.execute("SELECT status FROM scan_events").fetchone()[0] == "uncertain"
        assert tuple(conn.execute("SELECT used,printed FROM pool_codes WHERE code='previous-free'").fetchone()) == (1, 0)
        assert int(conn.execute("SELECT value FROM meta WHERE key='scan_summary_revision'").fetchone()[0]) >= 80
        code_insert(conn, "after-backup")
        assert tuple(conn.execute("SELECT used,printed FROM pool_codes WHERE code='after-backup'").fetchone()) == (1, 0)
        code_insert(conn, "never-claimed")
        assert not conn.execute("SELECT used FROM pool_codes WHERE code='never-claimed'").fetchone()[0]

    db.close_all_connections()
    db.init_db()
    with db.get_conn() as conn:
        row = conn.execute("SELECT assigned_point FROM pool_codes WHERE code='never-claimed'").fetchone()
        assert row[0] is None
    with closing(db.connect_database(db.DB_FILE, read_only=True)) as reader:
        assert reader.execute("SELECT COUNT(*) FROM pool_codes").fetchone()[0] == 4
        try:
            reader.execute("DELETE FROM pool_codes")
        except Exception as error:
            assert "readonly" in str(error).lower()
        else:
            raise AssertionError("Diagnostic connection accepted a write")


def restore_pending_delivery(db, profile):
    import backup

    assert backup.acquire_profile_lock()
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("INSERT INTO meta VALUES ('pc_role','worker')")
    snapshot = backup.create_backup()
    assert snapshot["ok"]
    with db.get_conn() as conn:
        conn.execute("CREATE TABLE sync_report_outbox(route TEXT PRIMARY KEY, batch TEXT NOT NULL, "
                     "payload TEXT NOT NULL, pending_ids TEXT NOT NULL)")
        conn.execute("INSERT INTO sync_report_outbox VALUES ('worker-route','pending-report','{}','[]')")
        conn.execute("INSERT INTO code_history(seq,code,job_id,event,status) VALUES (9,'code','job','scan','ok')")
    assert backup.stage_restore(snapshot["path"])["ok"]
    db.close_all_connections()
    assert not backup.apply_staged_restore()["ok"]
    with db.get_conn() as conn:
        assert conn.execute("SELECT batch FROM sync_report_outbox").fetchone()[0] == "pending-report"
        conn.execute("DELETE FROM sync_report_outbox")  # model a successfully acknowledged delivery
    db.close_all_connections()
    assert not backup.apply_staged_restore()["ok"]
    with db.get_conn() as conn:
        assert not conn.execute("SELECT sent FROM code_history WHERE seq=9").fetchone()[0]
        conn.execute("UPDATE code_history SET sent=1 WHERE seq=9")
    db.close_all_connections()
    assert backup.apply_staged_restore()["ok"]


def restore_sync_sequences(db, profile):
    import backup
    import sync

    assert backup.acquire_profile_lock()
    db.init_db()
    with db.get_conn() as conn:
        conn.execute("CREATE TABLE scanner_stats(id INTEGER PRIMARY KEY AUTOINCREMENT, scanner_name TEXT NOT NULL)")
        conn.execute("INSERT INTO scanner_stats(id,scanner_name) VALUES (2,'older event')")
        conn.execute("CREATE TABLE sync_report_outbox(route TEXT PRIMARY KEY, batch TEXT NOT NULL, "
                     "payload TEXT NOT NULL, pending_ids TEXT NOT NULL)")
        conn.execute("INSERT INTO sync_report_outbox VALUES ('test-route','stable-report-id','{}','[]')")
    snapshot = backup.create_backup()
    assert snapshot["ok"]
    with db.get_conn() as conn:
        conn.execute("INSERT INTO scanner_stats(id,scanner_name) VALUES (17,'later event')")
        conn.execute("INSERT INTO code_history(seq,code,job_id,event,status) VALUES (31,'code','job','scan','ok')")
    assert backup.stage_restore(snapshot["path"])["ok"]
    db.close_all_connections()
    hook = getattr(sync, "refresh_restored_sync_identity", None)
    with patch.object(sync, "refresh_restored_sync_identity", create=True, wraps=hook) as refresh:
        result = backup.apply_staged_restore()
        assert result["ok"], result
        refresh.assert_called_once()
        assert refresh.call_args.kwargs["previous_scanner_stats_seq"] == 17
        assert refresh.call_args.kwargs["previous_code_history_seq"] == 31
    with db.get_conn() as conn:
        assert conn.execute("SELECT batch FROM sync_report_outbox").fetchone()[0] == "stable-report-id"
        if hook is not None:  # When run against the integrated release, exercise the actual hook.
            assert conn.execute("INSERT INTO scanner_stats(scanner_name) VALUES ('new event')").lastrowid == 18
            assert conn.execute(
                "INSERT INTO code_history(code,job_id,event,status) VALUES ('new-code','job','scan','ok')"
            ).lastrowid == 32


def restore_receipt_pallet(db, profile):
    import aggregation
    import backup
    import print_jobs

    assert backup.acquire_profile_lock()
    db.init_db()
    aggregation.configure("test", "Synthetic pallet order", 10, {"printer_name": "Offline fixture"})
    base = backup.create_backup()
    assert base["ok"]
    with db.get_conn() as conn:
        prefix = conn.execute("SELECT prefix FROM pallet_batches").fetchone()[0]
        conn.execute("INSERT INTO pallets(code,batch_key,number,capacity) VALUES (?, 'test', 13, 10)",
                     ("90" + prefix + "000013",))
    assert backup.stage_restore(base["path"])["ok"]
    pending = backup._pending_restore()
    with closing(db.connect_database(pending, read_only=True)) as source:
        first_request = backup._restore_request(source)
    db.close_all_connections()

    real_unlink = Path.unlink
    def cannot_clean(path, *args, **kw):
        if path == pending:
            raise PermissionError("simulated cleanup failure")
        return real_unlink(path, *args, **kw)

    with patch.object(Path, "unlink", new=cannot_clean):
        committed = backup.apply_staged_restore()
    assert committed["ok"] and pending.is_file()
    with db.get_conn() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key=?", (backup._RESTORE_RECEIPT_KEY,)).fetchone()[0] == first_request
        assert int(conn.execute("SELECT value FROM meta WHERE key=?", ("pallet_highwater:" + prefix,)).fetchone()[0]) == 13
        conn.execute("INSERT INTO meta VALUES ('new_after_restore', 'preserved')")
    db.close_all_connections()
    previous_safety_files = set(backup.BACKUP_DIR.glob("chestzn_before_restore_*.db"))
    assert backup.apply_staged_restore()["ok"] and not pending.exists()
    assert set(backup.BACKUP_DIR.glob("chestzn_before_restore_*.db")) == previous_safety_files
    with db.get_conn() as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='new_after_restore'").fetchone()[0] == "preserved"

    # Intentionally restoring the same file again is a new request, not old cleanup.
    assert backup.stage_restore(base["path"])["ok"]
    with closing(db.connect_database(pending, read_only=True)) as source:
        assert backup._restore_request(source) != first_request
    db.close_all_connections()
    with patch.object(Path, "unlink", new=cannot_clean):
        assert backup.apply_staged_restore()["ok"]
    assert backup.cancel_staged_restore()["ok"] and not pending.exists()
    with db.get_conn() as conn:
        assert not conn.execute("SELECT value FROM meta WHERE key='new_after_restore'").fetchone()
        pallet_code = "90" + prefix + "000014"
        conn.execute("INSERT INTO pallets(code,batch_key,number,capacity) VALUES (?, 'test', 14, 10)",
                     (pallet_code,))
    open_pallet = backup.create_backup()
    assert open_pallet["ok"]
    job_id = "pallet:" + pallet_code
    with db.get_conn() as conn:
        print_jobs.enqueue(conn, {"id": job_id, "scanner": "Offline fixture", "operator": "", "batch_name": "",
                                  "package_id": "", "config": {"printer_name": "Offline fixture"}},
                           {"point": "", "code": pallet_code, "gtin": "", "sn": "", "barcode": ""},
                           is_copy=True)
        conn.execute("UPDATE pallets SET label_job_id=? WHERE code=?", (job_id, pallet_code))
    assert backup.stage_restore(open_pallet["path"])["ok"]
    db.close_all_connections()
    previous_safety_files = set(backup.BACKUP_DIR.glob("chestzn_before_restore_*.db"))
    refused = backup.apply_staged_restore()
    assert not refused["ok"] and pallet_code in refused["info"]
    assert set(backup.BACKUP_DIR.glob("chestzn_before_restore_*.db")) == previous_safety_files
    with db.get_conn() as conn:
        assert conn.execute("SELECT label_job_id FROM pallets WHERE code=?", (pallet_code,)).fetchone()[0] == job_id
    assert backup.cancel_staged_restore()["ok"] and not pending.exists()


def defensive_profile(db, profile):
    import crypto
    import security
    from store import Store

    store = Store()
    assert store.create_initial_admin("chosen test password")["ok"]
    original = crypto.KEY_FILE.read_bytes()
    with patch.object(crypto, "_get_dpapi", side_effect=crypto.DPAPIUnavailableError("test unavailable")):
        try:
            crypto.save_key(crypto.generate_key())
        except crypto.DPAPIUnavailableError:
            pass
        else:
            raise AssertionError("Need Windows protection for the key")
    assert crypto.KEY_FILE.read_bytes() == original
    assert store.set_security_question("admin", "A temporary question?", "Fixture answer")
    assert not store.change_password("admin", "chosen test password", "x" * 9)[0]
    assert not store.recover_password("admin", "Fixture answer", "x" * 9)[0]
    assert not store.recover_password("admin", "Wrong answer", "other test password")[0]
    assert store.check_login("admin", "chosen test password")
    assert store.recover_password("admin", "Fixture answer", "other test password")[0]
    assert not store.check_login("admin", "chosen test password")
    assert store.check_login("admin", "other test password")
    assert store.change_password("admin", "other test password", "new test password")[0]
    assert store.check_login("admin", "new test password")

    with patch.object(security, "_get_current_user", return_value="Test user"), patch.object(
        security, "_run_icacls", return_value=(False, "", "simulated failure")
    ), patch.object(security, "is_permissions_configured", return_value=True):
        assert not security.harden_folder_permissions()["ok"]


def fresh_profile(db, profile):
    from store import Store

    store = Store()
    assert not store.points and not store.current_point and not store.current_operator
    assert not store.list_templates() and not store.list_users() and not store.has_local_users()
    assert not store.create_initial_admin("123")["ok"]
    assert not store.create_initial_admin(" " * 15)["ok"]
    assert not store.has_local_users()
    password = "first-run-test-password"
    assert store.create_initial_admin(password)["ok"]
    assert not store.create_initial_admin("another-test-password")["ok"]
    assert store.check_login("admin", "another-test-password") is None
    assert store.check_login("admin", password)["role"] == "Администратор"
    with db.get_conn() as conn:
        conn.execute(
            "INSERT INTO points(id, name, printer, operator) VALUES (?, ?, ?, ?)",
            ("T-01", "Configured point", "Zebra ZD421", "Иванов И.И."),
        )
    restored = Store()
    assert [user["login"] for user in restored.list_users()] == ["admin"]
    point = restored.get_point("T-01")
    assert point and (point["printer"], point["operator"]) == ("Zebra ZD421", "Иванов И.И.")


def stale_assignment(db, profile):
    import sync
    from store import Store

    db.init_db()
    store = Store()
    store.current_point = "P1"
    store.set_setting("pc_role", "worker")
    store.set_setting("master_host", "master-a.invalid")
    initial = {"assigned_order_revision": "old-revision", "assigned_template_source": "master-catalog",
               "assigned_package_id": "existing", "active_package_id": "existing",
               "active_batch_name": "Active order", "active_batch_template_code": "current",
               "active_batch_template_name": "Current label", "assigned_template_error": "",
               "assigned_gtin_templates": "{}"}
    for key, value in initial.items():
        store.set_setting(key, value)
    assert store.create_template("current", "Current label")["ok"]
    stale_layout = dict(store.get_template("current"), code="stale", name="Stale label")
    order_reply = dict(ok=True, template_catalog_current=True,
                       order=dict(batch_id=17, revision="new-revision", package_title="Stale order", codes=[]),
                       template=stale_layout)
    error_reply = dict(ok=True, template_catalog_current=True, order=dict(revision="new-revision"),
                       template_error="Stale template error")

    def switch_master(host, *_args, **_kwargs):
        assert host == "master-a.invalid"
        store.set_setting("master_host", "master-b.invalid")
        return order_reply

    def switch_point(host, *_args, **_kwargs):
        assert host == "master-b.invalid"
        store.current_point = "P2"
        return error_reply

    def switch_role(*_args, **_kwargs):
        store.set_setting("pc_role", "master")
        return order_reply

    for reply in (switch_master, switch_point, switch_role):
        with patch.object(sync, "_http_json_request", side_effect=reply):
            assert not sync.receive_assigned_order(store)
        assert {key: store.get_setting(key) for key in initial} == initial
        assert not store.get_template("stale")


if __name__ == "__main__":
    name, folder = sys.argv[1:]
    sys.path.insert(0, str(ROOT))
    logging.disable(logging.CRITICAL)
    import db

    assert db.APP_DIR.parent == Path(folder)
    try:
        checks = {"migration": migration, "snapshots": snapshots, "packages": packages,
                  "scans": scans, "assignment": assignment, "stale_assignment": stale_assignment,
                  "fresh_profile": fresh_profile, "restore_maintenance": restore_maintenance,
                  "defensive_profile": defensive_profile, "restore_receipt_pallet": restore_receipt_pallet,
                  "restore_sync_sequences": restore_sync_sequences,
                  "restore_pending_delivery": restore_pending_delivery}
        checks[name](db, Path(folder))
    finally:
        db.close_all_connections()
        logging.shutdown()

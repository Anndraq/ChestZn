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
    assert not backup.restore_backup(invalid)["ok"]
    with db.get_conn() as live:
        assert live.execute("SELECT value FROM meta WHERE key='fixture'").fetchone()[0] == "later"
    restored = backup.restore_backup(result["path"])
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
                  "fresh_profile": fresh_profile}
        checks[name](db, Path(folder))
    finally:
        db.close_all_connections()
        logging.shutdown()

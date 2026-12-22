"""Label snapshot is frozen before first dispatch, never at reprint time."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def _exercise():
    from contextlib import contextmanager
    from copy import deepcopy
    import sqlite3

    sys.path.insert(0, str(ROOT))
    import db
    import printer

    gtin, sn = "04612345678901", "SN000001"
    code = f"01{gtin}21{sn}\x1d91TEST\x1d92SAMPLE"
    route = {"printer_ip": "192.0.2.1", "printer_lang": "tspl",
             "template_code": "T1", "barcode": "4612345678901"}
    original = {
        "template_code": "T1", "template_name": "Original", "w": 40, "h": 30,
        "dpi": 203, "fields": [{"name": "dataMatrix", "size": 10}, {"name": "name_ru"}, {"name": "date"}],
    }
    values = {"name_ru": "Original product", "gtin": gtin, "sn": sn, "serial": sn, "date": "01.01.2026"}
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE scan_events(id TEXT PRIMARY KEY, status TEXT, cz_code TEXT, gtin TEXT, sn TEXT, print_config TEXT)")
    conn.execute("CREATE TABLE pool_codes(code TEXT,gtin TEXT,sn TEXT,label_fields TEXT)")
    conn.execute("INSERT INTO pool_codes VALUES(?,?,?,?)", (code, gtin, sn, json.dumps({"name_ru": "Stored product"})))
    conn.execute("INSERT INTO scan_events VALUES(?,?,?,?,?,?)", ("origin", "printing", code, gtin, sn, json.dumps(route)))
    conn.commit()

    @contextmanager
    def get_conn():
        with conn:
            yield conn

    def read_snapshot(job_id):
        return json.loads(conn.execute("SELECT print_config FROM scan_events WHERE id=?", (job_id,)).fetchone()[0])["_label_snapshot"]

    def transport(*args):
        snapshot = read_snapshot(active_job[0])
        assert printer.is_valid_label_snapshot(snapshot, code, gtin, sn)
        assert snapshot["template"] == original
        assert snapshot["fields"] == values
        return {"ok": True, "info": "accepted"}

    active_job = ["origin"]
    send = Mock(side_effect=transport)
    build = Mock(return_value=b"rendered")
    with patch.object(db, "get_conn", side_effect=get_conn), patch.object(
        printer, "resolve_label_field_values", return_value=deepcopy(values)
    ) as fields, patch.object(printer, "get_active_template_spec", return_value=deepcopy(original)) as template, patch.object(
        printer, "_send_raw_bytes_to_printer", send
    ), patch.object(printer, "build_wysiwyg_tspl_from_template", build):
        assert printer.print_code(code, dict(route, _history_job_id="origin"))["ok"]
        snapshot = read_snapshot("origin")
        saved = dict(route, _label_snapshot=snapshot, copies=1)
        conn.execute("INSERT INTO scan_events VALUES(?,?,?,?,?,?)", ("copy", "printing", code, gtin, sn, json.dumps(saved)))
        conn.commit()
        active_job[:] = ["copy"]
        fields.side_effect = AssertionError("Current product must not be loaded")
        template.side_effect = AssertionError("Current layout must not be loaded")
        assert printer.print_code(code, dict(saved, _history_job_id="copy", _history_exact_copy=True))["ok"]
        assert read_snapshot("copy") == snapshot
        assert send.call_count == 2
        assert build.call_args.args[2] == values
        assert build.call_args.args[1]["fields"] == original["fields"]

        # Invalid identity or a stale original cannot slip through to transport.
        bad = deepcopy(snapshot)
        bad["code"] = "different"
        assert not printer.print_code(code, dict(saved, _history_job_id="copy", _label_snapshot=bad))["ok"]
        assert not printer.print_code(code, dict(saved, _history_job_id="missing"))["ok"]
        conn.execute("UPDATE scan_events SET status='printed' WHERE id='copy'")
        conn.commit()
        assert not printer.print_code(code, dict(saved, _history_job_id="copy"))["ok"]
        assert not printer.print_code(code, dict(saved, _history_job_id="origin", _history_exact_copy=True, printer_lang="ezpl"))["ok"]
        assert send.call_count == 2

    # Legacy reconstruction needs the original SKU record and explicit template.
    job = {"cz_code": code, "gtin": gtin, "sn": sn, "barcode": route["barcode"], "printed_at": "2026-01-01 17:30:10"}
    with patch.object(db, "get_conn", side_effect=get_conn), patch.object(
        printer, "get_active_template_spec", return_value=deepcopy(original)
    ), patch.object(printer, "resolve_label_field_values", side_effect=AssertionError("No current catalogue")):
        restored = printer.legacy_history_snapshot(job, route)
        assert restored["fields"]["date"] == "01.01.2026"
        assert restored["fields"]["name_ru"] == "Stored product"
        assert restored["fields"]["shk"] == route["barcode"]
        for bad_job, bad_route in ((dict(job, sn="wrong"), route), (job, dict(route, template_code=""))):
            with unittest.TestCase().assertRaises(ValueError):
                printer.legacy_history_snapshot(bad_job, bad_route)
        conn.execute("UPDATE pool_codes SET label_fields='{}'")
        conn.commit()
        with unittest.TestCase().assertRaises(ValueError):
            printer.legacy_history_snapshot(job, route)
    conn.close()



def _integration(profile):
    """Exercise real encrypted local queue, renderer and exact history copy."""
    from types import SimpleNamespace
    sys.path.insert(0, str(ROOT))
    assert all(Path(os.environ[k]).resolve() == profile for k in ("APPDATA", "LOCALAPPDATA"))
    from PySide6.QtWidgets import QApplication
    import db
    import printer
    import print_jobs
    import printed_history
    import product_catalog
    import workstation_engine as engine_mod

    assert Path(db.APP_DIR).resolve().is_relative_to(profile)
    app = QApplication([])
    db.init_db()
    engine_mod.ensure_operators_table()
    gtin, sn = "04612345678901", "SN000001"
    code = f"01{gtin}21{sn}\x1d91TEST\x1d92SAMPLE"
    route = dict(printer_name="Synthetic TSC", printer_ip="192.0.2.1", printer_lang="tspl",
                 template_code="T1", shk="4612345678901", copies=1)
    template = dict(combined=dict(w=58.0, h=40.0, dpi=203, fields=[
        dict(name="dataMatrix", x=16, y=16, size=15.0),
        dict(name="name_ru", x=190, y=16, width=240, height=60, font_size=10),
        dict(name="color", x=190, y=100, width=240, height=85, font_size=9),
    ]))
    with db.get_conn() as conn:
        original_operator = conn.execute(
            "INSERT INTO operators(full_name,pin_hash,active,created_at) VALUES('Original operator','',1,'test')"
        ).lastrowid
        current_operator = conn.execute(
            "INSERT INTO operators(full_name,pin_hash,active,created_at) VALUES('Current operator','',1,'test')"
        ).lastrowid
        conn.execute("INSERT INTO pool_codes(gtin,code,sn,used,assigned_point,label_fields) VALUES(?,?,?,1,?,?)",
                     (gtin, code, sn, "P1", json.dumps({"name_ru": "Original product"})))
        conn.execute("INSERT INTO label_templates(code,name,config_json) VALUES(?,?,?)",
                     ("T1", "Original layout", json.dumps(template)))
        product_catalog.save_fields(conn, gtin, {"color": "Original color"})
        print_jobs.enqueue(conn,
            dict(id="orig", scanner="COM3", operator="Original operator", operator_id=original_operator,
                 batch_name="Original order", package_id="Pack", config=route),
            dict(code=code, gtin=gtin, sn=sn, barcode=route["shk"], point="P1"))
    target = print_jobs.printer_target(route)
    engine = SimpleNamespace(
        store=SimpleNamespace(current_point="P1"), _shutdown_started=None,
        print_readiness=lambda key: (key, dict(route, _operator_id=current_operator, _operator_name="Current operator"), ""),
        pump_print_queue=Mock(),
    )
    printed_payloads = []
    active_job = ["orig"]

    def transport(name, ip, port, payload):
        assert (name, ip, port) == ("Synthetic TSC", "192.0.2.1", 9100)
        with db.get_conn() as conn:
            row = conn.execute("SELECT status,print_config FROM scan_events WHERE id=?", (active_job[0],)).fetchone()
        assert row["status"] == "printing"
        snapshot = json.loads(row["print_config"])["_label_snapshot"]
        assert printer.is_valid_label_snapshot(snapshot, code, gtin, sn)
        assert snapshot["fields"]["name_ru"] == "Original product"
        assert snapshot["fields"]["color"] == "Original color"
        printed_payloads.append(payload)
        return {"ok": True, "info": "Test transport accepted"}

    send = Mock(side_effect=transport)
    finished = Mock()
    try:
        with patch.object(printer, "_send_raw_bytes_to_printer", send):
            job = print_jobs.take_next(target)
            assert job["id"] == "orig"
            engine_mod._PrintJobTask(job, finished).run()
            assert finished.emit.call_args.args[0]["status"] == "printed"
            with db.get_conn() as conn:
                before = dict(conn.execute("SELECT * FROM scan_events WHERE id='orig'").fetchone())
                old_snapshot = json.loads(before["print_config"])["_label_snapshot"]
                conn.execute("UPDATE pool_codes SET label_fields=? WHERE code=?",
                             (json.dumps({"name_ru": "Edited product"}), code))
                product_catalog.save_fields(conn, gtin, {"color": "Edited color"})
                template["combined"]["fields"][0]["size"] = 20.0
                conn.execute("UPDATE label_templates SET config_json=?,name='Edited layout' WHERE code='T1'",
                             (json.dumps(template),))
            rows, _ = printed_history.page("P1")
            assert len(rows) == 1 and rows[0]["id"] == "orig"
            approved = printed_history.prepare(engine, "P1", rows[0])
            assert not approved["legacy"] and approved["snapshot"] == old_snapshot
            copy_id = printed_history.enqueue_confirmed(engine, rows[0], approved)
            engine.pump_print_queue.assert_called_once()
            active_job[:] = [copy_id]
            copy = print_jobs.take_next(target)
            assert copy["id"] == copy_id
            assert copy["operator_id"] == current_operator
            assert copy["operator"] == "Current operator" and copy["cz_code"] == code and copy["is_copy"] == 1
            engine_mod._PrintJobTask(copy, finished).run()
            assert finished.emit.call_args.args[0]["status"] == "printed"
            assert send.call_count == 2
            assert printed_payloads[0] == printed_payloads[1], "copy no longer matches the first rendered label"
            with db.get_conn() as conn:
                assert dict(conn.execute("SELECT * FROM scan_events WHERE id='orig'").fetchone()) == before
                actual_copy = dict(conn.execute("SELECT * FROM scan_events WHERE id=?", (copy_id,)).fetchone())
                assert actual_copy["status"] == "printed"
                assert json.loads(actual_copy["print_config"])["_label_snapshot"] == old_snapshot
                assert tuple(conn.execute("SELECT scans,prints,errors FROM counters WHERE id=1").fetchone()) == (1, 1, 0)
                assert tuple(conn.execute("SELECT COUNT(*),SUM(used),SUM(printed) FROM pool_codes").fetchone()) == (1, 1, 1)
            assert [r["id"] for r in printed_history.page("P1")[0]] == ["orig"]
            assert print_jobs.take_next(target) is None
    finally:
        db.close_all_connections()
        app.quit()


class LabelHistorySnapshot(unittest.TestCase):
    def test_actual_queue_renders_original_and_one_identical_history_copy(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-snapshot-integration-") as profile:
            env = dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile,
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--integration", profile],
                                    cwd=ROOT, env=env, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)

    def test_freeze_before_transport_and_reuse_exact_identity(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-snapshot-test-") as profile:
            env = dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile,
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--exercise"],
                                    cwd=ROOT, env=env, capture_output=True, encoding="utf-8",
                                    errors="replace", timeout=45)
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if "--exercise" in sys.argv:
        _exercise()
    elif "--integration" in sys.argv:
        _integration(Path(sys.argv[-1]).resolve())
    else:
        unittest.main()

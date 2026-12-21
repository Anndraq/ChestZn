"""Queue persistence and replacement flows: temporary profile and simulated transports only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from threading import Event


ROOT = Path(__file__).resolve().parents[1]


def exercise(profile):
    sys.path.insert(0, str(ROOT))
    from PySide6.QtWidgets import QApplication
    import aggregation
    import db
    import print_jobs
    import printer
    import workstation_engine as routing

    app = QApplication([])
    assert Path(db.APP_DIR).resolve().is_relative_to(profile)
    db.init_db()
    point = "Synthetic point"
    key = aggregation.batch_key(point, "Test order", "test-package", "")
    aggregation.configure(key, "Test order", 10, {"printer_name": "Pallet queue"})

    def enqueue(job_id, name="Old queue", pallet=False):
        with db.get_conn() as conn:
            event = dict(id=job_id, scanner="COM3", operator="Original employee",
                         operator_id=17, batch_name="Test order", package_id="test-package",
                         config={"printer_name": name, "template_code": "original-layout"})
            if pallet:
                event["pallet_batch_key"] = key
            item = dict(point=point, code=job_id, gtin="04612345678901", sn="SYNTHETIC", barcode="123")
            print_jobs.enqueue(conn, event, item)

    store = SimpleNamespace(local_point=SimpleNamespace(point_id=point), current_point=point)
    with patch.object(routing.WorkstationEngine, "_attach_store_and_operator_hooks"), patch.object(
        routing, "install_global_print_router"
    ), patch.object(routing, "PYSIDE_AVAILABLE", False):
        engine = routing.WorkstationEngine(store)
    engine.print_job_finished.disconnect(engine._on_print_job_finished)
    # A configured TCP scanner comes from the Store's address and port, not COM.
    store.local_point.computer_id = "PC"
    store.list_computers = Mock(return_value=[])
    store.get_computer = Mock(return_value={"id": "PC"})
    store.list_printers_for_computer = Mock(return_value=[{"id": "print-id", "name": "Paired queue"}])
    store.list_scanners_for_computer = Mock(return_value=[
        {"connect_type": "tcp", "name": "Invalid", "ip": "bad:host", "port": 9100},
        {"connect_type": "tcp", "name": "Network scanner", "ip": "fixture", "port": 9191, "printer_id": "print-id"},
    ])
    with patch.object(engine, "_attach_store_and_operator_hooks"), patch.object(routing, "install_global_print_router"):
        assert engine.load_pairs_from_config(str(profile / "synthetic-device-config.json")) == 1
    configured_scanner = engine.get_scanner_pair("FIXTURE:9191")
    assert configured_scanner.scanner_type == "tcp"
    assert configured_scanner.printer_name == "Paired queue"
    assert configured_scanner.scanner_online is None
    engine._on_scanner_status_changed(configured_scanner.pair_id, "Connected", True)
    assert configured_scanner.scanner_online is True
    engine._on_scanner_status_changed(configured_scanner.pair_id, "Disconnected", False)
    assert configured_scanner.scanner_online is False

    def join():
        assert engine.thread_pool.waitForDone(3500)
        app.processEvents()

    def row(job_id):
        with db.get_conn() as conn:
            return dict(conn.execute("SELECT * FROM scan_events WHERE id=?", (job_id,)).fetchone())

    def due_now(job_id):
        with engine._completion_lock:
            job, outcome, _ = engine._pending_completions[job_id]
            engine._pending_completions[job_id] = job, outcome, 0

    enqueue("stalled")
    enqueue("following")
    enqueue("separate", "Another queue")
    finish = print_jobs.finish
    attempts = []
    def fail_two_writes(job_id, *args, **kwargs):
        if job_id == "stalled":
            attempts.append(job_id)
            if len(attempts) <= 2:
                raise OSError("Temporary storage failure, not printer failure")
        return finish(job_id, *args, **kwargs)

    def accepted(code, config):
        return {"ok": True, "info": "Mock spool accepted"}

    with patch.object(engine, "job_print_error", return_value=""), patch.object(
        print_jobs, "finish", side_effect=fail_two_writes
    ), patch.object(printer, "print_code", side_effect=accepted) as send:
        engine.pump_print_queue()
        join()
        assert row("stalled")["status"] == "printing"
        assert row("following")["status"] == "queued"
        assert row("separate")["status"] == "printed"
        assert engine.is_saving_print_result("stalled")
        due_now("stalled")
        engine.pump_print_queue()
        join()
        assert row("stalled")["status"] == "printing"
        due_now("stalled")
        engine.pump_print_queue()
        join()
        assert row("stalled")["status"] == "printed"
        engine.pump_print_queue()
        join()
        assert row("following")["status"] == "printed"
        assert sorted(c.args[0] for c in send.call_args_list) == ["following", "separate", "stalled"]
        assert len(attempts) == 3

    enqueue("move", pallet=True)
    configured = {"printer_name": "Replacement queue"}
    with patch.object(engine, "print_readiness", return_value=("COM3", configured, "")), patch.object(
        printer, "print_code", side_effect=accepted
    ) as send:
        # Queue's normal preflight observes that the old printer was intentionally reassigned.
        engine.pump_print_queue()
        join()
        send.assert_not_called()
        item = row("move")
        assert print_jobs.is_known_unsent(item)
        assert aggregation.batch_state(key)["pending"] == 1
        route, error = engine.replacement_route_for_job(item)
        assert route == configured and not error
        assert print_jobs.reroute_unsent(item["id"], item["printer_id"], item["retry_count"], route)
        assert not print_jobs.reroute_unsent(item["id"], item["printer_id"], item["retry_count"], route)
        engine.pump_print_queue()
        join()
        send.assert_called_once()
        assert send.call_args.args[0] == item["cz_code"]
        final = row("move")
        assert final["operator_id"] == item["operator_id"]
        assert final["printer_id"] == "windows:replacement queue"
        assert json.loads(final["print_config"])["template_code"] == "original-layout"
        assert aggregation.batch_state(key)["pending"] == 0
        assert aggregation.finish_pallet(key, point, close_batch=True) == 1

    # A quick copy of a prior-point item must never get relabelled as current.
    with patch.object(engine, "print_readiness", return_value=(
        "COM3", dict(configured, _operator_id=17, _operator_name="Test"), ""
    )), patch.object(engine, "pump_print_queue") as pump:
        item = dict(point_id="PREVIOUS", code="foreign-point", barcode="123",
                    gtin="04612345678901", sn="TEST", template_code="layout")
        ours = dict(item, point_id=point, code="current-point")
        assert not engine.enqueue_reprints([ours, item], configured, scanner_key="COM3")
        pump.assert_not_called()
        with db.get_conn() as conn:
            assert conn.execute(
                "SELECT COUNT(*) FROM scan_events WHERE cz_code IN ('foreign-point','current-point')"
            ).fetchone()[0] == 0
        assert engine.enqueue_reprints([ours], configured, scanner_key="COM3") == 1
        pump.assert_called_once()
        job = print_jobs.take_next("windows:replacement queue")
        assert job["cz_code"] == "current-point" and job["is_copy"]
        assert print_jobs.finish(job["id"], True)

    # Uncertain and legacy failed attempts are not eligible for transfer.
    enqueue("unknown")
    job = print_jobs.take_next("windows:old queue")
    assert job["id"] == "unknown"
    assert print_jobs.mark_uncertain(job["id"], "Indeterminate")
    item = row("unknown")
    assert not print_jobs.reroute_unsent(item["id"], item["printer_id"], item["retry_count"], configured)
    assert not engine.replacement_route_for_job(item)[0]
    assert print_jobs.retry(item["id"], confirmed_not_printed=True)
    job = print_jobs.take_next("windows:old queue")
    assert print_jobs.finish(job["id"], False, "Legacy undifferentiated failure")
    item = row("unknown")
    assert not print_jobs.reroute_unsent(item["id"], item["printer_id"], item["retry_count"], configured)

    # A live TCP reader mid-frame and an already active print both drain before destruction.
    # WorkstationEngine must not pick the next queued job while exiting.
    # The already queued pallet job remains available for startup recovery.
    with db.get_conn() as conn:
        conn.execute("UPDATE scan_events SET status='failed' WHERE id LIKE 'pallet:%'")
    enqueue("in-flight", "Close-test queue")
    enqueue("not-yet-sent", "Close-test queue")
    scanner_started = Event()
    release_scanner = Event()
    print_started = Event()
    release_print = Event()
    class FakeSocket:
        def settimeout(self, timeout):
            pass
        def connect(self, address):
            pass
        def recv(self, length):
            scanner_started.set()
            release_scanner.wait(3)
            return b"sample\r"
        def close(self):
            pass
    def delayed_send(code, config):
        print_started.set()
        release_print.wait(3)
        return accepted(code, config)
    captured = Mock()
    pair = routing.DevicePairConfig(1, "Synthetic TCP", "tcp", "fixture:9100", "Close-test queue")
    with patch.object(routing.socket, "socket", return_value=FakeSocket()), patch.object(
        engine, "job_print_error", return_value=""
    ), patch.object(printer, "print_code", side_effect=delayed_send) as send:
        scanner = routing._ScannerWorkerThread(pair, engine)
        scanner.barcode_received.connect(captured)
        engine.threads[1] = scanner
        scanner.start()
        engine.pump_print_queue()
        try:
            assert scanner_started.wait(2) and print_started.wait(2)
            engine.begin_shutdown()
            assert not engine.shutdown_ready()
            engine.pump_print_queue()
            assert engine.submit_scan("test", "COM3", {})["error_code"] == "SHUTTING_DOWN"
            release_scanner.set()
            assert scanner.wait(2000)
            assert not engine.shutdown_ready()
        finally:
            release_scanner.set()
            release_print.set()
            join()
        assert engine.shutdown_ready() and not engine.shutdown_warning()
        captured.assert_not_called()
        assert row("in-flight")["status"] == "printed"
        assert row("not-yet-sent")["status"] == "queued"
        send.assert_called_once()


class QueueRecovery(unittest.TestCase):
    def test_persistence_retry_reroute_and_graceful_close(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-queue-recovery-") as folder:
            profile = Path(folder).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=35,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    if "--exercise" in sys.argv:
        exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

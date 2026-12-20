"""One scanner per printer, tested only against synthetic endpoints and a temporary profile."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    global app, engine
    import json
    import logging
    import socket

    assert Path(os.environ["APPDATA"]).resolve() == profile
    assert Path(os.environ["LOCALAPPDATA"]).resolve() == profile
    sys.path.insert(0, str(ROOT))
    from PySide6.QtWidgets import QApplication
    import db
    import print_jobs
    import workstation_engine as routing
    from store import Store

    app = QApplication([])
    assert Path(db.APP_DIR).resolve().is_relative_to(profile)
    try:
        with patch.object(routing.WorkstationEngine, "_attach_store_and_operator_hooks"), patch.object(
            routing, "install_global_print_router"
        ), patch.object(routing, "PYSIDE_AVAILABLE", False), patch.object(
            socket.socket, "connect", side_effect=AssertionError("network forbidden")
        ):
            store = Store()
            engine = routing.WorkstationEngine(store)
            engine.pump_print_queue = Mock()
            from types import SimpleNamespace
            store.local_point = SimpleNamespace(point_id="", computer_id="")
            assert engine.submit_scan("4612345678901", "USB-HID", {"name": "Any"}, operator="Test")[
                "error_code"] == "NO_POINT"
            del store.local_point
            p1 = routing.DevicePairConfig(1, "Post A", "usb-hid", "USB-HID", "Queue A")
            p2 = routing.DevicePairConfig(2, "Post B", "usb-com", "COM3", "Queue B")
            engine.register_pair(p1)
            engine.register_pair(p2)
            routing.ensure_operators_table()
            with db.get_conn() as conn:
                op_id = conn.execute(
                    "INSERT INTO operators (full_name, pin_hash, active, created_at) VALUES (?, '', 1, 'test')",
                    ("Test employee",),
                ).lastrowid
            with patch.object(routing, "resolve_and_claim_cz_code") as resolve:
                denied = engine.submit_scan("4612345678901", "USB-HID", {"name": "Queue A"},
                                            operator="Claimed admin", operator_id=op_id)
                assert not denied["ok"] and "оператора" in denied["info"]
                assert not engine.submit_scan("4612345678901", "Ручной ввод", {"name": "Queue A"})["ok"]
                resolve.assert_not_called()
            assert engine.pallet_readiness()
            p1.operator_id = op_id
            p2.operator_id = op_id
            assert not engine.pallet_readiness()
            assert engine.print_readiness()[2], "manual print must not guess a post"
            assert not engine.print_readiness("USB-HID")[2]
            location = profile / "ChestZn" / "devices_config.json"
            with patch.object(routing, "_resolve_config_path", return_value=location):
                routing.save_scanner_binding("COM3", "Queue B")
                before = location.read_bytes()
                try:
                    routing.save_scanner_binding("USB-HID", " queue b ")
                except ValueError as exc:
                    assert "COM3" in str(exc)
                else:
                    raise AssertionError("duplicate Windows queue accepted")
                assert before == location.read_bytes()
                assert engine.printer_route("USB-HID")["printer_name"] == "Queue A"

            with patch.object(routing, "resolve_and_claim_cz_code", return_value={"ok": True}) as resolve:
                result = engine.submit_scan("4612345678901", "USB-HID",
                                            {"printer_name": "Queue B", "name": "Queue B", "ip": "192.0.2.9"},
                                            operator="Test")
                assert result["ok"], result
                event = resolve.call_args.kwargs["scan_event"]
                assert event["operator_id"] == op_id and event["operator"] == "Test employee"
                fixed = event["config"]
                assert fixed["printer_name"] == fixed["name"] == "Queue A"
                assert fixed["printer_ip"] == fixed["ip"] == ""
                assert fixed["_fixed_printer"]
                p1.printer_name = "Queue B"  # an old invalid file can contain duplicates
                resolve.reset_mock()
                result = engine.submit_scan("4612345678901", "USB-HID", {"name": "Queue A"}, operator="Test")
                assert result["error_code"] == "PRINTER_ROUTE" and "COM3" in result["info"]
                resolve.assert_not_called()

            p1.printer_name = "Network A"
            p1.printer_ip = "192.0.2.30"
            p2.printer_name = "Network B"
            p2.printer_ip = "192.0.2.30"
            assert engine.printer_binding_conflicts({"printer_ip":"192.0.2.30"}, "USB-HID") == ["COM3"]
            assert engine.printer_route("COM3").get("_route_error")
            p2.printer_ip = "192.0.2.31"
            stale_config = {"printer_ip": "192.0.2.31", "printer_name": "Network B"}
            stale_job = dict(scanner_id="USB-HID", printer_id=print_jobs.printer_target(stale_config),
                             print_config=json.dumps(stale_config), is_copy=0)
            reason = engine._print_dispatch_error(stale_job)
            assert reason
            finished = Mock()
            row = dict(stale_job, id="old", gtin="04612345678901", sn="TEST", barcode="4612345678901",
                       cz_code="SYNTHETIC")
            import printer
            with patch.object(printer, "print_code", side_effect=AssertionError("printer forbidden")) as send, patch.object(
                print_jobs, "finish", return_value={"id": "old", "status": "failed"}
            ) as finish:
                routing._PrintJobTask(row, finished, reason).run()
                send.assert_not_called()
                finish.assert_called_once_with("old", False, reason, known_unsent=True)
            current_config = engine.printer_route("USB-HID")
            assert not engine._print_dispatch_error(dict(stale_job, printer_id=print_jobs.printer_target(current_config),
                                                          print_config=json.dumps(current_config)))

            # No fallback from an unassigned or unbound post, including after a restart.
            p1.operator_id = 0
            assert "оператора" in engine.job_print_error(dict(
                stale_job, printer_id=print_jobs.printer_target(current_config), print_config=json.dumps(current_config)
            ))
            assert not engine.enqueue_reprints([{}], current_config, scanner_key="USB-HID")
            p2.printer_ip, p2.printer_name = "", ""
            assert engine.pallet_readiness()
            p1.operator_id = op_id
            p1.printer_name, p1.printer_ip = "Queue A", ""
            with db.get_conn() as conn:
                conn.execute("UPDATE operators SET active=0 WHERE id=?", (op_id,))
            assert "оператора" in engine.print_readiness("USB-HID")[2]
            assert engine.pallet_readiness()
            with db.get_conn() as conn:
                conn.execute("UPDATE operators SET active=1 WHERE id=?", (op_id,))
            location.write_text(json.dumps({
                "pairs": [{"pair_id": 17, "scanner_port": "USB-HID", "printer_name": "Queue A",
                           "operator_id": op_id, "operator_name": "Old operator"}],
                "bindings_operators": {},
            }), encoding="utf-8")
            with patch.object(routing, "_resolve_config_path", return_value=location):
                engine.load_pairs_from_config()
            assert engine.get_scanner_pair("USB-HID").operator_id == 0
            assert "оператора" in engine.print_readiness("USB-HID")[2]

            # Separate printer rows can nevertheless describe the same Windows queue.
            with db.get_conn() as conn:
                conn.execute("INSERT INTO points(id, name) VALUES ('T-01', 'Synthetic point')")
            store.reload_points()
            computer = store.create_computer("T-01", "Synthetic PC")["id"]
            q1 = store.create_printer(computer, "Print A")["id"]
            q2 = store.create_printer(computer, " print a ")["id"]
            q3 = store.create_printer(computer, "Print B")["id"]
            first = store.create_scanner(computer, "Scanner A", printer_id=q1, com_port="COM1")
            duplicate = store.create_scanner(computer, "Scanner B", printer_id=q2, com_port="COM2")
            assert first["ok"] and not duplicate["ok"] and "Scanner A" in duplicate["info"]
            second = store.create_scanner(computer, "Scanner B", printer_id=q3, com_port="COM2")
            assert second["ok"]
            assert not store.update_scanner(second["id"], printer_id=q2)["ok"]
            assert store.get_scanner(second["id"])["printer_id"] == q3
    finally:
        db.close_all_connections()
        logging.shutdown()


class PrinterRouteInvariants(unittest.TestCase):
    def test_duplicate_and_wrong_route_are_blocked(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-route-") as folder:
            profile = Path(folder).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile),
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        _exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

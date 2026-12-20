"""Product label identity regressions without a real printer or a work profile."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


def _exercise():
    import sqlite3

    sys.path.insert(0, str(ROOT))
    from PySide6.QtWidgets import QApplication, QWidget
    import db
    import printer

    with patch.object(printer.socket, "gethostname", return_value="POST-9"):
        assert printer.detect_point({}) == ""
        assert printer.detect_point({"current_point": "T-17"}) == "T-17"

    app = QApplication([])
    screen = QWidget()
    screen.operator = SimpleNamespace(_active_batch_info={
        "title": "Other active order", "gtin": "04600000000052", "shk": "1111111111111",
    })
    screen.show()
    app.processEvents()
    assert screen in app.topLevelWidgets()

    gtin = "04612345678901"
    serial = "5!.&V(2/%?-WJ"
    code = f"01{gtin}21{serial}\x1d91TEST\x1d92TESTTAIL"
    test_code = "010460700000000021SN00000001\x1d91TEST\x1d92SAMPLE01"
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE pool_codes (code TEXT, label_fields TEXT)")
        conn.execute("CREATE TABLE gtin_map (cz_gtin TEXT, foreign_gtin TEXT)")
        conn.execute("INSERT INTO pool_codes VALUES (?, ?)", (code, json.dumps({
            "gtin": "01234567890123", "sn": "fake", "serial": "fake", "shk": "99999", "size": "46",
        })))
        thermal = {"printer_ip": "192.0.2.1", "printer_lang": "tspl", "name": "Queue A"}
        build = Mock(return_value=b"rendered")
        transport = Mock(return_value={"ok": True, "info": "mock printer accepted"})
        with patch.object(db, "get_conn", return_value=conn), patch.object(
            printer, "build_wysiwyg_tspl_from_template", build
        ), patch.object(printer, "_send_raw_bytes_to_printer", transport):
            for bad in ("", "SYNTHETIC", f"01{gtin}", f"01{gtin}21\x1d91TEST\x1d92TESTTAIL"):
                result = printer.print_code(bad, dict(thermal, gtin=gtin, sn="fabricated"))
                assert not result["ok"] and result["error_code"] == "INVALID_MARKING_CODE", result
            build.assert_not_called()
            transport.assert_not_called()

            assert printer.print_code(code, dict(thermal, product_name="Own queued order"))["ok"]
            assert build.call_args.args[0] == code
            fields = build.call_args.args[2]
            assert fields["name"] == fields["name_ru"] == "Own queued order", fields
            assert fields["shk"] == "", fields
            assert fields["gtin"] == gtin and fields["sn"] == fields["serial"] == serial, fields
            assert fields["size"] == "46", fields
            transport.assert_called_once()

            assert printer.print_code(code, dict(thermal, shk="4612345678901"))["ok"]
            fields = build.call_args.args[2]
            assert fields["name"] == fields["name_ru"] == "", fields
            assert fields["shk"] == "4612345678901", fields

            # An offline fixed Windows route must not discover a different live printer.
            with patch("device_discovery.get_currently_connected_printer") as discovery:
                result = printer.print_code(code, {
                    "printer_name": "Disconnected queue", "online": False, "_fixed_printer": True,
                })
                assert result["error_code"] == "PRINTER_OFFLINE", result
                discovery.assert_not_called()

            # An explicitly requested Admin test may provide a structurally complete sample.
            assert printer.print_code(test_code, dict(thermal, _is_test_print=True))["ok"]
            assert build.call_args.args[0] == test_code
    screen.close()


class PrintLabelIdentity(unittest.TestCase):
    def test_worker_renders_only_actual_label_identity(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-label-identity-") as profile:
            env = dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile,
                       QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise"],
                cwd=ROOT, env=env, capture_output=True, encoding="utf-8", errors="replace", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if "--exercise" in sys.argv:
        _exercise()
    else:
        unittest.main()

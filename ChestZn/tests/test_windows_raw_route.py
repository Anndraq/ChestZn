"""GDI jobs never fall through to RAW output when an IP address is configured."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import Mock, patch
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _exercise():
    sys.path.insert(0, str(ROOT))
    import printer

    code = "010460000000000021TEST000000001"
    gdi = Mock(return_value={"ok": True})
    raw = Mock(return_value={"ok": True, "info": "accepted by mock"})
    raw_builder = Mock(return_value=b"mock-raster")
    db_fields = Mock(return_value={"gtin": "04600000000000"})
    template = {"w": 58, "h": 40, "dpi": 203, "fields": [], "template_name": "Test"}
    with patch.multiple(
        printer, _print_sections_via_windows_gdi=gdi, _send_raw_bytes_to_printer=raw,
        build_wysiwyg_tspl_from_template=raw_builder, resolve_label_field_values=db_fields,
        detect_language=Mock(return_value="windows"), get_active_template_spec=Mock(return_value=template),
    ):
        for dialect, route in (
            ("windows", {"printer_name": "Test Win queue", "printer_ip": "192.0.2.1"}),
            ("gdi", {"printer_ip": "192.0.2.1"}),
            ("auto", {"printer_name": "Test Win queue", "printer_ip": "192.0.2.1"}),
        ):
            settings = dict(route, printer_lang=dialect, group_label="demo")
            for result in (printer.print_code(code, settings), printer.print_pallet_label("PALLET", settings)):
                assert not result["ok"] and result["error_code"] == "INVALID_PRINTER_ROUTE", result
        gdi.assert_not_called()
        raw.assert_not_called()
        raw_builder.assert_not_called()
        db_fields.assert_not_called()

        win = dict(printer_name="Test Win queue", printer_lang="windows", group_label="demo")
        assert printer.print_code(code, win)["ok"]
        assert gdi.call_args.kwargs["printer_name"] == win["printer_name"]
        assert printer.print_pallet_label("PALLET", win)["ok"]
        raw.assert_not_called()

        tspl = dict(printer_ip="192.0.2.2", printer_lang="tspl", group_label="demo")
        assert printer.print_code(code, tspl)["ok"] and printer.print_pallet_label("PALLET", tspl)["ok"]
        assert raw.call_count == 2 and raw.call_args.args[1] == tspl["printer_ip"]
        assert gdi.call_count == 2


class WindowsRawRouteTest(unittest.TestCase):
    def test_explicit_windows_and_auto_never_fall_through(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-printer-route-") as profile:
            result = subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "--exercise"],
                cwd=ROOT, env=dict(os.environ, APPDATA=profile, LOCALAPPDATA=profile,
                                   QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
                capture_output=True, encoding="utf-8", errors="replace", timeout=25,
            )
            self.assertEqual(result.returncode, 0, result.stdout + "\n" + result.stderr)


if __name__ == "__main__":
    if "--exercise" in sys.argv:
        _exercise()
    else:
        unittest.main()

"""Startup diagnostics: enumerate physical scanner identities and present every device."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _exercise(profile):
    global app, dialog
    assert Path(os.environ["APPDATA"]).resolve() == profile
    sys.path.insert(0, str(ROOT))
    import logging
    import device_discovery as discovery
    import hid_scanners
    import startup_check
    from PySide6.QtWidgets import QApplication, QLabel
    from startup_problems_window import StartupProblemsWindow
    import serial.tools.list_ports

    app = QApplication([])
    try:
        def com(port):
            return SimpleNamespace(device=port, description="USB Serial", hwid="USB VID_05E0",
                                   serial_number=port, vid=0x05E0, pid=0x1234)

        unknown_com = SimpleNamespace(device="COM4", description="USB-Serial CH340", hwid="USB VID_1A86",
                                      serial_number="ID4", vid=0x1A86, pid=0x1234)
        a = r"\\?\HID#VID_05E0&PID_1234#DEVICE_A#GUID"
        b = r"\\?\HID#VID_05E0&PID_1234#DEVICE_B#GUID"
        c = r"\\?\HID#VID_1111&PID_2222#DEVICE_C#GUID"
        keyboard = r"\\?\HID#VID_1111&PID_2222#NORMAL_KEYBOARD#GUID"
        raw = SimpleNamespace(keyboard_paths=lambda: [a, b, c, keyboard, a.lower()])
        with patch.object(discovery.platform, "system", return_value="Windows"), patch.object(
            discovery, "_refresh_ps_hardware_snapshot"
        ), patch.object(hid_scanners, "WindowsRawInput", return_value=raw), patch.object(
            discovery, "_registered_hid_names", return_value={hid_scanners.device_key(c): "Опознанный сканер"}
        ), patch.object(serial.tools.list_ports, "comports", return_value=[com("COM3"), com("COM7"), com("com3"), unknown_com]):
            scanners = discovery._scan_scanners_sync()
        assert len(scanners) == 5, scanners
        assert [x["device"] for x in scanners[:2]] == ["COM3", "COM7"]
        assert {x["scanner_uid"] for x in scanners[2:]} == {hid_scanners.device_key(path) for path in (a, b, c)}
        assert all(x["device"] == "USB-HID" for x in scanners[2:])

        with patch.object(discovery, "detect_local_scanners", return_value=scanners), patch.object(
            discovery, "detect_local_printers", return_value=[{"name":"Printer A","port":"USB001"},
                                                           {"name":"Printer B","port":"192.0.2.10"}]
        ):
            sc = startup_check.check_scanner()
            pr = startup_check.check_printer()
        assert sc["status"] == pr["status"] == "ok"
        assert sc["message"].count("\n• ") == 5
        assert all(term in sc["message"] for term in
                   ("COM3","COM7",hid_scanners.device_key(a)[-6:],hid_scanners.device_key(b)[-6:],"Опознанный сканер"))
        assert pr["message"].count("\n• ") == 2 and "Printer A" in pr["message"] and "Printer B" in pr["message"]
        card_owner = SimpleNamespace(_build_actions=lambda result: [])
        dialog = [StartupProblemsWindow._make_problem_card(card_owner, result) for result in (sc, pr)]
        texts = {label.text() for card in dialog for label in card.findChildren(QLabel)
                 if label.objectName() == "problemMessage"}
        assert texts == {sc["message"], pr["message"]}
        for card in dialog:
            card.close()
    finally:
        logging.shutdown()


class StartupHardwareInventory(unittest.TestCase):
    def test_all_devices_listed_without_collapsing_identical_scanners(self):
        with tempfile.TemporaryDirectory(prefix="dotmark-startup-hardware-") as folder:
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

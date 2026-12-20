"""Exercise the real worker Devices page and its Refresh button, without any external I/O."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


def exercise(profile):
    assert all(Path(os.environ[k]).resolve() == profile for k in ("APPDATA", "LOCALAPPDATA"))
    assert os.environ["QT_QPA_PLATFORM"] == "offscreen"
    sys.path.insert(0, str(ROOT))
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QPushButton, QWidget
    import admin_window
    import sync
    import device_discovery
    import printer
    from admin_window import AdminWindow

    class Roster:
        def __init__(self):
            self.points = [
                {"id": "ОБУВЬ", "name": "Обувь"},
                {"id": "same", "name": "Старое название"},
            ]
            self.records = [
                {"id": "old-pc", "point_id": "ОБУВЬ", "name": "Пост обувь", "sync_node": "DESK"},
                {"id": "wired-pc", "point_id": "same", "name": "Прежнее имя ПК", "sync_node": "DESK"},
            ]
            self.cfg = {"pc_role": "worker", "pc_node_name": "Упаковщик", "master_host": "master-a.invalid",
                        "worker_point_explicit": "1", "worker_point_id": "СКЛАД 1", "sync_folder": str(profile)}
            self.writes = []
            self.current_point = "СКЛАД 1"

        def get_setting(self, key):
            return self.cfg.get(key)

        def set_setting(self, key, value):
            self.writes.append(key)
            self.cfg[key] = value

        def reload_points(self):
            pass

        def get_point(self, key):
            return next((p for p in self.points if p["id"] == key), None)

        def list_computers(self, point_id=None):
            return [r.copy() for r in self.records if point_id is None or r["point_id"] == point_id]

        def list_printers_for_computer(self, pk):
            assert pk in {"old-pc", "wired-pc"}
            return [{"id": pk + "-pr", "name": pk + "-printer"}]

        def list_scanners_for_computer(self, pk):
            assert pk in {"old-pc", "wired-pc"}
            return [{"id": pk + "-sc", "name": pk + "-scanner", "printer_id": pk + "-pr"}]

    class Pane(AdminWindow):
        def __init__(self, store):
            QWidget.__init__(self)
            self.store = store
            self.toast = SimpleNamespace(show_message=Mock())
            self._cached_real_ip = "127.0.0.1"

    def wait(predicate):
        end = time.monotonic() + 5
        while not predicate() and time.monotonic() < end:
            app.processEvents()
            time.sleep(.01)
        assert predicate(), "timed out waiting for catalog"

    def rows():
        return [wnd.devices_tree.topLevelItem(i) for i in range(wnd.devices_tree.topLevelItemCount())]

    def names():
        return [i.text(0).strip() for i in rows()]

    store = Roster()
    master_a = [{"id": "СКЛАД 1", "name": "Стол 1"}, {"id": "SAME", "name": "Общий склад"}]
    address = sync.get_master_address(store)
    store.cfg["master_point_catalog"] = json.dumps({"address": address, "points": master_a})

    app = QApplication([])
    with ExitStack() as guards:
        def no_io(*_a, **_k):
            raise AssertionError("Live I/O forbidden")
        for name in ("connect", "connect_ex", "bind", "sendto"):
            guards.enter_context(patch.object(socket.socket, name, no_io))
        guards.enter_context(patch.object(socket, "gethostname", return_value="DESK"))
        guards.enter_context(patch.object(sync, "read_pc_heartbeats", return_value={}))
        guards.enter_context(patch.object(device_discovery, "detect_local_printers", return_value=[]))
        guards.enter_context(patch.object(device_discovery, "detect_local_scanners", return_value=[]))
        guards.enter_context(patch.object(printer, "get_active_template_spec", return_value={}))
        try:
            import serial.tools.list_ports
            guards.enter_context(patch.object(serial.tools.list_ports, "comports", return_value=[]))
        except ImportError:
            pass
        guards.enter_context(patch.object(sync, "_http_json_request", side_effect=no_io))
        wnd = Pane(store)
        widget = wnd._page_devices()
        widget.setParent(wnd)
        button, = [b for b in widget.findChildren(QPushButton) if b.text() == "Обновить"]
        request = guards.enter_context(patch.object(sync, "_http_json_request"))
        response = {"ok": True, "points": [dict(master_a[0], name="Стол после обновления"), master_a[1]]}
        request.return_value = response
        wnd._refresh_devices()
        assert names() == ["🏢  СКЛАД 1 — Стол 1", "🏢  SAME — Общий склад"], names()
        current, shared = rows()
        assert current.childCount() == 1 and "Упаковщик" in current.child(0).text(0)
        assert current.child(0).data(0, Qt.UserRole) is None and current.child(0).childCount() == 0
        assert not store.get_point("СКЛАД 1")  # view-only, not an invented local assignment
        assert shared.child(0).data(0, Qt.UserRole) == ("computer", "wired-pc")
        assert "wired-pc-printer" in shared.child(0).child(1).text(4)
        report = profile / "recent-point-report.json"
        report.write_text("{}", encoding="utf-8")
        with patch.object(sync, "inbox_path", return_value=report):
            wnd._refresh_devices()
            current, shared = rows()
            remote = shared.child(0)
            assert "офлайн" in remote.text(2), remote.text(2)
            assert "обмен по точке" in remote.text(4), remote.text(4)
        wnd._devices_edit_item(current)
        assert "Мастер-ПК" in wnd.toast.show_message.call_args.args[0]
        assert not hasattr(wnd, "sync_target_point_combo")  # Sync UI has never been opened

        button.click()
        wait(lambda: "после обновления" in names()[0])
        assert request.call_args.args == (*address, "/api/points")
        assert "Точек с Мастер-ПК: 2" == wnd.devices_points_status.text()
        assert store.get_point("ОБУВЬ")["name"] == "Обувь"

        store.cfg["worker_point_id"] = "same"
        wnd._refresh_devices()
        cur_comp = rows()[1].child(0)
        assert cur_comp.data(0, Qt.UserRole) == ("computer", "wired-pc")
        assert "Упаковщик" in cur_comp.text(0)
        assert "wired-pc-printer" in cur_comp.child(1).text(4)
        assert [r["point_id"] for r in store.records] == ["ОБУВЬ", "same"]

        request.side_effect = OSError("offline")
        button.click()
        wait(lambda: "недоступен" in wnd.devices_points_status.text())
        assert "последний" in wnd.devices_points_status.text() and "после обновления" in names()[0]

        first_done = threading.Event()
        release_first = threading.Event()
        def race(host, *_args, **_kwargs):
            if host == "master-a.invalid":
                release_first.wait(3)
                first_done.set()
                return {"ok": True, "points": [{"id": "STALE", "name": "Old master"}]}
            return {"ok": True, "points": [{"id": "NEW", "name": "Новая точка"}]}
        request.side_effect = race
        button.click()
        store.cfg["master_host"] = "master-b.invalid"
        assert sync.master_point_catalog(store) is None  # no leak across master addresses
        button.click()
        wait(lambda: names() == ["🏢  NEW — Новая точка"])
        release_first.set()
        wait(first_done.is_set)
        for _ in range(15):
            app.processEvents()
            time.sleep(.01)
        assert names() == ["🏢  NEW — Новая точка"] and sync.master_point_catalog(store)[0]["id"] == "NEW"

        request.side_effect = None
        request.return_value = {"ok": True, "points": []}
        button.click()
        wait(lambda: not names())
        assert sync.master_point_catalog(store) == []  # valid empty catalog must not revive old points
        store.cfg["pc_role"] = "master"
        count = request.call_count
        wnd.refresh("devices")
        assert names() == ["🏢  ОБУВЬ — Обувь", "🏢  same — Старое название"] and request.call_count == count
        assert set(store.writes) == {"master_point_catalog"}

        store.cfg["pc_role"] = "worker"
        store.cfg["worker_point_id"] = "same"
        sync_page = wnd._page_sync()
        sync_page.setParent(wnd)
        wnd.sync_master_ip_edit.setText("master-b.invalid")
        with patch.object(sync, "test_master_connection",
                          return_value={"ok": False, "info": "Точка не зарегистрирована"}) as probe:
            wnd._sync_test_master_connection()
            wait(lambda: wnd.btn_test_master.isEnabled())
            probe.assert_called_once_with("master-b.invalid", sync.DEFAULT_SYNC_PORT, timeout=2.5, store=store)
            assert "Точка не зарегистрирована" in wnd.lbl_http_status.text()
            probe.return_value = {"ok": True, "latency_ms": 13.1}
            wnd._sync_test_master_connection()
            wait(lambda: wnd.btn_test_master.isEnabled())
            assert "Доступ этого ПК к точке подтверждён" in wnd.lbl_http_status.text()
            store.local_point = sync.LocalPoint(point_id="OTHER")
            wnd._sync_update_probe_label()
            assert "ещё не проверялся" in wnd.lbl_http_status.text()
        wnd.close()


class TestWorkerDeviceCatalog(unittest.TestCase):
    def test_worker_tree_and_manual_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp).resolve()
            env = dict(os.environ, APPDATA=str(profile), LOCALAPPDATA=str(profile), QT_QPA_PLATFORM="offscreen",
                       PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
            run = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "--exercise", str(profile)],
                                 cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", timeout=40)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--exercise":
        exercise(Path(sys.argv[2]).resolve())
    else:
        unittest.main()

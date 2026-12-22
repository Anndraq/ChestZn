"""Regression: a local DataMatrix template must open regardless of catalog connectivity.

Every GUI run gets its own profile and child process. No production DB, printers,
ODBC server or real sockets are used; connectivity is injected at the repository
boundary, not by replacing the template screen or its renderer.
"""
from contextlib import ExitStack
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = (
    'fresh-install', 'unconfigured', 'available', 'lan-without-internet',
    'no-local-route', 'timeout', 'refused', 'malformed', 'reconnect', 'stale', 'geometry',
)


def check_editor_geometry(win, app, select_server_sample):
    """Drive actual canvas and controls; type into the same custom size dialog as the user."""
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDoubleSpinBox, QInputDialog

    preview = win.label_preview
    def select_dm():
        preview.grab()
        assert preview._dm_screen_rects
        QTest.mouseClick(preview, Qt.LeftButton, pos=preview._dm_screen_rects[0].center())
        app.processEvents()
        assert win.tpl_dm_preset.isEnabled()

    def activate(combo, index):
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        app.processEvents()

    def section():
        return win._collect_all_config()['combined']

    def dm(sec):
        return next(f for f in sec['fields'] if f['name'] == 'dataMatrix')

    select_server_sample()
    select_dm()
    for index, expected in ((1, 20), (0, 10)):
        activate(win.tpl_dm_preset, index)
        assert dm(section())['size'] == expected
    entered = []
    def type_size():
        dialog = app.activeModalWidget()
        assert isinstance(dialog, QInputDialog), type(dialog)
        spin = dialog.findChild(QDoubleSpinBox)
        spin.lineEdit().selectAll()
        QTest.keyClicks(spin.lineEdit(), '13' + spin.locale().decimalPoint() + '7')
        spin.interpretText()
        entered.append(spin.value())
        dialog.accept()

    QTimer.singleShot(100, type_size)
    activate(win.tpl_dm_preset, 2)
    assert entered == [13.7] and dm(section())['size'] == 13.7
    for angle in (90, 180, 270, 0):
        activate(win.tpl_field_angle, angle // 90)
        assert int(dm(section()).get('rotation') or 0) == angle
    start = section()
    ori = win._tpl_tab_widgets['combined']['orientation']
    activate(ori, 1)
    port = section()
    assert (port['w'], port['h']) == (start['h'], start['w'])
    assert int(dm(port)['rotation']) == 90
    assert win._tpl_save()
    assert dm(win.store.get_template('qa-local')['config']['combined'])['size'] == 13.7
    win.switch('dashboard')
    win.nav_templates.click()
    saved = section()
    assert dm(saved)['size'] == 13.7 and dm(saved)['rotation'] == 90
    activate(win._tpl_tab_widgets['combined']['orientation'], 0)
    final = section()
    assert (final['w'],final['h']) == (start['w'], start['h'])
    assert all(dm(final).get(k) == dm(start).get(k) for k in ('size','x','y','rotation'))


def run_screen(scenario, profile):
    assert profile == Path(os.environ['APPDATA']).resolve()
    assert profile == Path(os.environ['LOCALAPPDATA']).resolve()
    sys.path.insert(0, str(ROOT))
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox
    from shiboken6 import isValid

    issues, real_io, calls = [], [], []

    def forbid(*_args, **_kwargs):
        real_io.append('unexpected I/O')
        raise AssertionError('real device/network I/O is forbidden')

    def qt_error(kind, value, tb):
        traceback.print_exception(kind, value, tb)
        issues.append(str(value))

    with ExitStack() as guards:
        guards.enter_context(patch.object(sys, 'excepthook', qt_error))
        for method in ('connect', 'connect_ex', 'bind', 'sendto'):
            guards.enter_context(patch.object(socket.socket, method, forbid))
        guards.enter_context(patch.object(socket, 'getaddrinfo', forbid))
        try:
            import pyodbc
        except ImportError:
            pass
        else:
            guards.enter_context(patch.object(pyodbc, 'connect', forbid))
        import db
        import mssql
        import printer
        import workstation_engine
        from admin_window import AdminWindow
        from store import Store
        assert profile in Path(db.DB_FILE).resolve().parents
        for name in ('print_code', 'print_pallet_label', '_send_raw_bytes_to_printer',
                     '_print_sections_via_windows_gdi'):
            guards.enter_context(patch.object(printer, name, forbid))
        guards.enter_context(patch.object(workstation_engine, '_resolve_config_path',
            lambda name='devices_config.json': profile / name))
        guards.enter_context(patch.object(AdminWindow, '_refresh_dashboard', lambda self: None))
        guards.enter_context(patch.object(AdminWindow, '_get_live_connected_devices', staticmethod(lambda: [])))
        for name in ('warning', 'critical'):
            guards.enter_context(patch.object(QMessageBox, name,
                side_effect=lambda _w, _title, message: issues.append(str(message))))

        state = 'no-local-route' if scenario == 'reconnect' else scenario
        old_query_started = threading.Event()
        release_old_query = threading.Event()

        def query(_manager):
            assert threading.current_thread() is not threading.main_thread()
            calls.append(state)
            if state == 'stale' and len(calls) == 1:
                old_query_started.set()
                assert release_old_query.wait(8)
                return [{'id': 91, 'title': 'Old, already replaced order'}]
            time.sleep(.1)
            if state == 'no-local-route':
                raise OSError('QA: no route to local server')
            if state == 'timeout':
                raise TimeoutError('QA: timed out')
            if state == 'refused':
                raise ConnectionRefusedError('QA: connection refused')
            if state == 'malformed':
                return [{'wrong': 'shape'}]
            return [{'id': 19, 'title': 'QA order'}]

        guards.enter_context(patch.object(mssql.MSSQLManager, 'supplier_template_batch_choices', query))
        guards.enter_context(patch.object(mssql.MSSQLManager, 'supplier_template_products',
            return_value=[{'code': '010460123456789321QA001', 'gtin': '04601234567893',
                           'sn': 'QA001', 'label_fields': {'name_ru': 'QA'}}]))
        app = QApplication([])
        store = Store()
        guards.callback(db.close_all_connections)
        if scenario not in ('unconfigured', 'fresh-install'):
            # Leave connection state untouched on the fresh profile; put a
            # synthetic, non-resolvable address only in the other test profiles.
            import json
            store.set_setting('mssql_config', json.dumps({'server': 'qa.invalid', 'enabled': True}))
        template = {'print_mode': 'combined', 'combined': {'w': 58, 'h': 40, 'dpi': 203,
                    'fields': [{'name': 'dataMatrix', 'label': 'DM', 'size': 10, 'x': 16, 'y': 16}]}}
        if scenario != 'fresh-install':
            assert store.create_template('qa-local', 'QA local layout', template)['ok']
        win = AdminWindow(store)

        def dispose_window():
            # close() hides a QWidget; it does not normally destroy it. Drain
            # pending catalog work while the GUI and I/O guards are still alive.
            release_old_query.set()
            closed = win.close()
            assert closed and not win.isVisible()
            deadline = time.monotonic() + 6
            while True:
                app.processEvents()
                workers = [t for t in threading.enumerate() if t.name == 'dotmark-template-catalog']
                if not workers:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError('catalog workers did not stop')
                for worker in workers:
                    worker.join(.01)
            win.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            assert not isValid(win), 'test window has not been destroyed'

        guards.callback(dispose_window)
        win._dashboard_metrics_timer.stop()
        win.resize(1300, 850)
        win.show()
        win.nav_templates.click()
        assert win.nav_templates.isChecked()
        if scenario != 'fresh-install':
            assert win._current_tpl_code == 'qa-local'
        else:
            assert win.tpl_list.rowCount() == 0
        ticks = []
        timer = QTimer(win)
        guards.callback(timer.stop)
        timer.timeout.connect(lambda: ticks.append(1))
        timer.start(15)

        def wait(predicate):
            end = time.monotonic() + 6
            while time.monotonic() < end:
                app.processEvents()
                if issues:
                    raise AssertionError(issues[0])
                if predicate():
                    return
                time.sleep(.01)
            raise AssertionError(f'{scenario}: timeout; status={win.tpl_linked_dm_label.text()!r}')

        def select_server_sample():
            wait(lambda: win.tpl_batch_combo.findData('sql:19') >= 0)
            win.tpl_batch_combo.setCurrentIndex(win.tpl_batch_combo.findData('sql:19'))
            wait(lambda: win.tpl_product_combo.currentData() is not None)
            assert win.tpl_product_combo.currentData()['gtin'] == '04601234567893'

        if scenario == 'geometry':
            check_editor_geometry(win, app, select_server_sample)
        elif scenario == 'stale':
            wait(old_query_started.is_set)
            # A new request wins even though the old background thread finishes last.
            win._tpl_refresh_catalog()
            select_server_sample()
            release_old_query.set()
            previous = len(ticks)
            wait(lambda: len(ticks) >= previous + 8)
            assert win.tpl_batch_combo.findData('sql:91') < 0
        elif scenario in ('available', 'lan-without-internet'):
            # Local service succeeds; the Internet is unreachable for the entire process.
            select_server_sample()
        else:
            wait(lambda: bool(win._tpl_catalog_error))
            assert win.tpl_batch_combo.findData('sql:19') < 0
        assert not win.label_preview.grab().isNull()  # force an actual DM paint
        wait(lambda: len(ticks) >= 4)
        if scenario == 'reconnect':
            state = 'available'
            win._tpl_refresh_catalog()
            select_server_sample()
            assert not win._tpl_catalog_error
        assert not issues and not real_io, (issues, real_io)
        assert bool(calls) == (scenario not in ('unconfigured', 'fresh-install'))
        if scenario not in ('fresh-install', 'geometry'):
            assert store.get_template('qa-local')['config'] == template
    assert not issues and not real_io, (issues, real_io)
    print('PASS', scenario, flush=True)


class TemplateConnectivity(unittest.TestCase):
    def test_open_local_template(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory(prefix='dotmark-network-qa-') as temp:
                env = dict(os.environ, APPDATA=temp, LOCALAPPDATA=temp, QT_QPA_PLATFORM='offscreen',
                           PYTHONDONTWRITEBYTECODE='1', PYTHONIOENCODING='utf-8')
                child = subprocess.run([sys.executable, '-B', __file__, '--scenario', scenario, temp],
                                       env=env, cwd=temp, capture_output=True, timeout=35,
                                       encoding='utf-8', errors='replace')
                self.assertEqual(child.returncode, 0, child.stdout + '\n' + child.stderr[-4000:])
                self.assertIn(f'PASS {scenario}', child.stdout.splitlines())


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--scenario':
        run_screen(sys.argv[2], Path(sys.argv[3]).resolve())
    else:
        unittest.main()

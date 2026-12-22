"""Synthetic Dotmark runtime workload. No hardware, SQL, or live profile access."""
import argparse
from contextlib import ExitStack
from datetime import datetime
import json
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

def apply_cpu_limit(n):
    if not n:
        return
    if sys.platform == "win32":
        import ctypes
        import ctypes.wintypes as w
        k = ctypes.windll.kernel32
        k.GetCurrentProcess.restype = w.HANDLE
        mask, system = ctypes.c_size_t(), ctypes.c_size_t()
        k.GetProcessAffinityMask.argtypes = [w.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
        k.SetProcessAffinityMask.argtypes = [w.HANDLE, ctypes.c_size_t]
        process = k.GetCurrentProcess()
        if not k.GetProcessAffinityMask(process, ctypes.byref(mask), ctypes.byref(system)):
            raise OSError("Could not read CPU affinity")
        selected = [1 << i for i in range(mask.value.bit_length()) if mask.value & (1 << i)][:n]
        if len(selected) != n or not k.SetProcessAffinityMask(process, sum(selected)):
            raise OSError("Could not set requested CPU affinity")
    elif hasattr(os, "sched_getaffinity"):
        available = sorted(os.sched_getaffinity(0))
        if len(available) < n:
            raise ValueError("Requested CPU count is not available")
        os.sched_setaffinity(0, available[:n])
    else:
        raise NotImplementedError("CPU affinity unavailable")

def measure(fn, runs=5):
    times = []
    for _ in range(runs):
        now = time.perf_counter()
        fn()
        times.append(round((time.perf_counter() - now) * 1000, 2))
    return {"median_ms": statistics.median(times), "runs_ms": times}

def fixture(db, n):
    db.init_db()
    with db.get_conn() as conn:
        if conn.execute("SELECT COUNT(*) FROM audit").fetchone()[0]:
            raise RuntimeError("Refusing nonempty fixture")
        node = db.get_node_id(conn)
        conn.executemany(
            "INSERT INTO audit(time,action,point,operator,gtin,sn,result,hmac,prev_hmac) VALUES(?,?,?,?,?,?,?,?,?)",
            (("09:00:00", "Скан", f"P{i%5}", f"U{i%20}", "00000000000001", f"S{i}", "успех", "synthetic", "synthetic") for i in range(n)),
        )
        conn.executemany(
            "INSERT INTO scan_events(id,node_id,scanner_id,printer_id,point_id,operator,status,print_config,scanned_at,printed_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ((f"j{i}",node,"COM1","P1",f"P{i%5}",f"U{i%20}","printed","{}", "2025-01-01 08:00:00" if i<n-1000 else "2026-01-01 08:00:00",None) for i in range(n)),
        )
        conn.executemany(
            "INSERT INTO code_history(job_id,code,event,status,point,scanner,printer,operator,ts) VALUES(?,?,?,?,?,?,?,?,?)",
            ((f"j{i}",f"code{i}","printed","printed",f"P{i%5}","COM1","P1",f"U{i%20}","2025-01-01 08:00:00" if i<n-1000 else "2026-01-01 08:00:00") for i in range(0,n,2)),
        )

def probe(profile, app_root, n):
    assert Path(os.environ["APPDATA"]).resolve() == profile.resolve()
    assert Path(os.environ["LOCALAPPDATA"]).resolve() == profile.resolve()
    sys.path.insert(0,str(app_root))
    def forbid(*_a, **_kw):
        raise AssertionError("Actual network/printer I/O forbidden")
    with ExitStack() as stack:
        for method in ("connect","connect_ex","bind","sendto"):
            stack.enter_context(patch.object(socket.socket,method,forbid))
        stack.enter_context(patch.object(socket,"getaddrinfo",forbid))
        start = time.perf_counter()
        import main
        result = {"main_import_ms":round((time.perf_counter()-start)*1000,2), "admin_imported": "admin_window" in sys.modules}
        import db
        from store import Store
        from production_report import local_events, grouped
        from PySide6.QtWidgets import QApplication
        import device_discovery
        import printer
        import pyodbc
        stack.enter_context(patch.object(pyodbc,"connect",forbid))
        for method in ("print_code","print_pallet_label","_print_sections_via_windows_gdi","_send_raw_bytes_to_printer"):
            stack.enter_context(patch.object(printer,method,forbid))
        for method in ("detect_local_scanners","detect_local_printers"):
            stack.enter_context(patch.object(device_discovery,method,lambda **kw: []))
        assert Path(db.APP_DIR).resolve().is_relative_to(profile.resolve())
        now=time.perf_counter()
        fixture(db,n)
        result['fixture_insert_ms']=round((time.perf_counter()-now)*1000,2)
        db.close_all_connections()
        result["reopen_schema"] = measure(lambda: db.init_db(force=True),3)
        store = Store()
        result["signed_audit_check"] = measure(store.migrate_audit_hmac)
        result["journal_filters"] = measure(store.get_audit_filter_values)
        result["journal_page"] = measure(lambda:store.query_audit({"point":"P1"},100,0))
        period=(datetime(2026,1,1),datetime(2026,1,2),"TEST")
        expected=local_events(*period)
        assert len(expected)==1000
        result["report_1000_of_history"] = measure(lambda:grouped(local_events(*period)))
        app=QApplication([])
        from production_report_ui import PrintReportDialog
        dialog=PrintReportDialog(None,"TEST",can_server=lambda:False)
        def render():
            dialog.invalidate()
            dialog.finish(dialog.generation,("local",*period[:2],expected),"")
        result["report_ui_1000"] = measure(render)
        def report_fixture():
            # Same data shape at max accepted report size; event copies are just for measuring UI operations.
            dialog.invalidate()
            dialog.finish(dialog.generation,("local",*period[:2],expected*25),"")
        result["report_ui_25000"] = measure(report_fixture,3)
        result["report_unfiltered_25000"] = measure(dialog.apply,5)
        point=dialog.selectors["point"]
        assert point.count()>1
        point.setCurrentIndex(1)
        expected_count=sum(row.get("point")==point.currentData() for row in expected)*25
        assert expected_count and len(dialog.visible_rows)==expected_count
        result["report_filtered_25000"] = measure(dialog.apply,5)
        assert len(dialog.visible_rows)==expected_count
        dialog.close()
        app.processEvents()
        db.close_all_connections()
        return result

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app-root",type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument("--rows",type=int,default=100000)
    parser.add_argument("--cpus",type=int,default=0,help="0 = native CPU allocation")
    parser.add_argument("--child",type=Path)
    args=parser.parse_args()
    app_root=args.app_root.resolve()
    if args.rows<1000:
        parser.error("--rows must be >= 1000")
    if args.child:
        apply_cpu_limit(args.cpus)
        result=probe(args.child.resolve(),app_root,args.rows)
        print("DOTMARK_BENCH "+json.dumps(result,ensure_ascii=False),flush=True)
        return
    with tempfile.TemporaryDirectory(prefix="dotmark-perf-") as f:
        env=dict(os.environ,APPDATA=f,LOCALAPPDATA=f,QT_QPA_PLATFORM="offscreen",PYTHONIOENCODING="utf-8",PYTHONDONTWRITEBYTECODE="1")
        result=subprocess.run([sys.executable,"-B",str(Path(__file__).resolve()),"--app-root",str(app_root),"--rows",str(args.rows),"--cpus",str(args.cpus),"--child",f],cwd=f,env=env,capture_output=True,text=True,encoding="utf-8",errors="replace",timeout=180)
        if result.returncode:
            print(result.stdout,result.stderr,file=sys.stderr)
            raise SystemExit(result.returncode)
        print(next(line.removeprefix("DOTMARK_BENCH ") for line in result.stdout.splitlines() if line.startswith("DOTMARK_BENCH ")))

if __name__ == "__main__":
    main()

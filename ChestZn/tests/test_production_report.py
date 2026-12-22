"""Isolated SQLite and Qt checks for the customer-visible print report."""
import csv
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch


class ProductionReportTests(unittest.TestCase):
    def test_report_auto_columns_fit_and_retain_full_captions(self):
        import production_report as report
        from production_report_ui import PrintReportDialog
        from PySide6.QtGui import QFontMetrics
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QApplication, QHeaderView, QStyleOptionViewItem
        app = QApplication.instance() or QApplication([])
        dialog = PrintReportDialog(None, "Master")
        self.addCleanup(dialog.close)
        start, end = datetime(2026, 1, 7, 8), datetime(2026, 1, 7, 16)
        row = dict(event="printed", status="printed", is_copy=0,
                   point="Длинное название точки " * 10, operator="Иванов",
                   node_id="long-id-" * 20, ts=start, detail="Описание " * 30)
        dialog.finish(dialog.generation, ("local", start, end, [row]), "")
        dialog.show()
        for width in (1080, 1366, 1920, 1080):
            dialog.resize(width, 680)
            for index, (table, labels) in enumerate((
                    (dialog.summary, (*report.GROUP_LABELS, *report.METRIC_LABELS)),
                    (dialog.details, report.DETAIL_LABELS))):
                dialog.tabs.setCurrentIndex(index)
                app.processEvents()
                table.fit_columns()
                app.processEvents()
                header = table.horizontalHeader()
                font = header.font()
                font.setBold(True)
                font.setPixelSize(12)
                metrics = QFontMetrics(font)
                minimum = 0
                for i, label in enumerate(labels):
                    item = table.horizontalHeaderItem(i)
                    self.assertEqual(item.toolTip(), label)
                    self.assertEqual(header.sectionResizeMode(i), QHeaderView.Fixed)
                    required = max(30, max(metrics.horizontalAdvance(line)
                                           for line in item.text().splitlines()) + 8)
                    if index == 1 and i == 0:
                        required = max(required, QFontMetrics(table.font()).horizontalAdvance("2026-12-22") + 26)
                    minimum += required
                    self.assertGreaterEqual(table.columnWidth(i), required)
                    self.assertGreaterEqual(header.height(),
                                            len(item.text().splitlines()) * metrics.lineSpacing())
                self.assertFalse(header.sectionsMovable())
                boundary = header.sectionViewportPosition(1) - 1
                before = [header.sectionSize(i) for i in range(header.count())]
                QTest.mousePress(header.viewport(), Qt.LeftButton, pos=QPoint(boundary, header.height() // 2))
                QTest.mouseMove(header.viewport(), QPoint(boundary + 35, header.height() // 2))
                QTest.mouseRelease(header.viewport(), Qt.LeftButton, pos=QPoint(boundary + 35, header.height() // 2))
                self.assertEqual(before, [header.sectionSize(i) for i in range(header.count())])
                self.assertEqual(header.length(), max(minimum, table.viewport().width()))
                self.assertEqual(table.item(0, 0 if index == 0 else 1).toolTip(), row["point"])
                if index == 1:
                    self.assertEqual(table.item(0, 0).text(), report.pretty("ts", start))
                    opt = QStyleOptionViewItem()
                    table.itemDelegate().initStyleOption(opt, table.model().index(0, 0))
                    self.assertEqual(opt.text, "2026-01-07\n08:00:00")
                    self.assertGreaterEqual(table.columnWidth(0), QFontMetrics(table.font()).horizontalAdvance("2026-01-07") + 26)
        dialog.close()
        app.processEvents()

    def test_missing_server_data_and_legacy_jobs_are_not_zero_totals(self):
        import production_report as report
        from production_report_ui import PrintReportDialog
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        dialog = PrintReportDialog(None, "Master", can_server=lambda: True)
        self.addCleanup(dialog.close)
        start, end = datetime(2026, 1, 7, 8), datetime(2026, 1, 7, 16)
        dialog.finish(dialog.generation, ("sql", start, end, []), "")
        self.assertIn("синхронизац", dialog.status.text())
        self.assertNotIn("Событий: 0", dialog.status.text())
        self.assertFalse(dialog.save.isEnabled())
        self.assertIsNone(dialog.snapshot)

        legacy = dict(event="legacy", status="printed", is_copy=0, point="Склад")
        dialog.source.setCurrentIndex(0)
        dialog.finish(dialog.generation, ("local", start, end, [legacy]), "")
        self.assertEqual(dialog.details.rowCount(), 1)
        self.assertEqual(dialog.summary.rowCount(), 0)
        self.assertEqual(report.grouped([legacy]), [])

    def test_two_posts_shift_filters_and_csv_match_both_tabs(self):
        import production_report as report
        from production_report_ui import PrintReportDialog
        from PySide6.QtWidgets import QApplication, QFileDialog

        app = QApplication.instance() or QApplication([])
        dialog = PrintReportDialog(None, "Master", can_server=lambda: True)
        self.addCleanup(dialog.close)
        start, end = datetime(2026, 1, 7, 20), datetime(2026, 1, 8, 8)
        rows = []
        for point, node in (("Точка А", "a"), ("Точка Б", "b")):
            for event, status in (("queued", "queued"), ("failed", "failed"), ("retry", "queued"),
                                  ("uncertain", "uncertain"), ("printed", "printed")):
                rows.append(dict(point=point, node_id=node, pc_name=node, operator="Иван", operator_id=1,
                                 scanner="S", printer="P", ts=start, event=event, status=status, is_copy=0))
        dialog.finish(dialog.generation, ("sql", start, end, rows), "")
        self.assertEqual(dialog.summary.rowCount(), 2)
        for group in report.grouped(rows):
            self.assertEqual([group[key] for key in report.METRICS], [1, 1, 0, 1, 1, 1, 0, 0])

        def select(key, index):
            dialog.selectors[key].setCurrentIndex(index)

        select("point", 2)
        self.assertEqual(dialog.visible_rows, rows[5:])
        select("operator", 1)
        self.assertEqual(dialog.visible_rows, [])
        select("operator", 2)
        self.assertEqual(dialog.visible_rows, rows[5:])
        select("status", dialog.selectors["status"].findData("uncertain"))
        self.assertEqual(dialog.visible_rows, [rows[8]])

        def cells(table):
            return [[table.item(i, j).text() for j in range(table.columnCount())]
                    for i in range(table.rowCount())]

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "shift.csv"
            with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")):
                dialog.save.click()
            with path.open(encoding="utf-8-sig", newline="") as stream:
                lines = list(csv.reader(stream, delimiter=";"))
        self.assertEqual(lines[5:lines.index([])], cells(dialog.summary))
        self.assertEqual(lines[lines.index(list(report.DETAIL_LABELS)) + 1:], cells(dialog.details))
        self.assertIn("Точка: Точка Б", lines[2])

    def test_journal_preview_filter_and_csv_are_one_snapshot(self):
        import db
        import production_report as r
        from production_report_ui import PrintReportDialog
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        self.addCleanup(conn.close)
        conn.executescript("""
            CREATE TABLE scan_events(id TEXT PRIMARY KEY, scanned_at TEXT, printed_at TEXT,status TEXT,
                 scanner_id TEXT, printer_id TEXT, operator TEXT, operator_id INT,point_id TEXT,batch_name TEXT,
                 gtin TEXT,sn TEXT,barcode TEXT,print_config TEXT,is_copy INT,error TEXT,node_id TEXT);
            CREATE TABLE code_history(seq INTEGER PRIMARY KEY,ts TEXT,point TEXT,scanner TEXT,printer TEXT,operator TEXT,
                 job_id TEXT,code TEXT,barcode TEXT,event TEXT,status TEXT,is_copy INT,detail TEXT);
            CREATE TABLE pool_codes(code TEXT PRIMARY KEY,gtin TEXT,sn TEXT);
            INSERT INTO scan_events VALUES ('j','2008-01-01 08:00:00',NULL,'printed','COM1','P1','OLD',4,'T1','Batch','002','003','004','{}',0,NULL,'worker1');
            INSERT INTO scan_events VALUES ('bad','2008-01-01 08:55:00',NULL,'rejected','COM2','P2','=User',5,'T2','Batch','','','005',NULL,0,'Ошибка','worker1');
            INSERT INTO scan_events VALUES ('later','2008-01-01 09:00:00',NULL,'rejected','COM2','P2','OLD',4,'T1','Batch','','','006',NULL,0,'Вне периода','worker1');
        """)
        for i,(event,state,copy) in enumerate([("queued","queued",0),("printing","printing",0),("failed","failed",0),
            ("retry","queued",0),("uncertain","uncertain",0),("confirmed","printed",0),("queued","queued",1),("printed","printed",1)]):
            conn.execute("INSERT INTO code_history VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (i+1,"2008-01-01 08:30:00","T1","COM1","P1","OLD","j","x","004",event,state,copy,""))
        start,end=datetime(2008,1,1,8),datetime(2008,1,1,9)
        with patch.object(db,"get_conn",return_value=conn),patch.object(db,"get_node_id",return_value="worker1"):
            data=r.local_events(start,end,"Pskov")
            for seq, time in enumerate(("07:59:59", "08:00:00", "08:59:59", "09:00:00"), start=10):
                conn.execute("INSERT INTO code_history(seq,ts,job_id,event,status,is_copy) VALUES (?,?,?,'printed','printed',0)",
                             (seq, "2008-01-01 " + time, "boundary"))
            shift = r.local_events(start, end, "Pskov")
            self.assertEqual([row["seq"] for row in shift if row["event"] == "printed" and not row["is_copy"]],
                             [12, 11])
            following = r.local_events(end, datetime(2008, 1, 1, 10), "Pskov")
            self.assertEqual([row["seq"] for row in following if row["event"] == "printed"], [13])
        self.assertEqual(len(data),9)
        dialog=PrintReportDialog(None,"Pskov"); self.addCleanup(dialog.close)
        dialog.finish(dialog.generation,("local",start,end,data),"")
        groups=r.grouped(dialog.visible_rows)
        self.assertEqual(sum(row["scans"] for row in groups),2)
        self.assertEqual(sum(row["errors"] for row in groups),2)
        self.assertEqual(sum(row["accepted"] for row in groups),0)
        self.assertEqual(sum(row["confirmed"] for row in groups),1)
        self.assertEqual(sum(row["copies"] for row in groups),1)
        chooser=dialog.selectors["operator"]
        chooser.setCurrentIndex(next(i for i in range(1,chooser.count()) if chooser.itemText(i).startswith("=User")))
        self.assertEqual([row["event"] for row in dialog.visible_rows],["rejected"])
        with tempfile.TemporaryDirectory() as f:
            path=Path(f)/"report.csv"
            from PySide6.QtWidgets import QFileDialog
            with patch.object(QFileDialog,"getSaveFileName",return_value=(str(path),"")): dialog.save.click()
            with path.open(encoding="utf-8-sig",newline="") as h: lines=list(csv.reader(h,delimiter=";"))
            detail=lines[lines.index(list(r.DETAIL_LABELS))+1:]
            self.assertEqual(len(detail),1)
            self.assertIn("'=User",detail[0]);self.assertIn("Ошибка",detail[0])
        dialog.start.setDate(dialog.start.date().addDays(-1))
        self.assertFalse(dialog.save.isEnabled())

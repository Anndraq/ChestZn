"""Functional ODBC boundary: NOCOUNT, extra result sets, failure rollback and build identity."""
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch


class RowCounts(unittest.TestCase):
    def test_use_named_result_from_sql_instead_of_driver_rowcount(self):
        from mssql import MSSQLManager
        class Cursor:
            rowcount = -1
            def __init__(self): self.i = 0
            def execute(self,sql,*args):
                self.sql,self.args=sql,args
            @property
            def description(self):return [None,[("trigger_result",)],[("dotmark_rows_affected",)]][self.i]
            def nextset(self):self.i+=1;return self.i<=2
            def fetchone(self):return (2,)
        c=Cursor()
        self.assertEqual(MSSQLManager._updated_rows(c,"UPDATE dbo.F SET a=?",3),2)
        self.assertIn("; SELECT @@ROWCOUNT",c.sql)
        self.assertEqual(c.args,(3,))

    def test_no_reply_is_not_not_found(self):
        from mssql import MSSQLManager
        conn=Mock(); cur=conn.cursor.return_value;cur.description=None;cur.nextset.return_value=False
        manager=MSSQLManager({})
        with patch.object(manager,"connect",return_value=conn), self.assertRaisesRegex(RuntimeError,"не подтвердил"):
            manager.export_code_statuses({"is_printed_col":"used"},"dbo.F",[{"code":"test"}])
        conn.rollback.assert_called_once();conn.close.assert_called_once();conn.commit.assert_not_called()

    def test_engine_and_compatibility_diagnostic_only_reads(self):
        from mssql import MSSQLManager
        for version,t in [("10.0.6547.0","2008"),("10.50.6542.0","2008 R2")]:
            conn=Mock();c=conn.cursor.return_value;c.execute.return_value.fetchone.return_value=(version,100)
            manager=MSSQLManager({})
            with patch.object(manager,"connect",return_value=conn):ok,msg=manager.test_connection()
            self.assertTrue(ok)
            self.assertIn("SQL Server "+t+" ·",msg);self.assertIn("100",msg)
            self.assertIn("SELECT",c.execute.call_args.args[0]);conn.close.assert_called_once()


class HistoryMigrationTests(unittest.TestCase):
    def setUp(self):
        from mssql import MSSQLManager
        self.manager = MSSQLManager({})
        self.conn = MagicMock()
        self.cursor = self.conn.cursor.return_value
        self.cursor.execute.return_value = self.cursor
        self.point = "Я" * 120
        self.node = "a" * 32
        connection = patch.object(self.manager, "connect", return_value=self.conn)
        connection.start()
        self.addCleanup(connection.stop)

    def test_upgrade_narrow_assignment_and_rejected_point_columns(self):
        self.cursor.fetchone.side_effect = [(0,), (None,), (1,), (0,)]
        self.cursor.fetchall.return_value = [SimpleNamespace(digest=b"x" * 32)]
        self.manager.assign_supplier_batch(1, self.node, 1, point_id=self.point)
        statements = "\n".join(call.args[0] for call in self.cursor.execute.call_args_list)
        for table in ("DotmarkCodeAllocations", "DotmarkPostOrders"):
            self.assertIn(f"ALTER TABLE dbo.{table} ALTER COLUMN point_id nvarchar(120)", statements)
        self.assertEqual(self.cursor.executemany.call_args.args[1][0][-1], self.point)

        self.cursor.reset_mock()
        # The previous schema already has printer and operator_id. Only point is short.
        self.cursor.fetchone.side_effect = [(1,), (128, 512, 8), (0,)]
        event = dict(seq=1, batch_id=1, code="sample", ts="2026-01-01 08:00:00", point=self.point)
        self.manager._save_rejected_scans(self.cursor, self.node, "Test", [event])
        statements = [call.args[0] for call in self.cursor.execute.call_args_list]
        self.assertIn("sp_getapplock", statements[2])
        self.assertIn("ALTER COLUMN point nvarchar(120)", statements[3])
        self.assertIn(self.point, self.cursor.executemany.call_args.args[1][0])

    def test_history_uses_recorded_point_and_printer_when_present(self):
        batch = SimpleNamespace(title="A", source_name="test", point="", imported_at=None, printed_at=None)
        for available in (True, False):
            with self.subTest(available=available), patch.object(self.manager, "_stock_select", return_value="stock"):
                length = 240 if available else None
                point = self.point if available else None
                allocation = SimpleNamespace(node_id=self.node, pc_name=None, allocated_at=None, point_id=point)
                self.cursor.fetchone.side_effect = [batch, (1,), (8, 256, length), allocation, (None,)]
                history = self.manager.supplier_code_history("sample")
                self.assertEqual(history[1]["point"], point)
                query = self.cursor.execute.call_args_list[-2].args[0]
                self.assertIn("point_id FROM", query)
                self.assertEqual("NULL AS point_id" in query, not available)

                self.cursor.fetchone.side_effect = [(None,), (1,), (length,)]
                self.cursor.description = [("ts",), ("printer",)]
                self.manager.supplier_batch_scans(1)
                select = self.cursor.execute.call_args.args[0]
                self.assertIn("scanner,printer," if available else "scanner,NULL AS printer,", select)

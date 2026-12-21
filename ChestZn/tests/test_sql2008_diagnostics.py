"""Functional ODBC boundary: NOCOUNT, extra result sets, failure rollback and build identity."""
import unittest
from unittest.mock import Mock, patch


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

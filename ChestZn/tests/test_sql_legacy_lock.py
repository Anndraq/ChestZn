"""SQL Server 2008 R2 transaction boundaries. No connection to customer systems."""
import unittest
from unittest.mock import Mock, patch


class LegacyLocks(unittest.TestCase):
    def test_import_aborts_before_schema_or_import_when_lock_denied(self):
        from mssql import MSSQLManager
        manager = MSSQLManager({})
        record = {"code": "test-code", "gtin": "00000000000000", "sn": "T1"}
        for reply in (None, (-1,), (-2,), (-3,), (-999,), (None,)):
            with self.subTest(reply=reply):
                conn = Mock()
                cur = conn.cursor.return_value
                cur.execute.return_value.fetchone.return_value = reply
                with patch.object(manager, "connect", return_value=conn), self.assertRaises(RuntimeError):
                    manager.import_supplier_batch([record], title="Test", source_name="Test.xlsx", point="")
                conn.rollback.assert_called_once()
                conn.commit.assert_not_called()
                cur.execute.assert_called_once()
                sql, resource = cur.execute.call_args.args
                self.assertIn("@LockOwner='Transaction'", sql)
                self.assertIn("BEGIN TRANSACTION", sql)
                self.assertNotIn("CREATE TABLE", sql)
                self.assertEqual(resource, "Dotmark.SupplierImport")

    def test_granted_after_wait(self):
        from mssql import MSSQLManager
        cur = Mock()
        cur.execute.return_value.fetchone.return_value = (1,)
        MSSQLManager._transaction_lock(cur, "Dotmark.CodeHistory")

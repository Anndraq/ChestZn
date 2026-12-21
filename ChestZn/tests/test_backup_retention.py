"""Exercise local backups and re-import against disposable profiles."""
import os
from datetime import datetime, timedelta
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


class BackupRetentionTests(unittest.TestCase):
    def exercise(self, scenario):
        with tempfile.TemporaryDirectory(prefix="dotmark-retention-") as folder:
            result = subprocess.run(
                [sys.executable, "-B", __file__, scenario, folder], cwd=ROOT,
                env=dict(os.environ, APPDATA=folder, LOCALAPPDATA=folder, PYTHONIOENCODING="utf-8"),
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_old_printed_code_never_becomes_free_after_importing_same_sheet(self):
        self.exercise("reimport")

    def test_failed_replacement_leaves_last_verified_old_copy(self):
        self.exercise("rotation")

    def test_backup_names_distinct_at_same_instant(self):
        self.exercise("naming")


def reimport(profile, db, backup):
    from openpyxl import Workbook
    from store import Store

    fixture = profile / "fixture.xlsx"
    gtin = "04612345678901"
    code = "(01)" + gtin + "(21)SYNTHETIC1234"
    workbook = Workbook()
    workbook.active.append(["GTIN", "Код маркировки"])
    workbook.active.append([gtin, code])
    workbook.save(fixture)
    workbook.close()

    store = Store()
    result = store.import_codes_from_file(str(fixture), "TEST-POINT")
    assert result["ok"] and result["added"] == 1, result
    with db.get_conn() as conn:
        conn.execute("UPDATE pool_codes SET used=1,printed=1,printed_at='2000-01-01 00:00:00' WHERE code=?",
                     (code,))
        conn.execute("CREATE TABLE scanner_stats(id INTEGER PRIMARY KEY, date_str TEXT NOT NULL)")
        conn.executemany("INSERT INTO scanner_stats(id,date_str) VALUES (?,?)",
                         [(1, "2000-01-01"), (2, datetime.now().strftime("%Y-%m-%d"))])

    before = store.import_codes_from_file(str(fixture), "TEST-POINT")
    assert before["added"] == 0 and before["skipped"] == 1, before
    purged = backup.purge_old_db_records()
    assert purged["ok"] and purged["deleted_stats"] == 1, purged
    after = store.import_codes_from_file(str(fixture), "TEST-POINT")
    assert after["added"] == 0 and after["skipped"] == 1, after
    with db.get_conn() as conn:
        assert tuple(conn.execute("SELECT used,printed FROM pool_codes WHERE code=?", (code,)).fetchone()) == (1, 1)
        assert [row[0] for row in conn.execute("SELECT id FROM scanner_stats")] == [2]


def rotation(profile, db, backup):
    db.init_db()
    created = backup.create_backup()
    assert created["ok"], created
    good = Path(created["path"])
    damaged = good.with_name("chestzn_damaged_test.db")
    damaged.write_bytes(b"1234 unusable SQLite")
    old = datetime.now() - timedelta(days=220)
    later = old + timedelta(days=10)
    os.utime(good, (old.timestamp(), old.timestamp()))
    os.utime(damaged, (later.timestamp(), later.timestamp()))

    with patch.object(backup, "_save_snapshot", side_effect=OSError("temporary lack of space")) as save:
        result = backup.auto_backup_if_needed()
        assert result is not None and not result["ok"] and save.called, result
    assert good.is_file(), "A failed backup removed the last recoverable copy"

    # A corrupt file newer than 14 days cannot suppress creation of a good copy.
    now = datetime.now().timestamp()
    os.utime(damaged, (now, now))
    result = backup.auto_backup_if_needed()
    assert result is not None and result["ok"], result
    assert Path(result["path"]).is_file()
    assert not good.exists(), "Expiry should still apply after successful verified replacement"


def naming(profile, db, backup):
    with patch.object(backup, "datetime", wraps=datetime) as clock:
        clock.now.return_value = datetime(2026, 1, 1, 12)
        assert backup.make_backup_path() != backup.make_backup_path()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        unittest.main()
    else:
        sys.path.insert(0, str(ROOT))
        import backup
        import crypto
        import db

        scenario, folder = sys.argv[1:]
        profile = Path(folder)
        assert db.APP_DIR.parent == profile and backup.BACKUP_DIR.is_relative_to(profile)
        # The cloud fixture is not a Windows installation: keep the application DPAPI
        # policy intact and supply the isolated test database with an in-memory key.
        key = crypto.generate_key()
        with patch.object(db, "get_or_create_key", return_value=key), patch.object(
            crypto, "get_or_create_key", return_value=key
        ):
            try:
                {"reimport": reimport, "rotation": rotation, "naming": naming}[scenario](profile, db, backup)
            finally:
                db.close_all_connections()

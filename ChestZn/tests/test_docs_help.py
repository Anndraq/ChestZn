"""Offline help and Windows print diagnostics. No user profile, queues or hardware."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import docs_helper as helpmod


class OfflineHelpTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.installed = self.base / "Папка с пробелами" / "docs"
        self.bundled = self.base / "bundle" / "docs"
        self.cache = self.base / "profile" / "docs"
        for p in (self.installed, self.bundled, self.cache):
            p.mkdir(parents=True)
        patches = (
            patch.object(helpmod, "DOCS_DIR", self.cache),
            patch.object(sys, "executable", str(self.installed.parent / "Dotmark.exe")),
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "_MEIPASS", str(self.bundled.parent), create=True),
        )
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

    def test_source_priority_filter_and_preserve_user_notes(self):
        for path, content in [
                (self.bundled / "printer.md", "old"), (self.installed / "printer.md", "new"),
                (self.bundled / "database.md", "embedded"), (self.installed / "notes.txt", "help"),
                (self.installed / "install.bat", "do not copy"),
                (self.installed / "requirements.txt", "build input"),
                (self.cache / "личное.txt", "do not delete")]:
            path.write_text(content, encoding="utf-8")
        self.assertEqual(helpmod.ensure_docs_copied(), self.cache)
        self.assertEqual({p.name for p in self.cache.iterdir()},
                         {"printer.md", "database.md", "notes.txt", "личное.txt"})
        before = (self.cache / "printer.md").stat().st_mtime_ns
        helpmod.ensure_docs_copied()
        self.assertEqual((self.cache / "printer.md").stat().st_mtime_ns, before)
        self.assertEqual((self.cache / "printer.md").read_text(encoding="utf-8"), "new")

    def test_launch_reports_browser_failure(self):
        with patch.object(helpmod.webbrowser, "open", return_value=False):
            self.assertFalse(helpmod.open_url("https://example.invalid"))

    def test_pdf_guide_is_copied_with_working_contents_and_readable_labels(self):
        from PySide6.QtCore import QModelIndex
        from PySide6.QtPdf import QPdfDocument, QPdfLinkModel
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication([])
        root = Path(__file__).resolve().parents[1]
        name = helpmod.MANUAL_PDF
        for manifest in (root / "ChestZn.spec", root / "docs/setup_inno.iss"):
            self.assertIn(name, manifest.read_text(encoding="utf-8-sig"))
        shutil.copyfile(root / "docs" / name, self.bundled / name)
        (self.installed / "other.pdf").write_bytes(b"unrelated")
        helpmod.ensure_docs_copied()
        self.assertFalse((self.cache / "other.pdf").exists())
        pdf = QPdfDocument()
        self.addCleanup(pdf.close)
        self.assertEqual(pdf.load(str(self.cache / name)), QPdfDocument.Error.None_)
        self.assertEqual(pdf.pageCount(), 10)
        links = QPdfLinkModel()
        links.setDocument(pdf)
        links.setPage(0)
        app.processEvents()
        pages = [links.data(links.index(i, 0), QPdfLinkModel.Role.Page.value)
                 for i in range(links.rowCount(QModelIndex()))]
        self.assertEqual(pages, list(range(1, 10)))
        for i in pages:
            self.assertIn(f"РАЗДЕЛ {i:02}", pdf.getAllText(i).text())
        self.assertIn("+ Поле", " ".join(pdf.getAllText(5).text().split()))
        self.assertIn("Повтор печати → Задания печати", " ".join(pdf.getAllText(7).text().split()))

    def test_first_click_before_background_copy_and_restricted_names(self):
        (self.installed / "printer.md").write_text("правки", encoding="utf-8")
        with patch.object(os, "startfile", create=True) as openfile:
            self.assertTrue(helpmod.open_doc("printer.md"))
            self.assertEqual((self.cache / "printer.md").read_text(encoding="utf-8"), "правки")
            openfile.assert_called_once_with(str(self.cache / "printer.md"))
            for name in ("../printer.md", r"..\printer.md", "install.bat", "requirements.txt"):
                self.assertFalse(helpmod.open_doc(name))
            self.assertEqual(openfile.call_count, 1)

    def test_unreadable_installed_directory_uses_bundle(self):
        (self.bundled / "printer.md").write_text("embedded copy", encoding="utf-8")
        iterdir = Path.iterdir

        def list_directory(path):
            if path == self.installed:
                raise PermissionError("cannot list installed guides")
            return iterdir(path)

        with patch.object(Path, "iterdir", list_directory), patch.object(os, "startfile", create=True) as openfile:
            self.assertTrue(helpmod.open_doc("printer.md"))
            openfile.assert_called_once_with(str(self.cache / "printer.md"))
        self.assertEqual((self.cache / "printer.md").read_text(encoding="utf-8"), "embedded copy")

    def test_unreadable_installed_file_uses_bundle(self):
        installed = self.installed / "printer.md"
        installed.write_text("installed copy", encoding="utf-8")
        (self.bundled / "printer.md").write_text("embedded copy", encoding="utf-8")
        read_bytes = Path.read_bytes

        def read_file(path):
            if path == installed:
                raise PermissionError("cannot read installed guide")
            return read_bytes(path)

        with patch.object(Path, "read_bytes", read_file):
            self.assertEqual(helpmod.ensure_docs_copied(), self.cache)
        self.assertEqual((self.cache / "printer.md").read_text(encoding="utf-8"), "embedded copy")

    def test_readonly_cache_and_no_markdown_association(self):
        src = self.installed / "printer.md"
        src.write_text("help", encoding="utf-8")
        failure = OSError("no file association")
        failure.winerror = 1155
        with patch.object(helpmod, "_copy_guide", side_effect=PermissionError), \
             patch.dict(os.environ, {"SystemRoot": r"C:\Windows"}), \
             patch.object(os, "startfile", side_effect=failure, create=True), \
             patch.object(subprocess, "Popen") as opened:
            self.assertTrue(helpmod.open_doc("printer.md"))
            self.assertEqual(opened.call_args[0][0][-1], str(src))
            self.assertEqual(Path(opened.call_args[0][0][0]).name, "notepad.exe")


@unittest.skipUnless(os.name == "nt", "diagnostic targets Windows PowerShell")
class PrintDiagnosticTests(unittest.TestCase):
    script = Path(__file__).resolve().parents[1] / "support" / "check-printing.ps1"

    @classmethod
    def setUpClass(cls):
        # Respect machine policy. Use an already available host that permits local
        # scripts; never set ExecutionPolicy or relax restrictions for the tests.
        system = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        for host in (str(system), shutil.which("pwsh")):
            if not host:
                continue
            policy = subprocess.run([host, "-NoProfile", "-NonInteractive", "-Command", "Get-ExecutionPolicy"],
                                    capture_output=True, encoding='ascii', errors='replace', timeout=20)
            if policy.returncode == 0 and policy.stdout.strip() in ("RemoteSigned", "Unrestricted", "Bypass"):
                cls.exe = host
                break
        else:
            raise unittest.SkipTest("no installed PowerShell host permits local unsigned scripts")

    def run_case(self, body):
        # All device-facing commands replaced. Read no live spooler/driver state.
        cmd = (
            "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false);"
            "function Get-Service {[pscustomobject]@{Status='Running'}};"
            "function Get-Printer {throw 'unexpected call'};"
            "function Get-CimInstance {throw 'unexpected call'};"
            + body + "; & $env:DOTMARK_SCRIPT; exit $LASTEXITCODE")

        run = subprocess.run([self.exe, "-NoProfile", "-NonInteractive", "-Command", cmd],
                             env=dict(os.environ, DOTMARK_SCRIPT=str(self.script)),
                             capture_output=True, encoding="utf-8", errors="replace", timeout=20)
        return run.returncode, run.stdout + run.stderr

    def test_service_and_queue(self):
        code, out = self.run_case("function Get-Printer {"
                                  "[pscustomobject]@{Name='Test Zebra';DriverName='MOCK';PrinterStatus='Normal'}}")
        self.assertEqual(code, 0, out)
        self.assertIn("Test Zebra", out)
        self.assertIn("MOCK", out)

    def test_no_queues_or_stopped_service(self):
        code, out = self.run_case("function Get-Printer {}; function Get-Service {"
                                  "[pscustomobject]@{Status='Stopped'}}")
        self.assertEqual(code, 1, out)
        self.assertIn("Stopped", out)
        self.assertIn("не найдены", out)

    def test_missing_module_uses_readonly_cim_and_unsupported_is_not_no_devices(self):
        code, out = self.run_case("function Get-Command {}; function Get-CimInstance {"
                                  "[pscustomobject]@{Name='Test CIM';DriverName='TEST';WorkOffline=$true}}")
        self.assertEqual(code, 0, out)
        self.assertIn("Test CIM", out)
        self.assertIn("Автономная очередь", out)
        code, out = self.run_case("function Get-Printer {throw 'denied'}")
        self.assertEqual(code, 2, out)
        self.assertIn("Не удалось прочитать", out)

"""Regression tests for bounded technical log preview; no live logs or database."""
from io import BytesIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from logger import LOG_PREVIEW_BYTES, read_log_tail


class LogTailTests(TestCase):
    def preview(self, data, **filters):
        reads = []

        class MeasuredStream(BytesIO):
            def read(self, size=-1):
                if not 0 <= size <= LOG_PREVIEW_BYTES:
                    raise AssertionError("an unbounded log read was requested")
                reads.append(size)
                return super().read(size)

        with patch.object(Path, "open", return_value=MeasuredStream(data)):
            result = read_log_tail("not-a-real-log", **filters)
        self.assertLessEqual(sum(reads), LOG_PREVIEW_BYTES + 1)
        return result

    def test_small_utf8_log_reads_first_line_and_unterminated_last(self):
        data = (
            "2026-12-18 12:00:01 INFO [app] \u041d\u0430\u0447\u0430\u043b\u043e\r\n"
            "2026-12-18 12:00:02 ERROR [app] end"
        ).encode("utf-8-sig")
        entries, size, clipped = self.preview(data)
        self.assertEqual(size, len(data))
        self.assertFalse(clipped)
        self.assertEqual([row[3] for row in entries], ["end", "\u041d\u0430\u0447\u0430\u043b\u043e"])

    def test_large_log_filters_only_the_byte_window(self):
        first = b"2026-12-18 12:00:00 WARNING [app] archived-needle\r\n"
        recent = (
            "2026-12-18 12:00:01 INFO [app] normal\r\n"
            "2026-12-18 12:00:02 CRITICAL [PrinTeR] \u042d\u0442\u0438\u043a\u0435\u0442\u043a\u0430\x1dGS\r\n"
            "2026-12-18 12:00:03 ERROR [app] no-final-newline"
        ).encode("utf-8")
        data = first + "\u044f".encode("utf-8") * (LOG_PREVIEW_BYTES // 2 + 20)
        data += b"x" * (len(recent) % 2) + b"\n" + recent
        self.assertEqual(data[-LOG_PREVIEW_BYTES] & 0b11000000, 0b10000000)
        matches, size, clipped = self.preview(data, level="CRITICAL", search="printer")
        self.assertTrue(clipped)
        self.assertEqual(size, len(data))
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][3], "\u042d\u0442\u0438\u043a\u0435\u0442\u043a\u0430\x1dGS")
        self.assertEqual(self.preview(data, search="archived-needle")[0], [])
        self.assertEqual(self.preview(data, limit=1)[0][0][3], "no-final-newline")

    def test_traceback_is_preserved_and_searchable(self):
        data = (b"2026-12-18 12:00:00 ERROR [app] operation failed\n"
                b"Traceback (most recent call last):\n"
                b"  File \"test.py\", line 12, in check\n"
                b"ValueError: malformed trace sample\n"
                b"2026-12-18 12:00:02 INFO [app] ok\n")
        entries, _, _ = self.preview(data, search="trace sample")
        self.assertEqual(len(entries), 1)
        self.assertIn("test.py", entries[0][3])
        self.assertTrue(entries[0][3].endswith("malformed trace sample"))

    def test_line_start_at_exact_cut_is_not_discarded(self):
        entry = b"2026-12-18 12:00:00 INFO [app] boundary\n"
        data = b"earlier\n" + entry + b"#" * (LOG_PREVIEW_BYTES - len(entry))
        out, _, truncated = self.preview(data)
        self.assertTrue(truncated)
        self.assertEqual(out[0][3], "boundary")

"""Render the often-unpainted Qt header areas against a dark system palette."""
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def check():
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication, QTableWidget
    sys.path.insert(0, str(ROOT))
    import styles

    app = QApplication([])
    palette = app.palette()
    for role in (QPalette.Button, QPalette.Window, QPalette.Base):
        palette.setColor(role, QColor("#393939"))
    app.setPalette(palette)

    for theme, expected in (("light", "#f5f7fb"), ("dark", "#1c293e")):
        app.setStyleSheet(styles.get_qss(theme))
        table = QTableWidget(1, 1)
        table.setHorizontalHeaderLabels(["Example"])
        table.setVerticalHeaderLabels(["1"])
        table.verticalHeader().setFixedWidth(36)
        table.resize(480, 270)
        table.show()
        app.processEvents()
        image = table.grab().toImage()
        horizontal = table.horizontalHeader().geometry()
        vertical = table.verticalHeader().geometry()
        ratio = image.devicePixelRatio()
        positions = {
            "empty after last column": (horizontal.right() - 10, horizontal.center().y()),
            "empty below last row": (vertical.center().x(), vertical.bottom() - 10),
            "top left corner": (vertical.center().x(), horizontal.center().y()),
        }
        for where, (x, y) in positions.items():
            actual = image.pixelColor(int(x * ratio), int(y * ratio)).name()
            assert actual == expected, (theme, where, actual, expected)
        table.close()


class TableThemeTest(unittest.TestCase):
    def test_uncell_header_space_and_corner_use_current_theme(self):
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve()), "--check"], cwd=ROOT,
            env=dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8"),
            capture_output=True, encoding="utf-8", errors="replace", timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__" and sys.argv[1:] == ["--check"]:
    check()

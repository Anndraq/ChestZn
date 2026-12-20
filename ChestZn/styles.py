"""
Централизованные стили Dotmark (styles.py).
Общая компоновка, светлая и тёмная палитры, кэш активной темы.
"""
import os
import json
from pathlib import Path
from string import Template
from typing import Optional

_CURRENT_THEME_CACHE: Optional[str] = None


def get_current_theme(force_reload: bool = False) -> str:
    """Возвращает текущую тему ('dark' или 'light') из кэша в памяти (чтение с диска – только 1 раз)."""
    global _CURRENT_THEME_CACHE
    if _CURRENT_THEME_CACHE is not None and not force_reload:
        return _CURRENT_THEME_CACHE
    try:
        cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
        if cfg_path.exists():
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            _CURRENT_THEME_CACHE = "light" if str(data.get("app_theme", "dark")).lower() == "light" else "dark"
            return _CURRENT_THEME_CACHE
    except Exception:
        pass
    _CURRENT_THEME_CACHE = "dark"
    return _CURRENT_THEME_CACHE


def set_current_theme(theme: str, *, require_save: bool = False) -> str:
    """Меняет оформление в памяти, сохраняя только его ключ в конфиге поста."""
    from PySide6.QtCore import QIODevice, QSaveFile

    global _CURRENT_THEME_CACHE
    norm = "light" if str(theme).lower() == "light" else "dark"
    _CURRENT_THEME_CACHE = norm
    try:
        cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            cfg = {}
        if not isinstance(cfg, dict):
            raise ValueError("Неверный формат настроек поста")
        if cfg.get("app_theme") != norm:
            cfg["app_theme"] = norm
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            # При ошибке чтения, записи или замены исходный конфиг не меняется.
            payload = json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
            out = QSaveFile(str(cfg_path))
            out.setDirectWriteFallback(False)
            if not out.open(QIODevice.WriteOnly):
                raise OSError(out.errorString())
            if out.write(payload) != len(payload):
                out.cancelWriting()
                raise OSError(out.errorString())
            if not out.commit():
                raise OSError(out.errorString())
    except (OSError, ValueError):
        if require_save:
            raise
    return norm


def is_light_theme() -> bool:
    """Быстрая проверка (0 мс, из памяти): активна ли светлая тема."""
    return get_current_theme() == "light"


# Цвета заданы парами: светлая и тёмная тема. Геометрия у обеих тем общая.
_COLORS = {
    "canvas":   ("#f1f4f9", "#0b1120"),
    "panel":    ("#ffffff", "#141e30"),
    "field":    ("#ffffff", "#0e1727"),
    "subtle":   ("#f5f7fb", "#1c293e"),
    "alternate": ("#f9fbfd", "#162237"),
    "line":     ("#dce3ed", "#293850"),
    "rule":     ("#e8edf4", "#223149"),
    "edge":     ("#bdcadd", "#40516c"),
    "thumb":    ("#acbbce", "#485c77"),
    "ink":      ("#13213b", "#eef4ff"),
    "body":     ("#2c405e", "#d2deef"),
    "muted":    ("#526581", "#a3b5cf"),
    "focus":    ("#3169dc", "#71a7ff"),
    "blue":     ("#214fc0", "#8ab7ff"),
    "tint":     ("#e7efff", "#20385f"),
    "wash":     ("#f6f9ff", "#152640"),
    "outline":  ("#a9c3f8", "#3a6096"),
    "selected": ("#dceaff", "#27456e"),
    "green":    ("#006b56", "#60dfbd"),
    "mint":     ("#e4f7ef", "#123b38"),
    "red":      ("#b1283b", "#ff97a3"),
    "rose":     ("#fff0f1", "#3c2332"),
    "amber":    ("#895004", "#ffcc78"),
    "sand":     ("#fff4da", "#392e20"),
}


def set_state(widget, state: str):
    """Обновляем QSS только при смене состояния, а не на каждом опросе."""
    if widget.property("state") != state:
        widget.setProperty("state", state)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()


_QSS = Template("""
QMainWindow, QDialog, QStackedWidget, QStackedWidget > QWidget {
    background: $canvas;
    color: $ink;
    font: 14px 'Segoe UI';
}
QLabel, QPushButton, QLineEdit, QComboBox, QTableView, QHeaderView, QMenu, QTabBar,
QCheckBox, QToolTip, QGroupBox, QSpinBox, QDoubleSpinBox {
    font-family: 'Segoe UI';
    font-size: 14px;
    color: $ink;
}
QLabel#title, QLabel#integrationHeading { font-size: 23px; font-weight: 700; }
QLabel#sectionTitle, QLabel#integrationSubheading { font-size: 15px; font-weight: 600; }
QLabel#subtitle, QLabel#integrationHelp, QLabel#caption, QLabel#metricLabel {
    font-size: 13px;
    color: $muted;
}
QLabel#metricLabel { font-weight: 600; }
QLabel#metric { font-size: 29px; font-weight: 700; }
QLabel#metric[state="accent"] { color: $blue; }
QLabel#metric[state="ok"], QLabel#integrationStatus[state="ok"] { color: $green; }
QLabel#metric[state="err"], QLabel#integrationStatus[state="error"] { color: $red; }
QLabel#metric[state="warn"], QLabel#integrationStatus[state="warning"] { color: $amber; }
QLabel#integrationStatus { color: $muted; font-weight: 600; }
QLabel#badge {
    background: #265ddb; color: white; font-size: 12px; font-weight: 600;
    padding: 3px 10px; border-radius: 10px;
}

/* Верхняя панель и навигация */
QFrame#header, QTabWidget#workspaceTabs, QTabBar#workspaceNav { background: $panel; }
QFrame#noticeStrip { background: $panel; border-top: 1px solid $line; }
QPushButton#themeShortcut { padding: 1px 11px; min-height: 22px; font-size: 13px; }
QLabel#toastMessage { color: $body; background: $field; border: 1px solid $line; border-radius: 6px; padding: 0 10px; font-size: 13px; font-weight: 600; }
QLabel#toastMessage[state="ok"] { color: $green; }
QLabel#toastMessage[state="warn"] { color: $amber; }
QLabel#toastMessage[state="err"] { color: $red; }
QLabel#brand { color: $ink; font-size: 21px; font-weight: 700; }
QLabel#meta { color: $muted; font-size: 12px; }
QLabel#pointBadge { color: $body; font-size: 13px; font-weight: 600; }
QLabel#headerDeviceBadge { color: $body; font-size: 13px; font-weight: 600; }
QLabel#headerDeviceBadge[state="ok"] { color: $green; }
QLabel#headerDeviceBadge[state="warn"] { color: $amber; }
QLabel#headerDeviceBadge[state="err"] { color: $red; }
QTabWidget::pane { border: 1px solid $line; border-radius: 8px; background: $canvas; }
QTabWidget#workspaceTabs::pane { border: none; border-top: 1px solid $line; }
QTabBar::tab {
    border: none; border-bottom: 3px solid transparent; padding: 9px 16px;
    color: $muted; font-weight: 600; font-size: 14px;
}
QTabBar#workspaceNav::tab { padding: 17px 20px 14px; }
QTabBar::tab:hover:!selected { background: $subtle; color: $ink; }
QTabBar::tab:selected { color: $blue; border-bottom: 3px solid $focus; }
QFrame#sidebar { background: $panel; border-right: 1px solid $line; }
QLabel#navSection {
    color: $muted; font-size: 11px; font-weight: 600; letter-spacing: 1px;
    padding: 12px 10px 5px;
}
QPushButton#navBtn {
    background: transparent; border: 1px solid transparent; border-radius: 7px;
    color: $body; text-align: left; font-weight: 500; padding: 0 6px 0 39px;
}
QPushButton#navBtn:hover:!checked { background: $subtle; color: $ink; }
QPushButton#navBtn:checked { background: $tint; color: $blue; font-weight: 600; }
QPushButton#navBtn:focus { border-color: $focus; }
QLabel#navIcon, QLabel#scanIcon {
    font-family: 'Segoe Fluent Icons', 'Segoe MDL2 Assets';
    font-size: 16px; color: $muted;
}
QLabel#sidebarRole {
    color: $body; background: $subtle; font-size: 12px;
    font-weight: 600; padding: 7px; border-radius: 7px;
}
QFrame#warningBanner { background: $sand; border-bottom: 1px solid $line; }
QLabel#bannerIcon, QLabel#bannerLabel {
    background: transparent; color: $amber; font-size: 13px; font-weight: 600;
}
QPushButton#bannerButton { padding: 4px 14px; font-size: 13px; min-height: 20px; }

/* Поля, действия и меню */
QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QSpinBox, QDoubleSpinBox {
    background: $field; color: $ink; border: 1px solid $edge; border-radius: 7px;
    padding: 8px 11px; font-size: 14px; selection-background-color: #255bd6;
    selection-color: white; placeholder-text-color: $muted;
}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QComboBox:focus,
QSpinBox:focus, QDoubleSpinBox:focus { border-color: $focus; }
QLineEdit:disabled, QComboBox:disabled { color: $muted; background: $subtle; }
QComboBox::drop-down { width: 24px; border: none; }
QComboBox::down-arrow, QSpinBox::down-arrow, QDoubleSpinBox::down-arrow {
    image: url("$icons/down.svg"); width: 14px; height: 14px;
}
QSpinBox::up-arrow, QDoubleSpinBox::up-arrow {
    image: url("$icons/up.svg"); width: 14px; height: 14px;
}
QSpinBox, QDoubleSpinBox { padding: 5px 22px 5px 10px; min-height: 24px; }
QSpinBox::up-button, QDoubleSpinBox::up-button,
QSpinBox::down-button, QDoubleSpinBox::down-button {
    width: 18px; border: none; background: transparent;
}
QPushButton {
    background: $panel; color: $body; border: 1px solid $edge;
    font-weight: 600; padding: 8px 15px; border-radius: 7px;
}
QPushButton:hover { background: $subtle; color: $ink; border-color: $thumb; }
QPushButton:checked { background: $tint; color: $blue; border-color: $outline; }
QPushButton:pressed { background: $selected; }
QPushButton:focus { border-color: $focus; }
QPushButton[primary="true"], QPushButton#btn_accent {
    background: #265adb; color: white; border-color: #265adb;
}
QPushButton[primary="true"]:hover, QPushButton#btn_accent:hover {
    background: #194ac1; border-color: #194ac1;
}
QPushButton[primary="true"]:pressed, QPushButton#btn_accent:pressed { background: #173fa3; }
QPushButton#btn_primary { background: #00745e; border-color: #00745e; color: white; }
QPushButton#btn_primary:hover { background: #005f4d; }
QPushButton#btn_danger { background: #bb3042; border-color: #bb3042; color: white; }
QPushButton#btn_danger:hover { background: #a32034; }
QPushButton:disabled, QPushButton[primary="true"]:disabled, QPushButton#btn_accent:disabled,
QPushButton#btn_primary:disabled, QPushButton#btn_danger:disabled {
    color: $muted; background: $subtle; border-color: $line;
}
QMenu, QToolTip, QComboBox QAbstractItemView {
    background: $panel; color: $ink; border: 1px solid $edge;
    selection-background-color: $selected; selection-color: $ink;
}
QMenu { padding: 5px; }
QMenu::item { padding: 7px 22px; border-radius: 5px; }
QMenu::item:selected { background: $selected; color: $ink; }
QMenu::item:disabled { color: $muted; }
QMenu::separator { height: 1px; background: $line; margin: 4px; }
QToolTip { padding: 5px 8px; font-size: 13px; }
QCheckBox { spacing: 8px; font-size: 13px; }
QCheckBox::indicator {
    width: 16px; height: 16px; border-radius: 4px; border: 1px solid $thumb; background: $field;
}
QCheckBox::indicator:hover, QCheckBox:focus::indicator { border-color: $focus; }
QCheckBox::indicator:checked {
    background: #265adb; border-color: #265adb; image: url("$icons/check.svg");
}

QPushButton#recoveryLink {
    background: transparent; border: 1px solid transparent; color: $blue;
    font-size: 12px; text-decoration: underline; padding: 2px 6px;
}
QPushButton#recoveryLink:focus { border-color: $focus; }

/* Таблицы и панели */
QTreeWidget {
    background: $panel; color: $ink; border: 1px solid $line; border-radius: 8px;
}
QTreeWidget::item { padding: 8px 6px; border-bottom: 1px solid $rule; min-height: 26px; }
QTreeWidget::item:selected { background: $selected; color: $ink; }
QTreeWidget::item:hover:!selected { background: $subtle; }
QTreeWidget::branch { background: transparent; }
QTableWidget, QTableView {
    background: $panel; alternate-background-color: $alternate;
    border: 1px solid $line; border-radius: 8px; gridline-color: $rule;
    color: $ink; font-size: 13px; selection-background-color: $selected; selection-color: $ink;
}
/* Qt also paints the area after the last column/row, plus the table corner. */
QHeaderView {
    background: $subtle; border: none;
}
QTableCornerButton::section {
    background: $subtle; border: none; border-bottom: 1px solid $line;
}
QHeaderView::section {
    background: $subtle; color: $body; font-weight: 600; font-size: 13px;
    padding: 6px 8px; border: none; border-bottom: 1px solid $line;
}
QTableView::item { padding: 3px 9px; border-bottom: 1px solid $rule; }
QTableWidget::item:selected, QTableView::item:selected {
    background: $selected; color: $ink; border-bottom: 1px solid $outline;
}
QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; border: none; }
QScrollBar:vertical { background: $subtle; width: 10px; margin: 0; }
QScrollBar::handle:vertical { background: $thumb; border-radius: 5px; min-height: 26px; }
QScrollBar::handle:vertical:hover { background: $muted; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QFrame#card, QFrame#card_interactive, QFrame#kpi, QGroupBox,
QFrame#batchCard, QFrame#lastCard, QFrame#kpiCard, QFrame#postsPanel, QFrame#historyPanel {
    background: $panel; border: 1px solid $line; border-radius: 11px;
}
QFrame#card_interactive:hover { border-color: $focus; background: $subtle; }
QGroupBox { margin-top: 12px; padding: 14px; font-weight: 600; }
QGroupBox::title {
    subcontrol-origin: margin; subcontrol-position: top left;
    left: 12px; padding: 0 6px; color: $muted;
}

/* Настройка макета */
QFrame#templateTools { background: $subtle; border-radius: 8px; }
QFrame#templateTools QLabel { font-size: 13px; color: $body; }
QFrame#templateTools QComboBox, QFrame#templateTools QPushButton {
    padding: 3px 8px; font-size: 13px; border-radius: 6px;
}
QFrame#templateTools QLabel#toolValue {
    background: $field; color: $blue; border: 1px solid $line; border-radius: 6px;
    font-weight: 600;
}
QScrollBar:horizontal { background: $subtle; height: 10px; margin: 0; }
QScrollBar::handle:horizontal { background: $thumb; border-radius: 5px; min-width: 26px; }
QScrollBar::handle:horizontal:hover { background: $muted; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }

/* Рабочее место оператора */
QFrame#headerCard QPushButton, QFrame#batchCard QPushButton {
    padding: 4px 12px; font-size: 13px;
}
QFrame#headerCard QPushButton[state="ok"] { color: $green; }
QFrame#headerCard QPushButton[state="err"] { color: $red; background: $rose; }
QLabel#batchBadge {
    background: $subtle; color: $muted; border-radius: 5px;
    font-size: 12px; font-weight: 600; padding: 0 8px;
}
QLabel#batchBadge[state="active"] { background: $tint; color: $blue; }
QLabel#batchTitle { font-size: 17px; font-weight: 700; }
QLabel#batchCounter { color: $blue; font-size: 14px; font-weight: 600; }
QProgressBar#batchProgress { background: $line; border: none; border-radius: 4px; }
QProgressBar#batchProgress::chunk {
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0,stop:0 #3064eb,stop:1 #4a96fa);
    border-radius: 4px;
}
QPushButton#clearBatch:hover { background: $rose; color: $red; border-color: $red; }
QFrame#statusCard { background: $wash; border: 1px solid $outline; border-radius: 12px; }
QFrame#statusCard[state="success"] { background: $mint; border-color: $green; }
QFrame#statusCard[state="error"] { background: $rose; border-color: $red; }
QLabel#scanIcon {
    color: $blue; background: $tint; border-radius: 9px; font-size: 22px;
}
QLabel#scanTitle { color: $ink; font-size: 20px; font-weight: 700; }
QLabel#scanTitle[state="success"], QLabel#scanIcon[state="success"] { color: $green; }
QLabel#scanTitle[state="error"], QLabel#scanIcon[state="error"] { color: $red; }
QLabel#scanIcon[state="error"], QLabel#scanIcon[state="success"] { background: $panel; }
QLineEdit#scanInput {
    font-size: 17px; padding: 6px 14px; border-radius: 8px; font-weight: 500;
}
QLineEdit#scanInput:focus { border: 2px solid $focus; padding: 5px 13px; }
QPushButton#printLabel { font-size: 16px; font-weight: 600; border-radius: 8px; }
QLabel#codeDetail { color: $muted; font-family: Consolas, monospace; font-size: 13px; }
QFrame#postsPanel QHeaderView::section, QFrame#historyPanel QHeaderView::section { padding: 4px 14px; }
QFrame#postsPanel QTableWidget::item, QFrame#historyPanel QTableWidget::item { padding: 3px 12px; }
QFrame#postsPanel QTableWidget, QFrame#historyPanel QTableWidget {
    background: $panel; border: none; border-radius: 0;
}
""")


def _theme_qss(light: bool) -> str:
    palette = {key: pair[0 if light else 1] for key, pair in _COLORS.items()}
    return _QSS.substitute(palette, icons=Path(__file__).with_name("ui_icons").as_posix())


APP_QSS = _theme_qss(False)
LIGHT_QSS = _theme_qss(True)


def get_qss(theme: Optional[str] = None) -> str:
    """Возвращает QSS-стили в зависимости от выбранной темы и синхронизирует кэш в памяти."""
    global _CURRENT_THEME_CACHE
    if theme is None:
        theme = get_current_theme()
    else:
        _CURRENT_THEME_CACHE = "light" if str(theme).lower() == "light" else "dark"
    return LIGHT_QSS if _CURRENT_THEME_CACHE == "light" else APP_QSS

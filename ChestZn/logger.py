r"""
Логирование ChestZn.
Пишет в %APPDATA%\ChestZn\logs\chestzn.log с ротацией по дням.
При разработке (не .exe) дублирует в консоль.
"""
import logging
import os
import re
import sys
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path


APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
LOG_DIR = APP_DIR / "logs"
LOG_FILE = LOG_DIR / "chestzn.log"

_initialized = False

# The log viewer only reads this recent byte window, even for negative searches.
LOG_PREVIEW_BYTES = 1024 * 1024
_LOG_ENTRY = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+"
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\[([^\]]+)\]\s+(.*)$"
)


def read_log_tail(path, *, limit=500, level="", search=""):
    """Read at most LOG_PREVIEW_BYTES from the active file, newest first."""
    with Path(path).open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        start = max(0, size - LOG_PREVIEW_BYTES)
        starts_on_line = not start
        if start:
            stream.seek(start - 1)
            starts_on_line = stream.read(1) == b"\n"
        else:
            stream.seek(0)
        tail = stream.read(size - start)
    if not starts_on_line:
        tail = tail.partition(b"\n")[2]
    needle = search.strip().casefold()
    result = []
    limit = max(1, min(5000, int(limit)))
    continuation = []
    for line in reversed(tail.decode("utf-8-sig", errors="replace").split("\n")):
        line = line.rstrip("\r")
        match = _LOG_ENTRY.match(line)
        if not match:
            continuation.append(line)
            continue
        ts, severity, module, message = match.groups()
        if continuation and any(row.startswith("Traceback (most recent call last):") for row in continuation):
            message = (message + "\n" + "\n".join(reversed(continuation))).rstrip()
        continuation.clear()
        if level and severity != level:
            continue
        if needle and needle not in message.casefold() and needle not in module.casefold():
            continue
        result.append((ts, severity, module, message))
        if len(result) == limit:
            break
    return result, size, bool(start)



def setup_logging(debug: bool = False):
    """Инициализировать логирование. Вызывать один раз при старте."""
    global _initialized
    if _initialized:
        return

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("chestzn")
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    root.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # --- Файл с ротацией по дням ---
    file_handler = TimedRotatingFileHandler(
        str(LOG_FILE),
        when="midnight",
        interval=1,
        backupCount=30,
        encoding="utf-8",
    )
    file_handler.suffix = "%Y-%m-%d"
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # --- Консоль (только при запуске из Python, не из .exe) ---
    if not getattr(sys, "frozen", False):
        console = logging.StreamHandler()
        console.setFormatter(fmt)
        root.addHandler(console)

    _initialized = True
    root.info("Логирование инициализировано")
    root.info("Файл логов: %s", LOG_FILE)


def get_logger(name: str) -> logging.Logger:
    """Вернуть логгер для модуля. Пример: get_logger('printer')."""
    if not _initialized:
        setup_logging()
    return logging.getLogger(f"chestzn.{name}")


def log_file_path() -> str:
    return str(LOG_FILE)


def log_dir_path() -> str:
    return str(LOG_DIR)
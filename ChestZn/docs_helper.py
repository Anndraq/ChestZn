"""
Работа с документацией ChestZn.
Копирование docs/ в %APPDATA% и открытие файлов.
"""
import os
import subprocess
import tempfile
import sys
import webbrowser
from pathlib import Path, PureWindowsPath


# ---------- Пути ----------
APP_DIR  = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
DOCS_DIR = APP_DIR / "docs"
MANUAL_PDF = "Dotmark_Руководство_по_эксплуатации.pdf"


def _project_docs_dirs():
    """Installer guides take priority over the copy embedded in the executable."""
    if getattr(sys, "frozen", False):
        yield Path(sys.executable).parent / "docs"
        if hasattr(sys, "_MEIPASS"):
            yield Path(sys._MEIPASS) / "docs"
    else:
        yield Path(__file__).parent / "docs"


def _guide_name(name: str) -> bool:
    p = PureWindowsPath(name)
    return (bool(name) and p.name == name and ":" not in name
            and (p.suffix.lower() in {".md", ".txt"} or name.casefold() == MANUAL_PDF.casefold())
            and name.lower() != "requirements.txt" and not name.startswith("."))


def _guides():
    result = {}
    for folder in _project_docs_dirs():
        try:
            if not folder.is_dir():
                continue
            for src in folder.iterdir():
                if _guide_name(src.name) and not src.is_symlink() and src.is_file():
                    result.setdefault(src.name.casefold(), []).append(src)
        except OSError as e:
            print(f"[docs] Не удалось прочитать папку справки: {e}")
    return result


def _read_guide(sources):
    """Choose the first readable version, falling back to the bundled guide."""
    for src in sources:
        try:
            return src, src.read_bytes()
        except OSError as e:
            print(f"[docs] Не удалось прочитать {src.name}: {e}")
    return None


def _copy_guide(src: Path, data: bytes) -> Path:
    target = DOCS_DIR / src.name
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    if target.is_file() and not target.is_symlink() and target.read_bytes() == data:
        return target
    # Background startup copy and the first click on Help can overlap.
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=DOCS_DIR, delete=False) as stream:
            tmp = Path(stream.name)
            stream.write(data)
        tmp.replace(target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    return target


def ensure_docs_copied():
    """Copy text guides and the manual, preserving user notes."""
    for candidates in _guides().values():
        guide = _read_guide(candidates)
        if guide is None:
            continue
        try:
            _copy_guide(*guide)
        except OSError as e:
            print(f"[docs] Не удалось скопировать {guide[0].name}: {e}")
    return DOCS_DIR


def open_doc(name: str) -> bool:
    """Open a guide even before startup copying finishes or without an MD association."""
    if not _guide_name(name):
        return False
    guide = _read_guide(_guides().get(name.casefold(), ()))
    path = DOCS_DIR / name
    if guide is not None:
        try:
            path = _copy_guide(*guide)
        except OSError:
            path = guide[0]
    if path.is_symlink() or not path.is_file():
        print(f"[docs] Файл не найден: {name}")
        return False
    try:
        os.startfile(str(path))
        return True
    except OSError as e:
        if path.suffix.lower() != ".pdf" and getattr(e, "winerror", None) == 1155 and os.environ.get("SystemRoot"):
            notepad = Path(os.environ["SystemRoot"]) / "System32" / "notepad.exe"
            try:
                subprocess.Popen([str(notepad), str(path)])
                return True
            except OSError:
                pass
        print(f"[docs] Не удалось открыть {name}: {e}")
        return False


def open_docs_folder() -> bool:
    """Открыть папку с документацией в проводнике."""
    try:
        DOCS_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(DOCS_DIR))
        return True
    except Exception as e:
        print(f"[docs] не удалось открыть папку: {e}")
        return False


def open_url(url: str) -> bool:
    """Открыть URL в браузере по умолчанию."""
    try:
        return bool(webbrowser.open(url))
    except Exception as e:
        print(f"[docs] не удалось открыть URL: {e}")
        return False


def open_app_folder() -> bool:
    """Открыть папку %APPDATA%\\ChestZn\\ в проводнике."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(APP_DIR))
        return True
    except Exception as e:
        print(f"[docs] не удалось открыть папку приложения: {e}")
        return False


# ---------- Тест из командной строки ----------
if __name__ == "__main__":
    print("=== docs_helper ===")
    print(f"APP_DIR:  {APP_DIR}")
    print(f"DOCS_DIR: {DOCS_DIR}")
    print()

    print("Копируем docs/...")
    ensure_docs_copied()

    print()
    print("Файлы в %APPDATA%\\ChestZn\\docs\\:")
    if DOCS_DIR.exists():
        for f in sorted(DOCS_DIR.iterdir()):
            size = f.stat().st_size
            print(f"  {f.name:25} {size:>6} байт")
    print()

    print("Все доступные функции:")
    print("  ensure_docs_copied()  — скопировать docs/ в APPDATA")
    print("  open_doc('name.md')   — открыть файл руководства")
    print("  open_docs_folder()    — открыть папку docs")
    print("  open_app_folder()     — открыть папку ChestZn")
    print("  open_url('https://')  — открыть ссылку в браузере")

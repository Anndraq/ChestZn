# -*- mode: python ; coding: utf-8 -*-
"""
Dotmark (ChestZn) — PyInstaller Spec файл для сборки единого исполняемого файла Dotmark.exe
Сборка:
    pyinstaller ChestZn.spec
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, SPECPATH)
from release_build import check_environment, check_sqlcipher, version_resource

check_environment()
check_sqlcipher()
block_cipher = None

# Let PyInstaller's Qt hooks collect transitive Qt libraries, platform, image,
# style and printing plugins, and translations for the modules actually used.
# QtSvg is explicit because the QSS references SVG files without a Python import.
hidden_imports = [
    'win32print',
    'win32api',
    'win32con',
    'win32crypt',
    'serial',
    'serial.tools.list_ports',
    'pyodbc',
    'openpyxl',
    'sqlite3',
    'json',
    'socket',
    're',
    'ctypes',
    'logging',
    'pathlib',
    'datetime',
    'shutil',
    'tempfile',
    'concurrent.futures',
    'PySide6.QtCore',
    'PySide6.QtGui',
    'PySide6.QtWidgets',
    'PySide6.QtNetwork',
    'PySide6.QtPrintSupport',
    'PySide6.QtSvg',
]

hidden_imports += ['sqlcipher3', 'sqlcipher3.dbapi2', 'cryptography']

asset_files = [('ui_icons', 'ui_icons')]
for asset in ('app.ico', 'logo.png', 'brand_header.png', 'installer_banner.png'):
    if os.path.exists(asset):
        asset_files.append((asset, '.'))

# Embed only operator-facing manuals, never developer audits or local data.
guide_names = (
    'README.md', 'requirements.md', 'install-gs.md', 'admin.md', 'operator.md', 'printer.md',
    'problems.md', 'database.md', 'backup.md', 'network-upgrade.md', 'Dotmark_Руководство_по_эксплуатации.pdf',
)
for name in guide_names:
    guide = Path('docs') / name
    if guide.is_file():
        asset_files.append((str(guide), 'docs'))

datas = asset_files
binaries = []

a = Analysis(
    ['main.py'],
    pathex=['.'],
    binaries=binaries,
    datas=datas,
    hiddenimports=hidden_imports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'scipy', 'numpy', 'test', 'unittest'],
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    [],
    name='Dotmark',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    uac_admin=False,
    version=version_resource(),
    icon='app.ico',
)

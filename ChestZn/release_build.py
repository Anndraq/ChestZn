"""Build a Windows x64 artifact with pinned tools, version metadata and provenance."""

import argparse
import ast
from contextlib import closing
from hashlib import sha256
from importlib import metadata
import json
import platform
from pathlib import Path
import re
import sqlite3
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
SUPPORTED_PYTHON = {(3, 9), (3, 13)}
MANIFEST = "Dotmark.build.json"


def app_version():
    for node in ast.parse((ROOT / "main.py").read_text(encoding="utf-8-sig")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "APP_VERSION" for target in node.targets
        ):
            version = ast.literal_eval(node.value)
            if isinstance(version, str) and re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){1,3}", version):
                parts = tuple(map(int, version.split(".")))
                if max(parts) <= 65535:
                    return version, parts + (0,) * (4 - len(parts))
    raise RuntimeError("main.py must define a numeric APP_VERSION containing two to four PE components")


def check_environment():
    if (
        sys.platform != "win32"
        or struct.calcsize("P") != 8
        or platform.machine().lower() not in {"amd64", "x86_64"}
        or platform.python_implementation() != "CPython"
        or sys.version_info[:2] not in SUPPORTED_PYTHON
    ):
        raise RuntimeError("Release profile requires 64-bit Windows x64 CPython 3.13 (default) or 3.9 (legacy).")
    if sys.version_info[:2] == (3, 9) and sys.version_info[:3] != (3, 9, 13):
        raise RuntimeError("The legacy v1.0 profile uses CPython 3.9.13 x64.")
    from packaging.requirements import Requirement

    pins = {}
    for line in (ROOT / "requirements-release.txt").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "--")):
            continue
        requirement = Requirement(line)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        try:
            actual = metadata.version(requirement.name)
        except metadata.PackageNotFoundError as exc:
            raise RuntimeError(f"Install requirements-release.txt: missing {requirement.name}.") from exc
        if actual not in requirement.specifier:
            raise RuntimeError(f"Release dependency mismatch: {requirement}; installed {actual}.")
        pins[requirement.name] = actual
    return pins


def check_sqlcipher():
    """Verify real SQLCipher file creation and reopening with a temporary test key."""
    from sqlcipher3 import dbapi2

    with TemporaryDirectory(prefix="Dotmark-CipherCheck-") as temp:
        path = Path(temp) / "disposable.db"
        key = 'PRAGMA key = "dotmark-build-test-fixture"'
        with closing(dbapi2.connect(str(path))) as con:
            con.execute(key)
            result = con.execute("PRAGMA cipher_version").fetchone()
            if not result or not result[0]:
                raise RuntimeError("The release environment has no working SQLCipher.")
            con.execute("CREATE TABLE sample(value INTEGER NOT NULL)")
            con.execute("INSERT INTO sample VALUES (17)")
            con.commit()
        with path.open("rb") as source:
            if source.read(16) == b"SQLite format 3\0":
                raise RuntimeError("SQLCipher unexpectedly produced an ordinary SQLite database.")
        with closing(dbapi2.connect(str(path))) as con:
            con.execute(key)
            if con.execute("SELECT value FROM sample").fetchone() != (17,):
                raise RuntimeError("The disposable encrypted database could not be reopened.")
        with closing(sqlite3.connect(str(path))) as unkeyed:
            try:
                unkeyed.execute("SELECT value FROM sample").fetchone()
            except sqlite3.DatabaseError:
                pass
            else:
                raise RuntimeError("Standard SQLite can read the disposable encrypted database.")
    return str(result[0])


def version_resource():
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo,
    )

    version, parts = app_version()
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=parts, prodvers=parts, mask=0x3F, flags=0,
                          OS=0x40004, fileType=1, subtype=0, date=(0, 0)),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("FileDescription", "Dotmark"),
                StringStruct("ProductName", "Dotmark"),
                StringStruct("OriginalFilename", "Dotmark.exe"),
                StringStruct("FileVersion", version),
                StringStruct("ProductVersion", version),
            ])]),
            VarFileInfo([VarStruct("Translation", [1033, 1200])]),
        ],
    )


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True, encoding="utf-8").strip()


def clean_commit():
    if git("status", "--porcelain", "--untracked-files=normal"):
        raise RuntimeError("A release must be built from a clean, committed checkout.")
    return git("rev-parse", "HEAD")


def hash_file(path):
    digest = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def check_artifact(path):
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(path))
    has_native = any(name.replace("\\", "/").startswith("sqlcipher3/_sqlite3")
                     and name.lower().endswith(".pyd") for name in archive.toc)
    modules = archive.open_embedded_archive("PYZ.pyz").toc
    if not has_native or "sqlcipher3.dbapi2" not in modules:
        raise RuntimeError("Expected SQLCipher package and native module are not in Dotmark.exe.")



def sign_artifact(path, tool, thumbprint, timestamp):
    """Optional publisher operation; uses a certificate already configured in the OS."""
    from urllib.parse import urlsplit

    if tool.name.lower() != "signtool.exe" or not tool.is_file():
        raise RuntimeError("Specify the installed Windows SDK signtool.exe.")
    if not re.fullmatch(r"[A-Fa-f0-9]{40}", thumbprint):
        raise RuntimeError("Use an explicit Windows certificate-store thumbprint.")
    endpoint = urlsplit(timestamp)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password:
        raise RuntimeError("Use a trusted HTTPS RFC 3161 timestamp service.")
    subprocess.run([str(tool.resolve()), "sign", "/sha1", thumbprint, "/fd", "SHA256",
                    "/tr", timestamp, "/td", "SHA256", str(path)], check=True)
    subprocess.run([str(tool.resolve()), "verify", "/pa", "/tw", str(path)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, help="New output directory outside this repository")
    parser.add_argument("--check", action="store_true", help="Verify the pinned environment and disposable database only")
    parser.add_argument("--sign-tool", type=Path, help="Explicit Windows SDK signtool.exe for publisher builds only")
    parser.add_argument("--cert-thumbprint")
    parser.add_argument("--timestamp-url")
    args = parser.parse_args()
    signing = (args.sign_tool, args.cert_thumbprint, args.timestamp_url)
    if any(signing) and (args.check or not all(signing)):
        parser.error("publisher signing requires --stage and all three signing options")
    if bool(args.stage) == args.check:
        parser.error("choose exactly one of --stage or --check")
    pins = check_environment()
    cipher = check_sqlcipher()
    version, _ = app_version()
    if args.check:
        print(f"Dotmark {version}: CPython {platform.python_version()}, SQLCipher {cipher}")
        return
    stage = args.stage.resolve()
    if stage.is_relative_to(ROOT.parent):
        raise RuntimeError("Use a new staging directory outside this repository.")
    revision = clean_commit()
    stage.mkdir(parents=True, exist_ok=False)
    work = stage / "work"
    dist = stage / "dist"
    subprocess.run(
        [sys.executable, "-B", "-m", "PyInstaller", "--noconfirm", "--clean",
         "--distpath", str(dist), "--workpath", str(work), "ChestZn.spec"],
        cwd=ROOT, check=True,
    )
    exe = dist / "Dotmark.exe"
    if clean_commit() != revision:
        raise RuntimeError("Checkout changed during build; the artifact is not releasable.")
    check_artifact(exe)
    if all(signing):
        sign_artifact(exe, *signing)
    payload = {
        "schema": 1, "name": exe.name, "version": version, "commit": revision,
        "size": exe.stat().st_size, "sha256": hash_file(exe), "python": platform.python_version(),
        "platform": "windows-x64", "sqlcipher": cipher, "packages": pins,
    }
    (dist / MANIFEST).write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(exe)
    print(dist / MANIFEST)


if __name__ == "__main__":
    main()

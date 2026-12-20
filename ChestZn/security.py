"""
Безопасность окружения ChestZn.

Диагностика прав NTFS на локальную папку профиля. Проверка корня не заменяет аудит дочерних файлов.
"""
import os
import subprocess
from pathlib import Path

from logger import get_logger

log = get_logger("security")


APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"


def _run_icacls(args: list) -> tuple:
    """Запустить icacls. Возвращает (success, stdout, stderr)."""
    try:
        result = subprocess.run(
            ["icacls"] + args,
            capture_output=True,
            text=True,
            timeout=30,
            encoding="cp866",  # русская кодировка Windows-консоли
            errors="replace",
        )
        return (result.returncode == 0, result.stdout, result.stderr)
    except Exception as e:
        return (False, "", str(e))


def _get_current_user() -> str:
    """
    Вернуть имя текущего Windows-пользователя в формате DOMAIN\\User.
    Для локального пользователя — COMPUTERNAME\\User.
    """
    # Способ 1: через переменные окружения
    username = os.environ.get("USERNAME")
    userdomain = os.environ.get("USERDOMAIN")

    if username and userdomain:
        return f"{userdomain}\\{username}"

    # Способ 2: через pywin32
    try:
        import win32api
        import win32security
        sid = win32security.GetTokenInformation(
            win32security.OpenProcessToken(
                win32api.GetCurrentProcess(),
                win32security.TOKEN_QUERY
            ),
            win32security.TokenUser
        )[0]
        name, domain, _ = win32security.LookupAccountSid(None, sid)
        return f"{domain}\\{name}"
    except Exception as e:
        log.warning("Не удалось определить пользователя через pywin32: %s", e)

    return username or ""


def harden_folder_permissions() -> dict:
    """
    Настроить права NTFS на APP_DIR.
    Используем SID, чтобы работало на любой локали Windows.
    """
    APP_DIR.mkdir(parents=True, exist_ok=True)

    user = _get_current_user()
    if not user:
        return {"ok": False, "info": "Не удалось определить текущего пользователя"}

    steps = []
    commands_ok = True

    # 1. Отключить наследование
    ok, out, err = _run_icacls([str(APP_DIR), "/inheritance:r"])
    if ok:
        steps.append("Наследование отключено")
    else:
        commands_ok = False
        log.warning("Не удалось отключить наследование: %s", err or out)
        steps.append(f"Наследование: ошибка — {(err or out).strip()[:100]}")

    # 2. Убрать общие группы — по SID
    #    *S-1-1-0   = Everyone
    #    *S-1-5-32-545 = Users
    #    *S-1-5-11  = Authenticated Users
    groups_ok = True
    for sid in ["*S-1-1-0", "*S-1-5-32-545", "*S-1-5-11"]:
        for modifier in ("/remove:g", "/remove:d"):
            ok, out, err = _run_icacls([str(APP_DIR), modifier, sid, "/T", "/C", "/Q"])
            if not ok:
                groups_ok = False
                log.warning("Не удалось удалить правило доступа %s: %s", sid, err or out)
    commands_ok = commands_ok and groups_ok
    steps.append("Общие группы обработаны" if groups_ok else "Удаление общих правил выполнено не полностью")

    # 3. Полный доступ текущему пользователю
    ok, out, err = _run_icacls(
        [str(APP_DIR), "/grant:r", f"{user}:(OI)(CI)F", "/T", "/C", "/Q"]
    )
    if ok:
        steps.append(f"Полный доступ: {user}")
    else:
        commands_ok = False
        log.error("Не удалось выдать права пользователю: %s", err or out)
        steps.append(f"Права пользователя: ошибка — {(err or out).strip()[:100]}")

    # 4. SYSTEM — по SID
    #    *S-1-5-18 = SYSTEM
    ok, out, err = _run_icacls(
        [str(APP_DIR), "/grant:r", "*S-1-5-18:(OI)(CI)F", "/T", "/C", "/Q"]
    )
    if ok:
        steps.append("Полный доступ: SYSTEM")
    else:
        commands_ok = False
        log.warning("Не удалось выдать права SYSTEM: %s", err or out)

    # 5. Administrators — по SID
    #    *S-1-5-32-544 = Administrators
    ok, out, err = _run_icacls(
        [str(APP_DIR), "/grant:r", "*S-1-5-32-544:(OI)(CI)F", "/T", "/C", "/Q"]
    )
    if ok:
        steps.append("Полный доступ: Administrators")
    else:
        commands_ok = False
        log.warning("Не удалось выдать права Administrators: %s", err or out)

    restricted = is_permissions_configured()
    ok = commands_ok and restricted
    message = ("Проверены ограниченные права корня профиля. Дочерние права отдельно не проверялись."
               if ok else "Не удалось подтвердить настройку прав профиля. Проверьте журнал и права NTFS.")
    log.info("%s %s", message, ", ".join(steps))
    return {"ok": ok, "info": message, "steps": steps}


def check_folder_permissions() -> dict:
    """
    Показать текущие права на папку (для отображения в админке).
    Возвращает {ok, lines}.
    """
    if not APP_DIR.exists():
        return {"ok": False, "lines": ["Папка не создана"]}

    try:
        result = subprocess.run(
            ["icacls", str(APP_DIR)],
            capture_output=True, text=True, timeout=10,
            encoding="cp866", errors="replace",
        )
        if result.returncode != 0:
            return {"ok": False, "lines": [result.stderr or "Ошибка icacls"]}

        lines = [ln.strip() for ln in result.stdout.splitlines() if ln.strip()]
        return {"ok": True, "lines": lines, "restricted_root": is_permissions_configured()}
    except Exception as e:
        return {"ok": False, "lines": [str(e)]}


def is_permissions_configured() -> bool:
    """Inspect the root DACL via native Windows SIDs, not localized output."""
    if not APP_DIR.is_dir():
        return False
    try:
        import ntsecuritycon
        import win32api
        import win32security as sec

        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), sec.TOKEN_QUERY)
        try:
            account = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        wanted = {sec.ConvertSidToStringSid(account), "S-1-5-18", "S-1-5-32-544"}
        descriptor = sec.GetNamedSecurityInfo(str(APP_DIR), sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION)
        acl = descriptor.GetSecurityDescriptorDacl()
        control, _ = descriptor.GetSecurityDescriptorControl()
        if acl is None or not control & sec.SE_DACL_PROTECTED:
            return False
        found = set()
        for index in range(acl.GetAceCount()):
            entry = acl.GetAce(index)
            if len(entry) != 3:
                return False
            ((kind, flags), mask, sid) = entry
            identity = sec.ConvertSidToStringSid(sid)
            if kind != sec.ACCESS_ALLOWED_ACE_TYPE or identity not in wanted:
                return False
            if flags & (sec.INHERIT_ONLY_ACE | sec.INHERITED_ACE):
                return False
            if (mask & ntsecuritycon.FILE_ALL_ACCESS) == ntsecuritycon.FILE_ALL_ACCESS or mask & ntsecuritycon.GENERIC_ALL:
                found.add(identity)
        return found == wanted
    except Exception as exc:
        log.debug("Не удалось подтвердить права корня профиля: %s", exc)
        return False


def apply_permissions_if_needed() -> dict:
    """
    Настроить права, если ещё не настроены.
    Вызывается при старте приложения.
    """
    if not is_permissions_configured():
        log.info("Права NTFS не настроены — применяю")
        return harden_folder_permissions()
    else:
        log.debug("Права NTFS уже настроены")
        return {"ok": True, "info": "Права уже настроены", "skipped": True}
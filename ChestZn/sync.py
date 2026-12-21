"""
Модуль синхронизации: «MS SQL Server ↔ Мастер-ПК (связующее звено / шлюз) ↔ Обычный ПК (Рабочий пост)».

Архитектура работы:
1. Где хранятся коды:
   - Все коды (`ШК` товара и `ДМ` DataMatrix ЧЗ) хранятся централизованно на **MS SQL Server**.
   - **Мастер-ПК** НЕ хранит коды как склад, а выступает **связующим звеном (мостом/шлюзом)** между
     MS SQL сервером и обычными рабочими ПК.
2. Логика работы Обычного ПК во вкладке «Синхронизация»:
   - Обычный ПК нажимает кнопку «Запросить коды с сервера (через Мастер-ПК)» → открывается окно.
   - При открытии окна Мастер-ПК запрашивает актуальные партии с MS SQL сервера и формирует в транзитном
     каталоге `sync/master/packages/` понятные для старшего смены именованные JSON-файлы, например:
     `Заказ_101_Кроссовки_Черные__ШК_4607001234567__40шт.json`
   - Старший смены выбирает нужный JSON-файл → файл вытягивается с сервера и через Мастер-ПК
     отправляется на обычный ПК, где коды (`ДМ` + связка `ШК -> ДМ`) загружаются в локальную БД рабочего поста.
3. Логика обратной связи (Обычный ПК → Мастер-ПК → MS SQL Server):
   - Обычный ПК отправляет отчёт о напечатанных кодах через Мастер-ПК напрямую на MS SQL Server
     (и оставляет транзитную копию в `sync/master/inbox/`).
"""
import os
from contextlib import closing, nullcontext
import re
import json
import threading
import socket
import ssl
import sqlite3
from ipaddress import IPv4Address
from uuid import uuid4
from datetime import datetime
from dataclasses import dataclass
from pathlib import Path
from typing import Tuple, Optional, Dict, Any, List

from logger import get_logger
import scan_reporting
log = get_logger("sync")

SYNC_VERSION = 2


# ==============================================================================
# 1. РОЛЬ ПК: МАСТЕР-ПК (ШЛЮЗ К СЕРВЕРУ) vs ОБЫЧНЫЙ ПК (РАБОЧИЙ ПОСТ)
# ==============================================================================
def get_pc_role(store=None) -> str:
    """
    Возвращает роль текущего ПК:
    - 'master' — Мастер-ПК (связующее звено между MS SQL Server и обычными ПК)
    - 'worker' — Обычный ПК (рабочий пост упаковки, вытягивает JSON-пакеты с сервера через Мастер-ПК)
    """
    if store is not None:
        try:
            role = store.get_setting("pc_role")
            if role in ("master", "worker"):
                return role
        except Exception:
            pass

    cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            role = data.get("pc_role")
            if role in ("master", "worker"):
                return role
        except Exception:
            pass
    return "master"


def set_pc_role(store, role: str, pc_name: str = "") -> str:
    """Сохраняет выбранную роль ПК ('master' | 'worker') и имя узла в БД и config.json."""
    norm_role = "worker" if str(role).lower().strip() == "worker" else "master"
    node_name = (pc_name or "").strip() or socket.gethostname() or "PC-01"

    if store is not None:
        try:
            store.set_setting("pc_role", norm_role)
            store.set_setting("pc_node_name", node_name)
        except Exception:
            pass

    cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
    try:
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["pc_role"] = norm_role
        data["pc_node_name"] = node_name
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning("Не удалось сохранить pc_role в config.json: %s", e)

    return norm_role


def get_pc_node_name(store=None) -> str:
    """Возвращает человекочитаемое имя этого ПК (например, 'La1mer' или hostname)."""
    if store is not None:
        try:
            val = store.get_setting("pc_node_name")
            if val and val.strip():
                return val.strip()
        except Exception:
            pass
    return socket.gethostname() or "PC-01"


@dataclass(frozen=True)
class LocalPoint:
    """Read-only resolution of this PC's point and optional exact roster row."""
    point_id: str = ""
    point_name: str = ""
    computer_id: str = ""
    source: str = ""


def master_point_catalog(store):
    """Read the last catalog from the currently configured Master."""
    address = get_master_address(store)
    try:
        saved = json.loads(store.get_setting("master_point_catalog") or "{}")
        if saved.get("address") == list(address) and isinstance(saved.get("points"), list):
            return saved["points"]
    except (ValueError, TypeError, AttributeError):
        pass
    return None


def download_master_points(address):
    host, port = address
    response = _http_json_request(host, port, "/api/points", timeout=2.5)
    records = response.get("points")
    if not response.get("ok") or not isinstance(records, list):
        raise ValueError("Мастер-ПК не вернул справочник точек")
    points = {}
    for record in records:
        if not isinstance(record, dict):
            raise ValueError("Неверный формат точки")
        point_id = _http_report_target(Path("."), record.get("id"))[0] if record.get("id") else ""
        name = record.get("name")
        if not point_id or not isinstance(name, str):
            raise ValueError("Неверный формат точки")
        key = point_id.casefold()
        if key in points:
            raise ValueError("Мастер-ПК вернул повторяющийся код точки")
        points[key] = {"id": point_id, "name": name.strip() or point_id}
    return list(points.values())


def resolve_local_point(store, *, manual_point=None) -> LocalPoint:
    """Use explicit settings and exact names, never the first point/IP or a T-01 guess."""
    if store is None:
        return LocalPoint()
    points = {str(point["id"]).strip().casefold(): point
              for point in (getattr(store, "points", None) or ()) if point.get("id")}
    def key(value):
        return str(value or "").strip().casefold()

    try:
        cfg = json.loads((Path(os.environ.get("APPDATA", Path.home())) /
                          "ChestZn" / "config.json").read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}

    def configured(name):
        try:
            value = store.get_setting(name)
        except Exception:
            value = None
        return key(value if value is not None else cfg.get(name))

    def result(point_key, comp_id="", source="pc"):
        point = points[point_key]
        point_id = str(point["id"])
        return LocalPoint(point_id, str(point.get("name") or point_id), str(comp_id or ""), source)

    try:
        hostname = key(socket.gethostname())
    except OSError:
        hostname = ""
    alias = configured("pc_node_name")
    role = configured("pc_role") or get_pc_role(store)
    worker = role == "worker"
    worker_point = configured("worker_point_id")
    catalog = master_point_catalog(store) if worker else None
    remote_points = {key(point["id"]): point for point in catalog} if catalog is not None else None
    if remote_points is not None:
        points.update(remote_points)
    saved = configured("current_point")
    try:
        computers = store.list_computers()
    except Exception:
        computers = []

    def matching(machine, only_point=""):
        if not machine:
            return []
        # The DB node UUID is shared by rows entered on the same catalog host.
        matches = []
        for comp in computers:
            point_key = key(comp.get("point_id"))
            if (not comp.get("deleted") and machine in (key(comp.get("sync_node")), key(comp.get("name")))
                    and point_key in points and (not only_point or point_key == only_point)):
                matches.append((point_key, comp.get("id")))
        return matches

    def from_matches(matches):
        match_points = {point_key for point_key, _ in matches}
        if len(match_points) != 1:
            return LocalPoint(source="ambiguous")
        return result(matches[0][0], matches[0][1] if len(matches) == 1 else "")

    if worker and configured("worker_point_explicit") == "1":
        available = remote_points if remote_points is not None else points
        if worker_point not in available:
            return LocalPoint()
        matches = matching(hostname, worker_point) or matching(alias, worker_point)
        return result(worker_point, matches[0][1] if len(matches) == 1 else "", "worker_settings")

    matches = matching(hostname)
    if matches:
        return from_matches(matches)

    if worker and worker_point in points:
        # An explicit destination outranks a potentially copied friendly alias.
        # Don't import devices from an unrelated PC at the same point.
        matches = matching(alias, worker_point)
        return result(worker_point, matches[0][1] if len(matches) == 1 else "", "worker_settings")

    matches = matching(alias)
    if matches:
        return from_matches(matches)

    for value, source in ((key(manual_point), "manual"), (saved, "saved"), (worker_point, "saved")):
        if value in points:
            return result(value, source=source)
    return LocalPoint()


def point_display(store):
    """Name in both headers; keep the point identifier in the tooltip."""
    location = getattr(store, "local_point", None)
    if location is None:
        location = resolve_local_point(store)
    if location.point_id:
        name = location.point_name or location.point_id
        remote = getattr(store, "_master_point_label", None)
        if (remote and remote[0] == location.point_id and get_pc_role(store) == "worker"
                and remote[2] == get_master_address(store)):
            name = remote[1]
        tooltip = f"{location.point_id} · {name}" if name != location.point_id else name
        return name, tooltip
    if location.source == "ambiguous":
        hint = "Один и тот же ПК указан в нескольких точках. Проверьте «Админ → Точки и ПК»."
    else:
        hint = "Добавьте этот ПК в «Админ → Точки и ПК» или выберите точку в «Синхронизация»."
    return "Точка не настроена", hint


# ==============================================================================
# 2. СТРУКТУРА ТРАНЗИТНОГО КАНАЛА МАСТЕР-ПК (МОСТ МЕЖДУ СЕРВЕРОМ И ОБЫЧНЫМИ ПК)
# ==============================================================================
def _default_folder() -> Path:
    import db
    return db.APP_DIR / "sync"


def get_sync_folder(store=None) -> Path:
    """Транзитная папка шлюза Мастер-ПК. Переопределяется через settings['sync_folder']."""
    custom = None
    if store is not None:
        try:
            custom = store.get_setting("sync_folder")
        except Exception:
            custom = None
    if custom and str(custom).strip():
        return Path(str(custom).strip())
    return _default_folder()


def ensure_layout(folder: Path) -> None:
    (folder / "master" / "outbox").mkdir(parents=True, exist_ok=True)
    (folder / "master" / "inbox").mkdir(parents=True, exist_ok=True)
    (folder / "master" / "packages").mkdir(parents=True, exist_ok=True)
    (folder / "master" / "issued").mkdir(parents=True, exist_ok=True)


def packages_dir(folder: Path) -> Path:
    d = folder / "master" / "packages"
    d.mkdir(parents=True, exist_ok=True)
    return d


def outbox_path(folder: Path, point_id: str) -> Path:
    return folder / "master" / "outbox" / f"to_{point_id}.json"


def inbox_path(folder: Path, point_id: str) -> Path:
    return folder / "master" / "inbox" / f"from_{point_id}.json"


def _write_json(path: Path, data: dict, *, enrich=True, durable=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if enrich and isinstance(data, dict) and isinstance(data.get("codes"), list):
        from product_catalog import enrich_codes
        enrich_codes(data["codes"])
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        if durable:
            f.flush()
            os.fsync(f.fileno())
    tmp.replace(path)


def _read_json(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        log.error("Не удалось прочитать %s: %s", path, e)
        return None


# ==============================================================================
# 3. ФОРМИРОВАНИЕ И ВЫТЯГИВАНИЕ ИМЕНОВАННЫХ JSON-ФАЙЛОВ С MS SQL ЧЕРЕЗ МАСТЕР-ПК
# ==============================================================================
def _sanitize_filename_part(text: str, max_len: int = 44) -> str:
    """Очищает название партии/заказа/ШК для безопасного и понятного имени JSON-файла."""
    cleaned = re.sub(r'[\\/:*?"<>|\r\r\n\t]+', "_", str(text or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = cleaned.strip("_.")
    if not cleaned:
        return "Партия_Сервер"
    return cleaned[:max_len]


def build_readable_package_filename(
    batch_title: str,
    shk: str,
    gtin: str,
    count: int,
    include_timestamp: bool = False,
) -> str:
    """
    Формирует понятное старшему смены имя JSON-файла с сервера, например:
    `Заказ_101_Кроссовки_Черные__ШК_4607001234567__40шт.json`
    (Детерминированное имя без лишних секунд позволяет обновлять витрину пакетов с MS SQL сервера
    без создания дубликатов файлов при каждом открытии окна на обычном ПК).
    """
    safe_title = _sanitize_filename_part(batch_title or "Партия_Сервер", 40)
    shk_label = _sanitize_filename_part(shk or gtin or "БезШК", 20)
    if include_timestamp:
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
        return f"{safe_title}__ШК_{shk_label}__{int(count)}шт__{stamp}.json"
    return f"{safe_title}__ШК_{shk_label}__{int(count)}шт.json"


_PACKAGE_GS1_RE = re.compile(r"^(?:01|\(01\))([0-9]{14})(?:21|\(21\))([^\x1d\(\r\n]{1,24})")


def _real_package_gtin(value):
    from product_catalog import normalize_gtin
    gtin = normalize_gtin(value)
    return gtin if gtin and gtin != "00000000000000" and gtin.isascii() else ""


def _package_gtin(record, raw_code):
    if not raw_code:
        return ""
    match = _PACKAGE_GS1_RE.match(raw_code.lstrip("\x1d"))
    # A separate retail barcode isn't proof of the marking code's GTIN.
    return _real_package_gtin(match.group(1) if match else record.get("gtin"))


def create_named_json_packages_from_records(
    records: List[Dict[str, Any]],
    folder: Optional[Path] = None,
    store=None,
    custom_title: str = "",
    source_label: str = "MS SQL Server (через Мастер-ПК)",
) -> Dict[str, Any]:
    """
    Принимает список записей [{'code': '<ДМ>', 'gtin': '<GTIN>', 'sn': '<SN>', 'shk': '<ШК>', 'order_id': '...'}],
    полученных с MS SQL Server через Мастер-ПК, группирует их по (Заказ/Партия, ШК/GTIN)
    и выкладывает в транзитную витрину `sync/master/packages/` в виде понятных старшему смены JSON-файлов.
    Если пакет уже был ранее вытянут каким-то обычным ПК (`claimed_by`), сохраняет эту отметку.
    """
    if not records:
        return {"ok": False, "packages": [], "total_codes": 0, "info": "На сервере нет кодов для формирования JSON-пакетов"}

    folder = folder or get_sync_folder(store)
    ensure_layout(folder)
    pkg_dir = packages_dir(folder)

    grouped: Dict[str, Dict[str, Any]] = {}
    skipped_missing_gtin = 0

    for rec in records:
        dm_code = str(rec.get("code") or rec.get("mark_code") or "").strip()
        if not dm_code:
            continue

        raw_gtin = str(rec.get("gtin") or "").strip()
        raw_shk = str(rec.get("shk") or rec.get("barcode") or "").strip()
        sn = str(rec.get("sn") or rec.get("serial") or "").strip()
        batch_name = (
            custom_title.strip()
            or str(rec.get("order_id") or rec.get("batch") or rec.get("product_name") or "").strip()
            or "Партия_MS_SQL"
        )

        m = _PACKAGE_GS1_RE.match(dm_code.lstrip("\x1d"))
        dm_gtin14 = m.group(1) if m else ""
        dm_sn = m.group(2) if m else ""

        if not sn and dm_sn:
            sn = dm_sn

        digits_gtin = re.sub(r"\D", "", raw_gtin)
        digits_shk = re.sub(r"\D", "", raw_shk)

        if len(digits_shk) == 13:
            shk = digits_shk
        elif len(digits_gtin) == 13:
            shk = digits_gtin
        elif len(dm_gtin14) == 14 and dm_gtin14.startswith("0"):
            shk = dm_gtin14[1:]
        else:
            shk = digits_shk or digits_gtin or dm_gtin14

        cz_gtin = _package_gtin(rec, dm_code)
        if not cz_gtin:
            skipped_missing_gtin += 1
            continue
        shk = shk or cz_gtin

        group_key = f"{batch_name}|{shk}|{cz_gtin}"
        if group_key not in grouped:
            grouped[group_key] = {
                "batch_title": batch_name,
                "shk": shk,
                "gtin": cz_gtin,
                "codes": [],
            }
        grouped[group_key]["codes"].append({
            "code": dm_code,
            "gtin": cz_gtin,
            "shk": shk,
            "sn": sn,
        })

    created_packages = []
    total_codes = 0

    for g in grouped.values():
        codes_list = g["codes"]
        if not codes_list:
            continue
        cnt = len(codes_list)
        total_codes += cnt
        fname = build_readable_package_filename(
            batch_title=g["batch_title"],
            shk=g["shk"],
            gtin=g["gtin"],
            count=cnt,
            include_timestamp=False,
        )
        fpath = pkg_dir / fname

        # Сохраняем отметку claimed_by, если этот JSON-файл уже забирал обычный ПК
        prev_claimed_by = ""
        prev_claimed_at = ""
        if fpath.exists():
            old_data = _read_json(fpath)
            if isinstance(old_data, dict):
                prev_claimed_by = str(old_data.get("claimed_by") or "")
                prev_claimed_at = str(old_data.get("claimed_at") or "")

        gtin_map_list = []
        if g["shk"] and g["gtin"]:
            gtin_map_list.append({
                "foreign_gtin": g["shk"],
                "cz_gtin": g["gtin"],
            })

        payload = {
            "version": SYNC_VERSION,
            "direction": "server_via_master_to_worker",
            "source": source_label,
            "package_title": g["batch_title"],
            "shk": g["shk"],
            "gtin": g["gtin"],
            "total_codes": cnt,
            "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "claimed_by": prev_claimed_by,
            "claimed_at": prev_claimed_at,
            "gtin_map": gtin_map_list,
            "codes": codes_list,
        }
        _write_json(fpath, payload)
        created_packages.append({
            "filename": fname,
            "path": str(fpath),
            "batch_title": g["batch_title"],
            "shk": g["shk"],
            "gtin": g["gtin"],
            "total_codes": cnt,
        })

    info = f"Пакетов из SQL Server опубликовано: {len(created_packages)} (кодов: {total_codes})."
    if skipped_missing_gtin:
        info += f" Без действительного GTIN пропущено кодов: {skipped_missing_gtin}."
    return {"ok": bool(created_packages), "packages": created_packages, "total_codes": total_codes,
            "skipped_missing_gtin": skipped_missing_gtin, "info": info}


def pull_packages_from_mssql_via_master(
    store,
    folder: Optional[Path] = None,
    custom_title: str = "",
    where_filter: str = "",
    limit: int = 50000,
    save_to_master_db: bool = False,
) -> Dict[str, Any]:
    """
    Мастер-ПК как связующее звено обращается к MS SQL Server, получает актуальные партии кодов
    (ШК + ДМ) и формирует именованные JSON-файлы в транзитном каталоге `sync/master/packages/`,
    чтобы обычный ПК мог выбрать нужный JSON-файл и вытянуть его к себе.
    Важно: по умолчанию `save_to_master_db=False`, так как коды хранятся на MS SQL сервере,
    а Мастер-ПК выступает только связующим звеном между сервером и обычным ПК.
    """
    from mssql import MSSQLManager, load_mssql_config

    cfg = load_mssql_config(store)
    mapping = cfg.get("mapping", {}).get("import", {})
    table_name = mapping.get("table", "dbo.ChestnyZnakCodes")
    where_clause = where_filter.strip() or mapping.get("where", "")

    mgr = MSSQLManager(cfg)
    codes = mgr.import_codes_from_sql(
        mapping=mapping,
        table=table_name,
        limit=limit,
        where_clause=where_clause,
    )
    if not codes:
        return {
            "ok": False,
            "packages": [],
            "total_codes": 0,
            "info": "Сервер MS SQL не вернул ни одного кода по заданному условию",
        }

    db_added = 0
    if save_to_master_db:
        point_id = _local_transfer_point(store)
        if not point_id:
            return {"ok": False, "packages": [], "total_codes": 0,
                    "info": "Коды не сохранены: настройте точку Мастер-ПК в «Точки и ПК»."}
        save_res = save_codes_and_shk_links_to_db(
            store=store,
            point_id=point_id,
            codes=codes,
            batch_name=custom_title or f"MSSQL_{table_name}",
        )
        db_added = save_res.get("added", 0)

    pkg_res = create_named_json_packages_from_records(
        records=codes,
        folder=folder,
        store=store,
        custom_title=custom_title,
        source_label="MS SQL Server (транзит через Мастер-ПК)",
    )
    pkg_res["db_added"] = db_added
    return pkg_res


def generate_packages_from_master_db(
    store,
    folder: Optional[Path] = None,
    custom_title: str = "",
    point_filter: str = "",
) -> Dict[str, Any]:
    """Резервная функция: если нужно обернуть локальный пул в именованный JSON."""
    return pull_packages_from_mssql_via_master(
        store=store,
        folder=folder,
        custom_title=custom_title,
        save_to_master_db=False,
    )



_SUPPLIER_PUBLISH_LOCK = threading.Lock()


def publish_supplier_batches(manager, folder: Path, batch_id=None) -> None:
    """Восстанавливает доступные пакеты из серверных партий Dotmark."""
    with _SUPPLIER_PUBLISH_LOCK:
        batches = manager.supplier_batches(batch_id)
        for key, batch in batches.items():
            path = packages_dir(folder) / f"sql_dotmark_batch_{key}.json"
            previous = _read_json(path) or {}
            batch["version"] = SYNC_VERSION
            batch["direction"] = "server_via_master_to_worker"
            for name in ("claimed_by", "claimed_at", "template_code", "template_name"):
                if name in previous:
                    batch[name] = previous[name]
            if previous != batch:
                _write_json(path, batch, enrich=False)


def upload_supplier_batch(store, rows, *, title, source_name, point, rejected=0):
    """Импортирует Excel на настроенный SQL Server и делает партию видимой в обмене."""
    from mssql import MSSQLManager, load_mssql_config

    manager = MSSQLManager(load_mssql_config(store))
    result = manager.import_supplier_batch(rows, title=title, source_name=source_name,
                                           point=point, rejected=rejected)
    result["publish_error"] = ""
    if result["batch_id"] is not None:
        try:
            publish_supplier_batches(manager, get_sync_folder(store), result["batch_id"])
        except Exception as exc:
            log.exception("Партия сохранена в SQL Server, публикация пока не выполнена")
            result["publish_error"] = str(exc)
    return result



def uses_assigned_orders(store) -> bool:
    """Рабочий ПК использует назначения даже при ненастроенном адресе Мастер-ПК."""
    return get_pc_role(store) == "worker"


def post_batch_choices(store):
    from mssql import MSSQLManager, load_mssql_config
    return MSSQLManager(load_mssql_config(store)).post_batch_choices()


def assign_supplier_batch(store, batch_id, node_id, quantity, pc_name='', *, template_code):
    from mssql import MSSQLManager, load_mssql_config
    if not re.fullmatch(r"[0-9a-f]{32}", node_id):
        raise ValueError("Рабочий ПК ещё не зарегистрирован.")
    _, workers = _master_tls_options(_sync_tls_settings())
    point_id = workers.get(node_id)
    if not point_id:
        raise ValueError("Рабочий ПК не зарегистрирован для защищённой синхронизации.")
    templates = {item["code"]: item for item in store.list_templates()}
    template = templates.get(template_code)
    if not template or not template.get("config", {}).get("combined", {}).get("fields"):
        raise ValueError("Сохраните макет этикетки перед назначением партии.")
    variants = {}
    for binding in store.list_bindings():
        gtin = binding["gtin_prefix"]
        variant = templates.get(binding["template_code"])
        if len(gtin) == 14 and gtin.isascii() and gtin.isdigit() and variant:
            variants[gtin] = variant
    template = dict(template, gtin_templates=variants)
    marker = packages_dir(get_sync_folder(store)) / f"sql_dotmark_batch_{batch_id}.json"
    with _SUPPLIER_PUBLISH_LOCK:
        if (_read_json(marker) or {}).get("claimed_by"):
            raise ValueError("Партия уже была выдана вручную. Для назначения через мастер загрузите новую партию.")
        return MSSQLManager(load_mssql_config(store)).assign_supplier_batch(
            batch_id, node_id, quantity, pc_name, template=template, point_id=point_id,
        )


def current_template_for_order(store, order):
    """Build delivery from the Master catalog; an old snapshot is only a code hint."""
    from product_catalog import normalize_gtin

    code = order.get("bound_template_code") or (order.get("template") or {}).get("code") or ""
    templates = {template["code"]: template for template in store.list_templates()}
    base = templates.get(code)
    if not base or not base.get("config", {}).get("combined", {}).get("fields"):
        return None

    gtins = {normalize_gtin(record["gtin"]) for record in order["codes"]}
    variants = {}
    for binding in store.list_bindings():
        gtin = binding["gtin_prefix"]
        candidate = templates.get(binding["template_code"])
        if gtin and gtin in gtins and candidate and candidate.get("config", {}).get("combined", {}).get("fields"):
            variants.setdefault(gtin, dict(candidate, is_default=False))
    return dict(base, gtin_templates=variants, is_default=False)


def _hold_unverified_order(reason):
    """Block fresh scans without touching allocations, the queue or print history."""
    import db

    with db.get_conn() as conn:
        conn.executemany("INSERT INTO meta(key,value) VALUES (?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", [
                             ("assigned_template_source", ""),
                             ("assigned_template_error", reason),
                             ("active_batch_template_code", ""),
                             ("active_batch_template_name", ""),
                             ("assigned_gtin_templates", "{}"),
                         ])


def assigned_gtin_templates(raw):
    """None означает повреждение привязок. Печатать по общему макету в таком случае нельзя."""
    try:
        variants = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return None
    if not isinstance(variants, dict) or not all(
        len(gtin) == 14 and gtin.isascii() and gtin.isdigit() and isinstance(code, str) and code.strip()
        for gtin, code in variants.items()
    ):
        return None
    return variants


class _ObsoleteAssignment(Exception):
    pass


def receive_assigned_order(store):
    """Читает новое назначение на фоне и атомарно переключает настройки сканирования."""
    import db

    point = store.current_point or ""
    if not point:
        return False  # cannot receive an order on an unconfigured point
    host, port = get_master_address(store)
    role = get_pc_role(store)
    node_id = db.get_node_id()
    revision = store.get_setting("assigned_order_revision") or ""
    if store.get_setting("assigned_template_source") != "master-catalog":
        revision = ""
    assigned_id = store.get_setting("assigned_package_id") or ""
    if assigned_id and not store.get_setting("active_package_id"):
        # Старые версии снимали закрытую партию с поста. Получаем её назначение повторно.
        with db.get_conn() as conn:
            closed = conn.execute(
                "SELECT 1 FROM pallet_batches WHERE batch_key=? AND closed_at IS NOT NULL",
                ("package:" + assigned_id,),
            ).fetchone()
        if closed:
            revision = ""
    variants = assigned_gtin_templates(store.get_setting("assigned_gtin_templates"))
    if variants is None:
        revision = ""
        variants = {}
    active_codes = set(variants.values()) | {store.get_setting("active_batch_template_code") or ""}
    response = _http_json_request(host, port, "/api/active-order", method="POST", timeout=8,
                                  payload={"node_id": node_id, "revision": revision, "gtin_templates_supported": True,
                                           "active_template_codes": sorted(active_codes - {""})})
    # A reply from an old route must not even clear the current template.
    if (store.current_point != point or get_master_address(store) != (host, port)
            or get_pc_role(store) != role):
        return False
    if not response.get("ok"):
        if response.get("order_state") == "point_changed":
            reason = response.get("error") or "Назначьте партию этому ПК на новой точке."
            if store.get_setting("assigned_template_error") != reason:
                _hold_unverified_order(reason)
                return True
        return False
    if not response.get("template_catalog_current"):
        _hold_unverified_order("Обновите Dotmark на Мастер-ПК для проверки шаблона заказа")
        return True
    package = response.get("order")
    if not package:
        missing = "Мастер-ПК не подтвердил назначение партии. Проверьте назначение заказа."
        if (response.get("order_state") == "none" and (assigned_id or revision)
                and store.get_setting("assigned_template_error") != missing):
            _hold_unverified_order(missing)
            return True
        return False
    if response.get("template_error"):
        _hold_unverified_order(response["template_error"])
        return True
    try:
        if not isinstance(package, dict) or type(package.get("batch_id")) is not int or package["batch_id"] <= 0:
            raise ValueError("Мастер-ПК вернул неверный номер партии.")
        if not package.get("revision") or not package.get("package_title") or not isinstance(package.get("codes"), list):
            raise ValueError("Мастер-ПК вернул неполное назначение.")
        package_id = f"assigned_{package['batch_id']}_{node_id}.json"
        codes = package["codes"]
        bindings = response.get("template") or {}
        variants_by_gtin = bindings.get("gtin_templates", {})
        if not isinstance(variants_by_gtin, dict):
            raise ValueError("Мастер-ПК вернул неверный список макетов.")
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if codes:
                result = save_codes_and_shk_links_to_db(
                    store, point, codes, batch_name=package["package_title"], package_id=package_id,
                    conn=conn, strict=True,
                )
                if not result.get("ok"):
                    raise ValueError(result.get("info") or "Коды партии не сохранились.")
            elif not conn.execute("SELECT 1 FROM pool_codes WHERE package_id=? LIMIT 1", (package_id,)).fetchone():
                raise ValueError("В новом назначении нет доступных кодов.")
            if not upsert_template_in_db(store, bindings, conn=conn):
                raise ValueError("Шаблон заказа удалён или недоступен. Привяжите актуальный макет на Мастер-ПК.")
            gtin_templates = {}
            saved = {bindings["code"]}
            for gtin, variant in variants_by_gtin.items():
                code = variant.get("code") if isinstance(variant, dict) else None
                if not code or (code not in saved and not upsert_template_in_db(store, variant, conn=conn)):
                    raise ValueError(f"Макет для GTIN {gtin} удалён или недоступен. Проверьте привязку на Мастер-ПК.")
                saved.add(code)
                gtin_templates[gtin] = code
            gtins = {row[0] for row in conn.execute("SELECT DISTINCT gtin FROM pool_codes WHERE package_id=?", (package_id,))}
            settings = {
                "assigned_order_revision": package["revision"],
                "assigned_template_source": "master-catalog",
                "assigned_template_error": "",
                "assigned_package_id": package_id,
                "active_package_id": package_id,
                "active_batch_name": package["package_title"],
                "active_batch_gtin": next(iter(gtins)) if len(gtins) == 1 else "",
                "active_batch_shk": (codes[0].get("shk") or "") if codes and len(gtins) == 1 else "",
                "active_batch_template_code": bindings.get("code") or "",
                "active_batch_template_name": bindings.get("name") or "",
                "assigned_gtin_templates": json.dumps(gtin_templates),
            }
            if store.current_point != point:
                raise _ObsoleteAssignment()
            conn.executemany("INSERT INTO meta(key,value) VALUES (?,?) "
                             "ON CONFLICT(key) DO UPDATE SET value=excluded.value", list(settings.items()))
    except _ObsoleteAssignment:
        return False
    except ValueError as exc:
        _hold_unverified_order(str(exc))
    except Exception:
        log.exception("Импорт назначения прерван")
        _hold_unverified_order("Назначение не загружено. Проверьте локальную базу и повторите синхронизацию.")
    return True


def list_available_json_packages(
    store=None,
    folder: Optional[Path] = None,
    include_outbox: bool = True,
    auto_query_server: bool = True,
    *, include_server_batches: bool = True,
) -> List[Dict[str, Any]]:
    """
    Возвращает список доступных JSON-файлов с кодами с MS SQL сервера (через транзитный каталог Мастер-ПК).
    Если `auto_query_server=True`, предварительно запрашивает свежую витрину пакетов с MS SQL сервера
    через Мастер-ПК, чтобы обычный ПК всегда видел актуальные файлы сервера.
    """
    folder = folder or get_sync_folder(store)
    ensure_layout(folder)

    if auto_query_server:
        from mssql import MSSQLManager, load_mssql_config
        config = load_mssql_config(store)
        if config.get("server"):
            try:
                publish_supplier_batches(MSSQLManager(config), folder)
            except Exception as e:
                log.debug("Не удалось обновить партии Dotmark из SQL Server: %s", e)
        try:
            pull_packages_from_mssql_via_master(store=store, folder=folder, save_to_master_db=False)
        except Exception as e:
            log.debug("Автоопрос MS SQL при открытии списка пакетов: %s", e)

    search_dirs = [packages_dir(folder)]
    if include_outbox:
        search_dirs.append(folder / "master" / "outbox")

    items: List[Dict[str, Any]] = []
    for d in search_dirs:
        if not d.exists():
            continue
        for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
            data = _read_json(p)
            if not isinstance(data, dict):
                continue
            is_server_batch = "batch_id" in data
            if is_server_batch and not include_server_batches:
                continue
            codes = data.get("codes", [])
            if not isinstance(codes, list) or len(codes) == 0:
                continue

            first_code = codes[0] if codes else {}
            shk = str(data.get("shk") or first_code.get("shk") or first_code.get("gtin") or "—")
            gtin = str(data.get("gtin") or first_code.get("gtin") or "—")
            batch_title = str(
                data.get("package_title")
                or data.get("point_id")
                or p.stem.split("__")[0]
            )
            mtime = p.stat().st_mtime
            items.append({
                "filename": p.name,
                "is_server_batch": is_server_batch,
                "point_id": str(data.get("point_id") or "").strip(),
                "path": str(p),
                "batch_title": batch_title,
                "shk": shk,
                "gtin": gtin,
                "total_codes": len(codes),
                "created_at": str(data.get("generated_at") or datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")),
                "claimed_by": str(data.get("claimed_by") or ""),
                "claimed_at": str(data.get("claimed_at") or ""),
                "source": str(data.get("source") or "MS SQL Server (через Мастер-ПК)"),
                "sample_dm": str(first_code.get("code") or "")[:48],
                "template_code": str(data.get("template_code") or ""),
                "template_name": str(data.get("template_name") or ""),
                "mtime": mtime,
            })

    items.sort(key=lambda x: (x["batch_title"], x["shk"]))
    return items



def template_batch_choices(store):
    """Список серверных партий для предпросмотра."""
    from mssql import MSSQLManager, load_mssql_config

    config = load_mssql_config(store)
    if not config.get("server"):
        return {}, "Укажите параметры SQL Server"
    try:
        return {f"sql:{batch['id']}": f"{batch['title']} · №{batch['id']}"
                for batch in MSSQLManager(config).supplier_template_batch_choices()}, ""
    except Exception as exc:
        return {}, str(exc)


def template_batch_products(store, batch_key):
    """Возвращает образцы и данные именно выбранной партии."""
    import db
    from mssql import MSSQLManager, load_mssql_config
    from product_catalog import ALIASES, load_fields, normalize_field_key

    source, key = batch_key.split(":",1)
    if source == "sql":
        records = MSSQLManager(load_mssql_config(store)).supplier_template_products(int(key))
    elif source == "local":
        with db.get_conn() as conn:
            records = [dict(row) for row in conn.execute("""
                SELECT code,gtin,sn,label_fields,COALESCE(
                    (SELECT foreign_gtin FROM gtin_map WHERE cz_gtin=p.gtin ORDER BY length(foreign_gtin),foreign_gtin LIMIT 1),''
                ) AS shk FROM (
                    SELECT code,gtin,sn,label_fields,ROW_NUMBER() OVER (PARTITION BY gtin ORDER BY used,id) AS choice
                    FROM pool_codes WHERE COALESCE(import_batch,'')=?
                ) p WHERE choice=1
            """, (key,))]
        for record in records:
            record["label_fields"] = json.loads(record["label_fields"] or "{}")
    else:
        records = []
        for item in list_available_json_packages(store, include_outbox=False, auto_query_server=False):
            if item["batch_title"] == key:
                batch = _read_json(Path(item["path"])) or {}
                records.extend(batch.get("codes") or [])
    products = {}
    for record in records:
        if not isinstance(record,dict) or not record.get("code") or not record.get("gtin"):
            continue
        gtin = str(record["gtin"])
        batch_fields = record.get("label_fields") or {}
        if gtin in products and (products[gtin]["has_batch_fields"] or not batch_fields):
            continue
        fields = load_fields(gtin)
        fields.update({name: str(value) for name, value in batch_fields.items() if value is not None})
        captions = {}
        for column in record.get("source_fields") or []:
            name = str(column.get("name") or "").strip()
            field = column.get("key") or ALIASES.get(name.lower(),normalize_field_key(name))
            if name and field in fields:
                captions[field] = name
        products[gtin] = dict(record, label_fields=fields, field_captions=captions, has_batch_fields=bool(batch_fields))
    return list(products.values())


def find_published_preview_code(store, candidates: set) -> Optional[Dict[str, Any]]:
    """Ищет образец для предпросмотра среди опубликованных партий без бронирования."""
    folder = get_sync_folder(store) / "master"
    best = None
    priority = (False, "")
    for directory in (folder / "packages", folder / "outbox"):
        for path in directory.glob("*.json"):
            package = _read_json(path)
            if not isinstance(package, dict):
                continue
            mapped = {
                str(link.get("cz_gtin") or "").strip()
                for link in package.get("gtin_map") or []
                if isinstance(link, dict) and str(link.get("foreign_gtin") or "").strip() in candidates
            }
            accepted = candidates | mapped
            for record in package.get("codes") or []:
                if not isinstance(record, dict) or not record.get("code"):
                    continue
                gtin = str(record.get("gtin") or package.get("gtin") or "").strip()
                shk = str(record.get("shk") or record.get("barcode") or "").strip()
                if gtin in accepted or shk in candidates:
                    record_priority = (bool(record.get("label_fields")),
                                       str(package.get("generated_at") or "").replace("T", " "))
                    if best is None or record_priority > priority:
                        best = dict(record, gtin=gtin)
                        priority = record_priority
                    break
    return best


def save_codes_and_shk_links_to_db(
    store,
    point_id: str,
    codes: List[Dict[str, Any]],
    gtin_map_extra: Optional[List[Dict[str, Any]]] = None,
    batch_name: str = "SYNC_JSON",
    package_id: Optional[str] = None,
    *, conn=None, strict=False,
) -> Dict[str, Any]:
    """
    Быстро (одной транзакцией SQLite) сохраняет массив кодов ДМ и связки `ШК -> GTIN ЧЗ`
    в локальную базу данных Обычного ПК (`pool_codes` и `gtin_map`), на котором работают со сканером.
    """
    import db
    if not codes:
        return {"ok": True, "added": 0, "shk_links": 0}

    valid_codes = []
    for item in codes:
        if not isinstance(item, dict):
            continue
        raw_code = str(item.get("code") or item.get("mark_code") or "").strip("\r\n")
        gtin = _package_gtin(item, raw_code)
        if gtin:
            valid_codes.append((item, raw_code, gtin))
    skipped_missing_gtin = len(codes) - len(valid_codes)
    if not valid_codes or (strict and skipped_missing_gtin):
        return {"ok": False, "added": 0, "shk_links": 0, "skipped_missing_gtin": skipped_missing_gtin,
                "info": f"Пакет не загружен: кодов без действительного GTIN — {skipped_missing_gtin}."}

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    shk_links = 0

    with (nullcontext(conn) if conn is not None else db.get_conn()) as conn:
        # 1. Сохраняем явные связки ШК -> GTIN ЧЗ из пакета (точная схема gtin_map: foreign_gtin, cz_gtin)
        if gtin_map_extra:
            for gm in gtin_map_extra:
                fg = str(gm.get("foreign_gtin") or gm.get("shk") or "").strip()
                cz = _real_package_gtin(gm.get("cz_gtin") or gm.get("gtin"))
                if fg and cz:
                    try:
                        conn.execute(
                            "INSERT OR REPLACE INTO gtin_map (foreign_gtin, cz_gtin) VALUES (?, ?)",
                            (fg, cz),
                        )
                        shk_links += 1
                    except Exception:
                        if strict:
                            raise

        # 2. Сохраняем коды DataMatrix и автоматически создаём связку ШК <-> GTIN ЧЗ
        from product_catalog import save_fields
        for item, _, gtin in valid_codes:
            if isinstance(item.get("label_fields"), dict):
                save_fields(conn, gtin, item["label_fields"])
        seen_pairs = set()
        for c, raw_code, cz_gtin in valid_codes:
            if strict:
                existing = conn.execute(
                    "SELECT package_id,gtin,used,printed FROM pool_codes WHERE code=?", (raw_code,)
                ).fetchone()
                if existing and (
                    existing["gtin"] != cz_gtin or
                    (existing["package_id"] and existing["package_id"] != package_id) or
                    ((existing["used"] or existing["printed"]) and existing["package_id"] != package_id)
                ):
                    raise ValueError("В назначении есть код, уже использованный или принадлежащий другой партии.")
            raw_gtin = str(c.get("gtin") or "").strip()
            raw_shk = str(c.get("shk") or c.get("barcode") or "").strip()
            sn = str(c.get("sn") or c.get("serial") or "").strip()
            order_lbl = str(c.get("order_id") or batch_name or "SYNC_JSON").strip()

            m = _PACKAGE_GS1_RE.match(raw_code.lstrip("\x1d"))
            dm_gtin14 = m.group(1) if m else ""
            dm_sn = m.group(2) if m else ""

            if not sn:
                sn = dm_sn

            digits_gtin = re.sub(r"\D", "", raw_gtin)
            digits_shk = re.sub(r"\D", "", raw_shk)

            if len(digits_shk) == 13:
                shk = digits_shk
            elif len(digits_gtin) == 13:
                shk = digits_gtin
            elif len(dm_gtin14) == 14 and dm_gtin14.startswith("0"):
                shk = dm_gtin14[1:]
            else:
                shk = digits_shk or digits_gtin


            for candidate_shk in {raw_shk, shk, cz_gtin}:
                if candidate_shk and cz_gtin and (candidate_shk, cz_gtin) not in seen_pairs:
                    seen_pairs.add((candidate_shk, cz_gtin))
                    try:
                        conn.execute(
                            "INSERT OR REPLACE INTO gtin_map (foreign_gtin, cz_gtin) VALUES (?, ?)",
                            (candidate_shk, cz_gtin),
                        )
                        shk_links += 1
                    except Exception:
                        if strict:
                            raise

            try:
                fields = c.get("label_fields")
                label_fields = json.dumps(fields, ensure_ascii=False) if isinstance(fields, dict) else None
                cur = conn.execute(
                    "INSERT OR IGNORE INTO pool_codes "
                    "(gtin, code, sn, assigned_point, used, printed, import_batch, package_id, created_at, label_fields) "
                    "VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?)",
                    (cz_gtin, raw_code, sn, point_id, order_lbl, package_id, now_str, label_fields),
                )
                if cur.rowcount and cur.rowcount > 0:
                    added += 1
                else:
                    conn.execute(
                        "UPDATE pool_codes SET assigned_point = ?, package_id = COALESCE(?, package_id), "
                        "label_fields = COALESCE(?, label_fields) WHERE code = ? AND used = 0",
                        (point_id, package_id, label_fields, raw_code),
                    )
            except Exception:
                if strict:
                    raise
                cur = conn.execute(
                    "INSERT OR IGNORE INTO pool_codes (gtin, code, sn, assigned_point, used) "
                    "VALUES (?, ?, ?, ?, 0)",
                    (cz_gtin, raw_code, sn, point_id),
                )
                if cur.rowcount and cur.rowcount > 0:
                    added += 1

    return {"ok": True, "added": added, "shk_links": shk_links,
            "skipped_missing_gtin": skipped_missing_gtin}


def refresh_restored_sync_identity(conn, *, previous_summary_revision=0, previous_code_history_seq=0,
                                   previous_scanner_stats_seq=0):
    """Keep worker identity stable while forcing a fresh verified assignment after restore."""
    row = conn.execute("SELECT value FROM meta WHERE key='scan_summary_revision'").fetchone()
    revision = max(int(row[0]) if row and str(row[0]).isdecimal() else 0, int(previous_summary_revision or 0))
    conn.executemany(
        "INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        [("scan_summary_revision", str(revision + 1)), ("assigned_order_revision", ""),
         ("assigned_template_source", "")],
    )
    for table, previous in (("code_history", previous_code_history_seq), ("scanner_stats", previous_scanner_stats_seq)):
        if previous:
            cursor = conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name=?", (int(previous), table))
            if not cursor.rowcount:
                conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,?)", (table, int(previous)))


def _local_transfer_point(store, point_id="") -> str:
    explicit = str(point_id or "").strip()
    return explicit or resolve_local_point(store).point_id


def claim_and_import_json_package(
    store,
    package_path: Path,
    point_id: str = "",
    worker_pc_name: str = "",
) -> Dict[str, Any]:
    """
    Вызывается на Обычном ПК, когда старший смены выбрал нужный JSON-файл в окне:
    1. Вытягивает выбранный JSON-файл с сервера через транзитный канал Мастер-ПК.
    2. Загружает коды ДМ и связку `ШК -> GTIN ЧЗ` в локальную базу Обычного ПК.
    3. Фиксирует в транзитном канале Мастер-ПК, что пакет отправлен на этот Обычный ПК (`claimed_by`).
    """
    package_path = Path(package_path)
    if not package_path.exists():
        return {"ok": False, "added": 0, "info": f"Файл пакета не найден: {package_path}"}

    data = _read_json(package_path)
    if not data:
        return {"ok": False, "added": 0, "info": f"Повреждённый JSON-файл: {package_path.name}"}

    if "batch_id" in data:
        return {"ok": False, "added": 0, "info": "Назначьте серверную партию на Мастер-ПК: «Партии и маркировка» → «Назначить посту». Рабочий ПК получит её автоматически."}
    codes = data.get("codes", [])
    if not codes:
        return {"ok": False, "added": 0, "info": f"В файле {package_path.name} нет кодов маркировки"}

    # The embedded layout is a legacy cache, never a source for the editable catalog.
    cached = data.get("template")
    tpl_code = str(data.get("template_code") or (cached.get("code") if isinstance(cached, dict) else "") or "").strip()
    tpl = store.get_template(tpl_code) if tpl_code else None
    if tpl_code and (not tpl or not tpl.get("config", {}).get("combined", {}).get("fields")):
        return {"ok": False, "added": 0,
                "info": "Макет заказа удалён или недоступен. Выберите нужный шаблон и нажмите «Привязать к заказу»."}
    tpl_name = tpl["name"] if tpl else ""

    point_id = _local_transfer_point(store, point_id)
    if not point_id:
        return {"ok": False, "added": 0, "info": "Пакет не загружен: настройте точку этого ПК в «Синхронизация»."}

    pc_label = worker_pc_name.strip() if worker_pc_name else get_pc_node_name(store)
    gtin_map_extra = data.get("gtin_map", [])
    batch_title = str(data.get("package_title") or package_path.stem.split("__")[0])

    save_res = save_codes_and_shk_links_to_db(
        store=store,
        point_id=point_id,
        codes=codes,
        gtin_map_extra=gtin_map_extra,
        batch_name=batch_title,
        package_id=package_path.name,
    )

    if not save_res.get("ok"):
        return {"ok": False, "added": 0, "info": save_res.get("info") or "Коды пакета не сохранены."}

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        data["claimed_by"] = f"{pc_label} ({point_id})"
        data["claimed_at"] = now_str
        _write_json(package_path, data)
    except Exception as e:
        log.warning("Не удалось обновить отметку транзита claimed_by для %s: %s", package_path.name, e)

    try:
        if store is not None:
            store.set_setting(f"last_import_{point_id}", now_str)
            store.set_setting(f"last_export_{point_id}", now_str)
    except Exception:
        pass

    added = save_res.get("added", 0)
    skipped = save_res.get("skipped_missing_gtin", 0)
    shk_val = data.get("shk") or data.get("gtin") or "—"
    return {
        "ok": True,
        "added": added,
        "total_in_file": len(codes),
        "shk": shk_val,
        "filename": package_path.name,
        "template_code": tpl_code,
        "template_name": tpl_name,
        "info": (
            f"С сервера через Мастер-ПК на ПК «{pc_label}» (точка {point_id}) "
            f"отправлен файл «{package_path.name}»: загружено {added} новых ДМ "
            f"(всего в пакете: {len(codes)}, ШК: {shk_val})."
            + (f" Без действительного GTIN пропущено кодов: {skipped}." if skipped else "")
        ),
    }


# ==============================================================================
# 4. ОБРАТНАЯ ОТПРАВКА ОТЧЁТОВ ЧЕРЕЗ МАСТЕР-ПК НА MS SQL SERVER
# ==============================================================================
def export_for_point(
    store,
    point_id: str,
    folder: Optional[Path] = None,
    only_new: bool = False,
) -> Dict[str, Any]:
    """Запрашивает свежие пакеты с MS SQL сервера через шлюз Мастер-ПК для выдачи точкам."""
    res = pull_packages_from_mssql_via_master(store, folder=folder, save_to_master_db=False)
    if res.get("ok") and point_id:
        try:
            store.set_setting(f"last_export_{point_id}", datetime.now().isoformat(timespec="seconds"))
        except Exception:
            pass
    return {
        "ok": res.get("ok", False),
        "count": res.get("total_codes", 0),
        "path": str(packages_dir(folder or get_sync_folder(store))),
        "info": res.get("info", ""),
    }


def export_for_all_points(
    store,
    folder: Optional[Path] = None,
    only_new: bool = False,
) -> Dict[str, Any]:
    """Обновляет транзитную витрину JSON-пакетов с MS SQL сервера через Мастер-ПК."""
    folder = folder or get_sync_folder(store)
    pkg_res = pull_packages_from_mssql_via_master(store, folder=folder, save_to_master_db=False)
    if not pkg_res.get("ok"):
        return {"ok": False, "total": 0, "info": pkg_res.get("info") or "Пакеты не обновлены."}
    pkg_cnt = len(pkg_res.get("packages", []))
    total = pkg_res.get("total_codes", 0)
    now_iso = datetime.now().isoformat(timespec="seconds")
    for p in getattr(store, "points", []) or []:
        try:
            store.set_setting(f"last_export_{p['id']}", now_iso)
        except Exception:
            pass
    return {
        "ok": True,
        "total": total,
        "info": f"Шлюз Мастер-ПК обновил с MS SQL сервера {pkg_cnt} JSON-пакетов (доступно {total} кодов ДМ)",
    }


def export_results_from_point(
    store,
    point_id: str,
    folder: Optional[Path] = None,
    only_new: bool = True,
) -> Dict[str, Any]:
    """
    Обычный ПК отправляет отчёт о напечатанных кодах через Мастер-ПК на MS SQL Server
    (и сохраняет транзитный файл в `sync/master/inbox/from_<точка>.json`).
    """
    folder = folder or get_sync_folder(store)
    ensure_layout(folder)

    since = store.get_setting(f"last_report_{point_id}") if only_new else None
    try:
        printed = store.printed_by_point(point_id, since=since)
    except Exception as e:
        log.error("export_results_from_point(%s): %s", point_id, e)
        return {"ok": False, "count": 0, "info": str(e)}

    payload = {
        "version": SYNC_VERSION,
        "direction": "worker_via_master_to_server",
        "point_id": point_id,
        "pc_name": get_pc_node_name(store),
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "printed_count": len(printed),
        "printed": printed,
    }
    path = inbox_path(folder, point_id)
    try:
        _write_json(path, payload)
    except Exception as e:
        return {"ok": False, "count": 0, "info": f"Ошибка записи транзитного отчёта: {e}"}

    # Одновременно прокидываем статусы через Мастер-ПК в MS SQL Server
    sql_updated = 0
    try:
        from mssql import MSSQLManager, load_mssql_config
        cfg = load_mssql_config(store)
        mapping = cfg.get("mapping", {}).get("status", {})
        table_name = mapping.get("table", "dbo.ChestnyZnakCodes")
        mgr = MSSQLManager(cfg)
        if printed:
            res_sql = mgr.export_code_statuses(mapping, table_name, printed)
            sql_updated = res_sql.get("updated", 0)
    except Exception as e:
        log.debug("Транзит отчёта в MS SQL: %s", e)

    now_iso = datetime.now().isoformat(timespec="seconds")
    store.set_setting(f"last_report_{point_id}", now_iso)
    return {
        "ok": True,
        "count": len(printed),
        "path": str(path),
        "info": (
            f"Точка {point_id} ({get_pc_node_name(store)}): через Мастер-ПК отправлено на MS SQL сервер "
            f"напечатанных ДМ — {len(printed)} (обновлено на сервере: {sql_updated})"
        ),
    }


def import_from_master(
    store,
    point_id: str,
    folder: Optional[Path] = None,
) -> Dict[str, Any]:
    """Точка читает транзитный пакет outbox/to_{point}.json."""
    folder = folder or get_sync_folder(store)
    path = outbox_path(folder, point_id)
    data = _read_json(path)
    if not data:
        return {"ok": True, "added": 0, "info": "Нет транзитного пакета"}

    return claim_and_import_json_package(store, path, point_id=point_id)


def _confirmed_print_records(rows: list) -> list:
    """Don't turn a reserved code or an unspecified result into a printed label."""
    confirmed = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("code"):
            continue
        status = str(row.get("status") or "").strip().lower()
        flag = row.get("printed", row.get("is_printed"))
        printed = status == "printed" if flag is None else flag in (1, "1", "true", "True")
        if printed:
            confirmed.append(dict(row, printed=1, is_printed=True, status=status or "printed"))
    return confirmed


_SQL_REPORT_LOCK = threading.Lock()
_REPORT_RECEIPT_LOCK = threading.Lock()
_REPORT_WAKE = threading.Event()
_REPORT_RECEIPTS_MAX = 50000


def _report_receipt_db(folder):
    processed = folder / "master" / "inbox" / "processed"
    processed.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(processed / "receipts.sqlite3", timeout=10)
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("CREATE TABLE IF NOT EXISTS receipts ("
                 "id INTEGER PRIMARY KEY, worker TEXT NOT NULL, batch TEXT NOT NULL, point TEXT NOT NULL,"
                 "UNIQUE(worker,batch))")
    return conn


def _report_batch_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise _SyncRequestError(400, "У отчёта нет постоянного идентификатора. Обновите Dotmark на рабочем ПК.")
    return value


def _report_admission(folder, worker, point, data):
    batch = _report_batch_id(data.get("report_id") or uuid4().hex)
    inbox = folder / "master" / "inbox" / "pending"
    target = inbox / f"report_{worker}_{batch}.json"
    verified = dict(data, worker_id=worker, point_id=point, report_id=batch)
    with _REPORT_RECEIPT_LOCK, closing(_report_receipt_db(folder)) as conn:
        previous = conn.execute("SELECT point FROM receipts WHERE worker=? AND batch=?", (worker,batch)).fetchone()
        if previous:
            if previous[0] != point:
                raise _SyncRequestError(409, "Ранее подтверждённый отчёт относится к другой точке.")
            return target
        if target.exists():
            if _read_json(target) != verified:
                raise _SyncRequestError(409, "Ранее принятый отчёт с этим номером отличается.")
            return target
        _write_json(target, verified, enrich=False, durable=True)
    return target


def _already_delivered(folder, worker, batch):
    with _REPORT_RECEIPT_LOCK, closing(_report_receipt_db(folder)) as conn:
        return conn.execute("SELECT 1 FROM receipts WHERE worker=? AND batch=?", (worker, batch)).fetchone() is not None


def _mark_delivered(folder, path, worker, batch, point):
    with _REPORT_RECEIPT_LOCK, closing(_report_receipt_db(folder)) as conn, conn:
        conn.execute("INSERT OR IGNORE INTO receipts(worker,batch,point) VALUES(?,?,?)", (worker, batch, point))
        conn.execute("DELETE FROM receipts WHERE id <= (SELECT COALESCE(MAX(id),0) FROM receipts) - ?",
                     (_REPORT_RECEIPTS_MAX,))
    # The server may crash between receipt commit and unlink. On restart the receipt wins.
    path.unlink(missing_ok=True)


def import_results_at_master(store, folder: Optional[Path] = None) -> Dict[str, Any]:
    with _SQL_REPORT_LOCK:
        return _deliver_pending_reports(store, folder)


def _deliver_pending_reports(store, folder):
    """Migrate legacy inbox files and drain authenticated reports, retaining failures."""

    folder = folder or get_sync_folder(store)
    inbox_dir = folder / "master" / "inbox"
    if not inbox_dir.exists():
        return {"ok": True, "total": 0, "info": "Нет входящих отчётов от обычных ПК для отправки на сервер"}

    total = 0
    sql_total = 0
    lines = []
    failed = False

    from mssql import MSSQLManager, load_mssql_config
    cfg = load_mssql_config(store)
    mapping = cfg.get("mapping", {}).get("status", {})
    table_name = mapping.get("table", "dbo.ChestnyZnakCodes")
    mgr = MSSQLManager(cfg)

    files = sorted((inbox_dir / "pending").glob("report_*.json")) + sorted(inbox_dir.glob("from_*.json"))
    for path in files:
        pending = path.parent.name == "pending"
        data = _read_json(path)
        if not isinstance(data, dict):
            failed = True
            lines.append(f"  {path.name}: отчёт не удалось прочитать")
            continue
        point_id = str(data.get("point_id") or "").strip() or path.stem[len("from_"):].strip()
        if not point_id:
            failed = True
            lines.append(f"  {path.name}: точка не указана, отчёт не отправлен")
            continue
        rows = data.get("printed", [])
        if not isinstance(rows, list):
            failed = True
            lines.append(f"  {point_id}: неверный состав отчёта, отчёт не отправлен")
            continue
        worker_id = data.get("worker_id") if pending else None
        report_id = data.get("report_id") if pending else None
        if worker_id and report_id and _already_delivered(folder, worker_id, report_id):
            path.unlink(missing_ok=True)
            continue
        records = _confirmed_print_records(rows)
        if len(records) < len(rows):
            lines.append(f"  {point_id}: пропущено записей без подтверждённой печати — {len(rows) - len(records)}")
        try:
            scanner_rows = 0
            if pending and data.get("scanner_stats"):
                scanner_rows = _merge_remote_scanner_stats(
                    data["scanner_stats"], point_id, strict=True, source_node=worker_id or "",
                )
            if records and worker_id:
                external, updated, unconfirmed = mgr.export_supplier_statuses(records, worker_id=worker_id)
            elif records:
                external, updated, unconfirmed = mgr.export_supplier_statuses(records)
            else:
                external, updated, unconfirmed = [], 0, 0
            sql_total += updated
            not_found = 0
            if external:
                res_sql = mgr.export_code_statuses(mapping, table_name, external)
                sql_total += res_sql.get("updated", 0)
                not_found = res_sql.get("not_found", 0)
                if not_found:
                    lines.append(f"  {point_id}: кодов не найдено в SQL Server — {not_found}")
            if unconfirmed:
                lines.append(f"  {point_id}: марок без подтверждения в SQL Server — {unconfirmed}; отчёт сохранён для повтора")
            delivered = max(0, len(records) - not_found - unconfirmed)
            total += delivered
            if records:
                lines.append(f"  {point_id}: записей обработано в SQL Server — {delivered}")
            if scanner_rows:
                lines.append(f"  {point_id}: записей сканеров сохранено на Мастер-ПК — {scanner_rows}")
            if not_found or unconfirmed:
                failed = True  # keep unresolved records for the next retry
                continue
            if worker_id and report_id:
                _mark_delivered(folder, path, worker_id, report_id, point_id)
            else:
                done = inbox_dir / "processed"
                done.mkdir(exist_ok=True)
                archived = done / (path.name if pending else f"{path.stem}_{uuid4().hex}.json")
                path.rename(archived)
            if delivered:
                store.set_setting(f"last_import_{point_id}", datetime.now().isoformat(timespec="seconds"))
        except Exception as e:
            log.error("Ошибка транзита в MS SQL (%s): %s", point_id, e)
            failed = True
            lines.append(f"  {point_id}: не удалось завершить отправку в SQL Server")

    header = f"Записей обработано в SQL Server: {total} (обновлено: {sql_total})"
    return {
        "ok": not failed,
        "total": total,
        "info": "\r\n".join([header] + lines) if lines else header,
    }


# ==============================================================================
# ЖИВОЙ МОНИТОРИНГ АКТИВНОСТИ ПК И ТОЧЕК (HEARTBEAT)
# ==============================================================================

def _known_heartbeat_point_label(store, heartbeat):
    """Return one display name for a worker already matched at its declared point."""
    point_id = heartbeat["point_id"]
    if store is None or heartbeat["role"] != "worker" or not point_id:
        return None
    try:
        point = store.get_point(point_id)
        if not point or not point.get("name"):
            return None
        names = {heartbeat["hostname"].strip().casefold(), heartbeat["node_name"].strip().casefold()} - {""}
        if any(names.intersection({str(comp.get(field) or "").strip().casefold() for field in ("sync_node", "name")})
               for comp in store.list_computers(point_id=point_id)):
            return {"point_id": point["id"], "name": point["name"]}
    except Exception:
        pass  # Missing optional display metadata must not break heartbeats.
    return None


def _remember_master_point_label(store, point_id, address, value):
    """Names from the configured Master are presentation-only and limited to the same point."""
    location = getattr(store, "local_point", None)
    if location is None or location.point_id != point_id or get_pc_role(store) != "worker":
        return
    if get_master_address(store) != address:
        return  # connection settings changed while the request was in progress
    name = value.get("name") if isinstance(value, dict) and value.get("point_id") == point_id else None
    name = name.strip() if isinstance(name, str) else ""
    store._master_point_label = (point_id, name, address) if name else None


def heartbeats_dir(folder: Path) -> Path:
    return Path(folder) / "heartbeats"


def publish_pc_heartbeat(store=None) -> Optional[Path]:
    """
    Публикует живой маячок текущего ПК в <sync_folder>/heartbeats/<node>.json,
    чтобы Мастер-ПК видел реальное онлайн-состояние каждой точки и её оборудования.
    """
    import socket
    import time
    try:
        folder = get_sync_folder(store)
        hb_dir = heartbeats_dir(folder)
        role = get_pc_role(store)
        node_name = get_pc_node_name(store)
        point_id = getattr(store, "current_point", None) or ""
        if not point_id:
            return None  # don't register an invented T-01 on the master
        hostname = socket.gethostname().strip()

        local_ip = "127.0.0.1"
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.05)
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
            s.close()
        except Exception:
            try:
                local_ip = socket.gethostbyname(hostname)
            except Exception:
                pass

        printers_online = 0
        scanners_online = 0
        printer_names: List[str] = []
        scanner_names: List[str] = []
        try:
            from device_discovery import detect_local_printers, detect_local_scanners
            pr_list = detect_local_printers(connected_only=True, force_refresh=False) or []
            sc_list = detect_local_scanners(connected_only=True, force_refresh=False) or []
            printers_online = len(pr_list)
            scanners_online = len(sc_list)
            printer_names = [str(p.get("name") or "") for p in pr_list if p.get("name")]
            scanner_names = [
                f"{s.get('name')} ({s.get('connect_type', 'USB')})"
                if s.get("connect_type") else str(s.get("name"))
                for s in sc_list if s.get("name")
            ]
        except Exception:
            pass

        safe_key = _sanitize_filename_part(f"{point_id}_{node_name or hostname}", max_len=48)
        hb_path = hb_dir / f"{safe_key}.json"
        payload = {
            "point_id": point_id,
            "node_name": node_name or hostname,
            "hostname": hostname,
            "ip": local_ip,
            "role": role,
            "printers_online": printers_online,
            "scanners_online": scanners_online,
            "printer_names": printer_names,
            "scanner_names": scanner_names,
            "ts": time.time(),
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        if role != "master":
            snapshot = scan_reporting.local_snapshot(payload["node_name"], publish=True)
            payload["scan_summary"] = snapshot
            payload["worker_id"] = snapshot["node_id"]
            send_http_heartbeat(store, payload)
            return None  # only the authenticated Master writes the network heartbeat
        _write_json(hb_path, payload)
        return hb_path
    except Exception:
        return None


def scanner_summary_path(folder: Path, node_id: str) -> Path:
    return Path(folder) / "scanner_summaries" / f"{node_id}.json"


def read_shared_scanner_summaries(store) -> None:
    # Shared files have no authenticated origin. Remote summaries now arrive over TLS only.
    return None


def read_pc_heartbeats(folder: Optional[Path] = None, max_age_sec: float = 90.0) -> Dict[str, dict]:
    """
    Читает активные маячки ПК из <sync_folder>/heartbeats/*.json.
    Возвращает словарь по имени, hostname, IP, точке и ID рабочего ПК.
    Для каждого рабочего ПК учитывается только его самый свежий маячок.
    """
    import time

    now = time.time()
    current_workers: Dict[str, dict] = {}
    other_heartbeats = []

    def add_heartbeat(data: dict, fallback_ts: float = 0.0) -> None:
        age = now - (float(data.get("ts") or 0) or fallback_ts)
        if not 0 <= age <= max_age_sec:
            return
        heartbeat = dict(data, _age_sec=age)
        worker_id = str(data.get("worker_id") or "").strip().lower()
        if data.get("role") == "worker" and worker_id:
            previous = current_workers.get(worker_id)
            if previous is None or age < previous["_age_sec"]:
                current_workers[worker_id] = heartbeat
        else:
            other_heartbeats.append(heartbeat)

    for heartbeat in list(_HTTP_HEARTBEATS.values()):
        add_heartbeat(heartbeat)

    hb_dir = heartbeats_dir(folder if folder is not None else get_sync_folder(None))
    try:
        for path in hb_dir.glob("*.json"):
            data = _read_json(path)
            if not isinstance(data, dict):
                continue
            try:
                if data.get("role") == "master":
                    add_heartbeat(data, path.stat().st_mtime)
            except (OSError, TypeError, ValueError) as exc:
                log.debug("Не удалось учесть сетевой маячок %s: %s", path, exc)
    except OSError as exc:
        log.debug("Папка сетевых маячков недоступна: %s", exc)

    result = {}
    # Самый свежий маячок также получает общие ключи (например, имя точки).
    for heartbeat in sorted([*current_workers.values(), *other_heartbeats], key=lambda hb: hb["_age_sec"]):
        for field in ("node_name", "hostname", "ip", "point_id"):
            key = str(heartbeat.get(field) or "").strip().lower()
            if key:
                result.setdefault(key, heartbeat)
    result.update(current_workers)
    return result


# ==============================================================================
# ПРЯМОЙ СЕТЕВОЙ HTTP/JSON-ОБМЕН В ЛОКАЛЬНОЙ СЕТИ (ПОРТ 8765)
# ==============================================================================

DEFAULT_SYNC_PORT = 8765
_HTTP_SERVER = None
_HTTP_SERVER_THREAD = None
_HTTP_SERVER_LOCK = threading.Lock()
_HTTP_HEARTBEATS: Dict[Tuple[str, str], dict] = {}


def get_master_address(store=None) -> Tuple[str, int]:
    """Возвращает (ip_или_хост, порт) Мастер-ПК из настроек store или config.json."""
    host = ""
    port = DEFAULT_SYNC_PORT
    if store is not None and hasattr(store, "get_setting"):
        try:
            host = str(store.get_setting("master_host") or "").strip()
            p_raw = store.get_setting("master_port")
            if p_raw:
                port = int(p_raw)
        except Exception:
            pass
    if not host:
        try:
            cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
            if cfg_path.exists():
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                host = str(data.get("master_host") or "").strip()
                if data.get("master_port"):
                    port = int(data["master_port"])
        except Exception:
            pass
    return host, port


def set_master_address(store, host: str, port: int = DEFAULT_SYNC_PORT) -> None:
    """Сохраняет IP-адрес и порт Мастер-ПК в store и config.json."""
    host_clean = str(host or "").strip()
    port_val = int(port or DEFAULT_SYNC_PORT)
    if store is not None and hasattr(store, "set_setting"):
        try:
            store.set_setting("master_host", host_clean)
            store.set_setting("master_port", str(port_val))
        except Exception:
            pass
    try:
        cfg_path = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn" / "config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["master_host"] = host_clean
        data["master_port"] = port_val
        cfg_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def _sync_tls_settings():
    profile = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
    try:
        settings = json.loads((profile / "sync_tls.json").read_text(encoding="utf-8"))
        if not isinstance(settings, dict):
            raise ValueError
    except FileNotFoundError:
        raise ValueError("Настройте защищённую синхронизацию в sync_tls.json. См. справку «Сетевое подключение».") from None
    except (ValueError, OSError):
        raise ValueError("Не удалось прочитать настройки защищённой синхронизации sync_tls.json.") from None
    return settings


def _sync_tls_context(settings, *, master=False):
    try:
        ca, cert, key = (settings[name] for name in ("ca_file", "cert_file", "key_file"))
        if not all(isinstance(p, str) and Path(p).is_absolute() for p in (ca, cert, key)):
            raise ValueError
        if master:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.verify_mode = ssl.CERT_REQUIRED
        else:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.hostname_checks_common_name = False
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cafile=ca)
        # No password prompt on startup. Install the key on a protected Windows profile.
        context.load_cert_chain(cert, key, password=lambda: "")
        return context
    except (KeyError, TypeError, ValueError, OSError):
        raise ValueError("Не удалось загрузить сертификаты TLS. Проверьте ca_file, cert_file и key_file.") from None


def _master_tls_options(settings):
    try:
        bind_host = IPv4Address(settings.get("bind_host", "127.0.0.1"))
        workers = settings.get("workers", {})
        if (bind_host.is_unspecified or bind_host.is_multicast or not isinstance(workers, dict)
                or not all(re.fullmatch(r"[0-9a-f]{32}", worker) and isinstance(point, str) and point.strip()
                           for worker, point in workers.items())):
            raise ValueError
        return str(bind_host), {worker: point.strip() for worker, point in workers.items()}
    except (TypeError, ValueError):
        raise ValueError("Проверьте bind_host и список разрешённых рабочих ПК в sync_tls.json.") from None


def sync_transport_status(store=None, *, master=False):
    details = {}
    if not master and store is not None:
        import db
        try:
            details["worker_id"] = db.get_node_id()
        except Exception:
            log.debug("Не удалось прочитать идентификатор этого ПК.")
    try:
        settings = _sync_tls_settings()
        _sync_tls_context(settings, master=master)
        if master:
            bind_host, workers = _master_tls_options(settings)
            server = _HTTP_SERVER
            actual_host, port = server.server_address if server is not None else (bind_host, DEFAULT_SYNC_PORT)
            return {"ok": True, "info": f"Сертификаты TLS настроены · {actual_host} · разрешённых ПК: {len(workers)}",
                    "bind_host": actual_host, "port": port}
        return dict(details, ok=True, info="Сертификаты TLS настроены. Проверьте соединение с Мастер-ПК.")
    except ValueError as exc:
        return dict(details, ok=False, info=str(exc))


def _worker_tls_identity(cert):
    prefix = "urn:dotmark:worker:"
    identities = [value[len(prefix):] for kind, value in cert.get("subjectAltName", ())
                  if kind == "URI" and value.startswith(prefix)]
    return identities[0] if len(identities) == 1 and re.fullmatch(r"[0-9a-f]{32}", identities[0]) else ""


def _open_sync_https(request, timeout, context):
    # An installed OS/Internet proxy is not part of the private Dotmark link.
    from urllib.request import build_opener, HTTPSHandler, HTTPRedirectHandler, ProxyHandler

    class DirectEndpoint(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    return build_opener(ProxyHandler({}), HTTPSHandler(context=context), DirectEndpoint()).open(
        request, timeout=timeout,
    )


def _sync_json_bytes(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _http_json_request(
    host: str,
    port: int,
    path: str,
    method: str = "GET",
    payload: Optional[dict] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Выполняет HTTP/JSON-запрос к Мастер-ПК без внешних зависимостей (urllib)."""
    import urllib.request
    import urllib.error

    context = _sync_tls_context(_sync_tls_settings())
    url = f"https://{host}:{int(port)}{path}"
    body_bytes = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        body_bytes = _sync_json_bytes(payload)
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
    try:
        response = _open_sync_https(req, timeout, context)
    except urllib.error.HTTPError as exc:
        response = exc
    with response as resp:
        raw = resp.read().decode("utf-8")
        if not raw.strip():
            return {"ok": False, "error": "Мастер-ПК вернул пустой ответ"}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {"ok": False, "error": "Мастер-ПК вернул ответ неверного формата"}
        if isinstance(response, urllib.error.HTTPError):
            data["ok"] = False
        return data


def test_master_connection(host: str, port: int = DEFAULT_SYNC_PORT, timeout: float = 2.5, *, store=None) -> Dict[str, Any]:
    """Проверяет связь с Мастер-ПК по локальной сети на порту 8765."""
    import time
    h = str(host or "").strip()
    if not h:
        return {"ok": False, "info": "Укажите IP-адрес Мастер-ПК."}
    point = _local_transfer_point(store)
    if not point:
        return {"ok": False, "info": "Сначала сохраните точку этого рабочего ПК в «Синхронизация»."}
    from db import get_node_id
    t0 = time.time()
    try:
        res = _http_json_request(h, port, "/api/status", method="POST", timeout=timeout,
                                 payload={"node_id": get_node_id(), "point_id": point})
        ms = round((time.time() - t0) * 1000.0, 1)
        if res.get("ok"):
            node = res.get("node") or res.get("hostname") or h
            return {
                "ok": True,
                "latency_ms": ms,
                "master_node": node,
                "info": f"Мастер-ПК ({node}) подтвердил сертификат и точку {point} · {ms} мс",
            }
        return {"ok": False, "info": res.get("error") or "Мастер-ПК не подтвердил подключение."}
    except Exception as e:
        return {
            "ok": False,
            "info": (
                f"Не удалось подключиться к {h}:{port} ({e}). "
                f"Проверьте, что Dotmark запущен на Мастер-ПК и порт {port} открыт в брандмауэре."
            ),
        }


def register_worker_heartbeats(heartbeats) -> None:
    """Зарегистрировать точки и рабочие ПК из полученных сетевых маячков."""
    import db

    workers = {}
    for heartbeat in heartbeats:
        if heartbeat.get("role", "worker") != "worker":
            continue
        point_id = str(heartbeat.get("point_id") or "").strip()
        hostname = str(heartbeat.get("hostname") or "").strip()
        node_name = str(heartbeat.get("node_name") or hostname).strip()
        if point_id and node_name:
            workers[(point_id, node_name.lower())] = (
                point_id, node_name, hostname, str(heartbeat.get("ip") or "").strip()
            )
    if not workers:
        return

    with db.get_conn() as conn:
        # HTTP-приём и обновление дерева могут регистрировать один и тот же ПК.
        conn.execute("BEGIN IMMEDIATE")
        changed_points = set()
        for point_id, node_name, hostname, ip_addr in workers.values():
            lookup_ip = ip_addr if ip_addr not in ("127.0.0.1", "::1", "0.0.0.0") else ""
            comp = conn.execute(
                """
                SELECT id, ip, sync_node, online, deleted
                FROM computers
                WHERE point_id = ?
                  AND (LOWER(sync_node) = LOWER(?) OR LOWER(name) = LOWER(?)
                       OR (? != '' AND LOWER(name) = LOWER(?))
                       OR (? != '' AND ip = ?))
                ORDER BY deleted,
                         CASE WHEN LOWER(sync_node) = LOWER(?) THEN 0
                              WHEN LOWER(name) IN (LOWER(?), LOWER(?)) THEN 1
                              ELSE 2 END, sort_order, id
                LIMIT 1
                """,
                (point_id, node_name, node_name, hostname, hostname, lookup_ip, lookup_ip,
                 node_name, node_name, hostname),
            ).fetchone()
            if comp is not None and comp["deleted"]:
                continue

            conn.execute(
                "INSERT INTO points (id, name, address) VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                (point_id, f"Пост {point_id}", "Добавлен автоматически по сети"),
            )
            if comp is None:
                conn.execute(
                    "INSERT INTO computers (id, node_id, point_id, name, ip, role, sync_node, "
                    "sync_enabled, online) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 1)",
                    (uuid4().hex, db.get_node_id(conn), point_id, node_name, ip_addr, "Рабочий пост", node_name),
                )
                changed_points.add(point_id)
            else:
                current_ip = lookup_ip or comp["ip"]
                if (current_ip, node_name, 1) != (comp["ip"], comp["sync_node"], comp["online"]):
                    conn.execute(
                        "UPDATE computers SET ip = ?, sync_node = ?, online = 1 "
                        "WHERE id = ?",
                        (current_ip, node_name, comp["id"]),
                    )
                    changed_points.add(point_id)

        for point_id in changed_points:
            db.sync_computers_json(conn, point_id)


def _merge_remote_scanner_stats(rows: list, report_point_id: str = "", *, strict=False, source_node="") -> int:
    """Сохраняет на Мастер-ПК статистику сканеров от Рабочих ПК без дубликатов."""
    if not rows:
        return 0
    inserted = 0
    skipped = 0
    try:
        import db
        with db.get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scanner_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    date_str TEXT NOT NULL,
                    point_id TEXT NOT NULL,
                    scanner_name TEXT NOT NULL,
                    printer_name TEXT DEFAULT '',
                    gtin TEXT DEFAULT '',
                    sn TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'unknown',
                    operator_name TEXT DEFAULT ''
                )
                """
            )
            columns = {col[1] for col in conn.execute("PRAGMA table_info(scanner_stats)")}
            if "operator_name" not in columns:
                conn.execute("ALTER TABLE scanner_stats ADD COLUMN operator_name TEXT DEFAULT ''")
            if "source_node" not in columns:
                conn.execute("ALTER TABLE scanner_stats ADD COLUMN source_node TEXT NOT NULL DEFAULT ''")
            if "source_seq" not in columns:
                conn.execute("ALTER TABLE scanner_stats ADD COLUMN source_seq INTEGER")
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS scanner_stats_source_event "
                         "ON scanner_stats(source_node,source_seq) WHERE source_seq IS NOT NULL")
            for r in rows:
                if not isinstance(r, dict):
                    continue
                ts = str(r.get("ts") or "")
                date_str = str(r.get("date_str") or ts[:10])
                pt = str(r.get("point_id") or "").strip() or report_point_id
                sc = str(r.get("scanner_name") or "").strip()
                st = str(r.get("status") or "").strip()
                if not ts or not pt or not sc or not st:
                    skipped += 1
                    continue
                pr = str(r.get("printer_name") or "")
                gtin = str(r.get("gtin") or "")
                sn = str(r.get("sn") or "")
                op = str(r.get("operator_name") or "")
                sequence = r.get("source_seq")
                seq = sequence if source_node and type(sequence) is int and sequence > 0 else None
                if seq is None and conn.execute(
                    "SELECT 1 FROM scanner_stats WHERE ts = ? AND point_id = ? AND scanner_name = ? AND sn = ? LIMIT 1",
                    (ts, pt, sc, sn),
                ).fetchone():
                    continue
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO scanner_stats "
                    "(ts,date_str,point_id,scanner_name,printer_name,gtin,sn,status,operator_name,source_node,source_seq) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (ts, date_str, pt, sc, pr, gtin, sn, st, op, source_node, seq),
                )
                inserted += max(0, cursor.rowcount)
            conn.commit()
    except Exception as e:
        if strict:
            raise
        log.debug("merge_remote_scanner_stats: %s", e)
    if skipped:
        log.warning("Пропущено записей о сканировании без времени, точки, сканера или статуса: %d", skipped)
    return inserted


# Legacy reports include all used/printed rows, so their limit is deliberately
# higher than the one for heartbeats and other ordinary JSON requests.
_SYNC_HTTP_BODY_LIMIT = 16 * 1024 * 1024
_SYNC_HTTP_REPORT_LIMIT = 64 * 1024 * 1024
_SYNC_HTTP_IO_TIMEOUT = 10.0


class _SyncRequestError(Exception):
    """Request error whose message is safe to return to a workstation."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _read_sync_json_body(headers, stream, max_bytes: int) -> dict:
    if headers.get_all("Transfer-Encoding"):
        raise _SyncRequestError(400, "Мастер-ПК принимает только запросы с известным размером")
    lengths = headers.get_all("Content-Length", [])
    if not lengths:
        return {}
    if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,12}", lengths[0].strip()):
        raise _SyncRequestError(400, "Недопустимый размер запроса")
    length = int(lengths[0])
    if length > max_bytes:
        raise _SyncRequestError(413, f"Запрос больше допустимых {max_bytes // (1024 * 1024)} МБ")
    if length == 0:
        return {}
    try:
        raw = stream.read(length)
    except (TimeoutError, socket.timeout):
        raise _SyncRequestError(408, "Истекло время чтения запроса") from None
    if len(raw) != length:
        raise _SyncRequestError(400, "Тело запроса получено не полностью")
    try:
        text = raw.decode("utf-8")
        data = json.loads(text) if text.strip() else {}
    except (ValueError, RecursionError):
        raise _SyncRequestError(400, "Некорректный JSON в кодировке UTF-8") from None
    if not isinstance(data, dict):
        raise _SyncRequestError(400, "В запросе ожидается объект JSON")
    return data


def _required_report_point(point_id) -> str:
    if point_id is None or isinstance(point_id, str) and not point_id.strip():
        raise _SyncRequestError(400, "Не указана точка рабочего ПК. Настройте её в «Синхронизация».")
    if not isinstance(point_id, str):
        raise _SyncRequestError(400, "Недопустимый код точки")
    return point_id.strip()


def _http_report_target(folder: Path, point_id) -> Tuple[str, Path]:
    """Keep existing point IDs and legacy filenames, but never interpret an ID as a path."""
    point_id = _required_report_point(point_id)
    if (point_id in {".", ".."} or len(point_id) > 128
            or re.search(r'[\\/:*?"<>|\x00-\x1f\x7f]', point_id)):
        raise _SyncRequestError(400, "Недопустимый код точки")
    try:
        # Windows limits filename components in UTF-16 code units, not code points.
        if len(point_id.encode("utf-16-le")) > 256:
            raise _SyncRequestError(400, "Недопустимый код точки")
        inbox = (folder / "master" / "inbox").resolve()
        target = inbox / f"from_{point_id}.json"
        temp = target.with_suffix(".tmp")
        if target.resolve() != target or temp.resolve() != temp:
            raise _SyncRequestError(400, "Недопустимый путь отчёта")
    except (OSError, RuntimeError, ValueError):
        raise _SyncRequestError(400, "Недопустимый путь отчёта") from None
    return point_id, target


def start_master_http_server(store=None, port: int = DEFAULT_SYNC_PORT) -> bool:
    """Запускает встроенный HTTP/JSON-сервер на Мастер-ПК (порт 8765) в фоновом потоке."""
    global _HTTP_SERVER, _HTTP_SERVER_THREAD
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import time
    import socket

    with _HTTP_SERVER_LOCK:
        if _HTTP_SERVER is not None:
            return True

        try:
            tls_settings = _sync_tls_settings()
            tls_context = _sync_tls_context(tls_settings, master=True)
            bind_host, enrolled = _master_tls_options(tls_settings)
        except ValueError as exc:
            log.warning("Синхронизация не запущена: %s", exc)
            return False
        folder = get_sync_folder(store)
        ensure_layout(folder)
        node_name = get_pc_node_name(store)
        hostname = socket.gethostname().strip()

        class DotmarkTlsServer(ThreadingHTTPServer):
            def process_request_thread(self, request, client_address):
                request.settimeout(_SYNC_HTTP_IO_TIMEOUT)
                try:
                    secure = tls_context.wrap_socket(request, server_side=True)
                except (OSError, ssl.SSLError):
                    self.close_request(request)
                    return
                super().process_request_thread(secure, client_address)

        class DotmarkSyncHandler(BaseHTTPRequestHandler):
            timeout = _SYNC_HTTP_IO_TIMEOUT

            def log_message(self, format, *args):
                # Не засоряем stdout стандартными HTTP-логами
                return

            def _send_json(self, code: int, obj: dict):
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _worker(self):
                worker = _worker_tls_identity(self.connection.getpeercert() or {})
                if worker not in enrolled:
                    raise _SyncRequestError(403, "Этот рабочий ПК не зарегистрирован на Мастер-ПК.")
                return worker, enrolled[worker]

            def _read_json_body(self) -> dict:
                limit = _SYNC_HTTP_REPORT_LIMIT if self.path == "/api/report" else _SYNC_HTTP_BODY_LIMIT
                return _read_sync_json_body(self.headers, self.rfile, limit)

            def _send_internal_error(self, error):
                log.warning("[SyncHTTP] Ошибка обработки запроса: %s", type(error).__name__)
                self._send_json(500, {"ok": False, "error": "Мастер-ПК не смог обработать запрос"})

            def do_GET(self):
                try:
                    worker, point = self._worker()
                    if self.path == "/api/ping":
                        self._send_json(200, {
                            "ok": True,
                            "role": "master",
                            "node": node_name,
                            "hostname": hostname,
                            "port": port,
                        })
                    elif self.path == "/api/points":
                        store.reload_points()
                        self._send_json(200, {"ok": True, "points": [
                            {"id": point["id"], "name": point["name"]} for point in store.points
                        ]})
                    elif self.path == "/api/packages":
                        pkgs = list_available_json_packages(store, folder=folder)
                        if not pkgs and store is not None:
                            try:
                                ensure_packages_from_local_pool(store, folder=folder)
                                pkgs = list_available_json_packages(store, folder=folder, auto_query_server=False)
                            except Exception:
                                pass
                        legacy = [
                            {key: value for key, value in pkg.items() if key not in ("path", "sample_dm")}
                            for pkg in pkgs if not pkg.get("is_server_batch") and pkg.get("point_id") == point
                            and pkg.get("claimed_by") in (None, "", worker)
                        ]
                        self._send_json(200, {"ok": True, "packages": legacy})
                    elif self.path == "/api/templates":
                        tpls = store.list_templates() if (store is not None and hasattr(store, "list_templates")) else []
                        bnds = store.list_bindings() if (store is not None and hasattr(store, "list_bindings")) else []
                        self._send_json(200, {"ok": True, "templates": tpls, "bindings": bnds})
                    elif self.path == "/api/heartbeats":
                        heartbeats = read_pc_heartbeats(folder)
                        self._send_json(200, {"ok": True, "heartbeats": {
                            key: hb for key, hb in heartbeats.items() if hb.get("worker_id") == worker
                        }})
                    else:
                        self._send_json(404, {"ok": False, "error": "Not found"})
                except _SyncRequestError as exc:
                    self.close_connection = True
                    self._send_json(exc.status, {"ok": False, "error": str(exc)})
                except (ConnectionError, TimeoutError, socket.timeout):
                    self.close_connection = True
                except Exception as e:
                    self._send_internal_error(e)

            def do_POST(self):
                try:
                    worker, point = self._worker()
                    data = self._read_json_body()
                    if self.path == "/api/status":
                        if data.get("node_id") != worker or data.get("point_id") != point:
                            raise _SyncRequestError(403, "Сертификат рабочей станции не зарегистрирован для сохранённой точки.")
                        self._send_json(200, {"ok": True, "node": node_name, "point_id": point})
                    elif self.path == "/api/heartbeat":
                        if data.get("worker_id") != worker or data.get("point_id") != point:
                            raise _SyncRequestError(403, "Привязка точки или сертификата рабочего ПК не совпадает.")
                        client_ip = str(self.client_address[0] or "").strip()
                        hb = {
                            "point_id": str(data.get("point_id") or "").strip(),
                            "node_name": str(data.get("node_name") or data.get("hostname") or client_ip).strip(),
                            "hostname": str(data.get("hostname") or "").strip(),
                            "worker_id": str(data.get("worker_id") or "").strip(),
                            "ip": client_ip,
                            "role": "worker",
                            "printers_online": int(data.get("printers_online") or 0),
                            "scanners_online": int(data.get("scanners_online") or 0),
                            "printer_names": list(data.get("printer_names") or []),
                            "scanner_names": list(data.get("scanner_names") or []),
                            "ts": time.time(),
                            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }
                        if not hb["point_id"]:
                            self._send_json(400, {"ok": False, "error": "Укажите точку этого ПК"})
                            return
                        point_label = _known_heartbeat_point_label(store, hb)
                        register_worker_heartbeats((hb,))
                        summary = data.get("scan_summary")
                        if isinstance(summary, dict) and summary.get("node_id") == worker:
                            scan_reporting.save_remote(summary, expected_point=point)
                        heartbeat_key = (point, worker)
                        _HTTP_HEARTBEATS[heartbeat_key] = hb
                        hb_file = heartbeats_dir(folder) / (
                            _sanitize_filename_part(f"{hb['point_id']}_{hb['node_name']}", max_len=48) + ".json"
                        )
                        try:
                            _write_json(hb_file, hb)
                        except OSError as exc:
                            log.warning("Не удалось сохранить сетевой маячок %s: %s", hb_file, exc)
                        self._send_json(200, {"ok": True, "point_label": point_label})

                    elif self.path == "/api/code-history":
                        from mssql import MSSQLManager, load_mssql_config
                        worker_id = str(data.get("node_id") or "")
                        if worker_id != worker:
                            raise _SyncRequestError(403, "Идентификатор отчёта не соответствует сертификату рабочего ПК.")
                        events = data.get("events")
                        if not re.fullmatch(r"[0-9a-f]{32}", worker_id) or not isinstance(events, list) or not 1 <= len(events) <= 200:
                            self._send_json(400, {"ok": False, "error": "Недопустимый отчёт истории"})
                            return
                        if not all(
                            isinstance(e, dict) and type(e.get("seq")) is int and e["seq"] > 0
                            and all(isinstance(e.get(k), str) for k in ("code", "event", "status", "ts"))
                            and (
                                (e["event"] in ("queued", "printing", "printed", "failed", "uncertain", "retry", "confirmed")
                                 and e["status"] in ("queued", "printing", "printed", "failed", "uncertain"))
                                or (e["event"] == e["status"] == "rejected" and type(e.get("batch_id")) is int
                                    and 0 < e["batch_id"] < 2**63 and e.get("is_copy") == 0)
                            )
                            and e.get("is_copy") in (0,1)
                            for e in events
                        ):
                            self._send_json(400, {"ok": False, "error": "Недопустимое событие истории"})
                            return
                        config = load_mssql_config(store)
                        if not config.get("server"):
                            self._send_json(503, {"ok": False, "error": "SQL Server не настроен"})
                            return
                        acks = MSSQLManager(config).save_code_history(worker_id, str(data.get("pc_name") or ""), events)
                        self._send_json(200, {"ok": True, "acked_seqs": acks})

                    elif self.path == "/api/active-order":
                        from mssql import MSSQLManager, load_mssql_config
                        worker_id = str(data.get("node_id") or "")
                        revision = str(data.get("revision") or "")
                        if worker_id != worker:
                            raise _SyncRequestError(403, "Идентификатор назначения не соответствует сертификату рабочего ПК.")
                        if not re.fullmatch(r"[0-9a-f]{32}", worker_id):
                            self._send_json(400, {"ok": False, "error": "Рабочий ПК не зарегистрирован"})
                            return
                        config = load_mssql_config(store)
                        active = data.get("active_template_codes")
                        if revision and isinstance(active, list) and active:
                            known = {tpl["code"] for tpl in store.list_templates()}
                            if any(isinstance(code, str) and code not in known for code in active):
                                revision = ""  # a deleted layout invalidates an unchanged order
                        if not config.get("server"):
                            raise _SyncRequestError(503, "SQL Server не настроен.")
                        order = MSSQLManager(config).supplier_order_for_post(worker_id, revision, point_id=point)
                        if order and order.get("point_changed"):
                            self._send_json(409, {"ok": False, "order_state": "point_changed",
                                                  "error": "Старое назначение не относится к этой точке. Назначьте партию этому ПК заново на Мастер-ПК."})
                            return
                        if not order or order.get("unchanged"):
                            state = "unchanged" if order else "none"
                            self._send_json(200, {"ok": True, "order_state": state, "template_catalog_current": True})
                            return
                        template = current_template_for_order(store, order)
                        if order:
                            order.pop("template", None)
                            order.pop("bound_template_code", None)
                        if order and not template:
                            self._send_json(200, {
                                "ok": True, "template_catalog_current": True,
                                "order": {"revision": order["revision"]},
                                "template_error": "Макет заказа удалён или недоступен. Привяжите актуальный шаблон на Мастер-ПК.",
                            })
                            return
                        if (template or {}).get("gtin_templates") and not data.get("gtin_templates_supported"):
                            self._send_json(409, {"ok": False, "error": "Обновите Dotmark на рабочем ПК для макетов по GTIN."})
                            return
                        self._send_json(200, {"ok": True, "order": order, "template": template, "template_catalog_current": True})

                    elif self.path == "/api/packages/claim":
                        fname = str(data.get("file_name") or "").strip()
                        point_id = _required_report_point(data.get("point_id"))
                        if point_id != point:
                            raise _SyncRequestError(403, "Пакет можно принять только на свою точку.")
                        if not fname or Path(fname).name != fname or not fname.endswith(".json"):
                            self._send_json(404, {"ok": False, "error": "Пакет не найден на Мастер-ПК"})
                            return
                        pkg_path = packages_dir(folder) / fname
                        with _SUPPLIER_PUBLISH_LOCK:
                            pkg_data = _read_json(pkg_path)
                            if not pkg_data or not pkg_data.get("codes"):
                                self._send_json(404, {"ok": False, "error": "Пакет отсутствует или в нём нет доступных кодов"})
                                return
                            if "batch_id" in pkg_data:
                                self._send_json(409, {"ok": False, "error": "Назначьте серверную партию на Мастер-ПК: «Партии и маркировка» → «Назначить посту». Рабочий ПК получит её автоматически."})
                                return
                            if pkg_data.get("point_id") != point or pkg_data.get("claimed_by") not in (None, "", worker):
                                raise _SyncRequestError(409, "Пакет не назначен этому ПК или уже принят другим ПК.")
                            pkg_data["claimed_by"] = worker
                            pkg_data["claimed_at"] = datetime.now().isoformat(timespec="seconds")
                            t_code = str(pkg_data.get("template_code") or "").strip()
                            if t_code and store is not None and hasattr(store, "list_templates"):
                                try:
                                    for t in (store.list_templates() or []):
                                        if t.get("code") == t_code:
                                            pkg_data["template"] = t
                                            pkg_data["template_name"] = str(t.get("name") or "")
                                            break
                                except Exception:
                                    pass
                            _write_json(pkg_path, pkg_data, enrich="batch_id" not in pkg_data)
                        self._send_json(200, {"ok": True, "package": pkg_data})

                    elif self.path == "/api/report":
                        for field in ("printed", "scanner_stats"):
                            if data.get(field) is not None and not isinstance(data[field], list):
                                raise _SyncRequestError(400, "Недопустимый состав отчёта")
                        if data.get("worker_id") != worker or data.get("point_id") != point:
                            raise _SyncRequestError(403, "Привязка отчёта к рабочему ПК не совпадает.")
                        point_id, _ = _http_report_target(folder, point)
                        report_id = _report_batch_id(data.get("report_id"))
                        for field, key in (("scanner_stats", "point_id"), ("printed", "used_point")):
                            if any(not isinstance(row, dict) or row.get(key) not in (None, "", point)
                                   for row in data.get(field) or []):
                                raise _SyncRequestError(409, "В отчёте есть записи не для точки этого ПК.")
                        _report_admission(folder, worker, point_id, data)
                        _REPORT_WAKE.set()
                        self._send_json(200, {"ok": True, "report_id": report_id, "count": len(data.get("printed") or [])})

                    else:
                        self._send_json(404, {"ok": False, "error": "Not found"})
                except _SyncRequestError as e:
                    self.close_connection = True
                    self._send_json(e.status, {"ok": False, "error": str(e)})
                except (ConnectionError, TimeoutError, socket.timeout):
                    self.close_connection = True
                except Exception as e:
                    self._send_internal_error(e)

        try:
            DotmarkTlsServer.allow_reuse_address = True
            srv = DotmarkTlsServer((bind_host, int(port)), DotmarkSyncHandler)
            _HTTP_SERVER = srv
            _HTTP_SERVER_THREAD = threading.Thread(target=srv.serve_forever, daemon=True)
            _HTTP_SERVER_THREAD.start()
            def drain_reports():
                while _HTTP_SERVER is srv:
                    try:
                        import_results_at_master(store, folder=folder)
                    except Exception:
                        log.exception("Не удалось обработать очередь отчётов SQL Server.")
                    _REPORT_WAKE.wait(15)
                    _REPORT_WAKE.clear()
            if store is not None:
                threading.Thread(target=drain_reports, name="Dotmark-report-delivery", daemon=True).start()
            log.info("[SyncHTTP] Сервер Мастер-ПК запущен на порту %d", port)
            return True
        except Exception as e:
            log.error("[SyncHTTP] Не удалось запустить сервер на порту %d: %s", port, e)
            _HTTP_SERVER = None
            return False


def is_master_http_running():
    return _HTTP_SERVER is not None and _HTTP_SERVER_THREAD is not None and _HTTP_SERVER_THREAD.is_alive()


def stop_master_http_server() -> None:
    global _HTTP_SERVER
    with _HTTP_SERVER_LOCK:
        if _HTTP_SERVER is not None:
            try:
                _HTTP_SERVER.shutdown()
                _HTTP_SERVER.server_close()
            except Exception:
                pass
            _HTTP_SERVER = None
            _HTTP_HEARTBEATS.clear()
            _REPORT_WAKE.set()


_REPORT_FLUSH_LOCK = threading.Lock()
_LAST_FLUSH_CHECK_TS = 0.0


def maybe_auto_flush_pending_report(store, point_id: str = "") -> None:
    """Drain a bounded number of persistent batches without timing or ID watermarks."""
    global _LAST_FLUSH_CHECK_TS
    from time import monotonic
    point_id = _local_transfer_point(store, point_id)
    if not point_id or monotonic() - _LAST_FLUSH_CHECK_TS < 30 or not _REPORT_FLUSH_LOCK.acquire(blocking=False):
        return
    _LAST_FLUSH_CHECK_TS = monotonic()
    def flush():
        try:
            for _ in range(4):
                result = send_report_via_http(store, point_id)
                if not result or not result.get("ok") or not result.get("report_id"):
                    break
        except Exception:
            log.debug("Временная ошибка отправки отчёта. Пакет сохранён для повтора.", exc_info=True)
        finally:
            _REPORT_FLUSH_LOCK.release()
    threading.Thread(target=flush, daemon=True).start()


_HISTORY_ROUTE = None
_HISTORY_CURSOR = 0


def send_pending_code_history(store, host, port):
    import db
    global _HISTORY_ROUTE, _HISTORY_CURSOR

    node_id = db.get_node_id()
    route = (node_id, host, port)
    if _HISTORY_ROUTE != route:
        _HISTORY_ROUTE, _HISTORY_CURSOR = route, 0
    # Move past still-pending rows without dropping them or blocking newer history.
    for _ in range(4):
        with db.get_conn() as conn:
            events = [dict(row) for row in conn.execute(
                "SELECT seq,code,event,status,point,scanner,printer,operator,detail,is_copy,ts,batch_id,barcode "
                "FROM code_history WHERE sent=0 AND seq>? ORDER BY seq LIMIT 200", (_HISTORY_CURSOR,)
            )]
        if not events:
            _HISTORY_CURSOR = 0
            return
        response = _http_json_request(host, port, "/api/code-history", method="POST", timeout=8,
                                      payload={"node_id": node_id, "pc_name": get_pc_node_name(store),
                                               "events": events})
        if not response.get("ok") or not isinstance(response.get("acked_seqs"), list):
            return
        accepted = {seq for seq in response["acked_seqs"] if type(seq) is int}
        ack = [(event["seq"],) for event in events if event["seq"] in accepted]
        if ack:
            with db.get_conn() as conn:
                conn.executemany("UPDATE code_history SET sent=1 WHERE seq=?", ack)
        _HISTORY_CURSOR = events[-1]["seq"]
        if len(ack) != len(events):
            log.warning("Мастер-ПК не подтвердил часть событий истории. Они сохранены для повторной отправки.")


def send_http_heartbeat(store, payload: dict) -> bool:
    """Отправляет живой маячок от Рабочего ПК на Мастер-ПК по HTTP и досылает отчёты после обрыва сети."""
    host, port = get_master_address(store)
    if not host:
        return False
    try:
        res = _http_json_request(host, port, "/api/heartbeat", method="POST", payload=payload, timeout=1.5)
        ok = bool(res.get("ok"))
        if ok:
            pt = _local_transfer_point(store, (payload or {}).get("point_id"))
            if "point_label" in res:
                _remember_master_point_label(store, pt, (host, port), res["point_label"])
            if pt:
                maybe_auto_flush_pending_report(store, point_id=pt)
            send_pending_code_history(store, host, port)
        return ok
    except Exception:
        return False


def fetch_packages_via_http(store) -> Optional[List[Dict[str, Any]]]:
    """Запрашивает список доступных партий с Мастер-ПК по HTTP."""
    host, port = get_master_address(store)
    if not host:
        return None
    res = _http_json_request(host, port, "/api/packages", method="GET", timeout=3.0)
    if res.get("ok"):
        return list(res.get("packages") or [])
    return []


def claim_package_via_http(store, file_name: str, point_id: str) -> Dict[str, Any]:
    """Скачивает и бронирует JSON-пакет с Мастер-ПК по HTTP и сохраняет в локальную БД."""
    point_id = _local_transfer_point(store, point_id)
    if not point_id:
        return {"ok": False, "info": "Пакет не загружен: настройте точку этого ПК в «Синхронизация»."}
    host, port = get_master_address(store)
    if not host:
        return {"ok": False, "info": "Не указан IP-адрес Мастер-ПК"}
    # Проверяем каталог до бронирования пакета на мастере.
    catalog = sync_templates_via_http(store)
    if not catalog["ok"]:
        return catalog
    res = _http_json_request(
        host, port, "/api/packages/claim",
        method="POST",
        payload={"file_name": file_name, "point_id": point_id},
        timeout=5.0,
    )
    if not res.get("ok") or not isinstance(res.get("package"), dict):
        return {"ok": False, "info": res.get("error", "Не удалось скачать пакет с Мастер-ПК")}

    folder = get_sync_folder(store)
    ensure_layout(folder)
    local_pkg = packages_dir(folder) / file_name
    _write_json(local_pkg, res["package"])
    return claim_and_import_json_package(store, local_pkg, point_id=point_id)


_CLIENT_REPORT_BODY_LIMIT = 512 * 1024
_REPORT_ROWS_LIMIT = 250


def _ensure_worker_report_tables(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS sync_report_outbox ("
                 "route TEXT PRIMARY KEY, batch TEXT NOT NULL, payload TEXT NOT NULL, pending_ids TEXT NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sync_report_ack ("
                 "route TEXT NOT NULL, kind TEXT NOT NULL, source_id INTEGER NOT NULL,"
                 "PRIMARY KEY(route,kind,source_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS sync_report_print_candidates "
                 "ON pool_codes(printed, id) WHERE printed=1")


def _next_report(route, point, worker):
    import db
    maximum = min(_CLIENT_REPORT_BODY_LIMIT, _SYNC_HTTP_REPORT_LIMIT)
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_worker_report_tables(conn)
        stored = conn.execute("SELECT payload FROM sync_report_outbox WHERE route=?", (route,)).fetchone()
        if stored:
            return json.loads(stored[0]), ""
        payload = {"point_id": point, "worker_id": worker, "report_id": uuid4().hex,
                   "exported_at": datetime.now().isoformat(timespec="seconds"), "printed": [], "scanner_stats": []}
        size = overhead = len(_sync_json_bytes(payload))
        selected = []
        oversized = 0
        prints = conn.execute(
            "SELECT id AS source_seq,code,gtin,sn,used,printed,used_point,printed_at FROM pool_codes p "
            "WHERE printed=1 AND COALESCE(NULLIF(used_point,''),assigned_point)=? "
            "AND NOT EXISTS (SELECT 1 FROM sync_report_ack a WHERE a.route=? AND a.kind='printed' AND a.source_id=p.id) "
            "ORDER BY p.id LIMIT ?", (point,route,_REPORT_ROWS_LIMIT)
        ).fetchall()
        stat_columns = {r[1] for r in conn.execute("PRAGMA table_info(scanner_stats)")}
        if stat_columns:
            operator_column = "operator_name" if "operator_name" in stat_columns else "'' AS operator_name"
            # Do not re-attribute cached rows from other workers when a former Master changes role.
            local_only = "AND s.source_node='' " if "source_node" in stat_columns else ""
            stats = conn.execute(
                f"SELECT id AS source_seq,ts,date_str,point_id,scanner_name,printer_name,gtin,sn,status,{operator_column} "
                f"FROM scanner_stats s WHERE point_id=? {local_only}"
                "AND NOT EXISTS (SELECT 1 FROM sync_report_ack a WHERE a.route=? AND a.kind='scanner_stats' AND a.source_id=s.id) "
                "ORDER BY s.id LIMIT ?", (point,route,_REPORT_ROWS_LIMIT)
            ).fetchall()
        else:
            stats = []
        # Both queues make progress even while one of them is backlogged.
        from itertools import zip_longest
        for pair in zip_longest(prints, stats):
            for kind, row in zip(("printed", "scanner_stats"), pair):
                if row is None:
                    continue
                row = dict(row)
                item_size = len(_sync_json_bytes(row))
                needed = item_size + bool(payload[kind])
                if size + needed > maximum:
                    if overhead + item_size > maximum:
                        oversized += 1
                    continue
                selected.append((kind, row["source_seq"]))
                payload[kind].append(row)
                size += needed
        if not selected:
            if oversized:
                return None, "Не удалось отправить крупную запись. Она сохранена на рабочем ПК; сообщите администратору."
            return None, ""
        body = _sync_json_bytes(payload)
        if len(body) > maximum:
            raise ValueError("Отчёт превышает лимит отправки.")
        conn.execute("INSERT INTO sync_report_outbox(route,batch,payload,pending_ids) VALUES(?,?,?,?)",
                     (route,payload["report_id"],body.decode("utf-8"),json.dumps(selected)))
        return payload, ""


def _accept_report_receipt(route, report_id):
    import db
    with db.get_conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        batch = conn.execute("SELECT pending_ids FROM sync_report_outbox WHERE route=? AND batch=?",
                             (route, report_id)).fetchone()
        if batch:
            conn.executemany("INSERT OR IGNORE INTO sync_report_ack(route,kind,source_id) VALUES(?,?,?)",
                             [(route, kind, seq) for kind, seq in json.loads(batch[0])])
            conn.execute("DELETE FROM sync_report_outbox WHERE route=? AND batch=?", (route, report_id))


def send_report_via_http(store, point_id: str) -> Optional[Dict[str, Any]]:
    """Save a bounded report locally and advance only on an authenticated matching receipt."""
    point_id = _local_transfer_point(store, point_id)
    if not point_id:
        return {"ok": False, "info": "Отчёт не отправлен: настройте точку этого ПК в «Синхронизация»."}
    host, port = get_master_address(store)
    if not host:
        return None
    from db import get_node_id
    worker = get_node_id()
    route = json.dumps([worker, host.casefold(), port, point_id])
    payload, reason = _next_report(route, point_id, worker)
    if not payload:
        if reason:
            log.warning("%s", reason)
            return {"ok": False, "info": reason}
        return {"ok": True, "count": 0, "info": "Новых записей для отчёта нет."}
    if len(_sync_json_bytes(payload)) > min(_CLIENT_REPORT_BODY_LIMIT, _SYNC_HTTP_REPORT_LIMIT):
        return {"ok": False, "info": "Сохранённый отчёт больше лимита. Он не удалён; сообщите администратору."}
    res = _http_json_request(host, port, "/api/report", method="POST", payload=payload, timeout=4.0)
    report_id = payload["report_id"]
    if res.get("ok") and res.get("report_id") == report_id:
        _accept_report_receipt(route, report_id)
        return {"ok": True, "report_id": report_id, "count": len(payload["printed"]),
                "info": f"Мастер-ПК принял в очередь ({host}:{port}): {len(payload['printed'])} кодов"}
    return {"ok": False, "info": res.get("error") or "Мастер-ПК не подтвердил отчёт. Он сохранён для повтора."}


def upsert_template_in_db(store, tpl_obj: Dict[str, Any], *, conn=None) -> bool:
    """Создаёт или обновляет шаблон этикетки в локальной БД Рабочего ПК через Store."""
    if not isinstance(tpl_obj, dict) or not tpl_obj.get("code"):
        return False
    t_code = str(tpl_obj.get("code"))
    t_name = str(tpl_obj.get("name") or "Шаблон")
    t_mode = str(tpl_obj.get("print_mode") or "combined")
    t_def = bool(tpl_obj.get("is_default", False))
    t_cfg = tpl_obj.get("config") or {}
    if isinstance(t_cfg, str):
        try:
            t_cfg = json.loads(t_cfg)
        except Exception:
            t_cfg = {}
    if isinstance(t_cfg, dict) and t_mode and "print_mode" not in t_cfg:
        t_cfg = dict(t_cfg)
        t_cfg["print_mode"] = t_mode

    try:
        if conn is not None:
            combined = t_cfg.get("combined") if isinstance(t_cfg, dict) else None
            if not isinstance(combined, dict) or not combined.get("fields"):
                return False
            if conn.execute("SELECT 1 FROM deleted_label_templates WHERE code=?", (t_code,)).fetchone():
                return False
            conn.execute(
                "INSERT INTO label_templates (code,name,width_mm,height_mm,dpi,fields_json,config_json) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(code) DO UPDATE SET name=excluded.name,"
                "width_mm=excluded.width_mm,height_mm=excluded.height_mm,dpi=excluded.dpi,"
                "fields_json=excluded.fields_json,config_json=excluded.config_json,"
                "updated_at=datetime('now','localtime')",
                (t_code, t_name, combined["w"], combined["h"], combined["dpi"],
                 json.dumps(combined["fields"], ensure_ascii=False), json.dumps(t_cfg, ensure_ascii=False)),
            )
            return True
        if store.get_template(t_code):
            result = store.update_template(code=t_code, name=t_name, config=t_cfg,
                                           is_default=True if t_def else None)
        else:
            result = store.create_template(code=t_code, name=t_name, config=t_cfg,
                                           is_default=t_def, from_sync=True)
        if not result.get("ok"):
            log.warning("Не удалось синхронизировать макет %s: %s", t_code, result.get("info"))
        return bool(result.get("ok"))
    except Exception as exc:
        log.warning("Ошибка записи шаблона %s: %s", t_code, exc)
        return False


def sync_templates_via_http(store) -> Dict[str, Any]:
    """Скачивает шаблоны и привязки GTIN с Мастер-ПК по HTTP и сохраняет в локальную БД Рабочего ПК."""
    host, port = get_master_address(store)
    if not host:
        return {"ok": False, "count": 0, "info": "Мастер-ПК не задан"}
    res = _http_json_request(host, port, "/api/templates", method="GET", timeout=4.0)
    if not res.get("ok") or not isinstance(res.get("templates"), list) or not isinstance(res.get("bindings", []), list):
        return {"ok": False, "count": 0, "info": res.get("error", "Ошибка /api/templates")}
    saved = set()
    for template in res.get("templates") or []:
        if not upsert_template_in_db(store, template):
            return {"ok": False, "count": len(saved), "info": "Не удалось сохранить шаблон с Мастер-ПК."}
        saved.add(template["code"])
    for binding in res.get("bindings") or []:
        try:
            gtin = str(binding.get("gtin_prefix") or "").strip()
            code = str(binding.get("template_code") or "").strip()
            if code not in saved:
                raise ValueError("Шаблон привязки отсутствует в каталоге Мастер-ПК.")
            result = store.create_binding(code, gtin, int(binding.get("priority", 100)))
            if not result["ok"]:
                raise ValueError(result["info"])
        except (AttributeError, TypeError, ValueError) as exc:
            return {"ok": False, "count": len(saved), "info": f"Не удалось сохранить привязку GTIN. {exc}"}
    return {"ok": True, "count": len(saved), "info": f"Синхронизировано шаблонов: {len(saved)}"}


def bind_template_to_package(store, file_name: str, template_code: str, folder: Optional[Path] = None,
                             *, package_path: Optional[Path] = None) -> Dict[str, Any]:
    """Bind a local order, not a published copy of a server order."""
    fld = folder or get_sync_folder(store)
    parents = {packages_dir(fld).resolve(), (fld / "master" / "outbox").resolve()}
    pkg_path = (Path(package_path) if package_path is not None else packages_dir(fld) / file_name).resolve()
    if pkg_path.parent not in parents or pkg_path.name != file_name:
        return {"ok": False, "info": "Файл заказа не находится в папке синхронизации"}
    if not pkg_path.exists():
        return {"ok": False, "info": f"Файл партии не найден: {file_name}"}
    data = _read_json(pkg_path)
    if not isinstance(data, dict):
        return {"ok": False, "info": "Повреждённый JSON-файл партии"}

    tpl_obj = None
    if store is not None and hasattr(store, "list_templates"):
        for t in (store.list_templates() or []):
            if t.get("code") == template_code:
                tpl_obj = t
                break
    if tpl_obj is None or not tpl_obj.get("config", {}).get("combined", {}).get("fields"):
        return {"ok": False, "info": f"Шаблон «{template_code}» не найден или пуст"}
    if "batch_id" in data:
        return {"ok": False, "info": "Серверный заказ привязывается через SQL Server"}

    data["template_code"] = str(tpl_obj.get("code") or "")
    data["template_name"] = str(tpl_obj.get("name") or "")
    data["template"] = tpl_obj
    _write_json(pkg_path, data, enrich=False)
    return {
        "ok": True,
        "template_code": data["template_code"],
        "template_name": data["template_name"],
        "info": f"Шаблон «{data['template_name']}» привязан к партии «{data.get('package_title') or file_name}»",
    }
def ensure_packages_from_local_pool(store, folder: Optional[Path] = None) -> int:
    """
    Формирует JSON-пакеты в packages_dir из свободных кодов `pool_codes` с явно указанной партией,
    если пользователь загрузил партию через «Импорт xlsx (ЦРПТ)» или «Импорт CSV», а не через MS SQL.
    Сохраняет существующие привязки шаблонов (template_code / template) и отметки claimed_by.
    """
    import db
    fld = folder or get_sync_folder(store)
    ensure_layout(fld)
    pkg_dir = packages_dir(fld)

    with db.get_conn() as conn:
        rows = conn.execute(
            "SELECT code, gtin, sn, assigned_point, point, import_batch, label_fields "
            "FROM pool_codes WHERE used = 0 AND printed = 0 AND COALESCE(package_id, '') = '' ORDER BY id"
        ).fetchall()
        if not rows:
            return 0

        gtin_to_shk = {}
        for gtin, shk in conn.execute(
            "SELECT cz_gtin, foreign_gtin FROM gtin_map "
            "ORDER BY foreign_gtin = cz_gtin, length(foreign_gtin), foreign_gtin"
        ):
            if gtin and shk:
                gtin_to_shk.setdefault(gtin, shk)

    # Группируем свободные коды по (партия, точка)
    grouped: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    unassigned = unnamed = missing_gtin = 0
    for r in rows:
        rd = dict(r)
        pt = str(rd.get("assigned_point") or "").strip() or str(rd.get("point") or "").strip()
        if not pt:
            unassigned += 1
            continue
        b_name = str(rd.get("import_batch") or "").strip()
        if not b_name:
            unnamed += 1
            continue
        source_gtin = str(rd.get("gtin") or "").strip()
        gtin_v = _real_package_gtin(source_gtin)
        if not gtin_v:
            missing_gtin += 1
            continue
        shk_v = gtin_to_shk.get(source_gtin) or gtin_to_shk.get(gtin_v, gtin_v)
        item = {
            "code": str(rd.get("code") or ""),
            "gtin": gtin_v,
            "sn": str(rd.get("sn") or ""),
            "shk": shk_v,
            "product_name": str(rd.get("product_name") or ""),
        }
        if rd.get("label_fields"):
            fields = json.loads(rd["label_fields"])
            if isinstance(fields, dict):
                item["label_fields"] = fields
        grouped.setdefault((b_name, pt), []).append(item)

    if unassigned:
        log.warning("Коды без точки не опубликованы в пакетах: %d. Назначьте их точке.", unassigned)
    if unnamed:
        log.warning("Коды без указанной партии не опубликованы: %d. Укажите их партию.", unnamed)
    if missing_gtin:
        log.warning("Коды без действительного GTIN не опубликованы: %d. Проверьте исходные данные.", missing_gtin)
    created_or_updated = 0
    now_str = datetime.now().isoformat(timespec="seconds")
    for (b_name, pt), code_list in grouped.items():
        if not code_list:
            continue
        safe_b = _sanitize_filename_part(b_name, max_len=40)
        safe_pt = _sanitize_filename_part(pt, max_len=16)
        fname = f"{safe_b}__{safe_pt}.json"
        fpath = pkg_dir / fname

        old_data = _read_json(fpath) if fpath.exists() else {}
        if not isinstance(old_data, dict):
            old_data = {}

        first = code_list[0]
        gtin_map_extra = []
        seen_gm = set()
        for c_item in code_list:
            g = c_item.get("gtin") or ""
            s = c_item.get("shk") or g
            if g and (s, g) not in seen_gm:
                seen_gm.add((s, g))
                gtin_map_extra.append({"foreign_gtin": s, "cz_gtin": g})

        pkg_obj = {
            "package_title": b_name,
            "point_id": pt,
            "shk": first.get("shk") or first.get("gtin") or "—",
            "gtin": first.get("gtin") or "—",
            "generated_at": old_data.get("generated_at") or now_str,
            "source": "Локальный склад кодов ЧЗ (Excel / CSV)",
            "codes": code_list,
            "gtin_map": gtin_map_extra,
            "claimed_by": str(old_data.get("claimed_by") or ""),
            "claimed_at": str(old_data.get("claimed_at") or ""),
        }
        if old_data.get("template_code"):
            pkg_obj["template_code"] = old_data["template_code"]
            pkg_obj["template_name"] = old_data.get("template_name", "")
        if isinstance(old_data.get("template"), dict):
            pkg_obj["template"] = old_data["template"]

        _write_json(fpath, pkg_obj)
        created_or_updated += 1

    return created_or_updated
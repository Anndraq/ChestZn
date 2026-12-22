r"""
Работа с SQLite для ChestZn.
Шифрование через SQLCipher + ключ DPAPI (см. crypto.py).
Одна база, один файл — %APPDATA%\ChestZn\chestzn.db
"""
import os
import sys
from tempfile import TemporaryDirectory
import sqlite3
import threading
from pathlib import Path
from contextlib import closing, contextmanager

_THREAD_LOCAL = threading.local()
_ALL_CONNS_LOCK = threading.Lock()
_ALL_CONNS = []
_DB_INITIALIZED = False

from logger import get_logger
from crypto import get_or_create_key

log = get_logger("db")


APP_DIR = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
DB_FILE = APP_DIR / "chestzn.db"


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS counters (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    scans       INTEGER NOT NULL DEFAULT 0,
    prints      INTEGER NOT NULL DEFAULT 0,
    errors      INTEGER NOT NULL DEFAULT 0,
    limit_value INTEGER NOT NULL DEFAULT 500
);

CREATE TABLE IF NOT EXISTS pool_codes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    gtin           TEXT NOT NULL,
    code           TEXT NOT NULL UNIQUE,
    sn             TEXT NOT NULL,
    used           INTEGER NOT NULL DEFAULT 0,
    printed        INTEGER NOT NULL DEFAULT 0,
    point          TEXT,
    used_point     TEXT,
    assigned_point TEXT,
    assigned_node_id TEXT,
    import_batch   TEXT,
    package_id     TEXT,
    printed_at     TEXT,
    synced_at      TEXT,
    exported_at    TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_pool_gtin_used ON pool_codes(gtin, used);
CREATE INDEX IF NOT EXISTS idx_pool_printed   ON pool_codes(printed);

-- ВАЖНО: foreign_code БЕЗ UNIQUE.
-- Один и тот же иностранный ШК может быть на нескольких единицах товара
-- (например, одежда без серийников). Повторные сканы разрешены.
CREATE TABLE IF NOT EXISTS scanned_shk (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    foreign_code TEXT NOT NULL,
    foreign_gtin TEXT NOT NULL,
    foreign_sn   TEXT,
    cz_code      TEXT NOT NULL,
    cz_gtin      TEXT NOT NULL,
    cz_sn        TEXT NOT NULL,
    point        TEXT NOT NULL,
    operator     TEXT,
    scanned_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_scanned_foreign ON scanned_shk(foreign_code);
CREATE INDEX IF NOT EXISTS idx_scanned_cz      ON scanned_shk(cz_code);

-- Счётчик сканов по GTIN + точка.
CREATE TABLE IF NOT EXISTS gtin_counters (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    gtin         TEXT NOT NULL,
    point        TEXT NOT NULL,
    scans        INTEGER NOT NULL DEFAULT 0,
    last_scan_at TEXT,
    UNIQUE(gtin, point)
);
CREATE INDEX IF NOT EXISTS idx_gtin_counters_gtin
    ON gtin_counters(gtin, point);

CREATE TABLE IF NOT EXISTS import_batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT NOT NULL,
    file_name    TEXT NOT NULL,
    point        TEXT NOT NULL,
    total_codes  INTEGER NOT NULL DEFAULT 0,
    imported_by  TEXT,
    imported_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS queue (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    time       TEXT NOT NULL,
    gtin       TEXT NOT NULL,
    sn         TEXT NOT NULL,
    point      TEXT,
    operator   TEXT,
    status     TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);

CREATE TABLE IF NOT EXISTS audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    time       TEXT NOT NULL,
    action     TEXT NOT NULL,
    point      TEXT,
    operator   TEXT,
    gtin       TEXT,
    sn         TEXT,
    result     TEXT,
    hmac       TEXT,
    prev_hmac  TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit(created_at DESC);

CREATE TABLE IF NOT EXISTS gtin_map (
    foreign_gtin TEXT PRIMARY KEY,
    cz_gtin      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    login         TEXT NOT NULL UNIQUE,
    fio           TEXT NOT NULL,
    role          TEXT NOT NULL,
    point         TEXT,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    active        INTEGER NOT NULL DEFAULT 1,
    last_login    TEXT,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS security_questions (
    login          TEXT PRIMARY KEY,
    question       TEXT NOT NULL,
    answer_hash    TEXT NOT NULL,
    answer_salt    TEXT NOT NULL,
    updated_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS label_templates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    category    TEXT NOT NULL DEFAULT '',
    is_default  INTEGER NOT NULL DEFAULT 0,
    version     TEXT NOT NULL DEFAULT '1.0',
    width_mm    REAL NOT NULL DEFAULT 58,
    height_mm   REAL NOT NULL DEFAULT 40,
    dpi         INTEGER NOT NULL DEFAULT 203,
    fields_json TEXT NOT NULL DEFAULT '[]',
    sort_order  INTEGER NOT NULL DEFAULT 100,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS deleted_label_templates (
    code TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS template_bindings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    template_code TEXT NOT NULL,
    gtin_prefix   TEXT NOT NULL,
    priority      INTEGER NOT NULL DEFAULT 100,
    created_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_tpl_bindings_gtin
    ON template_bindings(gtin_prefix);

CREATE TABLE IF NOT EXISTS points (
    id             TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    address        TEXT,
    ip             TEXT,
    printer        TEXT,
    operator       TEXT,
    online         INTEGER NOT NULL DEFAULT 1,
    template       TEXT,
    computers_json TEXT NOT NULL DEFAULT '[]',
    sort_order     INTEGER NOT NULL DEFAULT 100
);

-- ==========================================================
-- Распределённая конфигурация: ПК -> принтеры -> сканеры
-- ==========================================================

CREATE TABLE IF NOT EXISTS computers (
    id          TEXT PRIMARY KEY,
    node_id     TEXT NOT NULL DEFAULT '',
    point_id    TEXT NOT NULL,
    name        TEXT NOT NULL,
    ip          TEXT,
    role        TEXT,
    sync_node   TEXT NOT NULL DEFAULT '',
    sync_enabled INTEGER NOT NULL DEFAULT 0,
    online      INTEGER NOT NULL DEFAULT 1,
    last_seen_at TEXT,
    deleted     INTEGER NOT NULL DEFAULT 0,
    sort_order  INTEGER NOT NULL DEFAULT 100,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_computers_point ON computers(point_id);
CREATE INDEX IF NOT EXISTS idx_computers_node  ON computers(node_id);
CREATE INDEX IF NOT EXISTS idx_computers_sync  ON computers(sync_node);

CREATE TABLE IF NOT EXISTS printers (
    id          TEXT PRIMARY KEY,
    node_id     TEXT NOT NULL DEFAULT '',
    computer_id TEXT NOT NULL,
    name        TEXT NOT NULL,
    ip          TEXT,
    port        INTEGER NOT NULL DEFAULT 9100,
    lang        TEXT NOT NULL DEFAULT 'auto',
    width_mm    REAL NOT NULL DEFAULT 58,
    height_mm   REAL NOT NULL DEFAULT 40,
    dpi         INTEGER NOT NULL DEFAULT 203,
    copies      INTEGER NOT NULL DEFAULT 1,
    online      INTEGER NOT NULL DEFAULT 1,
    deleted     INTEGER NOT NULL DEFAULT 0,
    sort_order  INTEGER NOT NULL DEFAULT 100,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (computer_id) REFERENCES computers(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_printers_computer ON printers(computer_id);

CREATE TABLE IF NOT EXISTS scanners (
    id            TEXT PRIMARY KEY,
    node_id       TEXT NOT NULL DEFAULT '',
    computer_id   TEXT NOT NULL,
    printer_id    TEXT,
    name          TEXT NOT NULL,
    operator      TEXT,
    connect_type  TEXT NOT NULL DEFAULT 'usb',
    com_port      TEXT,
    bt_address    TEXT,
    ip            TEXT,
    port          INTEGER NOT NULL DEFAULT 9100,
    enabled       INTEGER NOT NULL DEFAULT 1,
    deleted       INTEGER NOT NULL DEFAULT 0,
    sort_order    INTEGER NOT NULL DEFAULT 100,
    updated_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (computer_id) REFERENCES computers(id) ON DELETE CASCADE,
    FOREIGN KEY (printer_id)  REFERENCES printers(id)  ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_scanners_computer ON scanners(computer_id);
CREATE INDEX IF NOT EXISTS idx_scanners_printer  ON scanners(printer_id);

CREATE TABLE IF NOT EXISTS assignments (
    id          TEXT PRIMARY KEY,
    node_id     TEXT NOT NULL DEFAULT '',
    scanner_id  TEXT NOT NULL,
    gtin        TEXT,
    code_from   INTEGER,
    code_to     INTEGER,
    quota       INTEGER,
    priority    INTEGER NOT NULL DEFAULT 100,
    active      INTEGER NOT NULL DEFAULT 1,
    created_by  TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    deleted     INTEGER NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (scanner_id) REFERENCES scanners(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_assignments_scanner ON assignments(scanner_id);
CREATE INDEX IF NOT EXISTS idx_assignments_gtin    ON assignments(gtin);

CREATE TABLE IF NOT EXISTS scan_events (
    id            TEXT PRIMARY KEY,
    node_id       TEXT NOT NULL DEFAULT '',
    scanner_id    TEXT,
    printer_id    TEXT,
    computer_id   TEXT,
    point_id      TEXT,
    operator      TEXT,
    assignment_id TEXT,
    cz_code       TEXT,
    barcode       TEXT,
    batch_name    TEXT,
    package_id    TEXT,
    print_config  TEXT,
    print_pid     INTEGER,
    is_copy       INTEGER NOT NULL DEFAULT 0,
    gtin          TEXT,
    sn            TEXT,
    status        TEXT NOT NULL DEFAULT 'scanned',
    error         TEXT,
    scanned_at    TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    printed_at    TEXT,
    synced_at     TEXT,
    exported_at   TEXT
);
CREATE TABLE IF NOT EXISTS code_history (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL,
    job_id TEXT NOT NULL,
    event TEXT NOT NULL,
    status TEXT NOT NULL,
    point TEXT,
    scanner TEXT,
    printer TEXT,
    operator TEXT,
    detail TEXT,
    is_copy INTEGER NOT NULL DEFAULT 0,
    ts TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    sent INTEGER NOT NULL DEFAULT 0,
    batch_id INTEGER,
    barcode TEXT
);
CREATE INDEX IF NOT EXISTS idx_code_history_code ON code_history(code, seq);
CREATE INDEX IF NOT EXISTS idx_code_history_job ON code_history(job_id);
CREATE INDEX IF NOT EXISTS idx_code_history_ts ON code_history(ts);
CREATE INDEX IF NOT EXISTS idx_code_history_unsent ON code_history(sent, seq);
CREATE TABLE IF NOT EXISTS scanner_shift_snapshots (
    node_id TEXT PRIMARY KEY, pc_name TEXT NOT NULL, revision INTEGER NOT NULL, rows_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pallet_batches (
    batch_key TEXT PRIMARY KEY, name TEXT NOT NULL, prefix TEXT NOT NULL UNIQUE,
    capacity INTEGER NOT NULL, printer_json TEXT NOT NULL, closed_at TEXT
);
CREATE TABLE IF NOT EXISTS pallets (
    code TEXT PRIMARY KEY, batch_key TEXT NOT NULL REFERENCES pallet_batches(batch_key),
    number INTEGER NOT NULL, capacity INTEGER NOT NULL, label_job_id TEXT REFERENCES scan_events(id),
    UNIQUE(batch_key, number)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_pallet ON pallets(batch_key) WHERE label_job_id IS NULL;
CREATE TABLE IF NOT EXISTS pallet_contents (
    pallet_code TEXT NOT NULL REFERENCES pallets(code), event_id TEXT NOT NULL UNIQUE REFERENCES scan_events(id)
);
CREATE INDEX IF NOT EXISTS idx_pallet_contents_code ON pallet_contents(pallet_code);
CREATE INDEX IF NOT EXISTS idx_scan_events_scanner ON scan_events(scanner_id);
CREATE INDEX IF NOT EXISTS idx_scan_events_synced  ON scan_events(synced_at);
CREATE INDEX IF NOT EXISTS idx_scan_events_point   ON scan_events(point_id);

CREATE TABLE IF NOT EXISTS sync_applied (
    key         TEXT PRIMARY KEY,
    node_id     TEXT,
    direction   TEXT,
    applied_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);
CREATE INDEX IF NOT EXISTS idx_sync_applied_node ON sync_applied(node_id);

CREATE TABLE IF NOT EXISTS sync_outbox (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    entity      TEXT NOT NULL,
    entity_id   TEXT NOT NULL,
    op          TEXT NOT NULL DEFAULT 'upsert',
    payload     TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    sent_at     TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT
);
CREATE INDEX IF NOT EXISTS idx_sync_outbox_sent ON sync_outbox(sent_at);
CREATE INDEX IF NOT EXISTS idx_sync_outbox_entity
    ON sync_outbox(entity, entity_id);

"""


# ==========================================================
# Определение состояния БД
# ==========================================================
def _is_encrypted_db() -> bool:
    """
    Проверить, зашифрована ли БД.
    Незашифрованный SQLite начинается с 'SQLite format 3\\x00'.
    """
    if not DB_FILE.exists():
        return False
    try:
        with open(DB_FILE, "rb") as f:
            header = f.read(16)
        return not header.startswith(b"SQLite format 3\x00")
    except Exception:
        return False


def _is_valid_plain_sqlite() -> bool:
    """Файл существует и это открытый SQLite?"""
    if not DB_FILE.exists():
        return False
    try:
        with open(DB_FILE, "rb") as f:
            header = f.read(16)
        return header.startswith(b"SQLite format 3\x00")
    except Exception:
        return False


# ==========================================================
# Открытие БД через SQLCipher
# ==========================================================
def connect_database(path, *, read_only=False):
    """Отдельное соединение для локальной БД или её копии. Закрывает вызывающий код."""
    db_path = Path(path)
    if read_only and not db_path.is_file():
        raise FileNotFoundError(db_path)
    key = get_or_create_key()
    try:
        from sqlcipher3 import dbapi2 as driver
    except ImportError as exc:
        if getattr(sys, "frozen", False):
            raise RuntimeError("SQLCipher недоступен. Переустановите Dotmark; база не изменена.") from exc
        driver = sqlite3
    filename = db_path.resolve().as_uri() + "?mode=ro" if read_only else str(db_path)
    conn = driver.connect(filename, timeout=10, check_same_thread=False, uri=read_only)
    conn.row_factory = driver.Row
    try:
        if driver is not sqlite3:
            conn.execute(f"""PRAGMA key = "x'{key}'" """)
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except Exception as exc:
        conn.close()
        if "file is not a database" in str(exc).lower():
            reason = ("Установите SQLCipher для текущего интерпретатора Python."
                      if driver is sqlite3 else "Проверьте файл базы и ключ этого профиля.")
            raise RuntimeError(f"Не удалось открыть {Path(path).name}. {reason}") from exc
        raise
    return conn


def _open_encrypted():
    """Открыть рабочую БД и настроить соединение потока."""
    conn = connect_database(DB_FILE)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA cache_size=-16000")
    except Exception:
        conn.close()
        raise

    with _ALL_CONNS_LOCK:
        _ALL_CONNS.append(conn)
    return conn


def _get_thread_conn():
    """Возвращает постоянное открытое соединение для текущего потока (0 мс на повторные запросы)."""
    conn = getattr(_THREAD_LOCAL, "conn", None)
    db_file_str = str(DB_FILE)
    if conn is not None and getattr(_THREAD_LOCAL, "db_path", None) == db_file_str:
        try:
            conn.execute("SELECT 1")
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            _THREAD_LOCAL.conn = None

    conn = _open_encrypted()
    _THREAD_LOCAL.conn = conn
    _THREAD_LOCAL.db_path = db_file_str
    return conn


def close_all_connections():
    """Закрывает все кэшированные соединения (например, перед восстановлением бэкапа)."""
    global _DB_INITIALIZED
    _THREAD_LOCAL.conn = None
    with _ALL_CONNS_LOCK:
        for c in _ALL_CONNS:
            try:
                c.close()
            except Exception:
                pass
        _ALL_CONNS.clear()
    _DB_INITIALIZED = False


@contextmanager
def get_conn():
    """Быстрый контекстный менеджер соединения (переиспользует открытое соединение потока без пересоздания .db-shm)."""
    conn = _get_thread_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def db_path() -> str:
    return str(DB_FILE)


# ==========================================================
# Миграция открытой БД → зашифрованную
# ==========================================================
def _migrate_to_encrypted():
    """Перенести всю схему и данные, сохранив исходную БД до проверки результата."""
    from sqlcipher3 import dbapi2 as sqlcipher

    key = get_or_create_key()
    backup = DB_FILE.with_suffix(".db.plain_backup")
    if backup.exists():
        from datetime import datetime
        backup = DB_FILE.with_suffix(f".db.plain_backup_{datetime.now():%Y%m%d_%H%M%S_%f}")

    with TemporaryDirectory(dir=DB_FILE.parent) as folder:
        plain = Path(folder) / "plain.db"
        encrypted = Path(folder) / "encrypted.db"
        with closing(sqlcipher.connect(str(DB_FILE))) as source:
            # Не допускать записи между снимком и переносом, в том числе из WAL.
            source.execute("PRAGMA locking_mode=EXCLUSIVE")
            source.execute("BEGIN EXCLUSIVE")
            source.commit()
            if source.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise RuntimeError("Перед переносом базы закройте другие экземпляры Dotmark.")
            with closing(sqlcipher.connect(str(plain))) as copy:
                source.backup(copy)
            version = source.execute("PRAGMA user_version").fetchone()[0]
            source.execute(f"""ATTACH DATABASE ? AS encrypted KEY "x'{key}'" """, (str(encrypted),))
            source.execute("SELECT sqlcipher_export('encrypted')").fetchone()
            source.execute(f"PRAGMA encrypted.user_version = {version}")
            source.execute("DETACH DATABASE encrypted")
            with closing(connect_database(encrypted)) as check:
                if check.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                    raise RuntimeError("Не удалось проверить базу после переноса.")
        plain.rename(backup)
        encrypted.replace(DB_FILE)
    log.info("Миграция завершена. Копия исходной БД: %s", backup)


# ==========================================================
# Миграция: убрать UNIQUE на scanned_shk.foreign_code
# ==========================================================
def _migrate_scanned_shk_drop_unique(conn):
    """
    Пересоздать таблицу scanned_shk без UNIQUE на foreign_code.
    Нужно для одежды — один и тот же иностранный ШК
    может быть на нескольких единицах товара.
    """
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='scanned_shk'"
    ).fetchone()

    if not row:
        return

    table_sql = (row["sql"] if isinstance(row, dict) or hasattr(row, "keys")
                 else row[0]) or ""

    if "UNIQUE" not in table_sql.upper():
        return

    log.info("Миграция scanned_shk: убираю UNIQUE на foreign_code")

    existing_cols = [
        r[1] for r in conn.execute("PRAGMA table_info(scanned_shk)").fetchall()
    ]
    log.debug("scanned_shk колонки: %s", existing_cols)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS scanned_shk_new (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            foreign_code TEXT NOT NULL,
            foreign_gtin TEXT NOT NULL,
            foreign_sn   TEXT,
            cz_code      TEXT NOT NULL,
            cz_gtin      TEXT NOT NULL,
            cz_sn        TEXT NOT NULL,
            point        TEXT NOT NULL,
            operator     TEXT,
            scanned_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        )
    """)

    common = [c for c in [
        "id", "foreign_code", "foreign_gtin", "foreign_sn",
        "cz_code", "cz_gtin", "cz_sn", "point", "operator", "scanned_at"
    ] if c in existing_cols]

    cols_csv = ",".join(common)
    conn.execute(
        f"INSERT INTO scanned_shk_new ({cols_csv}) "
        f"SELECT {cols_csv} FROM scanned_shk"
    )

    conn.execute("DROP TABLE scanned_shk")
    conn.execute("ALTER TABLE scanned_shk_new RENAME TO scanned_shk")

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scanned_foreign "
        "ON scanned_shk(foreign_code)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scanned_cz "
        "ON scanned_shk(cz_code)"
    )

    log.info("Миграция scanned_shk: UNIQUE убран, индексы пересозданы")


# ==========================================================
# Миграция: создать gtin_counters (если ещё нет)
# ==========================================================
def _migrate_gtin_counters_create(conn):
    """
    Создать таблицу gtin_counters, если её нет.
    """
    row = conn.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name='gtin_counters'"
    ).fetchone()

    if row:
        return

    log.info("Миграция: создаю таблицу gtin_counters")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS gtin_counters (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            gtin         TEXT NOT NULL,
            point        TEXT NOT NULL,
            scans        INTEGER NOT NULL DEFAULT 0,
            last_scan_at TEXT,
            UNIQUE(gtin, point)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_gtin_counters_gtin "
        "ON gtin_counters(gtin, point)"
    )
    log.info("Таблица gtin_counters создана")


# ==========================================================
# Идентификатор узла (для синхронизации мастер <-> склады)
# ==========================================================
NODE_META_KEY = "node_id"


def get_node_id(conn=None) -> str:
    """
    Вернуть стабильный идентификатор этого узла (ПК).
    Генерируется один раз и хранится в таблице meta.
    """
    if conn is not None:
        return _get_or_create_node_id(conn)

    with get_conn() as c:
        return _get_or_create_node_id(c)


def _get_or_create_node_id(conn) -> str:
    import uuid

    row = conn.execute(
        "SELECT value FROM meta WHERE key = ?", (NODE_META_KEY,)
    ).fetchone()
    if row and row["value"]:
        return row["value"]

    node_id = uuid.uuid4().hex
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
        (NODE_META_KEY, node_id)
    )
    log.info("Сгенерирован идентификатор узла: %s", node_id)
    return node_id


# ==========================================================
# Миграция: points.computers_json -> таблица computers
# ==========================================================
def _migrate_computers_to_tables(conn):
    """
    Перенести ПК из плоского points.computers_json в таблицу computers.
    Идемпотентна: повторный вызов не создаёт дубликатов.
    """
    import json
    import uuid

    # Колонка sync_node появилась позже — добавим при необходимости
    cols = [r[1] for r in conn.execute("PRAGMA table_info(computers)").fetchall()]
    if "sync_node" not in cols:
        conn.execute(
            "ALTER TABLE computers ADD COLUMN sync_node TEXT NOT NULL DEFAULT ''"
        )
        log.info("Добавлена колонка computers.sync_node")
    if "sync_enabled" not in cols:
        conn.execute(
            "ALTER TABLE computers "
            "ADD COLUMN sync_enabled INTEGER NOT NULL DEFAULT 0"
        )
        log.info("Добавлена колонка computers.sync_enabled (выключена)")

    try:
        rows = conn.execute(
            "SELECT id, computers_json FROM points"
        ).fetchall()
    except Exception as e:
        log.warning("Миграция ПК пропущена: %s", e)
        return

    created = 0
    for row in rows:
        point_id = row["id"]
        try:
            computers = json.loads(row["computers_json"] or "[]")
        except Exception:
            computers = []
        if not isinstance(computers, list):
            continue

        for idx, comp in enumerate(computers):
            if not isinstance(comp, dict):
                continue
            name = (comp.get("name") or "").strip()
            if not name:
                continue

            exists = conn.execute(
                "SELECT id FROM computers "
                "WHERE point_id = ? AND name = ? AND deleted = 0",
                (point_id, name)
            ).fetchone()
            if exists:
                continue

            conn.execute(
                "INSERT INTO computers "
                "(id, node_id, point_id, name, ip, role, sync_node, online, "
                " sort_order, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now','localtime'))",
                (uuid.uuid4().hex, _get_or_create_node_id(conn), point_id,
                 name, (comp.get("ip") or "").strip(),
                 (comp.get("role") or "").strip(),
                 name,
                 1 if comp.get("online", True) else 0,
                 (idx + 1) * 10)
            )
            created += 1

    # Убедиться, что у остальных ПК имя узла заполнено
    missing = conn.execute(
        "SELECT id, name FROM computers "
        "WHERE COALESCE(sync_node, '') = '' AND deleted = 0"
    ).fetchall()
    for r in missing:
        conn.execute(
            "UPDATE computers SET sync_node = ? WHERE id = ?",
            (r["name"], r["id"])
        )

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_computers_sync ON computers(sync_node)"
    )

    if created:
        log.info("Миграция ПК: перенесено %s записей в таблицу computers",
                 created)


# ==========================================================
# Обратная сборка points.computers_json из таблицы computers
# ==========================================================
def _migrate_missing_computer_ids(conn):
    """Выдать ID старым компьютерам, зарегистрированным без первичного ключа."""
    import uuid

    rows = conn.execute("SELECT rowid AS legacy_rowid, id FROM computers WHERE id IS NULL OR id = ''").fetchall()
    for row in rows:
        computer_id = uuid.uuid4().hex
        if row["id"] == "":
            # Сохраняем связи с оборудованием при замене старого пустого ключа.
            conn.execute("PRAGMA defer_foreign_keys = ON")
            for table in ("printers", "scanners"):
                conn.execute(f"UPDATE {table} SET computer_id = ? WHERE computer_id = ''", (computer_id,))
        conn.execute("UPDATE computers SET id = ? WHERE rowid = ?", (computer_id, row["legacy_rowid"]))


def sync_computers_json(conn, point_id: str = None):
    """
    Пересобрать legacy-поле points.computers_json из таблицы computers.
    Нужно, чтобы существующий код видел актуальный список ПК.
    """
    import json

    if point_id:
        point_ids = [point_id]
    else:
        point_ids = [r["id"] for r in conn.execute(
            "SELECT id FROM points"
        ).fetchall()]

    for pid in point_ids:
        comps = conn.execute(
            "SELECT name, ip, role, online FROM computers "
            "WHERE point_id = ? AND deleted = 0 "
            "ORDER BY sort_order, name",
            (pid,)
        ).fetchall()

        data = [
            {
                "name": c["name"],
                "ip": c["ip"] or "",
                "role": c["role"] or "",
                "online": bool(c["online"]),
                "operator": "—",
            }
            for c in comps
        ]

        blob = json.dumps(data, ensure_ascii=False)
        conn.execute(
            "UPDATE points SET computers_json = ? WHERE id = ?",
            (blob, pid)
        )


# ==========================================================
# Миграция схемы (для существующих БД)
# ==========================================================
def _migrate_schema(conn):
    """
    Добавить новые колонки / таблицы в существующие БД.
    Безопасно вызывается при каждом запуске.
    """
    # --- audit.hmac / prev_hmac ---
    cols = [r[1] for r in conn.execute("PRAGMA table_info(audit)").fetchall()]
    if "hmac" not in cols:
        conn.execute("ALTER TABLE audit ADD COLUMN hmac TEXT")
        log.info("Добавлена колонка audit.hmac")
    if "prev_hmac" not in cols:
        conn.execute("ALTER TABLE audit ADD COLUMN prev_hmac TEXT")
        log.info("Добавлена колонка audit.prev_hmac")

    # Small partial index: verify whether an old unsigned audit row exists
    # without reading all signed rows and their encrypted pages at every start.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_unsigned ON audit(id) "
                 "WHERE hmac IS NULL OR hmac = ''")
    # These cover filter choices and support equality + ORDER BY id for pages.
    for column in ("point", "operator", "result"):
        conn.execute(f"CREATE INDEX IF NOT EXISTS idx_audit_{column} ON audit({column}) "
                     f"WHERE {column} IS NOT NULL")

    # --- Миграция: добавить config_json в label_templates ---
    cols = [r[1] for r in conn.execute(
        "PRAGMA table_info(label_templates)").fetchall()]
    if "category" not in cols:
        conn.execute("ALTER TABLE label_templates ADD COLUMN category TEXT NOT NULL DEFAULT ''")
    if "config_json" not in cols:
        conn.execute("ALTER TABLE label_templates ADD COLUMN config_json TEXT")
        log.info("Добавлена колонка label_templates.config_json")

        import json
        rows = conn.execute(
            "SELECT id, code, name, is_default, width_mm, height_mm, dpi, "
            "       fields_json FROM label_templates"
        ).fetchall()

        for r in rows:
            try:
                old_fields = json.loads(r["fields_json"] or "[]")
            except Exception:
                old_fields = []

            config = {
                "print_mode": "combined",
                "combined": {
                    "w": r["width_mm"] or 58,
                    "h": r["height_mm"] or 40,
                    "dpi": r["dpi"] or 203,
                    "fields": old_fields,
                },
                "cz": {
                    "w": 30, "h": 30, "dpi": 203,
                    "fields": [
                        {"name": "dataMatrix", "label": "",
                         "required": True, "font_size": 0, "x": 0, "y": 0}
                    ],
                },
                "label": {
                    "w": r["width_mm"] or 58,
                    "h": r["height_mm"] or 40,
                    "dpi": r["dpi"] or 203,
                    "fields": old_fields,
                },
            }
            conn.execute(
                "UPDATE label_templates SET config_json = ? WHERE id = ?",
                (json.dumps(config, ensure_ascii=False), r["id"])
            )
        log.info("Миграция шаблонов: %s записей", len(rows))

    # --- pool_codes.assigned_point / import_batch / used_point ---
    cols = [r[1] for r in conn.execute(
        "PRAGMA table_info(pool_codes)").fetchall()]
    if "assigned_point" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN assigned_point TEXT")
        log.info("Добавлена колонка pool_codes.assigned_point")
    if "import_batch" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN import_batch TEXT")
        log.info("Добавлена колонка pool_codes.import_batch")
    if "used_point" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN used_point TEXT")
        log.info("Добавлена колонка pool_codes.used_point")
    # --- Привязка кода к узлу склада (синхронизация мастер -> склад) ---
    if "package_id" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN package_id TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pool_package_gtin ON pool_codes(package_id, gtin, used)")

    if "assigned_node_id" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN assigned_node_id TEXT")
        log.info("Добавлена колонка pool_codes.assigned_node_id")
    if "synced_at" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN synced_at TEXT")
        log.info("Добавлена колонка pool_codes.synced_at")
    # --- Отметка выгрузки статуса кода в SQL Server ---
    if "exported_at" not in cols:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN exported_at TEXT")
        log.info("Добавлена колонка pool_codes.exported_at")

    # --- Заполнить assigned_point для старых кодов ---
    try:
        before = conn.execute(
            "SELECT COUNT(*) AS c FROM pool_codes "
            "WHERE (assigned_point IS NULL OR assigned_point = '') AND TRIM(COALESCE(point, '')) <> ''"
        ).fetchone()["c"]

        if before > 0:
            conn.execute(
                "UPDATE pool_codes "
                "SET assigned_point = TRIM(point) "
                "WHERE (assigned_point IS NULL OR assigned_point = '') AND TRIM(COALESCE(point, '')) <> ''"
            )
            log.info("Заполнено assigned_point для %s старых кодов", before)
    except Exception as e:
        log.warning("Не удалось заполнить assigned_point: %s", e)

    # --- Индексы (только после ALTER TABLE) ---
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pool_gtin_point_used "
        "ON pool_codes(gtin, assigned_point, used)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pool_assigned_node "
        "ON pool_codes(assigned_node_id, used)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pool_exported "
        "ON pool_codes(exported_at)"
    )

    # --- убрать UNIQUE на scanned_shk.foreign_code ---
    _migrate_scanned_shk_drop_unique(conn)

    # --- создать gtin_counters ---
    _migrate_gtin_counters_create(conn)

    # --- распределённая конфигурация ---
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_computers_node ON computers(node_id)"
    )
    _migrate_missing_computer_ids(conn)
    _migrate_computers_to_tables(conn)
    sync_computers_json(conn)

    history_columns = {row[1] for row in conn.execute("PRAGMA table_info(code_history)")}
    if "batch_id" not in history_columns:
        conn.execute("ALTER TABLE code_history ADD COLUMN batch_id INTEGER")
    if "barcode" not in history_columns:
        conn.execute("ALTER TABLE code_history ADD COLUMN barcode TEXT")
    pool_columns = {row[1] for row in conn.execute("PRAGMA table_info(pool_codes)")}
    if "label_fields" not in pool_columns:
        conn.execute("ALTER TABLE pool_codes ADD COLUMN label_fields TEXT")

    # --- scan_events: отметка выгрузки в SQL Server ---
    cols = [r[1] for r in conn.execute(
        "PRAGMA table_info(scan_events)").fetchall()]
    for column, definition in (
        ("barcode", "TEXT"), ("batch_name", "TEXT"), ("package_id", "TEXT"),
        ("print_config", "TEXT"), ("print_pid", "INTEGER"), ("is_copy", "INTEGER NOT NULL DEFAULT 0"),
        ("pallet_batch_key", "TEXT"), ("scanner_uid", "TEXT"),
        ("attempt_errors", "INTEGER NOT NULL DEFAULT 0"),
        ("operator_id", "INTEGER"), ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE scan_events ADD COLUMN {column} {definition}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scan_events_print_queue "
        "ON scan_events(status, printer_id) WHERE print_config IS NOT NULL"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_scan_events_code ON scan_events(cz_code, is_copy)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scan_events_operator_report "
        "ON scan_events(node_id,scanned_at) WHERE is_copy=0 AND scanner_id IS NOT NULL"
    )
    # Report dates refer to completion (when known) or scan, not just scanned_at.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_scan_events_report_ts "
                 "ON scan_events(COALESCE(printed_at, scanned_at)) "
                 "WHERE print_config IS NOT NULL OR status = 'rejected'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_printed_history_page ON scan_events("
                 "point_id,node_id,COALESCE(printed_at,scanned_at),id) WHERE status='printed' AND is_copy=0")
    snapshot_columns = {r[1] for r in conn.execute("PRAGMA table_info(scanner_shift_snapshots)")}
    for column in ("operator_rows_json", "operator_since", "operator_snapshot_at"):
        if column not in snapshot_columns:
            conn.execute(f"ALTER TABLE scanner_shift_snapshots ADD COLUMN {column} TEXT")
    if "exported_at" not in cols:
        conn.execute("ALTER TABLE scan_events ADD COLUMN exported_at TEXT")
        log.info("Добавлена колонка scan_events.exported_at")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_scan_events_export "
        "ON scan_events(exported_at)"
    )


# ==========================================================
# Инициализация
# ==========================================================
def init_db(force: bool = False):
    """
    Создать/открыть БД (выполняется 1 раз за сессию процесса).
    """
    global _DB_INITIALIZED
    if _DB_INITIALIZED and not force and DB_FILE.exists():
        return

    APP_DIR.mkdir(parents=True, exist_ok=True)

    try:
        import sqlcipher3
        has_cipher = True
    except ImportError:
        has_cipher = False
    if has_cipher and _is_valid_plain_sqlite():
        _migrate_to_encrypted()

    conn = _get_thread_conn()
    try:
        conn.executescript(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO counters (id) VALUES (1)")
        conn.commit()

        _migrate_schema(conn)
        conn.commit()

        _get_or_create_node_id(conn)
        conn.commit()

        _DB_INITIALIZED = True
        log.info("Схема БД актуальна")
    finally:
        pass


def is_encrypted() -> bool:
    """Публичная функция — проверить, зашифрована ли БД."""
    return _is_encrypted_db()
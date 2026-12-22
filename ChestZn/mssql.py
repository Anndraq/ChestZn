from datetime import datetime
from contextlib import closing
r"""
Dotmark — Модуль интеграции с Microsoft SQL Server (mssql.py).
Обеспечивает двухсторонний обмен между Мастер-ПК и сервером БД MS SQL:
1. Импорт пар «ШК товара (EAN-13 / GTIN) ↔ ДМ (DataMatrix Честного Знака)» + название партии/заказа
   с автоматическим разбором GTIN/SN из строки DataMatrix и формированием именованных JSON-пакетов для обычных ПК.
2. Выгрузка статусов напечатанных ДМ (UPDATE в таблицу MS SQL Server).
3. Выгрузка журнала событий сканирования и печати (INSERT в таблицу MS SQL Server).
4. Надёжное сохранение конфигурации подключения в таблице `settings` (SQLite) и `%APPDATA%\ChestZn\mssql_config.json`
   с защитой пароля через Windows DPAPI.
"""

import os
import re
import json
import logging
import platform
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional

logger = logging.getLogger("Dotmark.MSSQL")

try:
    import pyodbc
    PYODBC_AVAILABLE = True
except ImportError:
    pyodbc = None
    PYODBC_AVAILABLE = False


IDENTIFIER_REGEX = re.compile(r'^[A-Za-z0-9_#$А-Яа-яЁё]+$')


def quote_identifier(name: str) -> str:
    """
    Безопасное экранирование идентификаторов SQL Server (например, [dbo].[ChestnyZnakCodes]).
    Предотвращает SQL-инъекции в именах таблиц и колонок.
    """
    if not name or not isinstance(name, str):
        raise ValueError(f"Некорректный идентификатор: {name}")

    parts = name.strip().split(".")
    if len(parts) > 3:
        raise ValueError(f"Слишком много уровней вложенности в имени: {name}")

    quoted_parts = []
    for part in parts:
        clean_part = part.strip().strip("[]")
        if len(clean_part)>128 or not IDENTIFIER_REGEX.fullmatch(clean_part):
            raise ValueError(f"Недопустимые символы в имени идентификатора: {part}")
        quoted_parts.append(f"[{clean_part}]")

    return ".".join(quoted_parts)


def _config_file_path() -> Path:
    base = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
    base.mkdir(parents=True, exist_ok=True)
    return base / "mssql_config.json"


def _real_mssql_config(config: Dict[str, Any]) -> Dict[str, Any]:
    """Read legacy settings without carrying over the removed emulation mode."""
    result = dict(config)
    result.pop("mock_mode", None)
    if str(result.get("server") or "").strip().upper() in ("MOCK", "DEMO"):
        result["server"] = ""
    driver = str(result.get("driver") or "").strip()
    if driver == "ODBC Driver 17 for SQL Server (Эмуляция — pyodbc не установлен)":
        driver = ""
    result["driver"] = driver
    mode = result.get("encryption")
    if mode not in ("no", "optional") or result.get("allow_legacy_encryption") is not True:
        result["encryption"] = "strict"
        result["allow_legacy_encryption"] = False
    return result


def load_mssql_config(store: Any = None) -> Dict[str, Any]:
    """Загружает конфигурацию MS SQL Server из Store (settings['mssql_config']) или файла mssql_config.json."""
    if store is not None:
        try:
            if hasattr(store, "get_mssql_config"):
                cfg = store.get_mssql_config()
                if isinstance(cfg, dict) and cfg:
                    return _real_mssql_config(cfg)
            if hasattr(store, "get_setting"):
                raw = store.get_setting("mssql_config")
                if raw:
                    cfg = json.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(cfg, dict) and cfg:
                        return _real_mssql_config(cfg)
        except Exception as e:
            logger.debug("Ошибка чтения mssql_config из Store: %s", e)

    p = _config_file_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _real_mssql_config(data)
        except Exception as e:
            logger.debug("Ошибка чтения %s: %s", p, e)

    return {
        "driver": "",
        "server": "",
        "database": "ChestnyZnakDB",
        "auth_type": "windows",
        "user": "sa",
        "password_encrypted": "",
        "encryption": "strict",
        "timeout": 10,
        "mapping": {
            "import": {
                "table": "dbo.ChestnyZnakCodes",
                "code_col": "mark_code",
                "gtin_col": "gtin",
                "sn_col": "serial_number",
                "order_col": "order_id",
                "where": "is_printed = 0",
            },
            "status": {
                "table": "dbo.ChestnyZnakCodes",
                "code_col": "mark_code",
                "is_printed_col": "is_printed",
                "printed_at_col": "printed_at",
                "status_col": "status_code",
            },
        },
    }


def save_mssql_config(store: Any, cfg: Dict[str, Any]) -> None:
    """Не сохраняет пароль без защиты Windows; явно сообщает об ошибке записи."""
    if not isinstance(cfg, dict):
        raise ValueError("Неверные настройки SQL Server.")
    cfg = _real_mssql_config(cfg)
    password = str(cfg.get("password_encrypted") or "")
    if cfg.get("auth_type", "windows") == "windows":
        cfg["password_encrypted"] = ""
    elif password and not password.startswith("dpapi:"):
        cfg["password_encrypted"] = MSSQLManager._encrypt_password(password)
    raw_json = json.dumps(cfg, ensure_ascii=False, indent=2)
    path = _config_file_path()
    temp = path.with_suffix(".tmp")
    temp.write_text(raw_json, encoding="utf-8")
    try:
        if store is not None and hasattr(store, "set_setting"):
            store.set_setting("mssql_config", raw_json)
        elif store is not None and hasattr(store, "save_mssql_config"):
            store.save_mssql_config(cfg)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class MSSQLManager:
    """
    Основной сервис взаимодействия с Microsoft SQL Server.
    """

    def __init__(self, config_dict: Optional[Dict[str, Any]] = None):
        self.config = _real_mssql_config(config_dict) if config_dict is not None else load_mssql_config()
        self._conn = None

    @staticmethod
    def get_available_drivers() -> List[str]:
        if not PYODBC_AVAILABLE:
            return []
        try:
            return [d for d in pyodbc.drivers() if "sql server" in d.casefold()]
        except Exception as e:
            logger.error("Ошибка получения списка драйверов: %s", e)
            return []

    @classmethod
    def driver_configuration_error(cls, driver: str, available: Optional[List[str]] = None) -> str:
        if not PYODBC_AVAILABLE:
            return ("В этой сборке отсутствует компонент pyodbc. "
                    "Переустановите Dotmark; при запуске из исходников установите зависимости проекта.")
        available = cls.get_available_drivers() if available is None else available
        if not available:
            return ("Windows не сообщил о доступных драйверах ODBC для SQL Server. "
                    "Установите Microsoft ODBC Driver 18 или 17 нужной разрядности и откройте настройки заново.")
        if not driver:
            return "Выберите установленный драйвер ODBC для SQL Server."
        if not any(driver.casefold() == value.casefold() for value in available):
            return ("Выбранный драйвер ODBC для SQL Server недоступен. "
                    "Установите его либо выберите другой из списка.")
        return ""

    def build_connection_string(self) -> str:
        driver = str(self.config.get("driver") or "").strip()
        if not driver:
            raise RuntimeError("Выберите драйвер ODBC в параметрах подключения SQL Server.")
        server = self.config.get("server", "").strip()
        database = self.config.get("database", "").strip()
        auth_type = self.config.get("auth_type", "windows")
        encryption_mode = self.config.get("encryption", "strict")

        parts = [
            f"DRIVER={{{driver}}}",
            f"SERVER={server}",
            f"DATABASE={database}",
        ]

        if auth_type == "windows":
            parts.append("Trusted_Connection=yes")
        else:
            user = self.config.get("user", "")
            protected = self.config.get("password_encrypted", "")
            if protected and not protected.startswith("dpapi:"):
                raise ValueError("Введите пароль SQL Server заново: старый пароль сохранён без защиты Windows.")
            password = self._decrypt_password(protected)
            if protected and not password:
                raise ValueError("Не удалось открыть пароль SQL Server. Введите его заново под текущей учётной записью Windows.")
            parts.append("UID={" + user.replace("}", "}}") + "}")
            parts.append("PWD={" + password.replace("}", "}}") + "}")

        if encryption_mode == "no":
            parts.append("Encrypt=no")
            parts.append("TrustServerCertificate=no")
        elif encryption_mode == "optional":
            parts.append("Encrypt=yes")
            parts.append("TrustServerCertificate=yes")
        elif encryption_mode == "strict":
            parts.append("Encrypt=yes")
            parts.append("TrustServerCertificate=no")

        return ";".join(parts)

    def connect(self):
        server_val = str(self.config.get("server") or "").strip()
        if not server_val or server_val.upper() in ("MOCK", "DEMO"):
            raise RuntimeError(
                "Не указан адрес MS SQL Server. Откройте «Админ → SQL Server → Параметры подключения» и укажите сервер."
            )

        driver_error = self.driver_configuration_error(self.config.get("driver", ""))
        if driver_error:
            raise RuntimeError(driver_error)

        conn_str = self.build_connection_string()
        timeout = int(self.config.get("timeout", 10))
        logger.info("Подключение к SQL Server: %s / %s", self.config.get("server"), self.config.get("database"))
        self._conn = pyodbc.connect(conn_str, timeout=timeout)
        return self._conn

    def test_connection(self) -> Tuple[bool, str]:
        try:
            with closing(self.connect()) as conn:
                row = conn.cursor().execute(
                    "SELECT CAST(SERVERPROPERTY('ProductVersion') AS varchar(40)), "
                    "compatibility_level FROM sys.databases WHERE database_id=DB_ID()"
                ).fetchone()
                if row is None:
                    raise RuntimeError("Не удалось определить версию сервера и уровень базы.")
                version, level = str(row[0]), int(row[1])
                family = ("2008 R2" if version.startswith("10.50.") else "2008") if version.startswith("10.") else version
                return True, f"SQL Server {family} · сборка {version} · уровень базы {level}"
        except Exception as e:
            logger.exception("Сбой проверки подключения к SQL Server")
            return False, f"Ошибка подключения: {str(e)}"

    def get_tables(self) -> List[Tuple[str, str]]:
        query = """
            SELECT TABLE_SCHEMA, TABLE_NAME 
            FROM INFORMATION_SCHEMA.TABLES 
            WHERE TABLE_TYPE = 'BASE TABLE'
            ORDER BY TABLE_SCHEMA, TABLE_NAME
        """
        with closing(self.connect()) as conn:
            return conn.cursor().execute(query).fetchall()

    def get_columns(self, schema_name: str, table_name: str) -> List[Tuple[str, str]]:
        query = """
            SELECT COLUMN_NAME, DATA_TYPE 
            FROM INFORMATION_SCHEMA.COLUMNS 
            WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
            ORDER BY ORDINAL_POSITION
        """
        with closing(self.connect()) as conn:
            return conn.cursor().execute(query, schema_name, table_name).fetchall()


    @staticmethod
    def _transaction_lock(cursor, resource):
        """Hold the application lock through the caller's commit or rollback (SQL 2008 R2+)."""
        row = cursor.execute("""
            SET NOCOUNT ON;
            IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
            DECLARE @result int;
            EXEC @result=sys.sp_getapplock @Resource=?, @LockMode='Exclusive',
                 @LockOwner='Transaction', @LockTimeout=10000;
            SELECT @result;
        """, resource).fetchone()
        if row is None or row[0] not in (0, 1):
            raise RuntimeError(f"SQL Server: не удалось получить блокировку {resource}. Изменения отменены.")

    @staticmethod
    def _updated_rows(cursor, sql, *params):
        # ODBC SQLRowCount can be 0 or -1 for successful writes with NOCOUNT/triggers.
        # SELECT immediately after the UPDATE, in one batch; ignore earlier trigger rowsets.
        cursor.execute("SET NOCOUNT ON; " + sql + "; SELECT @@ROWCOUNT AS dotmark_rows_affected;", *params)
        while True:
            desc = cursor.description
            if desc and len(desc)==1 and str(desc[0][0]).lower()=="dotmark_rows_affected":
                row = cursor.fetchone()
                if row is not None and isinstance(row[0],int) and row[0] >= 0:
                    return row[0]
                break
            if not cursor.nextset(): break
        raise RuntimeError("SQL Server не подтвердил число обновлённых строк.")

    def import_supplier_batch(self, rows, *, title, source_name, rejected=0):
        """Сохраняет одну загрузку поставщика и её коды в одной транзакции."""
        from hashlib import sha256
        from cz_import import resolve_import_order

        title = resolve_import_order((row.get("order") for row in rows), Path(source_name).stem or title)
        items = {}
        for row in rows:
            code = row["code"]
            digest = sha256(code.encode("utf-8")).digest()
            items.setdefault(digest, (
                code, row["gtin"], row["sn"], str(row.get("external_key") or ""),
                json.dumps(row.get("label_fields") or {}, ensure_ascii=False, sort_keys=True),
                json.dumps(row.get("source_fields") or [], ensure_ascii=False),
            ))
        if not items:
            raise ValueError("В файле нет кодов маркировки.")
        fingerprint = sha256(json.dumps(
            [items[key] for key in sorted(items)], ensure_ascii=False
        ).encode("utf-8")).digest()

        conn = self.connect()
        try:
            cursor = conn.cursor()
            self._transaction_lock(cursor, "Dotmark.SupplierImport")
            cursor.execute("""
                IF OBJECT_ID(N'dbo.DotmarkImportBatches', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkImportBatches (
                        id bigint IDENTITY PRIMARY KEY,
                        fingerprint binary(32) NOT NULL UNIQUE,
                        title nvarchar(max) NOT NULL,
                        source_name nvarchar(max) NOT NULL,
                        point nvarchar(64) NOT NULL,
                        imported_at datetime2(0) NOT NULL DEFAULT SYSDATETIME(),
                        rejected int NOT NULL
                    );
                IF OBJECT_ID(N'dbo.DotmarkImportCodes', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkImportCodes (
                        digest binary(32) PRIMARY KEY,
                        batch_id bigint NOT NULL REFERENCES dbo.DotmarkImportBatches(id),
                        code nvarchar(max) NOT NULL,
                        gtin varchar(14) NOT NULL,
                        sn nvarchar(max) NOT NULL,
                        shk nvarchar(max) NOT NULL,
                        label_fields nvarchar(max) NOT NULL,
                        source_fields nvarchar(max) NOT NULL,
                        printed_at datetime2(0) NULL
                    );
                IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE object_id=OBJECT_ID(N'dbo.DotmarkImportCodes')
                               AND name=N'IX_DotmarkImportCodes_Batch')
                    CREATE INDEX IX_DotmarkImportCodes_Batch ON dbo.DotmarkImportCodes(batch_id,digest);
            """)
            existing = cursor.execute(
                "SELECT id FROM dbo.DotmarkImportBatches WHERE fingerprint=?", fingerprint
            ).fetchone()
            if existing:
                conn.commit()
                return {"batch_id": int(existing[0]), "added": 0, "skipped": len(rows),
                        "duplicate_batch": True}

            batch_id = cursor.execute(
                "INSERT dbo.DotmarkImportBatches (fingerprint,title,source_name,point,rejected) "
                "OUTPUT INSERTED.id VALUES (?,?,?,?,?)", fingerprint, title, source_name, "", rejected,
            ).fetchone()[0]
            cursor.executemany(
                "INSERT dbo.DotmarkImportCodes (digest,batch_id,code,gtin,sn,shk,label_fields,source_fields) "
                "SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM dbo.DotmarkImportCodes WHERE digest=?)",
                [(key, batch_id, *record, key) for key, record in items.items()],
            )
            added = cursor.execute(
                "SELECT COUNT(*) FROM dbo.DotmarkImportCodes WHERE batch_id=?", batch_id
            ).fetchone()[0]
            if not added:
                cursor.execute("DELETE dbo.DotmarkImportBatches WHERE id=?", batch_id)
            conn.commit()
            return {"batch_id": int(batch_id) if added else None, "added": added, "skipped": len(rows)-added}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def import_supplier_catalog(self, products, source_name):
        from product_catalog import normalize_gtin

        records = {normalize_gtin(key): fields for key, fields in products.items() if normalize_gtin(key)}
        if not records:
            raise ValueError("В Excel нет действительных GTIN в столбце Barcode, ШК или GTIN.")
        conn = self.connect()
        try:
            cursor = conn.cursor()
            self._transaction_lock(cursor, "Dotmark.SupplierCatalog")
            cursor.execute("""
                IF OBJECT_ID(N'dbo.DotmarkSupplierCatalog', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkSupplierCatalog (
                        gtin varchar(14) PRIMARY KEY, fields nvarchar(max) NOT NULL
                    );
                IF OBJECT_ID(N'dbo.DotmarkCatalogImports', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkCatalogImports (
                        id bigint IDENTITY PRIMARY KEY, imported_at datetime2(0) NOT NULL DEFAULT SYSDATETIME(),
                        source_name nvarchar(max) NOT NULL, product_count int NOT NULL
                    );
            """)
            previous = {row.gtin: json.loads(row.fields) for row in cursor.execute(
                "SELECT gtin,fields FROM dbo.DotmarkSupplierCatalog"
            ) if row.gtin in records}
            for gtin, fields in records.items():
                fields = dict(previous.get(gtin, {}), **{key: val for key, val in fields.items() if val})
                payload = json.dumps(fields, ensure_ascii=False)
                if gtin in previous:
                    cursor.execute("UPDATE dbo.DotmarkSupplierCatalog SET fields=? WHERE gtin=?", payload, gtin)
                else:
                    cursor.execute("INSERT dbo.DotmarkSupplierCatalog(gtin,fields) VALUES (?,?)", gtin, payload)
            cursor.execute("INSERT dbo.DotmarkCatalogImports(source_name,product_count) VALUES (?,?)",
                           source_name, len(records))
            conn.commit()
            return len(records)
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def supplier_catalog_imports(self):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCatalogImports', N'U')").fetchone()[0]:
                return []
            return cursor.execute("SELECT imported_at,source_name,product_count FROM dbo.DotmarkCatalogImports").fetchall()
        finally:
            conn.close()

    @staticmethod
    def _supplier_catalog_join(cursor, code_alias="c"):
        if cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkSupplierCatalog', N'U')").fetchone()[0]:
            return ("p.fields", f" LEFT JOIN dbo.DotmarkSupplierCatalog p ON p.gtin={code_alias}.gtin ")
        return "NULL", " "

    @staticmethod
    def _supplier_label_fields(row):
        fields = json.loads(row.catalog_fields or "{}")
        fields.update({key: value for key, value in json.loads(row.label_fields).items() if value})
        return fields

    def supplier_template_batch_choices(self):
        """Binding and preview need only batch identifiers, not stock/code counts."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportBatches', N'U')").fetchone()[0]:
                return []
            active = " WHERE archived_at IS NULL" if self._supplier_archive_enabled(cursor) else ""
            has_template = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkImportBatches','template_code')").fetchone()[0]
            column = "template_code" if has_template else "NULL AS template_code"
            rows = cursor.execute("SELECT id,title," + column + " FROM dbo.DotmarkImportBatches" + active + " ORDER BY id DESC")
            return [{"id": int(row.id), "title": row.title, "template_code": row.template_code or ""} for row in rows]
        finally:
            conn.close()

    def bind_supplier_template(self, batch_id, template_code):
        from uuid import uuid4

        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT COL_LENGTH('dbo.DotmarkImportBatches','template_code')").fetchone()[0]:
                cursor.execute("ALTER TABLE dbo.DotmarkImportBatches ADD template_code nvarchar(128) NULL")
            active_only = " AND archived_at IS NULL" if self._supplier_archive_enabled(cursor) else ""
            count = self._updated_rows(cursor, "UPDATE dbo.DotmarkImportBatches SET template_code=? WHERE id=?" + active_only,
                                       template_code, batch_id)
            if count == 0:
                raise ValueError("Партия не найдена или находится в архиве.")
            if cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkPostOrders', N'U')").fetchone()[0]:
                cursor.execute("UPDATE dbo.DotmarkPostOrders SET revision=? WHERE batch_id=?",
                               uuid4().hex, batch_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _supplier_archive_enabled(cursor):
        return bool(cursor.execute(
            "SELECT COL_LENGTH('dbo.DotmarkImportBatches','archived_at')"
        ).fetchone()[0])

    def set_supplier_batch_archived(self, batch_id, *, archived):
        """Скрывает неиспользованную партию без удаления кодов и истории."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            self._transaction_lock(cursor, "Dotmark.PostOrders")
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportBatches', N'U')").fetchone()[0]:
                raise ValueError("Партия не найдена.")
            if not self._supplier_archive_enabled(cursor):
                cursor.execute("ALTER TABLE dbo.DotmarkImportBatches ADD archived_at datetime2(0) NULL")
            batch = cursor.execute(
                "SELECT archived_at FROM dbo.DotmarkImportBatches WITH (UPDLOCK,HOLDLOCK) WHERE id=?",
                batch_id,
            ).fetchone()
            if batch is None:
                raise ValueError("Партия не найдена.")
            if (batch[0] is not None) == archived:
                conn.commit()
                return
            if archived:
                checks = (
                    ("DotmarkImportCodes", "SELECT TOP (1) 1 FROM dbo.DotmarkImportCodes WHERE batch_id=? AND printed_at IS NOT NULL"),
                    ("DotmarkPostOrders", "SELECT TOP (1) 1 FROM dbo.DotmarkPostOrders WHERE batch_id=?"),
                    ("DotmarkCodeAllocations", "SELECT TOP (1) 1 FROM dbo.DotmarkCodeAllocations a "
                     "JOIN dbo.DotmarkImportCodes c ON c.digest=a.digest WHERE c.batch_id=?"),
                    ("DotmarkCodeHistory", "SELECT TOP (1) 1 FROM dbo.DotmarkCodeHistory h "
                     "JOIN dbo.DotmarkImportCodes c ON c.digest=h.digest WHERE c.batch_id=?"),
                    ("DotmarkRejectedScans", "SELECT TOP (1) 1 FROM dbo.DotmarkRejectedScans WHERE batch_id=?"),
                )
                for table_name, query in checks:
                    exists = cursor.execute("SELECT OBJECT_ID(?, N'U')", "dbo." + table_name).fetchone()[0]
                    if exists and cursor.execute(query, batch_id).fetchone():
                        raise ValueError("В архив можно убрать только партию без назначений, сканов и печати.")
            value = "SYSDATETIME()" if archived else "NULL"
            cursor.execute(f"UPDATE dbo.DotmarkImportBatches SET archived_at={value} WHERE id=?", batch_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def supplier_batches(self, batch_id=None):
        """Читает опубликованные данные Dotmark независимо от внешнего сопоставления SQL."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportCodes', N'U')").fetchone()[0]:
                return {}
            field, join = self._supplier_catalog_join(cursor)
            has_archive = self._supplier_archive_enabled(cursor)
            archive_condition = " AND b.archived_at IS NULL" if has_archive else ""
            sql = (
                f"SELECT b.id,b.title,b.point,b.imported_at,c.code,c.gtin,c.sn,c.shk,c.label_fields,{field} AS catalog_fields "
                "FROM dbo.DotmarkImportBatches b LEFT JOIN dbo.DotmarkImportCodes c ON c.batch_id=b.id AND c.printed_at IS NULL"
                + archive_condition + join
            )
            if batch_id is not None:
                rows = cursor.execute(sql + " WHERE b.id=? ORDER BY c.digest", batch_id)
            else:
                rows = cursor.execute(sql + " ORDER BY b.id,c.digest")
            batches = {}
            for row in rows:
                current = batches.setdefault(row.id, {
                    "batch_id": int(row.id), "package_title": f"{row.title} · №{row.id}",
                    "point_id": row.point, "generated_at": row.imported_at.isoformat(timespec="seconds"),
                    "source": "SQL Server · Импорт Excel", "codes": [],
                })
                if row.code:
                    current["codes"].append({"code": row.code, "gtin": row.gtin, "sn": row.sn,
                                             "shk": row.shk, "label_fields": self._supplier_label_fields(row)})
            for batch in batches.values():
                codes = batch["codes"]
                gtins = {r["gtin"] for r in codes}
                batch["total_codes"] = len(codes)
                batch["gtin"] = next(iter(gtins)) if len(gtins) == 1 else ""
                batch["shk"] = codes[0]["shk"] if len(gtins) == 1 else ""
            return batches
        finally:
            conn.close()


    def supplier_template_products(self, batch_id):
        """Один образец на GTIN из выбранной партии, включая уже напечатанные коды."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            field, join = self._supplier_catalog_join(cursor)
            rows = cursor.execute(f"""
                SELECT c.code,c.gtin,c.sn,c.shk,c.label_fields,c.source_fields,{field} AS catalog_fields FROM (
                    SELECT code,gtin,sn,shk,label_fields,source_fields,
                           ROW_NUMBER() OVER (PARTITION BY gtin
                               ORDER BY CASE WHEN printed_at IS NULL THEN 0 ELSE 1 END,digest) AS choice
                    FROM dbo.DotmarkImportCodes WHERE batch_id=?
                ) c {join} WHERE choice=1 ORDER BY c.gtin
            """, batch_id)
            return [dict(code=row.code,gtin=row.gtin,sn=row.sn,shk=row.shk,
                         label_fields=self._supplier_label_fields(row),source_fields=json.loads(row.source_fields))
                    for row in rows]
        finally:
            conn.close()

    def export_supplier_statuses(self, records, *, worker_id=None):
        """Return external records, SQL updates, and still-unconfirmed managed prints."""
        from hashlib import sha256

        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportCodes', N'U')").fetchone()[0]:
                return records, 0, 0
            has_allocations = bool(worker_id and cursor.execute(
                "SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')"
            ).fetchone()[0])
            external = []
            updated = unconfirmed = 0
            for item in records:
                digest = sha256(str(item.get("code") or "").encode("utf-8")).digest()
                read_status = "SELECT printed_at FROM dbo.DotmarkImportCodes WHERE digest=?"
                row = cursor.execute(read_status, digest).fetchone()
                if row is None:
                    external.append(item)
                    continue
                if row[0] is not None:
                    continue
                if has_allocations and item.get("printed", item.get("is_printed", False)) and item.get("printed_at"):
                    count = self._updated_rows(cursor,
                        "UPDATE dbo.DotmarkImportCodes SET printed_at=? WHERE digest=? AND printed_at IS NULL "
                        "AND EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a WHERE a.digest=? AND a.node_id=?)",
                        item["printed_at"], digest, digest, worker_id,
                    )
                    if count:
                        updated += count
                        continue
                    # Code history can confirm the same print between our SELECT and UPDATE.
                    current = cursor.execute(read_status, digest).fetchone()
                    if current is not None and current[0] is not None:
                        continue
                unconfirmed += 1
            conn.commit()
            return external, updated, unconfirmed
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def post_batch_choices(self):
        """Партии и число свободных марок для назначения постам."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportCodes', N'U')").fetchone()[0]:
                return []
            has_allocations = bool(cursor.execute(
                "SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')"
            ).fetchone()[0])
            active = ("WHERE b.archived_at IS NULL " if self._supplier_archive_enabled(cursor) else "")
            rows = cursor.execute(
                "SELECT b.id,b.title,SUM(CASE WHEN c.printed_at IS NULL AND c.digest IS NOT NULL "
                "THEN 1 ELSE 0 END) AS free FROM dbo.DotmarkImportBatches b "
                "LEFT JOIN dbo.DotmarkImportCodes c ON c.batch_id=b.id " + (
                    "AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a WHERE a.digest=c.digest) "
                    if has_allocations else ""
                ) + active + "GROUP BY b.id,b.title ORDER BY b.id DESC"
            )
            return [{"id": int(row.id), "title": row.title, "free": int(row.free)} for row in rows]
        finally:
            conn.close()

    def assign_supplier_batch(self, batch_id, node_id, quantity, pc_name='', *, template=None, point_id):
        """Резервирует непересекающуюся часть партии и делает её текущей на ПК."""
        from uuid import uuid4

        if not isinstance(quantity, int) or quantity < 0:
            raise ValueError("Количество должно быть неотрицательным.")
        if not isinstance(point_id, str) or not point_id.strip() or len(point_id) > 120:
            raise ValueError("Укажите подтверждённую точку рабочего ПК.")
        conn = self.connect()
        try:
            cursor = conn.cursor()
            self._transaction_lock(cursor, "Dotmark.PostOrders")
            cursor.execute("""
                IF OBJECT_ID(N'dbo.DotmarkPostOrders', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkPostOrders (
                        node_id char(32) PRIMARY KEY, revision char(32) NOT NULL,
                        batch_id bigint NOT NULL REFERENCES dbo.DotmarkImportBatches(id),
                        template_json nvarchar(max) NULL,
                        point_id nvarchar(120) NULL
                    );
                IF COL_LENGTH('dbo.DotmarkPostOrders','template_json') IS NULL
                    ALTER TABLE dbo.DotmarkPostOrders ADD template_json nvarchar(max) NULL;
                IF COL_LENGTH('dbo.DotmarkPostOrders','point_id') IS NULL
                    ALTER TABLE dbo.DotmarkPostOrders ADD point_id nvarchar(120) NULL;
                ELSE IF COL_LENGTH('dbo.DotmarkPostOrders','point_id') BETWEEN 1 AND 239
                    ALTER TABLE dbo.DotmarkPostOrders ALTER COLUMN point_id nvarchar(120) NULL;
                IF OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkCodeAllocations (
                        digest binary(32) PRIMARY KEY REFERENCES dbo.DotmarkImportCodes(digest),
                        node_id char(32) NOT NULL
                    );
                IF COL_LENGTH('dbo.DotmarkCodeAllocations','allocated_at') IS NULL
                    ALTER TABLE dbo.DotmarkCodeAllocations ADD allocated_at datetime2(0) NULL;
                IF COL_LENGTH('dbo.DotmarkCodeAllocations','pc_name') IS NULL
                    ALTER TABLE dbo.DotmarkCodeAllocations ADD pc_name nvarchar(128) NULL;
                IF COL_LENGTH('dbo.DotmarkCodeAllocations','point_id') IS NULL
                    ALTER TABLE dbo.DotmarkCodeAllocations ADD point_id nvarchar(120) NULL;
                ELSE IF COL_LENGTH('dbo.DotmarkCodeAllocations','point_id') BETWEEN 1 AND 239
                    ALTER TABLE dbo.DotmarkCodeAllocations ALTER COLUMN point_id nvarchar(120) NULL;
            """)
            archive_condition = " AND archived_at IS NULL" if self._supplier_archive_enabled(cursor) else ""
            if not cursor.execute(
                "SELECT id FROM dbo.DotmarkImportBatches WHERE id=?" + archive_condition, batch_id
            ).fetchone():
                raise ValueError("Партия не найдена или находится в архиве.")
            already = cursor.execute(
                "SELECT COUNT(*) FROM dbo.DotmarkImportCodes c "
                "JOIN dbo.DotmarkCodeAllocations a ON a.digest=c.digest "
                "WHERE c.batch_id=? AND a.node_id=? AND c.printed_at IS NULL", batch_id, node_id,
            ).fetchone()[0]
            candidates = cursor.execute(
                "SELECT TOP (?) c.digest FROM dbo.DotmarkImportCodes c WITH (UPDLOCK,HOLDLOCK) "
                "WHERE c.batch_id=? AND c.printed_at IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a WHERE a.digest=c.digest) "
                "ORDER BY c.digest", quantity, batch_id,
            ).fetchall()
            if len(candidates) != quantity:
                raise ValueError("Свободных кодов стало меньше. Откройте список партий заново.")
            if already == 0 and quantity == 0:
                raise ValueError("У этого поста нет неиспользованных кодов в выбранной партии.")
            if candidates:
                cursor.executemany(
                    "INSERT dbo.DotmarkCodeAllocations (digest,node_id,allocated_at,pc_name,point_id) VALUES (?,?,SYSDATETIME(),?,?)",
                    [(row.digest, node_id, pc_name[:128], point_id) for row in candidates],
                )
            if template and template.get("gtin_templates"):
                from product_catalog import normalize_gtin
                rows = cursor.execute(
                    "SELECT DISTINCT c.gtin FROM dbo.DotmarkImportCodes c "
                    "JOIN dbo.DotmarkCodeAllocations a ON a.digest=c.digest "
                    "WHERE c.batch_id=? AND a.node_id=?", batch_id, node_id,
                )
                variants = template["gtin_templates"]
                assigned_gtins = {normalize_gtin(row.gtin) for row in rows}
                selected = {gtin: variants[gtin] for gtin in assigned_gtins if gtin in variants}
                if any(not item["config"].get("combined", {}).get("fields") for item in selected.values()):
                    raise ValueError("Один из макетов, привязанных к GTIN этой партии, пуст.")
                template = dict(template, gtin_templates=selected)
            revision = uuid4().hex
            template_json = json.dumps(template, ensure_ascii=False) if template else None
            cursor.execute(
                "UPDATE dbo.DotmarkPostOrders SET revision=?,batch_id=?,template_json=?,point_id=? WHERE node_id=?; "
                "IF @@ROWCOUNT=0 INSERT dbo.DotmarkPostOrders(node_id,revision,batch_id,template_json,point_id) VALUES (?,?,?,?,?);",
                revision, batch_id, template_json, point_id, node_id, node_id, revision, batch_id, template_json, point_id,
            )
            conn.commit()
            return already + quantity
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def supplier_order_for_post(self, node_id, known_revision, *, point_id):
        """Возвращает новую активную партию, с кодами только этого рабочего ПК."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkPostOrders', N'U')").fetchone()[0]:
                return None
            has_point = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkPostOrders','point_id')").fetchone()[0]
            if not has_point:
                entry = cursor.execute("SELECT 1 FROM dbo.DotmarkPostOrders WHERE node_id=?", node_id).fetchone()
                return {"point_changed": True} if entry else None
            has_template = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkPostOrders','template_json')").fetchone()[0]
            # Снимок макета нужен только в первой строке. Не передаём его на каждый код партии.
            template_column = (
                "CASE WHEN ROW_NUMBER() OVER (ORDER BY c.digest) = 1 THEN o.template_json END"
                if has_template else "NULL"
            )
            has_binding = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkImportBatches','template_code')").fetchone()[0]
            binding_column = "b.template_code" if has_binding else "NULL"
            field, join = self._supplier_catalog_join(cursor)
            # Выбор назначения и набора кодов идёт в одном SQL-операторе.
            rows = cursor.execute(
                f"SELECT o.revision,o.point_id,b.id,b.title,c.code,c.gtin,c.sn,c.shk,c.label_fields,{template_column} AS template_json,{binding_column} AS bound_template_code,{field} AS catalog_fields "
                "FROM dbo.DotmarkPostOrders o JOIN dbo.DotmarkImportBatches b ON b.id=o.batch_id "
                "LEFT JOIN (dbo.DotmarkImportCodes c JOIN dbo.DotmarkCodeAllocations a ON a.digest=c.digest) "
                "ON c.batch_id=b.id AND a.node_id=o.node_id AND c.printed_at IS NULL AND o.revision<>? AND o.point_id=? "
                + join + "WHERE o.node_id=? ORDER BY c.digest", known_revision, point_id, node_id,
            ).fetchall()
            if not rows:
                return None
            first = rows[0]
            if first.point_id != point_id:
                return {"point_changed": True}
            if first.revision == known_revision:
                return {"unchanged": True}
            return {
                "revision": first.revision, "batch_id": int(first.id),
                "template": json.loads(first.template_json) if first.template_json else None,
                "bound_template_code": first.bound_template_code or "",
                "package_title": f"{first.title} · №{first.id}",
                "codes": [{"code": row.code,"gtin": row.gtin,"sn": row.sn,"shk": row.shk,
                           "label_fields": self._supplier_label_fields(row)} for row in rows if row.code],
            }
        finally:
            conn.close()


    def _ensure_code_history(self, cursor):
        if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U')").fetchone()[0]:
            self._transaction_lock(cursor, "Dotmark.CodeHistory")
            cursor.execute("""
                IF OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U') IS NULL BEGIN
                    CREATE TABLE dbo.DotmarkCodeHistory (
                        node_id char(32) NOT NULL, seq bigint NOT NULL, digest binary(32) NOT NULL,
                        ts datetime2(0) NOT NULL, event varchar(16) NOT NULL, status varchar(16) NOT NULL,
                        point nvarchar(120), pc_name nvarchar(128), scanner nvarchar(256),
                        printer nvarchar(256), operator_name nvarchar(256), detail nvarchar(max),
                        is_copy bit NOT NULL, barcode nvarchar(max) NULL, operator_id bigint NULL, PRIMARY KEY (node_id,seq)
                    );
                    CREATE INDEX IX_DotmarkCodeHistory_Digest ON dbo.DotmarkCodeHistory(digest,is_copy,seq);
                END;
            """)
        needs = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkCodeHistory','barcode'), "
                               "COL_LENGTH('dbo.DotmarkCodeHistory','operator_id'), "
                               "COL_LENGTH('dbo.DotmarkCodeHistory','point')").fetchone()
        if not all(needs) or 0 < needs[2] < 240:
            self._transaction_lock(cursor, "Dotmark.CodeHistory")
            cursor.execute("""
                IF COL_LENGTH('dbo.DotmarkCodeHistory','barcode') IS NULL
                    ALTER TABLE dbo.DotmarkCodeHistory ADD barcode nvarchar(max) NULL;
                IF COL_LENGTH('dbo.DotmarkCodeHistory','operator_id') IS NULL
                    ALTER TABLE dbo.DotmarkCodeHistory ADD operator_id bigint NULL;
                IF COL_LENGTH('dbo.DotmarkCodeHistory','point') IS NULL
                    ALTER TABLE dbo.DotmarkCodeHistory ADD point nvarchar(120) NULL;
                ELSE IF COL_LENGTH('dbo.DotmarkCodeHistory','point') BETWEEN 1 AND 239
                    ALTER TABLE dbo.DotmarkCodeHistory ALTER COLUMN point nvarchar(120) NULL;
            """)

    def save_code_history(self, node_id, pc_name, events):
        """Принимает журнал только для кодов, выданных этому посту."""
        from hashlib import sha256

        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')").fetchone()[0]:
                return []
            accepted = [entry for entry in events if entry["event"] != "rejected"]
            rejected = [entry for entry in events if entry["event"] == "rejected"]
            if rejected:
                self._save_rejected_scans(cursor, node_id, pc_name, rejected)
            if accepted:
                self._ensure_code_history(cursor)
                cursor.executemany("""
                    INSERT dbo.DotmarkCodeHistory
                        (node_id,seq,digest,ts,event,status,point,pc_name,scanner,printer,operator_name,detail,is_copy,barcode,operator_id)
                    SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                    WHERE EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations WHERE digest=? AND node_id=?)
                      AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkCodeHistory WITH (UPDLOCK,HOLDLOCK)
                                      WHERE node_id=? AND seq=?)
                """, [
                    (
                        node_id, event["seq"], digest, event["ts"], event["event"], event["status"],
                        str(event.get("point") or "")[:120], pc_name[:128], str(event.get("scanner") or "")[:256],
                        str(event.get("printer") or "")[:256], str(event.get("operator") or "")[:256],
                        str(event.get("detail") or ""), bool(event["is_copy"]), event.get("barcode"), event.get("operator_id"),
                        digest, node_id, node_id, event["seq"],
                    )
                    for event in accepted
                    for digest in (sha256(event["code"].encode("utf-8")).digest(),)
                ])
                cursor.execute("""
                    UPDATE c SET printed_at=h.ts FROM dbo.DotmarkImportCodes c
                    CROSS APPLY (
                        SELECT TOP (1) ts FROM dbo.DotmarkCodeHistory h
                        WHERE h.digest=c.digest AND h.node_id=? AND h.is_copy=0 AND h.status='printed'
                        ORDER BY h.seq
                    ) h WHERE c.printed_at IS NULL
                """, node_id)
            ack = self._history_ack(cursor, "DotmarkCodeHistory", node_id, accepted)
            ack += self._history_ack(cursor, "DotmarkRejectedScans", node_id, rejected)
            conn.commit()
            return ack
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _history_ack(cursor, table, node_id, events):
        if not events:
            return []
        values = [e["seq"] for e in events]
        if len(values) > 1000:
            return [seq for n in range(0,len(events),1000)
                    for seq in MSSQLManager._history_ack(cursor, table, node_id, events[n:n+1000])]
        placeholders = ",".join("?" for _ in values)
        return [int(row[0]) for row in cursor.execute(
            f"SELECT seq FROM dbo.{table} WHERE node_id=? AND seq IN ({placeholders})", node_id, *values
        ).fetchall()]

    def _save_rejected_scans(self, cursor, node_id, pc_name, events):
        if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkRejectedScans', N'U')").fetchone()[0]:
            self._transaction_lock(cursor, "Dotmark.RejectedScans")
            cursor.execute("""
                IF OBJECT_ID(N'dbo.DotmarkRejectedScans', N'U') IS NULL BEGIN
                    CREATE TABLE dbo.DotmarkRejectedScans (
                        node_id char(32) NOT NULL, seq bigint NOT NULL,
                        batch_id bigint NOT NULL REFERENCES dbo.DotmarkImportBatches(id),
                        ts datetime2(0) NOT NULL, barcode nvarchar(max), pc_name nvarchar(128),
                        scanner nvarchar(256), operator_name nvarchar(256), detail nvarchar(max),
                        point nvarchar(120) NULL,printer nvarchar(256) NULL, operator_id bigint NULL,
                        PRIMARY KEY (node_id,seq)
                    );
                    CREATE INDEX IX_DotmarkRejectedScans_Batch ON dbo.DotmarkRejectedScans(batch_id,ts);
                END;
            """)
        known = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkRejectedScans','point'), "
                               "COL_LENGTH('dbo.DotmarkRejectedScans','printer'), "
                               "COL_LENGTH('dbo.DotmarkRejectedScans','operator_id')").fetchone()
        if not all(known) or 0 < known[0] < 240:
            self._transaction_lock(cursor, "Dotmark.RejectedScans")
            cursor.execute("""
                IF COL_LENGTH('dbo.DotmarkRejectedScans','point') IS NULL
                    ALTER TABLE dbo.DotmarkRejectedScans ADD point nvarchar(120) NULL;
                ELSE IF COL_LENGTH('dbo.DotmarkRejectedScans','point') BETWEEN 1 AND 239
                    ALTER TABLE dbo.DotmarkRejectedScans ALTER COLUMN point nvarchar(120) NULL;
                IF COL_LENGTH('dbo.DotmarkRejectedScans','printer') IS NULL
                    ALTER TABLE dbo.DotmarkRejectedScans ADD printer nvarchar(256) NULL;
                IF COL_LENGTH('dbo.DotmarkRejectedScans','operator_id') IS NULL
                    ALTER TABLE dbo.DotmarkRejectedScans ADD operator_id bigint NULL;
            """)
        cursor.executemany("""
            INSERT dbo.DotmarkRejectedScans (node_id,seq,batch_id,ts,barcode,pc_name,scanner,operator_name,detail,point,printer,operator_id)
            SELECT ?,?,?,?,?,?,?,?,?,?,?,?
            WHERE EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a
                          JOIN dbo.DotmarkImportCodes c ON c.digest=a.digest WHERE a.node_id=? AND c.batch_id=?)
              AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkRejectedScans WITH (UPDLOCK,HOLDLOCK)
                              WHERE node_id=? AND seq=?)
        """, [(node_id, entry["seq"], entry["batch_id"], entry["ts"], entry["code"], pc_name[:128],
                str(entry.get("scanner") or "")[:256], str(entry.get("operator") or "")[:256],
                str(entry.get("detail") or ""), str(entry.get("point") or "")[:120],
                str(entry.get("printer") or "")[:256], entry.get("operator_id"), node_id, entry["batch_id"], node_id, entry["seq"])
               for entry in events])

    def _stock_select(self, cursor, *, with_barcode=False):
        if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportCodes', N'U')").fetchone()[0]:
            return None
        history = cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U')").fetchone()[0]
        allocations = cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')").fetchone()[0]
        hist_join = ("OUTER APPLY (SELECT TOP (1) status FROM dbo.DotmarkCodeHistory h "
                     "WHERE h.digest=c.digest AND h.is_copy=0 ORDER BY h.seq DESC) last_event " if history else "")
        status = "WHEN last_event.status IS NOT NULL THEN last_event.status " if history else ""
        alloc_expr = ("WHEN EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a WHERE a.digest=c.digest) "
                      "THEN 'reserved' " if allocations else "")
        barcode_columns, barcode_join = "", ""
        if with_barcode:
            has_scan_barcode = history and cursor.execute(
                "SELECT COL_LENGTH('dbo.DotmarkCodeHistory','barcode')"
            ).fetchone()[0]
            barcode_columns = ",c.shk,NULLIF(c.shk,'') AS barcode"
            if has_scan_barcode:
                barcode_columns = ",c.shk,COALESCE(observed.barcode,NULLIF(c.shk,'')) AS barcode"
                barcode_join = (
                    "OUTER APPLY (SELECT TOP (1) h.barcode FROM dbo.DotmarkCodeHistory h "
                    "WHERE h.digest=c.digest AND h.is_copy=0 AND h.event='queued' "
                    "AND NULLIF(h.barcode,'') IS NOT NULL ORDER BY h.ts DESC,h.node_id,h.seq DESC) observed "
                )
        alloc_join = ""
        point_expr = "b.point"
        if allocations and cursor.execute("SELECT COL_LENGTH('dbo.DotmarkCodeAllocations','point_id')").fetchone()[0]:
            alloc_join = "LEFT JOIN dbo.DotmarkCodeAllocations ap ON ap.digest=c.digest "
            point_expr = "COALESCE(ap.point_id,b.point)"
        return ("SELECT c.batch_id,c.digest,c.gtin,c.code,c.sn," + point_expr + " AS point" + barcode_columns
                + ",CASE WHEN c.printed_at IS NOT NULL THEN 'printed' "
                + status + alloc_expr + "ELSE 'free' END state FROM dbo.DotmarkImportCodes c "
                "JOIN dbo.DotmarkImportBatches b ON b.id=c.batch_id " + hist_join + barcode_join + alloc_join)

    def supplier_stock(self, *, batch_id=None, point=None, gtin=None, state=None, search=""):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            sql = self._stock_select(cursor, with_barcode=True)
            if sql is None:
                return []
            parts, params = [], []
            if batch_id is not None:
                parts.append("batch_id=?")
                params.append(batch_id)
            if point:
                parts.append("point=?")
                params.append(point)
            if gtin:
                parts.append("gtin=?")
                params.append(gtin)
            if state:
                parts.append("state=?")
                params.append(state)
            if search:
                # Пробелы/управляющие разделители в самом КМ не удаляем.
                search = re.sub(r"\[(?:GS|0x1D)\]|␝", "\x1d", search.strip(" \t\r\n"), flags=re.IGNORECASE)
                search = search.replace("\x00", "")
                if search:
                    parts.append("(CHARINDEX(?,sn)>0 OR CHARINDEX(?,code)>0 OR CHARINDEX(?,gtin)>0 "
                                 "OR CHARINDEX(?,shk)>0 OR CHARINDEX(?,barcode)>0)")
                    params.extend((search,) * 5)
            where = " WHERE " + " AND ".join(parts) if parts else ""
            if gtin or batch_id is not None:
                query = ("SELECT TOP (501) code,sn,gtin,barcode,point,state FROM (" + sql + ") stock"
                         + where + " ORDER BY sn,digest")
            else:
                query = ("SELECT gtin,state,COUNT(*) AS total FROM (" + sql + ") stock" + where +
                         " GROUP BY gtin,state ORDER BY gtin")
            rows = cursor.execute(query, *params)
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns,row)) for row in rows]
        finally:
            conn.close()

    def supplier_batch_index(self, *, include_archived=False):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            stock = self._stock_select(cursor)
            if stock is None:
                return []
            has_template = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkImportBatches','template_code')").fetchone()[0]
            template_field = "b.template_code" if has_template else "NULL"
            has_archive = self._supplier_archive_enabled(cursor)
            archive_field = "b.archived_at" if has_archive else "NULL"
            active_only = "WHERE b.archived_at IS NULL " if has_archive and not include_archived else ""
            rows = cursor.execute(
                f"SELECT b.id,b.title,b.source_name,b.point,b.imported_at,{template_field} AS template_code,"
                f"{archive_field} AS archived_at,COUNT(s.digest) AS total,"
                "SUM(CASE WHEN s.state='free' THEN 1 ELSE 0 END) AS free,"
                "SUM(CASE WHEN s.state='printed' THEN 1 ELSE 0 END) AS printed "
                "FROM dbo.DotmarkImportBatches b LEFT JOIN (" + stock + ") s ON s.batch_id=b.id "
                + active_only + "GROUP BY b.id,b.title,b.source_name,b.point,b.imported_at"
                + (",b.template_code" if has_template else "") + (",b.archived_at" if has_archive else "")
                + " ORDER BY b.id DESC"
            )
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns, row)) for row in rows]
        finally:
            conn.close()

    def production_events(self, start, end):
        """Read only already synchronised history. Older schema leaves unknown fields empty."""
        from production_report import LIMIT, checked, period
        start,end = period(start,end)
        conn = self.connect()
        try:
            cur = conn.cursor()
            def has_column(table,col):
                return bool(cur.execute("SELECT COL_LENGTH(?,?)", "dbo."+table,col).fetchone()[0])
            parts = []
            if cur.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory',N'U')").fetchone()[0]:
                operator_id = "h.operator_id" if has_column("DotmarkCodeHistory","operator_id") else "NULL"
                barcode = "h.barcode" if has_column("DotmarkCodeHistory","barcode") else "NULL"
                point = "h.point" if has_column("DotmarkCodeHistory","point") else "NULL AS point"
                parts.append(f"""SELECT h.seq,h.ts,h.node_id,h.pc_name,{point},h.scanner,h.printer,h.operator_name AS operator,
                            {operator_id} AS operator_id,b.title AS batch,c.gtin,c.sn,{barcode} AS barcode,
                            h.event,h.status,h.is_copy,h.detail
                     FROM dbo.DotmarkCodeHistory h LEFT JOIN dbo.DotmarkImportCodes c ON c.digest=h.digest
                     LEFT JOIN dbo.DotmarkImportBatches b ON b.id=c.batch_id WHERE h.ts>=? AND h.ts<?""")
            if cur.execute("SELECT OBJECT_ID(N'dbo.DotmarkRejectedScans',N'U')").fetchone()[0]:
                snapshots = ",".join("r."+col if has_column("DotmarkRejectedScans",col) else "NULL AS "+col
                                     for col in ("point","printer","operator_id"))
                parts.append(f"""SELECT r.seq,r.ts,r.node_id,r.pc_name,r.scanner,r.operator_name AS operator,
                            {snapshots},b.title AS batch,NULL AS gtin,NULL AS sn,r.barcode,
                            'rejected' AS event,'rejected' AS status,0 AS is_copy,r.detail
                     FROM dbo.DotmarkRejectedScans r LEFT JOIN dbo.DotmarkImportBatches b ON b.id=r.batch_id
                     WHERE r.ts>=? AND r.ts<?""")
            rows=[]
            for statement in parts:
                result = cur.execute("SELECT TOP (?) * FROM (" + statement + ") t ORDER BY ts DESC,node_id,seq DESC",
                                     LIMIT+1,start,end)
                names = [x[0] for x in result.description]
                rows.extend(dict(zip(names,row)) for row in result)
                checked(rows)
            return sorted(rows, key=lambda row:(row["ts"],row["node_id"],row["seq"]), reverse=True)
        finally:
            conn.close()

    def supplier_batch_scans(self, batch_id):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            stock = self._stock_select(cursor)
            if stock is None:
                return []
            scans = []
            if cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U')").fetchone()[0]:
                has_barcode = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkCodeHistory','barcode')").fetchone()[0]
                scan_barcode = "NULLIF(h.barcode,'')," if has_barcode else ""
                rows = cursor.execute(
                    f"SELECT h.ts,COALESCE({scan_barcode}NULLIF(c.shk,''),c.gtin) AS shk,"
                    "c.sn,h.pc_name,h.scanner,h.printer,h.operator_name AS operator,s.state,"
                    "last_event.detail FROM dbo.DotmarkImportCodes c "
                    "JOIN dbo.DotmarkCodeHistory h ON h.digest=c.digest "
                    "JOIN (" + stock + ") s ON s.digest=c.digest "
                    "OUTER APPLY (SELECT TOP (1) detail FROM dbo.DotmarkCodeHistory "
                    "WHERE digest=c.digest AND is_copy=0 ORDER BY seq DESC) last_event "
                    "WHERE c.batch_id=? AND h.event='queued' AND h.is_copy=0",
                    batch_id,
                )
                columns = [col[0] for col in cursor.description]
                scans.extend(dict(zip(columns, row)) for row in rows)
            if cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkRejectedScans', N'U')").fetchone()[0]:
                has_printer = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkRejectedScans','printer')").fetchone()[0]
                printer = "printer" if has_printer else "NULL AS printer"
                rows = cursor.execute(
                    f"SELECT ts,barcode AS shk,NULL AS sn,pc_name,scanner,{printer},"
                    "operator_name AS operator,'rejected' AS state,detail "
                    "FROM dbo.DotmarkRejectedScans WHERE batch_id=?", batch_id,
                )
                columns = [col[0] for col in cursor.description]
                scans.extend(dict(zip(columns, row)) for row in rows)
            return sorted(scans, key=lambda row: row["ts"], reverse=True)
        finally:
            conn.close()

    def supplier_code_history(self, code):
        from hashlib import sha256

        digest = sha256(code.encode("utf-8")).digest()
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if self._stock_select(cursor) is None:
                return []
            first = cursor.execute(
                "SELECT b.imported_at,b.title,b.source_name,b.point,c.printed_at "
                "FROM dbo.DotmarkImportCodes c JOIN dbo.DotmarkImportBatches b ON b.id=c.batch_id WHERE c.digest=?",
                digest,
            ).fetchone()
            if first is None:
                return []
            result = [dict(ts=first.imported_at,event="received",point=first.point,
                           detail=f"{first.title} · {first.source_name}")]
            has_allocations = cursor.execute(
                "SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')"
            ).fetchone()[0]
            if has_allocations:
                lengths = cursor.execute(
                    "SELECT COL_LENGTH('dbo.DotmarkCodeAllocations','allocated_at'), "
                    "COL_LENGTH('dbo.DotmarkCodeAllocations','pc_name'), "
                    "COL_LENGTH('dbo.DotmarkCodeAllocations','point_id')"
                ).fetchone()
                projection = ", ".join(
                    name if length else f"NULL AS {name}"
                    for name, length in zip(("allocated_at", "pc_name", "point_id"), lengths)
                )
                allocated = cursor.execute(
                    f"SELECT node_id,{projection} FROM dbo.DotmarkCodeAllocations WHERE digest=?", digest
                ).fetchone()
                if allocated:
                    result.append(dict(event="allocated", ts=allocated.allocated_at, point=allocated.point_id,
                                       pc_name=allocated.pc_name or allocated.node_id))
            if cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U')").fetchone()[0]:
                has_point = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkCodeHistory','point')").fetchone()[0]
                point = "point" if has_point else "NULL AS point"
                rows = cursor.execute(
                    f"SELECT ts,event,{point},pc_name,scanner,printer,operator_name AS operator,detail,is_copy "
                    "FROM dbo.DotmarkCodeHistory WHERE digest=? ORDER BY seq",digest,
                )
                columns = [col[0] for col in cursor.description]
                result.extend(dict(zip(columns,row)) for row in rows)
            if first.printed_at and not any(row["event"] in ("printed","confirmed") and not row.get("is_copy") for row in result):
                result.append(dict(ts=first.printed_at, event="legacy", detail="Печать зарегистрирована"))
            return result
        finally:
            conn.close()

    def build_import_sql(
        self,
        mapping: Dict[str, str],
        table: str,
        limit: int = 50000,
        where_clause: str = ""
    ) -> Tuple[str, List[str]]:
        """
        Генерация безопасного SELECT-запроса для выгрузки кодов ДМ и связанных ШК с MS SQL Server.
        """
        quoted_table = quote_identifier(table or mapping.get("table") or mapping.get("source_table") or "dbo.ChestnyZnakCodes")
        code_col = quote_identifier(mapping.get("code_col") or "mark_code")
        gtin_col = quote_identifier(mapping["gtin_col"]) if mapping.get("gtin_col") else "NULL"
        sn_col = quote_identifier(mapping["sn_col"]) if mapping.get("sn_col") else "NULL"
        order_col = quote_identifier(mapping["order_col"]) if mapping.get("order_col") else "NULL"

        where_part = ""
        if where_clause and where_clause.strip():
            clean_where = where_clause.strip()
            if not clean_where.lower().startswith("where"):
                clean_where = f"WHERE {clean_where}"
            where_part = f" {clean_where}"

        if not 1 <= int(limit) <= 1000000:
            raise ValueError("Укажите лимит от 1 до 1 000 000 строк.")
        sql = (
            f"SELECT TOP {int(limit)} "
            f"{code_col} AS code, {gtin_col} AS gtin, {sn_col} AS sn, {order_col} AS order_id "
            f"FROM {quoted_table}{where_part}"
        )
        return sql, ["code", "gtin", "sn", "order_id"]

    def build_status_update_sql(self, mapping: Dict[str, str], table: str) -> str:
        quoted_table = quote_identifier(table or mapping.get("table") or mapping.get("target_table") or "dbo.ChestnyZnakCodes")
        code_col = quote_identifier(mapping.get("code_col") or "mark_code")

        set_clauses = []
        if mapping.get("is_printed_col"):
            set_clauses.append(f"{quote_identifier(mapping['is_printed_col'])} = ?")
        if mapping.get("printed_at_col"):
            printed_at = quote_identifier(mapping["printed_at_col"])
            set_clauses.append(f"{printed_at} = COALESCE({printed_at}, ?)")
        if mapping.get("status_col"):
            set_clauses.append(f"{quote_identifier(mapping['status_col'])} = ?")

        if not set_clauses:
            raise ValueError("Не указаны поля для обновления статуса в сопоставлении")

        set_str = ", ".join(set_clauses)
        return f"UPDATE {quoted_table} SET {set_str} WHERE {code_col} = ?"

    def build_event_insert_sql(self, mapping: Dict[str, str], table: str) -> Tuple[str, List[str]]:
        quoted_table = quote_identifier(table or "dbo.MarkingEvents")
        cols = []
        placeholders = []
        field_keys = []

        for key, target_col in mapping.items():
            if target_col and key not in ("event_id_check", "table", "target_table", "source_table"):
                cols.append(quote_identifier(target_col))
                placeholders.append("?")
                field_keys.append(key)

        if not cols or len(cols)>1024:
            raise ValueError("Задайте от 1 до 1024 столбцов таблицы событий.")
        cols_str = ", ".join(cols)
        placeholders_str = ", ".join(placeholders)
        sql = f"INSERT INTO {quoted_table} ({cols_str}) VALUES ({placeholders_str})"
        return sql, field_keys

    def import_codes_from_sql(
        self,
        mapping: Dict[str, str],
        table: str,
        limit: int = 50000,
        where_clause: str = ""
    ) -> List[Dict[str, Any]]:
        """
        Вытягивает коды ДМ и привязанные к ним ШК из MS SQL Server.
        Автоматически разбирает GTIN (14 цифр) и серийный номер (SN) из строки DataMatrix,
        если в колонке gtin передан 13-значный EAN-13 штрихкод товара (ШК).
        """
        sql, _ = self.build_import_sql(mapping, table, limit, where_clause)
        with closing(self.connect()) as conn:
            rows=conn.cursor().execute(sql).fetchall()

        records: List[Dict[str, Any]] = []
        for row in rows:
            code_dm = str(row[0]).strip() if row[0] is not None else ""
            if not code_dm:
                continue
            raw_gtin_or_shk = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
            raw_sn = str(row[2]).strip() if len(row) > 2 and row[2] is not None else ""
            raw_order = str(row[3]).strip() if len(row) > 3 and row[3] is not None else ""

            dm_gtin = ""
            dm_sn = ""
            m_dm = re.match(r"^(?:01|\(01\))(\d{14})(?:21|\(21\))([^\x1d\(\r\n]{1,24})", code_dm.lstrip("\x1d"))
            if m_dm:
                dm_gtin = m_dm.group(1)
                dm_sn = m_dm.group(2).strip()

            final_gtin = dm_gtin or (
                raw_gtin_or_shk.zfill(14)
                if raw_gtin_or_shk.isdigit() and len(raw_gtin_or_shk) == 13
                else raw_gtin_or_shk
            )
            final_shk = raw_gtin_or_shk or (
                final_gtin[1:] if len(final_gtin) == 14 and final_gtin.startswith("0") else final_gtin
            )
            final_sn = raw_sn or dm_sn or "—"

            records.append({
                "code": code_dm,
                "gtin": final_gtin,
                "shk": final_shk,
                "sn": final_sn,
                "order_id": raw_order or f"Партия_ШК_{final_shk}",
            })

        logger.info("Успешно получено %d кодов (ШК + ДМ) из MS SQL Server", len(records))
        return records

    def export_code_statuses(
        self,
        mapping: Dict[str, str],
        table: str,
        codes_data: List[Dict[str, Any]]
    ) -> Dict[str, int]:
        """Идемпотентная выгрузка статусов напечатанных марок обратно в MS SQL Server."""
        if not codes_data:
            return {"updated": 0, "not_found": 0}

        sql = self.build_status_update_sql(mapping, table)
        conn = self.connect()
        try:
            cursor = conn.cursor()

            updated_count = 0
            not_found_count = 0
            for item in codes_data:
                params = []
                if mapping.get("is_printed_col"):
                    is_pr = item.get("is_printed", True)
                    if item.get("printed") == 0:
                        is_pr = False
                    params.append(1 if is_pr else 0)
                if mapping.get("printed_at_col"):
                    params.append(item.get("printed_at"))
                if mapping.get("status_col"):
                    params.append(item.get("status", "printed"))

                params.append(item.get("code"))
                if self._updated_rows(cursor,sql,*params) > 0:
                    updated_count += 1
                else:
                    not_found_count += 1

            conn.commit()

            logger.info("Выгрузка статусов кодов в MS SQL: обновлено %d, не найдено %d", updated_count, not_found_count)
            return {"updated": updated_count, "not_found": not_found_count}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def export_marking_events(
        self,
        mapping: Dict[str, str],
        table: str,
        events_data: List[Dict[str, Any]]
    ) -> Dict[str, int]:
        """Выгрузка событий сканирования и печати в журнал событий MS SQL Server (INSERT в таблицу событий)."""
        if not events_data:
            return {"inserted": 0}

        table_name = table or mapping.get("table") or mapping.get("target_table") or "dbo.MarkingEvents"
        sql, field_keys = self.build_event_insert_sql(mapping, table_name)
        conn = self.connect()
        try:
            cursor = conn.cursor()

            inserted_count = 0
            for ev in events_data:
                # Do not invent timestamps or OK status when the original event omits a field.
                cursor.execute(sql, [ev.get(key) for key in field_keys])
                inserted_count += 1

            conn.commit()

            logger.info("Выгрузка событий в MS SQL: успешно добавлено %d записей", inserted_count)
            return {"inserted": inserted_count}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def export_structure_template(filepath: str):
        template = {
            "version": "1.1",
            "description": "Шаблон сопоставления структуры таблиц MS SQL Server для Dotmark (ШК + ДМ)",
            "import_codes_mapping": {
                "source_table": "dbo.ChestnyZnakCodes",
                "code_col": "mark_code",
                "gtin_col": "gtin",
                "sn_col": "serial_number",
                "order_col": "order_id",
            },
            "code_status_mapping": {
                "target_table": "dbo.ChestnyZnakCodes",
                "code_col": "mark_code",
                "is_printed_col": "is_printed",
                "printed_at_col": "printed_at",
                "status_col": "status_code",
            },
            "events_export_mapping": {
                "target_table": "dbo.MarkingEvents",
                "event_id": "event_id",
                "scanned_at": "scanned_at",
                "operator_name": "operator_name",
                "station_id": "station_id",
                "barcode": "barcode",
                "status": "status",
            },
        }
        with open(filepath, "w", encoding="utf-8") as f:
            json.dump(template, f, ensure_ascii=False, indent=2)

    @staticmethod
    def load_structure_template(filepath: str) -> Dict[str, Any]:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)

    @staticmethod
    def _encrypt_password(plain_password: str) -> str:
        if not plain_password:
            return ""
        if platform.system() == "Windows":
            try:
                import win32crypt
                import base64
                enc = win32crypt.CryptProtectData(plain_password.encode("utf-8"), None, None, None, None, 0)
                return "dpapi:" + base64.b64encode(enc).decode("ascii")
            except Exception as e:
                raise RuntimeError("Windows не защитила пароль SQL Server. Пароль не сохранён.") from e
        raise RuntimeError("Защита пароля SQL Server доступна только через DPAPI Windows.")

    @staticmethod
    def _decrypt_password(enc_password: str) -> str:
        if not enc_password:
            return ""
        if enc_password.startswith("dpapi:") and platform.system() == "Windows":
            try:
                import win32crypt
                import base64
                raw = base64.b64decode(enc_password[6:])
                _, decrypted = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
                return decrypted.decode("utf-8")
            except Exception as e:
                logger.error("Ошибка расшифровки пароля DPAPI: %s", e)
                return ""
        return enc_password

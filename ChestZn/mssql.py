from datetime import datetime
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
        if not IDENTIFIER_REGEX.match(clean_part):
            raise ValueError(f"Недопустимые символы в имени идентификатора: {part}")
        quoted_parts.append(f"[{clean_part}]")

    return ".".join(quoted_parts)


def _config_file_path() -> Path:
    base = Path(os.environ.get("APPDATA", Path.home())) / "ChestZn"
    base.mkdir(parents=True, exist_ok=True)
    return base / "mssql_config.json"


def load_mssql_config(store: Any = None) -> Dict[str, Any]:
    """Загружает конфигурацию MS SQL Server из Store (settings['mssql_config']) или файла mssql_config.json."""
    if store is not None:
        try:
            if hasattr(store, "get_mssql_config"):
                cfg = store.get_mssql_config()
                if isinstance(cfg, dict) and cfg:
                    return cfg
            if hasattr(store, "get_setting"):
                raw = store.get_setting("mssql_config")
                if raw:
                    cfg = json.loads(raw) if isinstance(raw, str) else raw
                    if isinstance(cfg, dict) and cfg:
                        return cfg
        except Exception as e:
            logger.debug("Ошибка чтения mssql_config из Store: %s", e)

    p = _config_file_path()
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data["mock_mode"] = False
                if str(data.get("server") or "").strip().upper() in ("MOCK", "DEMO"):
                    data["server"] = ""
                return data
        except Exception as e:
            logger.debug("Ошибка чтения %s: %s", p, e)

    return {
        "mock_mode": False,
        "driver": "ODBC Driver 17 for SQL Server",
        "server": "",
        "database": "ChestnyZnakDB",
        "auth_type": "windows",
        "user": "sa",
        "password_encrypted": "",
        "encryption": "no",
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
    """Сохраняет конфигурацию MS SQL Server и в таблицу settings (SQLite), и в mssql_config.json."""
    if not isinstance(cfg, dict):
        return
    raw_json = json.dumps(cfg, ensure_ascii=False, indent=2)

    if store is not None:
        try:
            if hasattr(store, "save_mssql_config"):
                store.save_mssql_config(cfg)
            if hasattr(store, "set_setting"):
                store.set_setting("mssql_config", raw_json)
        except Exception as e:
            logger.debug("Ошибка сохранения mssql_config в Store: %s", e)

    try:
        _config_file_path().write_text(raw_json, encoding="utf-8")
    except Exception as e:
        logger.debug("Ошибка сохранения mssql_config.json: %s", e)


class MockCursor:
    """
    Виртуальный курсор для домашней проверки и автономного тестирования без живого сервера MS SQL.
    Возвращает реалистичные партии товаров с привязанными парами «ШК (EAN-13) <-> ДМ (GS1 DataMatrix)».
    """
    def __init__(self, parent_conn):
        self.conn = parent_conn
        self.description = []
        self._data = []
        self.rowcount = 0

    def execute(self, sql: str, params: Optional[List[Any]] = None):
        sql_lower = sql.strip().lower()
        params = params or []

        if "information_schema.tables" in sql_lower or "sys.tables" in sql_lower:
            self.description = [("table_schema", str), ("table_name", str)]
            self._data = [
                ("dbo", "ChestnyZnakCodes"),
                ("dbo", "MarkingEvents"),
                ("dbo", "ProductionOrders"),
            ]
            self.rowcount = len(self._data)

        elif "information_schema.columns" in sql_lower or "sys.columns" in sql_lower:
            self.description = [("column_name", str), ("data_type", str)]
            if any("markingevents" in str(p).lower() for p in params) or "markingevents" in sql_lower:
                self._data = [
                    ("event_id", "varchar"),
                    ("scanned_at", "datetime"),
                    ("operator_name", "nvarchar"),
                    ("station_id", "varchar"),
                    ("barcode", "varchar"),
                    ("status", "varchar"),
                    ("order_id", "varchar"),
                    ("error_details", "nvarchar"),
                ]
            else:
                self._data = [
                    ("id", "int"),
                    ("mark_code", "varchar"),
                    ("gtin", "varchar"),
                    ("shk", "varchar"),
                    ("serial_number", "varchar"),
                    ("order_id", "nvarchar"),
                    ("is_printed", "bit"),
                    ("printed_at", "datetime"),
                    ("status_code", "varchar"),
                ]
            self.rowcount = len(self._data)

        elif sql_lower.startswith("select @@version"):
            self.description = [("version", str)]
            self._data = [("Microsoft SQL Server 2022 (Mock Mode — локальная проверка)",)]
            self.rowcount = 1

        elif sql_lower.startswith("select"):
            self.description = [("code", str), ("gtin", str), ("sn", str), ("order_id", str)]
            rows = []
            # 3 понятные партии товаров с разными ШК (EAN-13) и настоящими GS1 DataMatrix (ДМ)
            batches = [
                ("Заказ_101_Кроссовки_Черные", "4607001234567", "04607001234567", 40),
                ("Заказ_102_Ботинки_Зимние",   "4607009876543", "04607009876543", 35),
                ("Заказ_103_Куртки_Спорт",     "4607112233445", "04607112233445", 25),
            ]
            for batch_title, shk_ean13, cz_gtin14, cnt in batches:
                for i in range(1, cnt + 1):
                    sn_str = f"SN{cz_gtin14[-4:]}{str(i).zfill(5)}"
                    dm_str = (
                        f"01{cz_gtin14}21{sn_str}"
                        f"\x1d91EE06\x1d92dGVzdGNyeXB0b3RhaWx2ZXJ5bG9uZ3N0cmluZ_{i:03d}=="
                    )
                    # В колонке gtin возвращаем 13-значный ШК товара, чтобы проверить связывание ШК -> ДМ
                    rows.append((dm_str, shk_ean13, sn_str, batch_title))
            self._data = rows
            self.rowcount = len(self._data)

        elif sql_lower.startswith("insert") or sql_lower.startswith("update"):
            self.rowcount = 1
            self._data = []
        else:
            self.description = [("status", str)]
            self._data = [("OK",)]
            self.rowcount = 1

        return self

    def fetchall(self):
        return list(self._data)

    def fetchone(self):
        return self._data[0] if self._data else None

    def close(self):
        pass


class MockMSSQLConnection:
    """Виртуальное подключение к MS SQL Server для Mock Mode."""
    def __init__(self):
        self.autocommit = True

    def cursor(self):
        return MockCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class MSSQLManager:
    """
    Основной сервис взаимодействия с Microsoft SQL Server.
    """

    DEFAULT_DRIVERS = [
        "ODBC Driver 17 for SQL Server",
        "ODBC Driver 18 for SQL Server",
        "SQL Server",
    ]

    def __init__(self, config_dict: Optional[Dict[str, Any]] = None):
        self.config = config_dict or load_mssql_config()
        self._conn = None

    @classmethod
    def get_available_drivers(cls) -> List[str]:
        if not PYODBC_AVAILABLE:
            return ["ODBC Driver 17 for SQL Server (Эмуляция — pyodbc не установлен)"]
        try:
            drivers = [d for d in pyodbc.drivers() if "SQL Server" in d]
            return drivers or cls.DEFAULT_DRIVERS
        except Exception as e:
            logger.error("Ошибка получения списка драйверов: %s", e)
            return cls.DEFAULT_DRIVERS

    def build_connection_string(self) -> str:
        driver = self.config.get("driver") or "ODBC Driver 17 for SQL Server"
        if "(" in driver:
            driver = driver.split("(")[0].strip()
        server = self.config.get("server", "").strip()
        database = self.config.get("database", "").strip()
        auth_type = self.config.get("auth_type", "windows")
        encryption_mode = self.config.get("encryption", "no")

        parts = [
            f"DRIVER={{{driver}}}",
            f"SERVER={server}",
            f"DATABASE={database}",
        ]

        if auth_type == "windows":
            parts.append("Trusted_Connection=yes")
        else:
            user = self.config.get("user", "")
            password = self._decrypt_password(self.config.get("password_encrypted", ""))
            parts.append(f"UID={user}")
            parts.append(f"PWD={password}")

        if encryption_mode == "no":
            parts.append("Encrypt=no")
            parts.append("TrustServerCertificate=yes")
        elif encryption_mode == "optional":
            parts.append("Encrypt=yes")
            parts.append("TrustServerCertificate=yes")
        elif encryption_mode == "strict":
            parts.append("Encrypt=yes")
            parts.append("TrustServerCertificate=no")

        return ";".join(parts)

    def is_mock_mode(self) -> bool:
        return False

    def connect(self):
        if self.is_mock_mode():
            logger.info("Подключение к SQL Server в режиме Эмуляции (Mock Mode)")
            self._conn = MockMSSQLConnection()
            return self._conn

        server_val = str(self.config.get("server") or "").strip()
        if not server_val or server_val.upper() in ("MOCK", "DEMO"):
            raise RuntimeError(
                "Не указан адрес MS SQL Server. Откройте «Админ → SQL Server → Параметры подключения» и укажите сервер."
            )

        if not PYODBC_AVAILABLE:
            raise RuntimeError(
                "Модуль pyodbc не установлен в текущем окружении Python! "
                "Установите его командой: pip install pyodbc"
            )

        conn_str = self.build_connection_string()
        timeout = int(self.config.get("timeout", 10))
        logger.info("Подключение к SQL Server: %s / %s", self.config.get("server"), self.config.get("database"))
        self._conn = pyodbc.connect(conn_str, timeout=timeout)
        return self._conn

    def test_connection(self) -> Tuple[bool, str]:
        try:
            conn = self.connect()
            cursor = conn.cursor()
            cursor.execute("SELECT @@VERSION")
            row = cursor.fetchone()
            version_str = str(row[0]) if row else "OK"
            return True, f"Успешное подключение! Сервер: {version_str[:90]}"
        except Exception as e:
            logger.exception("Сбой проверки подключения к SQL Server")
            return False, f"Ошибка подключения: {str(e)}"

    def get_tables(self) -> List[Tuple[str, str]]:
        conn = self.connect()
        cursor = conn.cursor()
        query = """
            SELECT TABLE_SCHEMA, TABLE_NAME 
            FROM INFORMATION_SCHEMA.TABLES 
            WHERE TABLE_TYPE = 'BASE TABLE'
            ORDER BY TABLE_SCHEMA, TABLE_NAME
        """
        cursor.execute(query)
        return cursor.fetchall()

    def get_columns(self, schema_name: str, table_name: str) -> List[Tuple[str, str]]:
        conn = self.connect()
        cursor = conn.cursor()
        query = """
            SELECT COLUMN_NAME, DATA_TYPE 
            FROM INFORMATION_SCHEMA.COLUMNS 
            WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
            ORDER BY ORDINAL_POSITION
        """
        cursor.execute(query, [schema_name, table_name])
        return cursor.fetchall()


    def import_supplier_batch(self, rows, *, title, source_name, point, rejected=0):
        """Сохраняет одну загрузку поставщика и её коды в одной транзакции."""
        from hashlib import sha256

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
            cursor.execute("""
                SET NOCOUNT ON;
                IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @result int;
                EXEC @result = sys.sp_getapplock
                    @Resource=N'Dotmark.SupplierImport', @LockMode='Exclusive',
                    @LockOwner='Transaction', @LockTimeout=10000;
                IF @result < 0 THROW 50001, N'Не удалось получить блокировку импорта Dotmark.', 1;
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
                return {"batch_id": int(existing[0]), "added": 0, "skipped": len(rows)}

            batch_id = cursor.execute(
                "INSERT dbo.DotmarkImportBatches (fingerprint,title,source_name,point,rejected) "
                "OUTPUT INSERTED.id VALUES (?,?,?,?,?)", fingerprint, title, source_name, point, rejected,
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
            cursor.execute("""
                IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @result int;
                EXEC @result = sys.sp_getapplock
                    @Resource=N'Dotmark.SupplierCatalog', @LockMode='Exclusive',
                    @LockOwner='Transaction', @LockTimeout=10000;
                IF @result < 0 THROW 50001, N'Не удалось получить блокировку каталога Dotmark.', 1;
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

    def bind_supplier_template(self, batch_id, template_code):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT COL_LENGTH('dbo.DotmarkImportBatches','template_code')").fetchone()[0]:
                cursor.execute("ALTER TABLE dbo.DotmarkImportBatches ADD template_code nvarchar(128) NULL")
            cursor.execute("UPDATE dbo.DotmarkImportBatches SET template_code=? WHERE id=?", template_code, batch_id)
            if cursor.rowcount == 0:
                raise ValueError("Партия не найдена.")
            conn.commit()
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
            sql = (
                f"SELECT b.id,b.title,b.point,b.imported_at,c.code,c.gtin,c.sn,c.shk,c.label_fields,{field} AS catalog_fields "
                "FROM dbo.DotmarkImportBatches b LEFT JOIN dbo.DotmarkImportCodes c ON c.batch_id=b.id AND c.printed_at IS NULL"
                + join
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

    def export_supplier_statuses(self, records):
        """Обрабатывает отчёты для кодов Dotmark. Возвращает записи внешнего источника."""
        from hashlib import sha256

        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportCodes', N'U')").fetchone()[0]:
                return records, 0
            external = []
            updated = 0
            for item in records:
                code = str(item.get("code") or "")
                digest = sha256(code.encode("utf-8")).digest()
                row = cursor.execute(
                    "SELECT printed_at FROM dbo.DotmarkImportCodes WHERE digest=?", digest
                ).fetchone()
                if row is None:
                    external.append(item)
                elif row[0] is None and item.get("printed", item.get("is_printed", True)):
                    cursor.execute(
                        "UPDATE dbo.DotmarkImportCodes SET printed_at=COALESCE(?,SYSDATETIME()) "
                        "WHERE digest=? AND printed_at IS NULL",
                        item.get("printed_at") or item.get("used_at"), digest,
                    )
                    updated += max(cursor.rowcount, 0)
            conn.commit()
            return external, updated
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
            rows = cursor.execute(
                "SELECT b.id,b.title,SUM(CASE WHEN c.printed_at IS NULL AND c.digest IS NOT NULL "
                "THEN 1 ELSE 0 END) AS free FROM dbo.DotmarkImportBatches b "
                "LEFT JOIN dbo.DotmarkImportCodes c ON c.batch_id=b.id " + (
                    "AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a WHERE a.digest=c.digest) "
                    if has_allocations else ""
                ) + "GROUP BY b.id,b.title ORDER BY b.id DESC"
            )
            return [{"id": int(row.id), "title": row.title, "free": int(row.free)} for row in rows]
        finally:
            conn.close()

    def assign_supplier_batch(self, batch_id, node_id, quantity, pc_name='', *, template=None):
        """Резервирует непересекающуюся часть партии и делает её текущей на ПК."""
        from uuid import uuid4

        if not isinstance(quantity, int) or quantity < 0:
            raise ValueError("Количество должно быть неотрицательным.")
        conn = self.connect()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                SET NOCOUNT ON;
                IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @result int;
                EXEC @result = sys.sp_getapplock
                    @Resource=N'Dotmark.PostOrders', @LockMode='Exclusive',
                    @LockOwner='Transaction', @LockTimeout=10000;
                IF @result < 0 THROW 50001, N'Не удалось получить блокировку назначения партии.', 1;
                IF OBJECT_ID(N'dbo.DotmarkPostOrders', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkPostOrders (
                        node_id char(32) PRIMARY KEY, revision char(32) NOT NULL,
                        batch_id bigint NOT NULL REFERENCES dbo.DotmarkImportBatches(id),
                        template_json nvarchar(max) NULL
                    );
                IF COL_LENGTH('dbo.DotmarkPostOrders','template_json') IS NULL
                    ALTER TABLE dbo.DotmarkPostOrders ADD template_json nvarchar(max) NULL;
                IF OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U') IS NULL
                    CREATE TABLE dbo.DotmarkCodeAllocations (
                        digest binary(32) PRIMARY KEY REFERENCES dbo.DotmarkImportCodes(digest),
                        node_id char(32) NOT NULL
                    );
                IF COL_LENGTH('dbo.DotmarkCodeAllocations','allocated_at') IS NULL
                    ALTER TABLE dbo.DotmarkCodeAllocations ADD allocated_at datetime2(0) NULL, pc_name nvarchar(128) NULL;
            """)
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
                    "INSERT dbo.DotmarkCodeAllocations (digest,node_id,allocated_at,pc_name) VALUES (?,?,SYSDATETIME(),?)",
                    [(row.digest, node_id, pc_name[:128]) for row in candidates],
                )
            revision = uuid4().hex
            template_json = json.dumps(template, ensure_ascii=False) if template else None
            cursor.execute(
                "UPDATE dbo.DotmarkPostOrders SET revision=?,batch_id=?,template_json=? WHERE node_id=?; "
                "IF @@ROWCOUNT=0 INSERT dbo.DotmarkPostOrders(node_id,revision,batch_id,template_json) VALUES (?,?,?,?);",
                revision, batch_id, template_json, node_id, node_id, revision, batch_id, template_json,
            )
            conn.commit()
            return already + quantity
        finally:
            conn.close()

    def supplier_order_for_post(self, node_id, known_revision):
        """Возвращает новую активную партию, с кодами только этого рабочего ПК."""
        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkPostOrders', N'U')").fetchone()[0]:
                return None
            has_template = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkPostOrders','template_json')").fetchone()[0]
            template_column = "o.template_json" if has_template else "NULL"
            field, join = self._supplier_catalog_join(cursor)
            # Выбор назначения и набора кодов идёт в одном SQL-операторе.
            rows = cursor.execute(
                f"SELECT o.revision,b.id,b.title,c.code,c.gtin,c.sn,c.shk,c.label_fields,{template_column} AS template_json,{field} AS catalog_fields "
                "FROM dbo.DotmarkPostOrders o JOIN dbo.DotmarkImportBatches b ON b.id=o.batch_id "
                "LEFT JOIN (dbo.DotmarkImportCodes c JOIN dbo.DotmarkCodeAllocations a ON a.digest=c.digest) "
                "ON c.batch_id=b.id AND a.node_id=o.node_id AND c.printed_at IS NULL "
                + join + "WHERE o.node_id=? AND o.revision<>? ORDER BY c.digest", node_id, known_revision,
            ).fetchall()
            if not rows:
                return None
            first = rows[0]
            return {
                "revision": first.revision, "batch_id": int(first.id),
                "template": json.loads(first.template_json) if first.template_json else None,
                "package_title": f"{first.title} · №{first.id}",
                "codes": [{"code": row.code,"gtin": row.gtin,"sn": row.sn,"shk": row.shk,
                           "label_fields": self._supplier_label_fields(row)} for row in rows if row.code],
            }
        finally:
            conn.close()


    def _ensure_code_history(self, cursor):
        cursor.execute("""
            IF OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U') IS NULL BEGIN
                IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @result int;
                EXEC @result = sys.sp_getapplock
                    @Resource=N'Dotmark.CodeHistory', @LockMode='Exclusive',
                    @LockOwner='Transaction', @LockTimeout=10000;
                IF @result < 0 THROW 50001, N'Не удалось подготовить журнал кодов Dotmark.', 1;
                IF OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U') IS NULL BEGIN
                    CREATE TABLE dbo.DotmarkCodeHistory (
                        node_id char(32) NOT NULL, seq bigint NOT NULL, digest binary(32) NOT NULL,
                        ts datetime2(0) NOT NULL, event varchar(16) NOT NULL, status varchar(16) NOT NULL,
                        point nvarchar(64), pc_name nvarchar(128), scanner nvarchar(256),
                        printer nvarchar(256), operator_name nvarchar(256), detail nvarchar(max),
                        is_copy bit NOT NULL, barcode nvarchar(max) NULL, PRIMARY KEY (node_id,seq)
                    );
                    CREATE INDEX IX_DotmarkCodeHistory_Digest ON dbo.DotmarkCodeHistory(digest,is_copy,seq);
                END;
            END;
        """)
        if not cursor.execute("SELECT COL_LENGTH('dbo.DotmarkCodeHistory','barcode')").fetchone()[0]:
            cursor.execute("""
                IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @result int;
                EXEC @result = sys.sp_getapplock
                    @Resource=N'Dotmark.CodeHistory', @LockMode='Exclusive',
                    @LockOwner='Transaction', @LockTimeout=10000;
                IF @result < 0 THROW 50001, N'Не удалось обновить журнал кодов Dotmark.', 1;
                IF COL_LENGTH('dbo.DotmarkCodeHistory','barcode') IS NULL
                    ALTER TABLE dbo.DotmarkCodeHistory ADD barcode nvarchar(max) NULL;
            """)

    def save_code_history(self, node_id, pc_name, events):
        """Принимает журнал только для кодов, выданных этому посту."""
        from hashlib import sha256

        conn = self.connect()
        try:
            cursor = conn.cursor()
            if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')").fetchone()[0]:
                return
            accepted = [entry for entry in events if entry["event"] != "rejected"]
            rejected = [entry for entry in events if entry["event"] == "rejected"]
            if rejected:
                self._save_rejected_scans(cursor, node_id, pc_name, rejected)
            if not accepted:
                conn.commit()
                return
            self._ensure_code_history(cursor)
            cursor.executemany("""
                INSERT dbo.DotmarkCodeHistory
                    (node_id,seq,digest,ts,event,status,point,pc_name,scanner,printer,operator_name,detail,is_copy,barcode)
                SELECT ?,?,?,?,?,?,?,?,?,?,?,?,?,?
                WHERE EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations WHERE digest=? AND node_id=?)
                  AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkCodeHistory WITH (UPDLOCK,HOLDLOCK)
                                  WHERE node_id=? AND seq=?)
            """, [
                (
                    node_id, event["seq"], digest, event["ts"], event["event"], event["status"],
                    str(event.get("point") or "")[:64], pc_name[:128], str(event.get("scanner") or "")[:256],
                    str(event.get("printer") or "")[:256], str(event.get("operator") or "")[:256],
                    str(event.get("detail") or ""), bool(event["is_copy"]), event.get("barcode"),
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
            conn.commit()
        finally:
            conn.close()

    def _save_rejected_scans(self, cursor, node_id, pc_name, events):
        cursor.execute("""
            IF OBJECT_ID(N'dbo.DotmarkRejectedScans', N'U') IS NULL BEGIN
                IF @@TRANCOUNT = 0 BEGIN TRANSACTION;
                DECLARE @result int;
                EXEC @result = sys.sp_getapplock
                    @Resource=N'Dotmark.RejectedScans', @LockMode='Exclusive',
                    @LockOwner='Transaction', @LockTimeout=10000;
                IF @result < 0 THROW 50001, N'Не удалось подготовить журнал сканов Dotmark.', 1;
                IF OBJECT_ID(N'dbo.DotmarkRejectedScans', N'U') IS NULL BEGIN
                    CREATE TABLE dbo.DotmarkRejectedScans (
                        node_id char(32) NOT NULL, seq bigint NOT NULL,
                        batch_id bigint NOT NULL REFERENCES dbo.DotmarkImportBatches(id),
                        ts datetime2(0) NOT NULL, barcode nvarchar(max), pc_name nvarchar(128),
                        scanner nvarchar(256), operator_name nvarchar(256), detail nvarchar(max),
                        PRIMARY KEY (node_id,seq)
                    );
                    CREATE INDEX IX_DotmarkRejectedScans_Batch ON dbo.DotmarkRejectedScans(batch_id,ts);
                END;
            END
        """)
        cursor.executemany("""
            INSERT dbo.DotmarkRejectedScans (node_id,seq,batch_id,ts,barcode,pc_name,scanner,operator_name,detail)
            SELECT ?,?,?,?,?,?,?,?,?
            WHERE EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a
                          JOIN dbo.DotmarkImportCodes c ON c.digest=a.digest WHERE a.node_id=? AND c.batch_id=?)
              AND NOT EXISTS (SELECT 1 FROM dbo.DotmarkRejectedScans WITH (UPDLOCK,HOLDLOCK)
                              WHERE node_id=? AND seq=?)
        """, [(node_id, entry["seq"], entry["batch_id"], entry["ts"], entry["code"], pc_name[:128],
                str(entry.get("scanner") or "")[:256], str(entry.get("operator") or "")[:256],
                str(entry.get("detail") or ""), node_id, entry["batch_id"], node_id, entry["seq"])
               for entry in events])

    def _stock_select(self, cursor):
        if not cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkImportCodes', N'U')").fetchone()[0]:
            return None
        history = cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U')").fetchone()[0]
        allocations = cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeAllocations', N'U')").fetchone()[0]
        hist_join = ("OUTER APPLY (SELECT TOP (1) status FROM dbo.DotmarkCodeHistory h "
                     "WHERE h.digest=c.digest AND h.is_copy=0 ORDER BY h.seq DESC) last_event " if history else "")
        status = "WHEN last_event.status IS NOT NULL THEN last_event.status " if history else ""
        alloc_expr = ("WHEN EXISTS (SELECT 1 FROM dbo.DotmarkCodeAllocations a WHERE a.digest=c.digest) "
                      "THEN 'reserved' " if allocations else "")
        return ("SELECT c.batch_id,c.digest,c.gtin,c.code,c.sn,b.point,CASE WHEN c.printed_at IS NOT NULL THEN 'printed' "
                + status + alloc_expr + "ELSE 'free' END state FROM dbo.DotmarkImportCodes c "
                "JOIN dbo.DotmarkImportBatches b ON b.id=c.batch_id " + hist_join)

    def supplier_stock(self, *, batch_id=None, point=None, gtin=None, state=None, search=""):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            sql = self._stock_select(cursor)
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
                parts.append("(CHARINDEX(?,sn)>0 OR CHARINDEX(?,code)>0)")
                params.extend((search,search))
            where = " WHERE " + " AND ".join(parts) if parts else ""
            if gtin or batch_id is not None:
                query = "SELECT TOP (501) code,sn,point,state FROM (" + sql + ") stock" + where + " ORDER BY sn"
            else:
                query = ("SELECT gtin,state,COUNT(*) AS total FROM (" + sql + ") stock" + where +
                         " GROUP BY gtin,state ORDER BY gtin")
            rows = cursor.execute(query, *params)
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns,row)) for row in rows]
        finally:
            conn.close()

    def supplier_batch_index(self):
        conn = self.connect()
        try:
            cursor = conn.cursor()
            stock = self._stock_select(cursor)
            if stock is None:
                return []
            has_template = cursor.execute("SELECT COL_LENGTH('dbo.DotmarkImportBatches','template_code')").fetchone()[0]
            template_field = "b.template_code" if has_template else "NULL"
            rows = cursor.execute(
                f"SELECT b.id,b.title,b.source_name,b.point,b.imported_at,{template_field} AS template_code,COUNT(s.digest) AS total,"
                "SUM(CASE WHEN s.state='free' THEN 1 ELSE 0 END) AS free,"
                "SUM(CASE WHEN s.state='printed' THEN 1 ELSE 0 END) AS printed "
                "FROM dbo.DotmarkImportBatches b LEFT JOIN (" + stock + ") s ON s.batch_id=b.id "
                "GROUP BY b.id,b.title,b.source_name,b.point,b.imported_at"
                + (",b.template_code" if has_template else "") + " ORDER BY b.id DESC"
            )
            columns = [col[0] for col in cursor.description]
            return [dict(zip(columns, row)) for row in rows]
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
                rows = cursor.execute(
                    "SELECT ts,barcode AS shk,NULL AS sn,pc_name,scanner,NULL AS printer,"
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
                if cursor.execute(
                    "SELECT COL_LENGTH('dbo.DotmarkCodeAllocations','allocated_at')"
                ).fetchone()[0]:
                    allocated = cursor.execute(
                        "SELECT node_id,allocated_at,pc_name FROM dbo.DotmarkCodeAllocations WHERE digest=?", digest
                    ).fetchone()
                    if allocated:
                        result.append(dict(event="allocated",ts=allocated.allocated_at,
                                           pc_name=allocated.pc_name or allocated.node_id))
                else:
                    allocated = cursor.execute("SELECT node_id FROM dbo.DotmarkCodeAllocations WHERE digest=?",digest).fetchone()
                    if allocated:
                        result.append(dict(event="allocated",pc_name=allocated.node_id))
            if cursor.execute("SELECT OBJECT_ID(N'dbo.DotmarkCodeHistory', N'U')").fetchone()[0]:
                rows = cursor.execute(
                    "SELECT ts,event,point,pc_name,scanner,printer,operator_name AS operator,detail,is_copy "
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
        quoted_table = quote_identifier(table or mapping.get("table") or "dbo.ChestnyZnakCodes")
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

        sql = (
            f"SELECT TOP {int(limit)} "
            f"{code_col} AS code, {gtin_col} AS gtin, {sn_col} AS sn, {order_col} AS order_id "
            f"FROM {quoted_table}{where_part}"
        )
        return sql, ["code", "gtin", "sn", "order_id"]

    def build_status_update_sql(self, mapping: Dict[str, str], table: str) -> str:
        quoted_table = quote_identifier(table or mapping.get("table") or "dbo.ChestnyZnakCodes")
        code_col = quote_identifier(mapping.get("code_col") or "mark_code")

        set_clauses = []
        if mapping.get("is_printed_col"):
            set_clauses.append(f"{quote_identifier(mapping['is_printed_col'])} = ?")
        if mapping.get("printed_at_col"):
            set_clauses.append(f"{quote_identifier(mapping['printed_at_col'])} = ?")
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
            if target_col and key not in ("event_id_check", "table"):
                cols.append(quote_identifier(target_col))
                placeholders.append("?")
                field_keys.append(key)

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
        conn = self.connect()
        cursor = conn.cursor()
        cursor.execute(sql)

        records: List[Dict[str, Any]] = []
        for row in cursor.fetchall():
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
        cursor = conn.cursor()

        updated_count = 0
        not_found_count = 0
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for item in codes_data:
            params = []
            if mapping.get("is_printed_col"):
                is_pr = item.get("is_printed", True)
                if item.get("printed") == 0:
                    is_pr = False
                params.append(1 if is_pr else 0)
            if mapping.get("printed_at_col"):
                dt_val = item.get("printed_at") or item.get("used_at") or now_str
                params.append(dt_val)
            if mapping.get("status_col"):
                params.append(item.get("status", "printed"))

            params.append(item.get("code"))
            cursor.execute(sql, params)
            if cursor.rowcount > 0:
                updated_count += 1
            else:
                not_found_count += 1

        if not self.is_mock_mode():
            conn.commit()

        logger.info("Выгрузка статусов кодов в MS SQL: обновлено %d, не найдено %d", updated_count, not_found_count)
        return {"updated": updated_count, "not_found": not_found_count}

    def export_marking_events(
        self,
        mapping: Dict[str, str],
        table: str,
        events_data: List[Dict[str, Any]]
    ) -> Dict[str, int]:
        """Выгрузка событий сканирования и печати в журнал событий MS SQL Server (INSERT в таблицу событий)."""
        if not events_data:
            return {"inserted": 0}

        table_name = table or mapping.get("table") or "dbo.MarkingEvents"
        sql, field_keys = self.build_event_insert_sql(mapping, table_name)
        conn = self.connect()
        cursor = conn.cursor()

        inserted_count = 0
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        for ev in events_data:
            params = []
            for k in field_keys:
                val = ev.get(k)
                if val is None:
                    if "time" in k or "date" in k or "at" in k:
                        val = now_str
                    elif "status" in k:
                        val = "OK"
                    else:
                        val = ""
                params.append(val)
            try:
                cursor.execute(sql, params)
                inserted_count += 1
            except Exception as e:
                logger.warning("Ошибка вставки события в MS SQL: %s", e)

        if not self.is_mock_mode():
            conn.commit()

        logger.info("Выгрузка событий в MS SQL: успешно добавлено %d записей", inserted_count)
        return {"inserted": inserted_count}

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
                logger.warning("Не удалось зашифровать пароль через DPAPI: %s", e)
        return plain_password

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

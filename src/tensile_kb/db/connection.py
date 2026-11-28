"""SQLite 连接、只读/读写模式隔离、PRAGMA 安全配置与幂等 Schema 初始化."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

from tensile_kb.config import assert_writable_db_path

SCHEMA_VERSION = "0001_initial_core"
_STAGE0_TABLES = frozenset(
    {
        "curve_records",
        "datasets",
        "eval_runs",
        "experiment_records",
        "ingest_batches",
        "kg_assertions",
        "kg_entities",
        "knowledge_sources",
        "retrieval_chunks",
        "scalar_benchmarks",
        "schema_migrations",
        "validity_reviews",
        "visual_samples",
    }
)
_LEADING_SQL_TRIVIA_RE = re.compile(r"^(?:\s|--[^\n]*(?:\n|$)|/\*.*?\*/)+", re.DOTALL)
_FORBIDDEN_MIGRATION_STMT_RE = re.compile(
    r"^(?:BEGIN|COMMIT|END|ROLLBACK|SAVEPOINT|RELEASE|VACUUM)\b",
    re.IGNORECASE,
)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def connect_sqlite(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    """打开 SQLite 连接；只读模式使用 URI mode=ro 零副作用打开，读写模式校验写路径边界并启用外键/WAL."""
    if readonly:
        resolved = db_path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"SQLite 数据库文件不存在: {resolved}")
        # Immutable avoids creating sidecars on a checkpointed WAL database.
        wal = Path(f"{resolved}-wal")
        query = "mode=ro&immutable=1"
        if wal.exists() and wal.stat().st_size:
            if not Path(f"{resolved}-shm").is_file():
                raise RuntimeError("Cannot inspect uncheckpointed WAL without shared memory")
            query = "mode=ro"
        uri = f"{resolved.as_uri()}?{query}"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON;")
        return conn

    safe_target = assert_writable_db_path(db_path)
    safe_target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(safe_target))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def sqlite_session(db_path: Path, *, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    """提供带自动提交/回滚（读写模式）与连接关闭保障的会话上下文."""
    conn = connect_sqlite(db_path, readonly=readonly)
    try:
        yield conn
        if not readonly:
            conn.commit()
    except Exception:
        if not readonly:
            conn.rollback()
        raise
    finally:
        conn.close()


def load_schema_sql() -> str:
    return resources.files("tensile_kb.db.migrations").joinpath(f"{SCHEMA_VERSION}.sql").read_text("utf-8")


def migration_scripts(directory: Path | None = None) -> dict[str, bytes]:
    root = directory or resources.files("tensile_kb.db.migrations")
    scripts = {
        file.name[:-4]: file.read_bytes()
        for file in sorted(root.iterdir(), key=lambda f: f.name)
        if file.is_file() and re.fullmatch(r"[0-9]{4}_.+\.sql", file.name)
    }
    if next(iter(scripts), None) != SCHEMA_VERSION:
        raise RuntimeError("Missing baseline migration")
    return scripts


def verify_history(conn: sqlite3.Connection, scripts: dict[str, bytes]) -> int:
    applied = conn.execute(
        "SELECT version_id, ddl_sha256 FROM schema_migrations ORDER BY version_id"
    ).fetchall()
    if not applied or [row[0] for row in applied] != list(scripts)[: len(applied)]:
        raise RuntimeError("Missing baseline or inconsistent migration sequence")
    for version, checksum in applied:
        if hashlib.sha256(scripts[version]).hexdigest() != checksum:
            raise RuntimeError(f"Migration checksum mismatch: {version}")
    return len(applied)


def _execute_migration_statement(conn: sqlite3.Connection, version: str, stmt: str) -> None:
    stripped = _LEADING_SQL_TRIVIA_RE.sub("", stmt).strip()
    if not stripped:
        return
    if _FORBIDDEN_MIGRATION_STMT_RE.match(stripped):
        raise RuntimeError(f"Migration {version} cannot contain transaction control statements")
    if not conn.in_transaction:
        raise RuntimeError(f"Migration {version} lost active transaction before statement")
    conn.execute(stmt)
    if not conn.in_transaction:
        raise RuntimeError(f"Migration {version} terminated outer transaction")


def _apply(conn: sqlite3.Connection, version: str, script: bytes) -> None:
    # executescript would implicitly commit our transaction. Use SQLite's
    # statement parser so trigger bodies and quoted semicolons remain intact.
    pending = ""
    for part in re.findall(r"[^;]*;|[^;]+$", script.decode("utf-8")):
        pending += part
        if sqlite3.complete_statement(pending):
            _execute_migration_statement(conn, version, pending)
            pending = ""
    if pending.strip():
        _execute_migration_statement(conn, version, pending)
    if not conn.in_transaction:
        raise RuntimeError(f"Migration {version} terminated outer transaction")
    conn.execute(
        "INSERT INTO schema_migrations(version_id, ddl_sha256) VALUES (?, ?)",
        (version, hashlib.sha256(script).hexdigest()),
    )


def init_database(db_path: Path, *, migrations_dir: Path | None = None) -> list[str]:
    scripts = migration_scripts(migrations_dir)
    db_path = assert_writable_db_path(db_path)
    tables_query = "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT GLOB 'sqlite_*' ORDER BY name"
    with sqlite_session(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        tables = [r[0] for r in conn.execute(tables_query)]
        columns = {r[1] for r in conn.execute("PRAGMA table_info(schema_migrations)")}

        def has_data():
            return any(
                conn.execute(f"SELECT 1 FROM {_quote_identifier(t)} LIMIT 1").fetchone()
                for t in tables
                if t != "schema_migrations"
            )

        start = 0
        legacy = bool(columns) and "ddl_sha256" not in columns
        if legacy:
            legacy_versions = {
                row[0] for row in conn.execute("SELECT version_id FROM schema_migrations")
            }
            has_extra_objects = (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE type IN ('view', 'trigger') LIMIT 1"
                ).fetchone()
                is not None
            )
            is_known_stage0 = (
                columns == {"version_id", "applied_at"}
                and legacy_versions <= {SCHEMA_VERSION}
                and set(tables) <= _STAGE0_TABLES
                and not has_extra_objects
            )
            if not is_known_stage0 or has_data():
                raise RuntimeError(
                    "Unrecognized or non-empty legacy database: manual backup/migration required"
                )
            # Rebuild under the write lock. SQLite checkpoints and removes
            # its own WAL/SHM on close; never unlink sidecars of a live DB.
            for table in reversed(tables):
                conn.execute(f"DROP TABLE {_quote_identifier(table)}")
        elif columns:
            start = verify_history(conn, scripts)
        elif tables:
            raise RuntimeError("Missing baseline: manual migration required")

        if 0 < start < len(scripts) and has_data():
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            backup = assert_writable_db_path(Path(f"{db_path}.bak.{stamp}"))
            backup.touch(exist_ok=False)
            with (
                closing(sqlite3.connect(backup)) as dest,
                sqlite_session(db_path, readonly=True) as src,
            ):
                src.backup(dest)

        for index, (version, script) in enumerate(list(scripts.items())[start:], start):
            if index != start:
                conn.execute("BEGIN IMMEDIATE")
                # Another initializer may have advanced the ledger between commits.
                if verify_history(conn, scripts) > index:
                    conn.commit()
                    continue
            _apply(conn, version, script)
            conn.commit()
            if legacy and index == 0:
                conn.execute("VACUUM")  # rebuild the file without unlinking a live database
        return [r[0] for r in conn.execute(tables_query)]


def list_table_counts(db_path: Path) -> dict[str, int]:
    """以零副作用只读模式统计已存在 SQLite 数据库中各表的行数."""
    resolved = db_path.expanduser().resolve()
    if not resolved.is_file():
        return {}
    with sqlite_session(resolved, readonly=True) as conn:
        tables = [
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name;"
            ).fetchall()
        ]
        counts: dict[str, int] = {}
        for tbl in tables:
            quoted = _quote_identifier(tbl)
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {quoted};").fetchone()
            counts[tbl] = int(row["cnt"]) if row else 0
        return counts

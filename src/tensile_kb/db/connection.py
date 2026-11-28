"""SQLite 连接、只读/读写模式隔离、PRAGMA 安全配置与幂等 Schema 初始化."""

from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from pathlib import Path

from tensile_kb.config import assert_writable_db_path

SCHEMA_VERSION = "0001_initial_core"
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _quote_identifier(name: str) -> str:
    if not _SAFE_IDENT_RE.match(name):
        raise ValueError(f"非法的 SQLite 表标识符: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def connect_sqlite(db_path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    """打开 SQLite 连接；只读模式使用 URI mode=ro 零副作用打开，读写模式校验写路径边界并启用外键/WAL."""
    if readonly:
        resolved = db_path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"SQLite 数据库文件不存在: {resolved}")
        query = "mode=ro" if os.access(resolved.parent, os.W_OK) else "mode=ro&immutable=1"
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
    """读取包内 schema.sql 文本."""
    return resources.files("tensile_kb.db").joinpath("schema.sql").read_text(encoding="utf-8")


def init_database(db_path: Path) -> list[str]:
    """幂等执行 SQLite 主库建表并记录迁移版本，返回全部已建表名（12 张业务表 + schema_migrations）."""
    ddl = load_schema_sql()
    with sqlite_session(db_path, readonly=False) as conn:
        conn.executescript(ddl)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version_id) VALUES (?);",
            (SCHEMA_VERSION,),
        )
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name;"
        ).fetchall()
    return [str(r["name"]) for r in rows]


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

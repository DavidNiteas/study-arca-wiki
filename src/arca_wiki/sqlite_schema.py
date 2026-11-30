"""SQLite 物理映射的共享内核：DDL、连接与字节上限（P1.9）。

为什么单独放顶层模块：`adapters` 与 `store` 互不 import 是架构铁律
（`tests/test_adapter_architecture.py` / `tests/test_store_architecture.py`）。
SQLite 的「表形状」既有适配器侧（pages/files/relations/aliases）也有 store 侧
（cas_blobs/snapshots/pins），两边必须看到**同一份 DDL**，否则同库两套表结构。
这与 P1.4 把路径防护提升为 `arca_wiki/fsops.py` 是同一种做法：物理层的共享内核
放在包根，任何一侧都不需要反向依赖对方。

映射权威：`_dev/archive/wiki-foundation/source/_dev/wiki-foundation/物理映射-数据库.md`
§1 表。逐条回填（见 `docs/sqlite-backend.md`）：

| 表 | 权威事实 | PK |
|---|---|---|
| `spaces` | 空间与修订 | `space_id` |
| `pages` | Page 身份/父/序/标题/Profile/正文权威 | `(space_id, page_id)` |
| `files` | 文件身份/所属页/排列/MIME/字节摘要 | `(space_id, file_id)` |
| `file_blobs` | 文件原始字节（BLOB，保「单文件可移植性」王牌） | `(space_id, file_id)` |
| `relations` | 独立类型化关系 | `(space_id, relation_id)` |
| `aliases` | 独立别名（scope 含 space_id） | `(space_id, scope, alias)` |
| `snapshots` | 追加式快照账本（三种 kind 共用一张表） | `seq` |
| `pins` | pin 主表 | `(space_id, target_kind, target_id)` |
| `cas_blobs` | store 的 CAS 对象池（内容寻址） | `sha256` |

三条连接纪律：

1. **每连接 `PRAGMA foreign_keys=ON`**：父引用用复合键，跨 Space 的父子/归属一律
   由 SQLite 拒绝（core 不变量仍先判一次，数据库是第二道闸）。
2. **显式写事务**：`BEGIN IMMEDIATE`（写锁先拿），事务内 `PRAGMA defer_foreign_keys=ON`
   让「先整体删、再整体插」的落位顺序不受自引用外键阻碍；插入仍按**父先序**，
   让可提前暴露的错误尽早暴露（见 `adapters/sqlite/backend.py::_parent_first`）。
3. **`journal_mode=DELETE`（回滚日志，默认）**：不落 `-wal`/`-shm` 旁文件，
   复制 `.db` 一个文件即复制整个 Space（P1.9 的可移植性判据）。

字节上限：`MAX_BLOB_BYTES = 100 MiB`。契约《物理映射-数据库》§1 要求「BLOB 超过
后端大小上限时拒绝」——超限输入按 `object_write_failed` / `invalid_tree` 拒绝，
**不写半份**（不允许「成功但少数据」）。
"""

from __future__ import annotations

import os
import sqlite3
from typing import Iterable

#: DDL 版本（写入 `PRAGMA user_version`；改形状必须 +1 并登记迁移）
#: v2（P1.10 R3）：`pages` 增 `generated` 列（生成视图标记；老库按默认 0 自动迁移）
SCHEMA_VERSION = 2

#: 单个 BLOB 的字节上限（CAS 对象与文件字节共用；超限拒绝，不截断）
MAX_BLOB_BYTES = 100 * 1024 * 1024

#: `pages.profile` 的取值域（与 core 的 PROFILE_* 同字面量；这里不 import core，
#: 避免共享内核向上依赖语义层——适配器/store 各自 import core 就够了）
PROFILE_PLAIN = "plain-markdown/v1"
PROFILE_RICH = "rich-block/v1"

DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS spaces (
        space_id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL,
        revision TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pages (
        space_id TEXT NOT NULL,
        page_id TEXT NOT NULL,
        parent_id TEXT,
        order_key TEXT NOT NULL,
        title TEXT NOT NULL,
        profile TEXT NOT NULL CHECK (profile IN ('plain-markdown/v1', 'rich-block/v1')),
        body TEXT NOT NULL,
        revision TEXT NOT NULL,
        generated INTEGER NOT NULL DEFAULT 0 CHECK (generated IN (0, 1)),
        PRIMARY KEY (space_id, page_id),
        FOREIGN KEY (space_id, parent_id) REFERENCES pages (space_id, page_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS files (
        space_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        owner_page_id TEXT NOT NULL,
        file_order INTEGER NOT NULL CHECK (file_order >= 0),
        filename TEXT NOT NULL,
        mime TEXT NOT NULL,
        size INTEGER NOT NULL CHECK (size >= 0),
        sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
        projected INTEGER NOT NULL DEFAULT 0 CHECK (projected IN (0, 1)),
        locations_note TEXT,
        source_page_id TEXT,
        source_revision TEXT,
        revision TEXT NOT NULL,
        PRIMARY KEY (space_id, file_id),
        FOREIGN KEY (space_id, owner_page_id) REFERENCES pages (space_id, page_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS file_blobs (
        space_id TEXT NOT NULL,
        file_id TEXT NOT NULL,
        bytes BLOB NOT NULL,
        PRIMARY KEY (space_id, file_id),
        FOREIGN KEY (space_id, file_id) REFERENCES files (space_id, file_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS relations (
        space_id TEXT NOT NULL,
        relation_id TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        source_id TEXT NOT NULL,
        target_kind TEXT NOT NULL,
        target_id TEXT NOT NULL,
        type TEXT NOT NULL,
        anchor TEXT,
        PRIMARY KEY (space_id, relation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aliases (
        space_id TEXT NOT NULL,
        scope TEXT NOT NULL,
        alias TEXT NOT NULL,
        target_kind TEXT NOT NULL CHECK (target_kind IN ('page', 'file')),
        target_id TEXT NOT NULL,
        PRIMARY KEY (space_id, scope, alias)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS snapshots (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        snap_id TEXT UNIQUE,
        kind TEXT NOT NULL CHECK (kind IN ('snapshot', 'compress', 'pin')),
        label TEXT,
        trigger_json TEXT,
        parent TEXT,
        semantic_hash TEXT,
        recovery_payload_json TEXT,
        created_at TEXT NOT NULL,
        line_bytes BLOB NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pins (
        space_id TEXT NOT NULL,
        target_kind TEXT NOT NULL CHECK (target_kind IN ('snapshot', 'object')),
        target_id TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        added_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (space_id, target_kind, target_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cas_blobs (
        sha256 TEXT PRIMARY KEY CHECK (length(sha256) = 64),
        bytes BLOB NOT NULL,
        size INTEGER NOT NULL CHECK (size >= 0)
    )
    """,
    "CREATE INDEX IF NOT EXISTS pages_parent ON pages (space_id, parent_id, order_key)",
    "CREATE INDEX IF NOT EXISTS files_owner ON files (space_id, owner_page_id, file_order)",
    "CREATE INDEX IF NOT EXISTS relations_source ON relations (space_id, source_kind, source_id)",
    "CREATE INDEX IF NOT EXISTS aliases_target ON aliases (space_id, target_kind, target_id)",
)

#: `snapshots.line_bytes` 是账本记录的**权威字节**（`encode_record` 的 JSONL 行）；
#: 其余展开列只为查询方便，读侧一律以 `line_bytes` 重放 `read_ledger`，避免两套口径漂移。
SNAPSHOTS_NOTE = "line_bytes 是权威记录；展开列不参与读侧判定"


def connect(db_path: str | os.PathLike[str], *, create: bool = False) -> sqlite3.Connection:
    """打开连接并应用连接级 PRAGMA（外键 / 回滚日志）。

    `create=True` 时建表（幂等）。读路径请先确认库文件存在——`sqlite3.connect`
    对不存在的路径会**创建空文件**，这会污染「缺失就是缺失」的判定。
    """

    conn = sqlite3.connect(os.fspath(db_path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        if create:
            ensure_schema(conn)
        # 回滚日志（DELETE）不落 -wal/-shm 旁文件：单文件可移植性是本后端的验收判据。
        conn.execute("PRAGMA journal_mode = DELETE")
    except BaseException:
        conn.close()
        raise
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """幂等建表 + 迁移 + 记录 DDL 版本（不删不改既有列）。"""

    for statement in DDL:
        conn.execute(statement)
    migrate(conn)


def schema_version(conn: sqlite3.Connection) -> int:
    """库的 DDL 版本（`PRAGMA user_version`；0 表示从未登记过）。"""

    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def migrate(conn: sqlite3.Connection) -> None:
    """把已有库形状推进到 `SCHEMA_VERSION`（只做**加列**式迁移，幂等）。

    v1 → v2（P1.10 R3）：`pages` 补 `generated` 列（默认 0）。
    不删列、不改既有列；重复调用无副作用。调用方负责事务边界
    （读路径自动迁移用 `BEGIN IMMEDIATE`，见 `adapters/sqlite/backend.py`）。
    """

    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(pages)")}
    if columns and "generated" not in columns:
        conn.execute(
            "ALTER TABLE pages ADD COLUMN generated INTEGER NOT NULL DEFAULT 0 "
            "CHECK (generated IN (0, 1))"
        )
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def schema_present(conn: sqlite3.Connection) -> bool:
    """是否有本后端的核心表（空库/别人家的 sqlite 文件都算不存在）。"""

    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'spaces'"
    ).fetchone()
    return row is not None


def iter_tables(conn: sqlite3.Connection) -> Iterable[str]:
    for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
    ):
        name = str(row[0])
        if not name.startswith("sqlite_"):
            yield name


__all__ = [
    "DDL",
    "MAX_BLOB_BYTES",
    "PROFILE_PLAIN",
    "PROFILE_RICH",
    "SCHEMA_VERSION",
    "SNAPSHOTS_NOTE",
    "connect",
    "ensure_schema",
    "iter_tables",
    "migrate",
    "schema_present",
    "schema_version",
]

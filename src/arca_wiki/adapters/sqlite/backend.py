"""SQLite 后端的操作映射（P1.9 · 最小读写）：物理表 ↔ core 记录。

能力声明（`inspect`）诚实到「做不到就说做不到」：

- **写原子性**：单库 + `BEGIN IMMEDIATE` 事务 = 全量写入整体提交或整体回滚，
  外部读者看不到半棵树（`transaction-atomic`）。
- **读一致性等级**：仍按契约 §12.3——SQLite 事务只保证「库内一致读」，
  不覆盖库文件的外部字节写者；因此 `atomic` 恒 `False`，`observed` 需要调用方
  声明无外部写者（`trusted_window=True`）且读取事务内 `PRAGMA data_version` 未变。
  默认 `mixed`，不得用于无损证明。
- **条件写**：事务内比较 `spaces.revision`，因此 `expected_revision` 可以诚实支持
  （`revision_conflict` 时一字节不改）。

全量落位顺序（`save_space`）：**先整体删、再整体插**，事务内
`PRAGMA defer_foreign_keys=ON` 让自引用外键不阻碍「子行先被删」；
插入页仍按**父先序**（`_parent_first`），让环/悬空父尽早暴露。

正文权威：`pages.body` 对 Plain 存**原 Markdown 文本**，对 Rich 存 **AST 的规范 JSON**
（键排序 + 紧凑分隔 + UTF-8）；不从正文反写归属。

文件字节：`file_blobs` 库内 BLOB（单文件可移植性）；超过 `MAX_BLOB_BYTES` 的输入
一律拒绝，不截断、不写半份。`files` 的 `locations` 由库内位置**派生**
（`{"kind": "sqlite-blobs", "path": "<space_id>/<file_id>"}`），原始宿主路径不是语义。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import replace
from typing import Any, Iterable, Mapping, Sequence

from ...core.content import ast
from ...core.content.alias import AliasRecord
from ...core.content.file import FileRecord
from ...core.content.page import PROFILE_PLAIN, PROFILE_RICH, PageRecord
from ...core.content.relation import (
    KIND_BLOCK,
    KIND_EXTERNAL,
    KIND_FILE,
    KIND_PAGE,
    RelationRecord,
    parse_reference,
)
from ...core.errors import Violation
from ...core.identity.ids import is_valid_id
from ...core.space import model as space_model
from ...core.space.invariants import validate_space
from ..filesystem.backend import AdapterCapability
from ..filesystem.errors import (
    STATUS_INDETERMINATE,
    AdapterRejected,
    LoadResult,
    Notice,
    SaveResult,
    notice,
    violation,
)
from . import schema

ADAPTER_KIND = "sqlite"

#: 写入侧诚实标签（不是 §12.3 的读取等级）：单库事务整体提交
WRITE_TRANSACTION_ATOMIC = "transaction-atomic"

#: 一致性能力表（与 filesystem 的 CONSISTENCY_CAPABILITY 同形状，但每条都按 SQLite 实际写）
CONSISTENCY_CAPABILITY: dict[str, object] = {
    "atomic": False,
    "observed": "conditional",
    "mixed": True,
    "atomic_precondition": (
        "需要单时刻只读卷快照；SQLite 事务只保证库内一致读，不覆盖库文件的外部字节写者"
    ),
    "observed_precondition": (
        "调用方声明无外部写者（库文件不被非 SQLite 进程改写），且读取事务内 "
        "PRAGMA data_version 未变、无受管写入"
    ),
    "mixed_note": "默认等级；单文件+事务保证结构写原子，不等于卷级快照",
}

#: 读取接口面（契约 Adapter §1）与本批实际实现
READABLE_OPS: tuple[str, ...] = (
    "get_page",
    "read_content",
    "get_file",
    "list_child_pages",
    "list_files",
    "list_relations",
    "list_aliases",
    "export_snapshot",
    "inspect",
)
READABLE_IMPLEMENTED: tuple[str, ...] = READABLE_OPS
READABLE_PLANNED: tuple[str, ...] = ("resolve_link", "resolve_alias")

LOGICAL_WRITE_OPS: tuple[str, ...] = (
    "create_page",
    "move_page",
    "reorder_pages",
    "write_content",
    "put_file",
    "promote_file",
    "export_snapshot",
)

#: 载入/写出时展示的表（`SaveResult.published` 与诊断用）
MODEL_TABLES: tuple[str, ...] = (
    "spaces",
    "pages",
    "files",
    "file_blobs",
    "relations",
    "aliases",
)


# ---------------------------------------------------------------------------
# 能力声明
# ---------------------------------------------------------------------------


def inspect(db_path: str) -> AdapterCapability:
    """本库文件上的实际能力（不夸大）。"""

    ref = os.fspath(db_path)
    exists = os.path.isfile(ref)
    has_meta = False
    space_id = ""
    space_id_valid = True
    problems: list[str] = []
    if exists:
        conn: sqlite3.Connection | None = None
        try:
            conn = schema.connect(ref)
            if schema.schema_present(conn):
                row = conn.execute("SELECT space_id FROM spaces").fetchone()
                if row is not None:
                    has_meta = True
                    space_id = str(row["space_id"])
                    if not is_valid_id(space_id, "space"):
                        space_id_valid = False
                        problems.append(
                            f"invalid_space_id: {space_id!r} 不是合法 Space ID"
                            "（需 space_ 前缀 + 字母数字/下划线/连字符）"
                        )
            else:
                problems.append("sqlite_schema_missing: 库文件没有本后端的表结构")
        except sqlite3.Error as exc:
            problems.append(f"sqlite_unreadable: {exc}")
        finally:
            if conn is not None:
                conn.close()
    return AdapterCapability(
        kind=ADAPTER_KIND,
        space_ref=ref,
        usable=bool(exists and has_meta and space_id_valid),
        has_space_meta=has_meta,
        space_id=space_id,
        space_id_valid=space_id_valid,
        writable=("save_space",),
        block_anchors={PROFILE_PLAIN: False, PROFILE_RICH: True},
        consistency=dict(CONSISTENCY_CAPABILITY),
        conditional_write="supported",
        atomic_commit_scope=(
            "单库 BEGIN IMMEDIATE 事务：结构/正文/元数据/文件字节整体提交或整体回滚；"
            "库文件的外部字节写者不在保证内"
        ),
        byte_limits={
            "blob_bytes": schema.MAX_BLOB_BYTES,
            "file_bytes": schema.MAX_BLOB_BYTES,
            "cas_blob_bytes": schema.MAX_BLOB_BYTES,
        },
        preconditions=(
            "库文件由本后端受管写入创建（save_space）；读路径不创建空库",
            "每连接 PRAGMA foreign_keys=ON；父引用用复合键在库内复核",
            "读取一致性 observed 需要调用方声明无外部写者（trusted_window=True）",
        ),
        notes=(
            "atomic 不支持：SQLite 事务是库内一致读，不是卷级单时刻快照（契约 §12.3）",
            "observed 有条件：声明无外部写者 + 读取事务内 data_version 未变",
            "条件写（expected_revision）在 BEGIN IMMEDIATE 内比较 spaces.revision，可证明",
            "单文件可移植性：journal_mode=DELETE，无 -wal/-shm 旁文件；复制 .db 即整个 Space",
            "文件字节在库内 BLOB（file_blobs）；超过 MAX_BLOB_BYTES 拒绝，不写半份",
            "修订为内容派生：Page=rev-<16hex> / File=rev-<sha256 前 16 位>（P13-4 口径）",
            "别名在库内落 aliases 表（含原 page.json 的页别名，按 Space scope 计）；"
            "读回统一为 AliasRecord，语义合表不变（物理住址归一）",
            "adapter 不 import store：CAS/账本/pins 的库内实现位于 arca_wiki.store.sqlite_impl",
            *problems,
        ),
    )


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def _migrate_for_read(conn: sqlite3.Connection, ref: str) -> str | None:
    """读路径的 schema 自愈：检测 `user_version < SCHEMA_VERSION` 时执行加列迁移。

    返回 `None` 表示已就绪；返回错误文本表示迁移失败（调用方转成
    `schema_outdated` 诊断/拒绝）。迁移用 `BEGIN IMMEDIATE` 包住：
    `ALTER TABLE ... ADD COLUMN` 与版本号要么一起提交、要么一起回滚。
    """

    current = -1
    try:
        current = schema.schema_version(conn)
        if current >= schema.SCHEMA_VERSION:
            return None
        conn.execute("BEGIN IMMEDIATE")
        try:
            schema.migrate(conn)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - 连接可能已失效
                pass
            raise
        return None
    except sqlite3.Error as exc:
        return f"user_version={current} < {schema.SCHEMA_VERSION}：{exc}"


def load_space(
    db_path: str,
    *,
    trusted_window: bool = False,
    verify_files: bool = True,
) -> LoadResult:
    """整库读取 → `LoadResult`。默认只读；读路径**不创建**空库。"""

    ref = os.fspath(db_path)
    if not os.path.isfile(ref):
        return LoadResult(
            space_ref=ref,
            model=None,
            violations=(
                violation(
                    "sqlite_missing",
                    f"SQLite 库文件不存在：{ref}（读路径不创建空库）",
                    ref,
                ),
            ),
            consistency="mixed",
            consistency_reason="库文件不存在，没有可读的物理事实",
        )

    conn: sqlite3.Connection | None = None
    try:
        conn = schema.connect(ref)
        if not schema.schema_present(conn):
            return LoadResult(
                space_ref=ref,
                model=None,
                violations=(
                    violation(
                        "sqlite_schema_missing",
                        f"库文件没有本后端的表结构：{ref}",
                        ref,
                    ),
                ),
                consistency="mixed",
                consistency_reason="表结构缺失，无法读取",
            )
        migration_error = _migrate_for_read(conn, ref)
        if migration_error is not None:
            return LoadResult(
                space_ref=ref,
                model=None,
                violations=(
                    violation(
                        "schema_outdated",
                        f"库 schema 过旧且自动迁移失败（{migration_error}）：{ref}；"
                        "请调用 connect(create=True) 或专用迁移命令后重试",
                        ref,
                    ),
                ),
                consistency="mixed",
                consistency_reason="schema 版本过旧（读路径自动迁移未成功）",
            )
        conn.execute("BEGIN")
        start_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
        try:
            model, violations_, notices_, revision = _read_all(conn, ref, verify_files)
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - 连接可能已被关闭
                pass
            raise
        end_version = int(conn.execute("PRAGMA data_version").fetchone()[0])
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        return LoadResult(
            space_ref=ref,
            model=None,
            violations=(violation("sqlite_unreadable", f"读取失败：{exc}", ref),),
            consistency="mixed",
            consistency_reason=f"SQLite 读取失败：{exc}",
        )
    finally:
        if conn is not None:
            conn.close()

    if not trusted_window:
        level = "mixed"
        reason = "未声明无外部写者：SQLite 事务只保证库内一致读（契约 §12.3）"
    elif start_version != end_version:
        level = "mixed"
        reason = f"读取事务期间其他连接提交（data_version {start_version}→{end_version}）"
    else:
        level = "observed"
        reason = "声明无外部写者 + 事务内读取 + data_version 未变"
    return LoadResult(
        space_ref=ref,
        model=model,
        page_paths={},
        file_paths={},
        violations=tuple(violations_),
        notices=tuple(notices_),
        consistency=level,
        consistency_reason=reason,
    )


def load_space_model(db_path: str, **kwargs: Any) -> Any:
    """严格入口：有结构错误就拒绝（与 filesystem 的 `load_space_model` 同语义）。"""

    result = load_space(db_path, **kwargs)
    if result.model is None or result.errors:
        detail = "; ".join(f"{item.code}: {item.message}" for item in result.errors[:5])
        raise AdapterRejected(
            "invalid_tree",
            f"SQLite 库不可用（{len(result.errors)} 条结构错误）：{detail}",
            hints=tuple(item.message for item in result.notices[:3]),
        )
    return result.model


def read_blob_map(db_path: str) -> dict[str, bytes]:
    """`file_id → 原始字节`（目录 → SQLite → 目录往返时补 blobs 用）。"""

    ref = os.fspath(db_path)
    if not os.path.isfile(ref):
        raise AdapterRejected("invalid_tree", f"SQLite 库文件不存在：{ref}", object_id=ref)
    conn = schema.connect(ref)
    try:
        if not schema.schema_present(conn):
            raise AdapterRejected("invalid_tree", f"库文件没有本后端的表结构：{ref}", object_id=ref)
        rows = conn.execute("SELECT file_id, bytes FROM file_blobs").fetchall()
        return {str(row["file_id"]): bytes(row["bytes"]) for row in rows}
    finally:
        conn.close()


def read_blob(db_path: str, file_id: str) -> bytes:
    ref = os.fspath(db_path)
    if not os.path.isfile(ref):
        raise AdapterRejected("invalid_tree", f"SQLite 库文件不存在：{ref}", object_id=ref)
    conn = schema.connect(ref)
    try:
        row = conn.execute(
            "SELECT bytes FROM file_blobs WHERE file_id = ?", (file_id,)
        ).fetchone()
        if row is None:
            raise AdapterRejected(
                "invalid_tree", f"file_blobs 缺字节：{file_id}", object_id=file_id
            )
        return bytes(row["bytes"])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 子树读取（P1.10 R1）：递归 CTE 过滤 parents/children + files
# ---------------------------------------------------------------------------

#: 子树 CTE：从根页出发沿 `pages.parent_id` 反向递归（页 id 参数按序绑定 3 次）
_SUBTREE_CTE = """
WITH RECURSIVE sub(page_id) AS (
    SELECT page_id FROM pages WHERE space_id = ? AND page_id = ?
    UNION
    SELECT p.page_id FROM pages p
    JOIN sub ON p.parent_id = sub.page_id
    WHERE p.space_id = ?
)
"""


def load_subtree_model(db_path: str, page_id: str) -> Any:
    """只读某 Page 子树 → `SpaceModel`（子树根按根处理：`parent_id=None`）。

    R1 的 SQLite 侧实现：页/文件用**递归 CTE**（`WHERE page_id IN (SELECT page_id FROM sub)`）
    过滤；关系/别名按端点引用种类过滤（端点编码在 `*_kind/*_id` 两列，SQL 难以统一比较）。
    子树根不存在 → `AdapterRejected`（不能对不存在的子树签发凭证）。
    """

    ref = os.fspath(db_path)
    if not os.path.isfile(ref):
        raise AdapterRejected("invalid_tree", f"SQLite 库文件不存在：{ref}", object_id=ref)
    conn: sqlite3.Connection | None = None
    try:
        conn = schema.connect(ref)
        if not schema.schema_present(conn):
            raise AdapterRejected("invalid_tree", f"库文件没有本后端的表结构：{ref}", object_id=ref)
        migration_error = _migrate_for_read(conn, ref)
        if migration_error is not None:
            raise AdapterRejected(
                "invalid_tree",
                f"库 schema 过旧且自动迁移失败（{migration_error}）：{ref}",
                object_id=ref,
                hints=("调用 connect(create=True) 或专用迁移命令后重试",),
            )
        conn.execute("BEGIN")
        try:
            model = _read_subtree(conn, page_id)
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - 连接可能已失效
                pass
            raise
        conn.execute("COMMIT")
    except AdapterRejected:
        raise
    except sqlite3.Error as exc:
        raise AdapterRejected(
            "invalid_tree",
            f"SQLite 子树读取失败：{exc}",
            object_id=page_id,
            hints=(
                "读路径会自动迁移 v1→v2；仍失败则检查库 schema/迁移状态或调用 connect(create=True)",
            ),
        ) from exc
    finally:
        if conn is not None:
            conn.close()
    if model is None:
        raise AdapterRejected(
            "invalid_tree", f"子树根页不存在：{page_id}", object_id=page_id
        )
    return model


def _read_subtree(conn: sqlite3.Connection, page_id: str) -> Any:
    space_row = conn.execute("SELECT space_id, root_id FROM spaces").fetchone()
    if space_row is None:
        return None
    space_id = str(space_row["space_id"])
    exists = conn.execute(
        "SELECT 1 FROM pages WHERE space_id = ? AND page_id = ?", (space_id, page_id)
    ).fetchone()
    if exists is None:
        return None

    page_rows = conn.execute(
        _SUBTREE_CTE
        + "SELECT page_id, parent_id, order_key, title, profile, body, revision, generated "
        "FROM pages WHERE space_id = ? AND page_id IN (SELECT page_id FROM sub) ORDER BY page_id",
        (space_id, page_id, space_id, space_id),
    ).fetchall()
    page_ids = {str(row["page_id"]) for row in page_rows}

    file_rows = conn.execute(
        _SUBTREE_CTE
        + "SELECT file_id, owner_page_id, filename, mime, size, sha256, projected, "
        "locations_note, source_page_id, source_revision, revision FROM files "
        "WHERE space_id = ? AND owner_page_id IN (SELECT page_id FROM sub) ORDER BY file_id",
        (space_id, page_id, space_id, space_id),
    ).fetchall()
    file_ids = {str(row["file_id"]) for row in file_rows}
    owned: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT owner_page_id, file_id FROM files WHERE space_id = ? "
        "ORDER BY owner_page_id, file_order",
        (space_id,),
    ):
        owned.setdefault(str(row["owner_page_id"]), []).append(str(row["file_id"]))

    pages: list[PageRecord] = []
    for row in page_rows:
        current = str(row["page_id"])
        profile = str(row["profile"])
        body = str(row["body"])
        content: Any
        if profile == PROFILE_RICH:
            content = ast.document_from_dict(json.loads(body))
        else:
            content = body
        record = PageRecord(
            page_id=current,
            parent_id=None if current == page_id else row["parent_id"],
            order=str(row["order_key"]),
            title=str(row["title"]),
            content_profile=profile,
            content=content,
            file_ids=tuple(owned.get(current, ())),
            aliases=(),
            revision="",
            generated=bool(row["generated"]),
        )
        pages.append(replace(record, revision=_page_revision(record)))

    files: dict[str, FileRecord] = {}
    for row in file_rows:
        file_id = str(row["file_id"])
        sha = str(row["sha256"])
        files[file_id] = FileRecord(
            file_id=file_id,
            owner_page_id=str(row["owner_page_id"]),
            filename=str(row["filename"]),
            media_type=str(row["mime"]),
            size=int(row["size"]),
            sha256=sha,
            locations=({"kind": "sqlite-blobs", "path": f"{space_id}/{file_id}"},),
            revision=f"rev-{sha[:16]}",
            locations_note=row["locations_note"],
            source_page_id=row["source_page_id"],
            source_revision=row["source_revision"],
            projected=bool(row["projected"]),
        )

    relations: list[RelationRecord] = []
    for row in conn.execute(
        "SELECT relation_id, source_kind, source_id, target_kind, target_id, type, anchor "
        "FROM relations WHERE space_id = ? ORDER BY relation_id",
        (space_id,),
    ):
        try:
            source = _join_reference(str(row["source_kind"]), str(row["source_id"]))
            target = _join_reference(str(row["target_kind"]), str(row["target_id"]))
        except ValueError:  # pragma: no cover - 受管写入保证
            continue
        if _reference_within(source, page_ids, file_ids) and _reference_within(
            target, page_ids, file_ids
        ):
            relations.append(
                RelationRecord(
                    relation_id=str(row["relation_id"]),
                    source=source,
                    target=target,
                    type=str(row["type"]),
                    anchor=row["anchor"],
                )
            )

    aliases: list[AliasRecord] = []
    for row in conn.execute(
        "SELECT scope, alias, target_kind, target_id FROM aliases WHERE space_id = ? "
        "ORDER BY scope, alias",
        (space_id,),
    ):
        target = f"{row['target_kind']}:{row['target_id']}"
        if _reference_within(target, page_ids, file_ids):
            aliases.append(
                AliasRecord(
                    scope=str(row["scope"]), alias=str(row["alias"]), target=target
                )
            )

    return space_model.build_space(
        space_id,
        page_id,
        pages,
        files=files.values(),
        relations=tuple(relations),
        aliases=tuple(aliases),
        revision="rev-subtree",
    )


def _reference_within(
    reference: str, page_ids: set[str], file_ids: set[str]
) -> bool:
    """端点引用是否落在子树内（外部地址一律视为「在」；坏引用保守排除）。"""

    try:
        ref = parse_reference(reference)
    except Exception:  # noqa: BLE001 - 坏引用不属于子树语义，直接排除
        return False
    if ref.kind == KIND_PAGE:
        return ref.id in page_ids
    if ref.kind == KIND_FILE:
        return ref.id in file_ids
    if ref.kind == KIND_BLOCK:
        return (ref.page_id or "") in page_ids
    return True


# ---------------------------------------------------------------------------
# 按类型检索（P1.10 R4）：SQL WHERE + JSON schema 顶层字段
# ---------------------------------------------------------------------------

JSON_MEDIA_TYPES: frozenset[str] = frozenset({"application/json", "text/json"})


def _is_json_media(media_type: str) -> bool:
    value = (media_type or "").strip().lower()
    return value in JSON_MEDIA_TYPES or value.endswith("+json")


def _media_matches(actual: str, wanted: str) -> bool:
    if actual == wanted:
        return True
    if wanted.endswith("/*"):
        return actual.split("/", 1)[0] == wanted[:-2]
    return False


def list_files(
    db_path: str,
    *,
    media_type: str | None = None,
    schema_filter: str | None = None,
    owner_page_id: str | None = None,
) -> tuple[FileRecord, ...]:
    """按类型检索文件（R4 SQLite 侧）：`files.mime` 用 SQL WHERE，`schema` 读 BLOB 判定。

    `schema_filter` 与目录后端的 `schema` 同义：JSON 载体的顶层 `schema` 字段。
    （参数名带 `_filter` 避免与 `arce_wiki.sqlite_schema` 的 schema 概念混淆。）
    """

    ref = os.fspath(db_path)
    if not os.path.isfile(ref):
        raise AdapterRejected("invalid_tree", f"SQLite 库文件不存在：{ref}", object_id=ref)
    conn = schema.connect(ref)
    try:
        if not schema.schema_present(conn):
            raise AdapterRejected("invalid_tree", f"库文件没有本后端的表结构：{ref}", object_id=ref)
        sql = (
            "SELECT f.file_id, f.owner_page_id, f.filename, f.mime, f.size, f.sha256, "
            "f.projected, f.locations_note, f.source_page_id, f.source_revision, f.revision, "
            "b.bytes FROM files f LEFT JOIN file_blobs b ON b.space_id = f.space_id "
            "AND b.file_id = f.file_id WHERE f.space_id = (SELECT space_id FROM spaces LIMIT 1)"
        )
        params: list[Any] = []
        if owner_page_id is not None:
            sql += " AND f.owner_page_id = ?"
            params.append(owner_page_id)
        if media_type is not None and not media_type.endswith("/*"):
            sql += " AND f.mime = ?"
            params.append(media_type)
        sql += " ORDER BY f.file_id"
        selected: list[FileRecord] = []
        for row in conn.execute(sql, params):
            media = str(row["mime"])
            if media_type is not None and not _media_matches(media, media_type):
                continue
            if schema_filter is not None:
                if not _is_json_media(media):
                    continue
                raw = row["bytes"]
                if raw is None:
                    raise AdapterRejected(
                        "invalid_tree",
                        f"按 schema 检索时文件字节缺失：{row['file_id']}",
                        object_id=str(row["file_id"]),
                    )
                try:
                    data = json.loads(bytes(raw).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise AdapterRejected(
                        "invalid_tree",
                        f"按 schema 检索时 JSON 无法解析：{row['file_id']}（{exc}）",
                        object_id=str(row["file_id"]),
                    ) from exc
                if not isinstance(data, dict) or data.get("schema") != schema_filter:
                    continue
            sha = str(row["sha256"])
            selected.append(
                FileRecord(
                    file_id=str(row["file_id"]),
                    owner_page_id=str(row["owner_page_id"]),
                    filename=str(row["filename"]),
                    media_type=media,
                    size=int(row["size"]),
                    sha256=sha,
                    locations=({"kind": "sqlite-blobs", "path": str(row["file_id"])},),
                    revision=f"rev-{sha[:16]}",
                    locations_note=row["locations_note"],
                    source_page_id=row["source_page_id"],
                    source_revision=row["source_revision"],
                    projected=bool(row["projected"]),
                )
            )
        return tuple(selected)
    finally:
        conn.close()


def _read_all(
    conn: sqlite3.Connection, ref: str, verify_files: bool
) -> tuple[Any, list[Violation], list[Notice], str]:
    violations: list[Violation] = []
    notices: list[Notice] = []

    spaces = conn.execute("SELECT space_id, root_id, revision FROM spaces").fetchall()
    if not spaces:
        violations.append(violation("space_row_missing", "spaces 表没有行（空库）", ref))
        return None, violations, notices, ""
    if len(spaces) > 1:
        violations.append(
            violation(
                "multiple_spaces_in_file",
                f"一个库文件只承载一个 Space，实际 {len(spaces)} 个：{[str(row['space_id']) for row in spaces]}",
                ref,
            )
        )
        return None, violations, notices, ""
    space_row = spaces[0]
    space_id = str(space_row["space_id"])
    root_id = str(space_row["root_id"])
    stored_revision = str(space_row["revision"])

    pages = _load_pages(conn, space_id, violations, notices)
    generated_pages = sorted(record.page_id for record in pages if record.generated)
    if generated_pages:
        notices.append(
            notice(
                "generated_pages",
                f"{len(generated_pages)} 个页带 generated 标记（生成视图）："
                f"{generated_pages[:5]}…；正文是投影/聚合产物，人改属改生成物",
                generated_pages[0],
            )
        )
    files = _load_files(conn, space_id, violations, notices)
    relations = _load_relations(conn, space_id, violations, notices)
    aliases = _load_aliases(conn, space_id, violations, notices)
    if verify_files:
        _verify_blobs(conn, space_id, files, violations, notices)

    revision = _space_revision(pages, relations, aliases)
    if stored_revision != revision:
        notices.append(
            notice(
                "space_revision_mismatch",
                f"spaces.revision 与派生值不符：存 {stored_revision!r}，派生 {revision!r}"
                "（按派生值读取）",
                space_id,
            )
        )

    model = None
    if pages:
        try:
            model = space_model.build_space(
                space_id,
                root_id,
                pages,
                files=files.values(),
                relations=relations,
                aliases=aliases,
                revision=revision,
            )
        except ValueError as exc:
            violations.append(violation("invalid_tree", f"聚合装配失败：{exc}", space_id))
    else:
        violations.append(violation("root_page_missing", "pages 表为空：没有根页", root_id))

    if model is not None:
        violations.extend(validate_space(model))
    return model, violations, notices, revision


def _load_pages(
    conn: sqlite3.Connection, space_id: str, violations: list[Violation], notices: list[Notice]
) -> list[PageRecord]:
    owned: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT owner_page_id, file_id FROM files WHERE space_id = ? ORDER BY owner_page_id, file_order",
        (space_id,),
    ):
        owned.setdefault(str(row["owner_page_id"]), []).append(str(row["file_id"]))

    pages: list[PageRecord] = []
    rows = conn.execute(
        "SELECT page_id, parent_id, order_key, title, profile, body, revision, generated "
        "FROM pages WHERE space_id = ? ORDER BY page_id",
        (space_id,),
    ).fetchall()
    for row in rows:
        page_id = str(row["page_id"])
        profile = str(row["profile"])
        body = str(row["body"])
        content: Any
        if profile == PROFILE_RICH:
            try:
                content = ast.document_from_dict(json.loads(body))
            except Exception as exc:  # noqa: BLE001 - 坏正文按结构诊断收，不猜
                violations.append(
                    violation(
                        "page_body_invalid",
                        f"rich 页正文不是合法 AST JSON：{exc}",
                        page_id,
                    )
                )
                content = None
        else:
            content = body
        record = PageRecord(
            page_id=page_id,
            parent_id=row["parent_id"],
            order=str(row["order_key"]),
            title=str(row["title"]),
            content_profile=profile,
            content=content,
            file_ids=tuple(owned.get(page_id, ())),
            aliases=(),
            revision="",
            generated=bool(row["generated"]),
        )
        computed = _page_revision(record)
        stored = str(row["revision"])
        if stored != computed:
            notices.append(
                notice(
                    "page_revision_mismatch",
                    f"pages.revision 与内容派生值不符：存 {stored!r}，派生 {computed!r}"
                    "（按派生值读取）",
                    page_id,
                )
            )
        pages.append(replace(record, revision=computed))
    return pages


def _load_files(
    conn: sqlite3.Connection, space_id: str, violations: list[Violation], notices: list[Notice]
) -> dict[str, FileRecord]:
    files: dict[str, FileRecord] = {}
    rows = conn.execute(
        "SELECT file_id, owner_page_id, filename, mime, size, sha256, projected, "
        "locations_note, source_page_id, source_revision, revision "
        "FROM files WHERE space_id = ? ORDER BY file_id",
        (space_id,),
    ).fetchall()
    for row in rows:
        file_id = str(row["file_id"])
        sha = str(row["sha256"])
        computed = f"rev-{sha[:16]}"
        stored = str(row["revision"])
        if stored != computed:
            notices.append(
                notice(
                    "file_revision_mismatch",
                    f"files.revision 与字节摘要派生值不符：存 {stored!r}，派生 {computed!r}",
                    file_id,
                )
            )
        files[file_id] = FileRecord(
            file_id=file_id,
            owner_page_id=str(row["owner_page_id"]),
            filename=str(row["filename"]),
            media_type=str(row["mime"]),
            size=int(row["size"]),
            sha256=sha,
            locations=(
                {"kind": "sqlite-blobs", "path": f"{space_id}/{file_id}"},
            ),
            revision=computed,
            locations_note=row["locations_note"],
            source_page_id=row["source_page_id"],
            source_revision=row["source_revision"],
            projected=bool(row["projected"]),
        )
    return files


def _load_relations(
    conn: sqlite3.Connection, space_id: str, violations: list[Violation], notices: list[Notice]
) -> tuple[RelationRecord, ...]:
    records: list[RelationRecord] = []
    for row in conn.execute(
        "SELECT relation_id, source_kind, source_id, target_kind, target_id, type, anchor "
        "FROM relations WHERE space_id = ? ORDER BY relation_id",
        (space_id,),
    ):
        try:
            source = _join_reference(str(row["source_kind"]), str(row["source_id"]))
            target = _join_reference(str(row["target_kind"]), str(row["target_id"]))
        except ValueError as exc:  # pragma: no cover - 表内数据由受管写入保证
            violations.append(violation("relation_invalid", str(exc), str(row["relation_id"])))
            continue
        records.append(
            RelationRecord(
                relation_id=str(row["relation_id"]),
                source=source,
                target=target,
                type=str(row["type"]),
                anchor=row["anchor"],
            )
        )
    return tuple(records)


def _load_aliases(
    conn: sqlite3.Connection, space_id: str, violations: list[Violation], notices: list[Notice]
) -> tuple[AliasRecord, ...]:
    records: list[AliasRecord] = []
    for row in conn.execute(
        "SELECT scope, alias, target_kind, target_id FROM aliases WHERE space_id = ? "
        "ORDER BY scope, alias",
        (space_id,),
    ):
        records.append(
            AliasRecord(
                scope=str(row["scope"]),
                alias=str(row["alias"]),
                target=f"{row['target_kind']}:{row['target_id']}",
            )
        )
    return tuple(records)


def _verify_blobs(
    conn: sqlite3.Connection,
    space_id: str,
    files: Mapping[str, FileRecord],
    violations: list[Violation],
    notices: list[Notice],
) -> None:
    blobs: dict[str, bytes] = {}
    for row in conn.execute(
        "SELECT file_id, bytes FROM file_blobs WHERE space_id = ?", (space_id,)
    ):
        file_id = str(row["file_id"])
        blobs[file_id] = bytes(row["bytes"])
        if file_id not in files:
            notices.append(
                notice(
                    "unregistered_blob",
                    f"file_blobs 有未在 files 登记的字节：{file_id}（报告，不自动删）",
                    file_id,
                )
            )
    for file_id, record in sorted(files.items()):
        data = blobs.get(file_id)
        if data is None:
            violations.append(
                violation("file_missing", f"file_blobs 缺字节：{file_id}", file_id)
            )
            continue
        actual = hashlib.sha256(data).hexdigest()
        if len(data) != record.size or actual != record.sha256:
            violations.append(
                violation(
                    "file_hash_mismatch",
                    f"file_blobs 与 files 声明不符：{file_id}"
                    f"（声明 {record.sha256[:12]}/{record.size}B，"
                    f"实际 {actual[:12]}/{len(data)}B）",
                    file_id,
                )
            )


# ---------------------------------------------------------------------------
# 写入
# ---------------------------------------------------------------------------


def save_space(
    model: Any,
    db_path: str,
    *,
    blobs: Mapping[str, bytes] | None = None,
    expected_revision: str | None = None,
    expected_file_sha256: Mapping[str, str] | None = None,
    max_blob_bytes: int | None = None,
) -> SaveResult:
    """全量物化到 SQLite（单事务：整体提交或整体回滚）。

    条件写（P1.10 R2 补齐）：
    - `expected_revision`：事务内比较 `spaces.revision`；
    - `expected_file_sha256`：事务内逐行比较 `files.sha256`（行级 sha 校验；值 `absent`
      表示要求该 File 行当前不存在）。任一不符 → `revision_conflict`，事务回滚。
    """

    ref = os.fspath(db_path)
    limit = schema.MAX_BLOB_BYTES if max_blob_bytes is None else int(max_blob_bytes)
    blocking = [item for item in validate_space(model) if item.severity == "error"]
    if blocking:
        raise AdapterRejected(
            "invalid_tree",
            f"模型有 {len(blocking)} 条结构错误，拒绝落库："
            + "; ".join(f"{item.code}: {item.message}" for item in blocking[:3]),
            hints=("先用 core 的 apply_command 修正结构，或从物理树重新 load",),
        )
    if expected_revision is not None and not os.path.isfile(ref):
        raise AdapterRejected(
            "revision_conflict",
            f"期望修订 {expected_revision!r}，但目标库不存在（条件写不能凭空成立）",
            hints=("先做一次无 expected_revision 的初始落库",),
        )

    resolved = _resolve_blobs(model, ref, blobs, limit)
    page_order = _parent_first(model.pages)
    computed_pages = [replace(record, revision=_page_revision(record)) for record in page_order]
    file_rows = _file_rows(model)
    alias_rows = _alias_rows(model)
    relation_rows = [_relation_row(record, model.space_id) for record in model.relations]
    canonical_aliases = tuple(
        AliasRecord(scope, alias, f"{kind}:{ident}")
        for scope, alias, kind, ident in alias_rows
    )
    revision = _space_revision(computed_pages, model.relations, canonical_aliases)

    parent = os.path.dirname(os.path.abspath(ref))
    if parent:
        os.makedirs(parent, exist_ok=True)

    conn: sqlite3.Connection | None = None
    try:
        conn = schema.connect(ref, create=True)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("PRAGMA defer_foreign_keys = ON")
        space_count = int(conn.execute("SELECT count(*) FROM spaces").fetchone()[0])
        if space_count > 1:
            raise AdapterRejected(
                "invalid_tree",
                f"一个库文件只承载一个 Space，实际 {space_count} 个：拒绝写入（P19-8）",
                hints=("先人工拆分/清理多余 spaces 行，再重新 load 确认",),
            )
        existing = conn.execute("SELECT space_id, revision FROM spaces").fetchone()
        if existing is not None and str(existing["space_id"]) != model.space_id:
            raise AdapterRejected(
                "invalid_tree",
                f"目标库已属于另一个 Space（{existing['space_id']}），拒绝覆盖",
                object_id=str(existing["space_id"]),
            )
        if expected_revision is not None:
            if existing is None or str(existing["revision"]) != expected_revision:
                raise AdapterRejected(
                    "revision_conflict",
                    f"期望修订 {expected_revision!r} 与库内 "
                    f"{None if existing is None else str(existing['revision'])!r} 不符",
                    hints=("重新 load 取得当前修订后再提交",),
                )
        if expected_file_sha256:
            conflicts: list[str] = []
            for file_id, wanted in sorted(expected_file_sha256.items()):
                row = conn.execute(
                    "SELECT sha256 FROM files WHERE space_id = ? AND file_id = ?",
                    (model.space_id, file_id),
                ).fetchone()
                current = None if row is None else str(row["sha256"])
                if wanted == "absent":
                    if current is not None:
                        conflicts.append(f"{file_id}: 期望不存在，实际 {current[:12]}…")
                elif current != wanted:
                    conflicts.append(
                        f"{file_id}: 期望 {wanted[:12]}…，实际 "
                        f"{'<不存在>' if current is None else current[:12] + '…'}"
                    )
            if conflicts:
                raise AdapterRejected(
                    "revision_conflict",
                    f"{len(conflicts)} 个文件行的 sha256 与期望不符（事务回滚）：{conflicts[:3]}",
                    hints=("重新 load 取得当前文件摘要后再提交（行级乐观锁）",),
                )
        # 先整体删（defer_foreign_keys 让自引用外键不阻碍子行先删）
        for table in ("aliases", "relations", "file_blobs", "files", "pages", "spaces"):
            conn.execute(f"DELETE FROM {table} WHERE space_id = ?", (model.space_id,))
        conn.execute(
            "INSERT INTO spaces (space_id, root_id, revision) VALUES (?, ?, ?)",
            (model.space_id, model.root_page_id, revision),
        )
        for record in computed_pages:
            conn.execute(
                "INSERT INTO pages (space_id, page_id, parent_id, order_key, title, profile, body, "
                "revision, generated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    model.space_id,
                    record.page_id,
                    record.parent_id,
                    record.order,
                    record.title,
                    record.content_profile,
                    _body_text(record),
                    record.revision,
                    int(bool(record.generated)),
                ),
            )
        for record, file_order in file_rows:
            conn.execute(
                "INSERT INTO files (space_id, file_id, owner_page_id, file_order, filename, mime, "
                "size, sha256, projected, locations_note, source_page_id, source_revision, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    model.space_id,
                    record.file_id,
                    record.owner_page_id,
                    file_order,
                    record.filename,
                    record.media_type,
                    record.size,
                    record.sha256,
                    int(bool(record.projected)),
                    record.locations_note,
                    record.source_page_id,
                    record.source_revision,
                    f"rev-{record.sha256[:16]}",
                ),
            )
        for record, _order in file_rows:
            conn.execute(
                "INSERT INTO file_blobs (space_id, file_id, bytes) VALUES (?, ?, ?)",
                (model.space_id, record.file_id, resolved[record.file_id]),
            )
        for row in relation_rows:
            conn.execute(
                "INSERT INTO relations (space_id, relation_id, source_kind, source_id, "
                "target_kind, target_id, type, anchor) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                row,
            )
        for scope, alias, kind, ident in alias_rows:
            conn.execute(
                "INSERT INTO aliases (space_id, scope, alias, target_kind, target_id) "
                "VALUES (?, ?, ?, ?, ?)",
                (model.space_id, scope, alias, kind, ident),
            )
        conn.execute("COMMIT")
    except sqlite3.Error as exc:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - 连接可能已失效
                pass
        raise AdapterRejected(
            "invalid_tree",
            f"SQLite 写入失败（事务已回滚）：{exc}",
            status=STATUS_INDETERMINATE,
        ) from exc
    except BaseException:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover
                pass
        raise
    finally:
        if conn is not None:
            conn.close()

    return SaveResult(
        space_ref=ref,
        published=MODEL_TABLES,
        removed=(),
        notices=(),
        consistency=WRITE_TRANSACTION_ATOMIC,
        blob_source=tuple(sorted(resolved)),
    )


def _resolve_blobs(
    model: Any, db_path: str, blobs: Mapping[str, bytes] | None, limit: int
) -> dict[str, bytes]:
    """补齐文件字节并按声明校验：显式给 > 库内既有 > 拒绝（不写半份）。"""

    provided = {str(key): bytes(value) for key, value in (blobs or {}).items()}
    unknown = sorted(set(provided) - set(model.files))
    if unknown:
        raise AdapterRejected(
            "invalid_tree",
            f"blobs 里的 FileId 不在模型中：{unknown[:5]}（不写无主字节）",
            object_id=unknown[0],
        )
    existing: dict[str, bytes] = {}
    if os.path.isfile(db_path):
        conn: sqlite3.Connection | None = None
        try:
            conn = schema.connect(db_path)
            if schema.schema_present(conn):
                for row in conn.execute("SELECT file_id, bytes FROM file_blobs"):
                    existing[str(row["file_id"])] = bytes(row["bytes"])
        except sqlite3.Error:
            existing = {}
        finally:
            if conn is not None:
                conn.close()

    resolved: dict[str, bytes] = {}
    missing: list[str] = []
    mismatched: list[str] = []
    oversized: list[str] = []
    for file_id, record in model.files.items():
        if file_id in provided:
            payload = provided[file_id]
        elif file_id in existing:
            payload = existing[file_id]
        else:
            missing.append(file_id)
            continue
        if len(payload) > limit:
            oversized.append(f"{file_id}: {len(payload)}B > {limit}B")
            continue
        actual = hashlib.sha256(payload).hexdigest()
        if actual != record.sha256 or len(payload) != record.size:
            mismatched.append(
                f"{file_id}: 声明 {record.sha256[:12]}/{record.size}B，"
                f"实测 {actual[:12]}/{len(payload)}B"
            )
            continue
        resolved[file_id] = payload
    if oversized:
        raise AdapterRejected(
            "object_write_failed",
            f"{len(oversized)} 个文件字节超过 BLOB 上限（拒绝，不截断）：{oversized[:3]}",
            hints=("契约《物理映射-数据库》§1：超出后端大小上限时拒绝",),
        )
    if mismatched:
        raise AdapterRejected(
            "invalid_tree",
            f"{len(mismatched)} 个 File 的字节与声明不符（sha256/size 不一致，拒绝写半套）："
            f"{mismatched[:3]}",
            hints=("先修正 FileRecord 的 sha256/size，或显式提供正确字节",),
        )
    if missing:
        raise AdapterRejected(
            "invalid_tree",
            f"{len(missing)} 个 File 没有可用字节（save 不留半套）：{sorted(missing)[:5]}",
            hints=("把这些 FileId 的字节放进 blobs，或先把既有字节回填到库内 file_blobs",),
        )
    return resolved


def _parent_first(pages: Mapping[str, PageRecord]) -> list[PageRecord]:
    """父先序（父链可解析者先出）。环/悬空父在 invariants 已报 error，这里再兜底。"""

    remaining = dict(pages)
    placed: set[str] = set()
    ordered: list[PageRecord] = []
    while remaining:
        progress = False
        for page_id in sorted(remaining):
            record = remaining[page_id]
            if record.parent_id is None or record.parent_id in placed:
                ordered.append(record)
                placed.add(page_id)
                del remaining[page_id]
                progress = True
        if not progress:  # pragma: no cover - 结构错误已在 save 开头拒绝
            raise AdapterRejected(
                "invalid_tree",
                f"页面父链无法拓扑排序（环或悬空父）：{sorted(remaining)}",
            )
    return ordered


def _file_rows(model: Any) -> list[tuple[FileRecord, int]]:
    """文件 + 所属页内的排列序号（file_order 由 owner 的 file_ids 派生）。"""

    positions: dict[str, int] = {}
    for page in model.pages.values():
        for index, file_id in enumerate(page.file_ids):
            positions[file_id] = index
    rows: list[tuple[FileRecord, int]] = []
    for file_id in sorted(model.files):
        record = model.files[file_id]
        if file_id not in positions:  # pragma: no cover - invariants 已拒绝
            raise AdapterRejected(
                "invalid_tree",
                f"File 未在 owner 的 file_ids 中列出：{file_id}",
                object_id=file_id,
            )
        rows.append((record, positions[file_id]))
    return rows


def _alias_rows(model: Any) -> list[tuple[str, str, str, str]]:
    """语义合表 → aliases 行：独立 AliasRecord + Page 自带别名（Space scope）。"""

    rows: dict[tuple[str, str], tuple[str, str, str, str]] = {}
    for record in model.aliases:
        kind, ident = _split_reference(record.target)
        rows[(record.scope, record.alias)] = (record.scope, record.alias, kind, ident)
    for page in model.pages.values():
        for alias in page.aliases:
            rows[(model.space_id, alias)] = (model.space_id, alias, KIND_PAGE, page.page_id)
    return [rows[key] for key in sorted(rows)]


def _relation_row(record: RelationRecord, space_id: str) -> tuple[Any, ...]:
    source_kind, source_id = _split_reference(record.source)
    target_kind, target_id = _split_reference(record.target)
    return (
        space_id,
        record.relation_id,
        source_kind,
        source_id,
        target_kind,
        target_id,
        record.type,
        record.anchor,
    )


# ---------------------------------------------------------------------------
# 修订（P13-4：内容派生）
# ---------------------------------------------------------------------------


def _dump_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _body_canonical(record: PageRecord) -> Any:
    if isinstance(record.content, ast.Document):
        return ast.document_to_dict(record.content)
    return record.content


def _body_text(record: PageRecord) -> str:
    """Plain = 原 Markdown 文本；Rich = AST 的规范 JSON（键排序 + 紧凑）。"""

    if record.content_profile == PROFILE_RICH:
        if not isinstance(record.content, ast.Document):
            raise AdapterRejected(
                "invalid_tree",
                f"rich 页正文必须是 ast.Document：{record.page_id}",
                object_id=record.page_id,
            )
        return _dump_json(ast.document_to_dict(record.content)).decode("utf-8")
    return str(record.content)


def _page_revision(record: PageRecord) -> str:
    payload = {
        "page_id": record.page_id,
        "parent_id": record.parent_id,
        "order": record.order,
        "title": record.title,
        "content_profile": record.content_profile,
        "body": _body_canonical(record),
        "file_ids": list(record.file_ids),
        "generated": bool(record.generated),
    }
    digest = hashlib.sha256(_dump_json(payload)).hexdigest()
    return f"rev-{digest[:16]}"


def _space_revision(
    pages: Iterable[PageRecord],
    relations: Sequence[RelationRecord],
    aliases: Sequence[AliasRecord],
) -> str:
    digest = hashlib.sha256()
    for record in sorted(pages, key=lambda item: item.page_id):
        digest.update(record.page_id.encode("utf-8"))
        digest.update(b"\0")
        digest.update(record.revision.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(record.parent_id).encode("utf-8"))
        digest.update(b"\0")
        digest.update(record.order.encode("utf-8"))
        digest.update(b"\0")
    for relation in sorted(relations, key=lambda item: item.relation_id):
        digest.update(_dump_json(relation.to_dict()))
        digest.update(b"\0")
    for alias in sorted(aliases, key=lambda item: (item.scope, item.alias, item.target)):
        digest.update(_dump_json(alias.to_dict()))
        digest.update(b"\0")
    return f"rev-{digest.hexdigest()[:16]}"


# ---------------------------------------------------------------------------
# 引用编码（page:/file:/block:/外部地址 → kind + id）
# ---------------------------------------------------------------------------


def _split_reference(value: str) -> tuple[str, str]:
    ref = parse_reference(value)
    if ref.kind == KIND_EXTERNAL:
        return ref.kind, ref.value
    if ref.kind == KIND_BLOCK:
        return ref.kind, f"{ref.page_id}:{ref.block_id}"
    return ref.kind, str(ref.id)


def _join_reference(kind: str, ident: str) -> str:
    if not kind or not ident:
        raise ValueError(f"关系端点编码缺字段：kind={kind!r} id={ident!r}")
    if kind == KIND_EXTERNAL:
        return ident
    if kind in (KIND_PAGE, KIND_FILE, KIND_BLOCK):
        return f"{kind}:{ident}"
    raise ValueError(f"未知端点类型：{kind!r}")


__all__ = [
    "ADAPTER_KIND",
    "CONSISTENCY_CAPABILITY",
    "LOGICAL_WRITE_OPS",
    "MODEL_TABLES",
    "READABLE_IMPLEMENTED",
    "READABLE_OPS",
    "READABLE_PLANNED",
    "WRITE_TRANSACTION_ATOMIC",
    "inspect",
    "load_space",
    "load_space_model",
    "read_blob",
    "read_blob_map",
    "save_space",
]

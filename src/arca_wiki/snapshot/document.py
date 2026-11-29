"""`arca-wiki/snapshot/v1` 快照文档 + `wiki-snapshot/v2` 语义投影（契约 Snapshot §1/§3）。

分工：

```text
SpaceModel ──语义投影──▶ wiki-snapshot/v2（semantics）
                          │  ├─ pages/files/relations/aliases   ← 参与语义哈希
                          │  ├─ consistency                    ← 不参与（跨宿主分别报告）
                          │  └─ coverage / degradations / unresolved ← 不参与（观测证据与诊断）
                          ▼
                       tree_hash = SHA256(JCS({space_id,root_page_id,pages,files,relations,aliases}))
                          ▼
               arca-wiki/snapshot/v1 信封 {schema, space_id, created_at, parent, trigger,
                                            semantics, semantic_hash}
                          ▼  （CAS.put(semantic_bytes(信封))）
               recovery_payload = {snapshot_document: <信封摘要>, objects: [<blob 摘要>…]}
```

**信封里没有 `recovery_payload` 字段**（P15-1，经理裁 A）：P14-3 的 `snapshot_document`
= 「信封在 CAS 里的摘要」，把该摘要写回信封内部就是自指（先算摘要才能写字段，写字段又改变
摘要）。所以：落盘字节 = 纯信封；`RecoveryPayload` 形状由 `SnapshotDocument.payload` 给出，
摘要恒等于**读到字节**的哈希，可复核。`SnapshotDocument.as_view()` 给带便利字段的视图。

**`order` 与语义哈希**（契约 §7 末段「规范化语义哈希应使用同级的相对次序；原排序键另作
诊断」）：文档的 page 条目按契约 §1 保存**字面 `order`**（诊断用）；`project_semantics`
把它换成**组内排名 `order_rank`**（同一父页下按 `(order, page_id)` 升序的名次）再进哈希。
于是「排序键重编号但先后不变」⇒ 哈希相同，「次序颠倒」⇒ 哈希不同。

**Plain 页**（契约 BlockAST §5「Snapshot 使用派生 AST」）：正文经 `convert_markdown` 派生
为 AST 再进投影；派生产生的 degradations/unresolved 登记进 semantics（`object_id` = 页 id）；
Parsed 的临时块号（`b1..bn`）**剔除**（契约 §1「临时块号不入投影」）。Rich 页的块锚点是
承诺语义，保留。

**不参与语义哈希的东西**（契约 §3 明文清单 + 本实现的口径）：
物理 token / 路径 / mtime / `revision`（P13-4 的 `rev-<hex>` 是派生修订）/ `locations` /
`locations_note` / `source_page_id` / `source_revision` / `projected` / `created_at` /
`parent` / `trigger` / `consistency` / `coverage` / `degradations` / `unresolved`。
字段清单见 `docs/snapshot-semantics.md`。
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from ..core.content import ast
from ..core.content.alias import AliasRecord
from ..core.content.file import FileRecord
from ..core.content.page import PROFILE_PLAIN, PROFILE_RICH, PageRecord
from ..core.content.relation import RelationRecord
from ..core.space.model import SpaceModel, build_space
from .canonical import loads_checked, semantic_bytes, semantic_hash, sha256_hex, tree_hash
from .errors import (
    E_SNAPSHOT_HASH,
    E_SNAPSHOT_MISSING_FIELD,
    E_SNAPSHOT_SCHEMA,
    E_SNAPSHOT_SHAPE,
    SnapshotError,
)

#: 信封 schema（01 §2.5 的快照文档）
SNAPSHOT_SCHEMA = "arca-wiki/snapshot/v1"
#: 语义投影 schema（契约 Snapshot §1）
SEMANTICS_SCHEMA = "wiki-snapshot/v2"
#: 契约 §1 的 spec_version 字面值
SPEC_VERSION = "1"

#: 三维对账维度（契约 §4 / §7）
DIMENSIONS: tuple[str, ...] = ("shelf", "content_files", "metadata")

#: 一致性三值（契约 §2）
CONSISTENCY_ATOMIC = "atomic"
CONSISTENCY_OBSERVED = "observed"
CONSISTENCY_MIXED = "mixed"
CONSISTENCY_KINDS: tuple[str, ...] = (CONSISTENCY_ATOMIC, CONSISTENCY_OBSERVED, CONSISTENCY_MIXED)

#: 业务默认触发词（01 §2.4 显式版本法：触发归上游业务，库只记词）
DEFAULT_TRIGGER = "manual"

#: 信封字段集（**精确**；多一个少一个都是 schema 错误）
ENVELOPE_KEYS: tuple[str, ...] = (
    "schema",
    "space_id",
    "created_at",
    "parent",
    "trigger",
    "semantics",
    "semantic_hash",
)

#: 语义投影字段集（契约 §1）
SEMANTICS_KEYS: tuple[str, ...] = (
    "schema",
    "space_id",
    "root_page_id",
    "spec_version",
    "consistency",
    "pages",
    "files",
    "relations",
    "aliases",
    "coverage",
    "degradations",
    "unresolved",
)

#: 文档 page 条目字段集（契约 §1「每 Page 保存 page_id、parent_id、order、title、
#: 规范化 AST 和有序 file_ids」，加 profile 以记录承诺能力）
PAGE_ENTRY_KEYS: tuple[str, ...] = (
    "page_id",
    "parent_id",
    "order",
    "title",
    "content_profile",
    "content",
    "file_ids",
)

#: File 条目字段集（契约 §1；**不保存宿主 token/路径**）
FILE_ENTRY_KEYS: tuple[str, ...] = (
    "file_id",
    "owner_page_id",
    "filename",
    "media_type",
    "size",
    "sha256",
)

#: Relation 条目字段集
RELATION_ENTRY_KEYS: tuple[str, ...] = ("relation_id", "source", "target", "type", "anchor")

#: Alias 条目字段集（按 (scope, alias) 排列，保留类型化目标）
ALIAS_ENTRY_KEYS: tuple[str, ...] = ("scope", "alias", "target")

#: 一致性给不出的证据形状（本批不采集 source_revisions，`{}` 即「未声明」）
_EMPTY_CONSISTENCY: Mapping[str, Any] = {"kind": CONSISTENCY_MIXED, "source_revisions": {}, "registry_revision": 0}


def utc_now() -> str:
    """UTC 时间戳（与 federation pin 的 `verified_at` 同口径，带 `+00:00`）。"""

    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 语义投影（逐对象）
# ---------------------------------------------------------------------------


def _strip_block_ids(node: Any) -> Any:
    """剔除块 id（Plain 解析所得只是本次解析的临时编号，契约 BlockAST §1）。"""

    if isinstance(node, dict):
        return {key: _strip_block_ids(value) for key, value in node.items() if key != "id"}
    if isinstance(node, list):
        return [_strip_block_ids(item) for item in node]
    return node


@dataclass(frozen=True)
class ContentProjection:
    """一页正文的 Portable Core 投影 + 派生诊断（契约 BlockAST §5/§7）。"""

    content: Mapping[str, Any]
    degradations: tuple[Mapping[str, Any], ...] = ()
    unresolved: tuple[str, ...] = ()


def content_projection(record: PageRecord) -> ContentProjection:
    """Page → `wiki-content/v1` 规范化 AST（Plain 走派生解析、Rich 直接取权威 AST）。"""

    if record.content_profile == PROFILE_RICH:
        if not isinstance(record.content, ast.Document):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"rich 页 {record.page_id} 的 content 不是 ast.Document：{type(record.content).__name__}",
            )
        return ContentProjection(content=ast.document_to_dict(record.content))
    if record.content_profile == PROFILE_PLAIN:
        if not isinstance(record.content, str):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"plain 页 {record.page_id} 的 content 不是 str：{type(record.content).__name__}",
            )
        result = ast.convert_markdown(record.content)
        return ContentProjection(
            content=_strip_block_ids(ast.document_to_dict(result.document)),
            degradations=tuple(
                {"kind": item.kind, "detail": item.detail, "line": item.line}
                for item in result.degradations
            ),
            unresolved=tuple(result.unresolved_references),
        )
    raise SnapshotError(
        E_SNAPSHOT_SHAPE, f"{record.page_id} 的 content_profile 未知：{record.content_profile!r}"
    )


def page_entry(record: PageRecord, projection: ContentProjection | None = None) -> dict[str, Any]:
    """文档 page 条目（契约 §1 字段集，含**字面 order**）。"""

    if projection is None:
        projection = content_projection(record)
    return {
        "page_id": record.page_id,
        "parent_id": record.parent_id,
        "order": record.order,
        "title": record.title,
        "content_profile": record.content_profile,
        "content": dict(projection.content),
        "file_ids": list(record.file_ids),
    }


def file_entry(record: FileRecord) -> dict[str, Any]:
    """文档 file 条目（契约 §1：**不保存宿主 token/路径/修订**）。"""

    return {
        "file_id": record.file_id,
        "owner_page_id": record.owner_page_id,
        "filename": record.filename,
        "media_type": record.media_type,
        "size": int(record.size),
        "sha256": record.sha256,
    }


def relation_entry(record: RelationRecord) -> dict[str, Any]:
    return {
        "relation_id": record.relation_id,
        "source": record.source,
        "target": record.target,
        "type": record.type,
        "anchor": record.anchor,
    }


def alias_entries(model: SpaceModel) -> list[dict[str, Any]]:
    """别名表：独立 `AliasRecord` + Page 自带 `aliases`（按 Space scope 计，D6）合表。

    契约 §1「aliases 按 (scope,alias) 排列，保留类型化目标」——两种物理来源
    （`.wiki/aliases.json` 与 `page.json.aliases`，P13-2）在语义层合成**一张表**，
    否则同一「旧名解析」事实会因物理住址不同而被算成两种语义。
    """

    seen: dict[tuple[str, str, str], None] = {}
    for record in model.aliases:
        seen.setdefault((record.scope, record.alias, record.target), None)
    for record in model.pages.values():
        for name in record.aliases:
            seen.setdefault((model.space_id, name, f"page:{record.page_id}"), None)
    return [
        {"scope": scope, "alias": alias, "target": target}
        for scope, alias, target in sorted(seen)
    ]


def _order_ranks(entries: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """同级组内排名：同一 parent 下按 `(order, page_id)` 升序的名次（契约 §7）。"""

    groups: dict[Any, list[Mapping[str, Any]]] = {}
    for entry in entries:
        groups.setdefault(entry.get("parent_id"), []).append(entry)
    ranks: dict[str, int] = {}
    for group in groups.values():
        ordered = sorted(group, key=lambda item: (str(item.get("order") or ""), str(item.get("page_id") or "")))
        for index, item in enumerate(ordered):
            ranks[str(item.get("page_id"))] = index
    return ranks


# ---------------------------------------------------------------------------
# 语义投影（整树）
# ---------------------------------------------------------------------------


def _default_coverage() -> dict[str, Any]:
    """本批的诚实声明：三个维度都请求观察，且没有证实不到的（P15-3）。

    `unobserved` 机制（{对象或集合范围, 字段, 原因码}）在 P1.7 互操作才用；现在恒为空。
    """

    return {"requested": list(DIMENSIONS), "unobserved": []}


def _normalize_consistency(consistency: Mapping[str, Any] | str | None) -> dict[str, Any]:
    if consistency is None:
        return dict(_EMPTY_CONSISTENCY)
    if isinstance(consistency, str):
        consistency = {"kind": consistency}
    if not isinstance(consistency, Mapping):
        raise SnapshotError(
            E_SNAPSHOT_SHAPE, f"consistency 必须是映射或等级字符串：{type(consistency).__name__}"
        )
    kind = consistency.get("kind")
    if kind not in CONSISTENCY_KINDS:
        raise SnapshotError(
            E_SNAPSHOT_SHAPE, f"consistency.kind 必须是 {CONSISTENCY_KINDS} 之一：{kind!r}"
        )
    return {
        "kind": kind,
        "source_revisions": dict(consistency.get("source_revisions") or {}),
        "registry_revision": int(consistency.get("registry_revision") or 0),
    }


def _normalize_coverage(coverage: Mapping[str, Any] | None) -> dict[str, Any]:
    if coverage is None:
        return _default_coverage()
    if not isinstance(coverage, Mapping):
        raise SnapshotError(
            E_SNAPSHOT_SHAPE, f"coverage 必须是映射：{type(coverage).__name__}"
        )
    requested = coverage.get("requested")
    unobserved = coverage.get("unobserved")
    if not isinstance(requested, (list, tuple)) or not isinstance(unobserved, (list, tuple)):
        raise SnapshotError(
            E_SNAPSHOT_SHAPE, "coverage 形状必须是 {requested: [...], unobserved: [...]}"
        )
    return {"requested": [str(item) for item in requested], "unobserved": [dict(item) if isinstance(item, Mapping) else item for item in unobserved]}


def snapshot_semantics(
    model: SpaceModel,
    *,
    consistency: Mapping[str, Any] | str | None = None,
    coverage: Mapping[str, Any] | None = None,
    degradations: Iterable[Mapping[str, Any]] = (),
    unresolved: Iterable[Any] = (),
) -> dict[str, Any]:
    """SpaceModel → `wiki-snapshot/v2`（契约 §1 全文字段 + 排序规则）。

    排序：pages 按 page_id 字典序 / files 按 file_id / relations 按 relation_id /
    aliases 按 (scope, alias, target)。数组顺序是**语义**（对象顺序），不是装饰。
    """

    pages: list[dict[str, Any]] = []
    derived: list[dict[str, Any]] = []
    unresolved_refs: list[Any] = []
    for record in sorted(model.pages.values(), key=lambda item: item.page_id):
        projection = content_projection(record)
        pages.append(page_entry(record, projection))
        for item in projection.degradations:
            derived.append({**dict(item), "object_id": record.page_id})
        for reference in projection.unresolved:
            unresolved_refs.append({"page_id": record.page_id, "reference": reference})

    files = [file_entry(record) for record in sorted(model.files.values(), key=lambda item: item.file_id)]
    relations = [
        relation_entry(record) for record in sorted(model.relations, key=lambda item: item.relation_id)
    ]

    return {
        "schema": SEMANTICS_SCHEMA,
        "space_id": model.space_id,
        "root_page_id": model.root_page_id,
        "spec_version": SPEC_VERSION,
        "consistency": _normalize_consistency(consistency),
        "pages": pages,
        "files": files,
        "relations": relations,
        "aliases": alias_entries(model),
        "coverage": _normalize_coverage(coverage),
        "degradations": [*derived, *(dict(item) for item in degradations)],
        "unresolved": [*unresolved_refs, *(item for item in unresolved)],
    }


def _require_keys(entry: Mapping[str, Any], keys: Sequence[str], label: str) -> None:
    actual = set(entry)
    if actual != set(keys):
        raise SnapshotError(
            E_SNAPSHOT_SHAPE,
            f"{label} 字段集必须是 {sorted(keys)}，实际 {sorted(actual)}",
        )


def project_semantics(semantics: Mapping[str, Any]) -> dict[str, Any]:
    """`wiki-snapshot/v2` → `tree_hash` 的输入（契约 §3 的**精确六键**）。

    - pages：字面 `order` 换成组内排名 `order_rank`（契约 §7）；条目本身按 page_id 排序；
    - 其余四个数组按契约 §1 的排序规则重排（外部导入的文档可能乱序，投影不给歧义）；
    - 任何条目字段集不符即报错（fail-closed：多一个字段不得悄悄参与哈希）。

    这是**从文档复算哈希**的唯一入口：`semantic_hash(doc)` 必等于文档里的 `semantic_hash`。
    """

    if not isinstance(semantics, Mapping):
        raise SnapshotError(E_SNAPSHOT_SHAPE, f"semantics 必须是映射：{type(semantics).__name__}")
    schema = semantics.get("schema")
    if schema != SEMANTICS_SCHEMA:
        raise SnapshotError(E_SNAPSHOT_SCHEMA, f"semantics.schema 必须是 {SEMANTICS_SCHEMA}，实际 {schema!r}")
    missing = [key for key in ("space_id", "root_page_id", "pages", "files", "relations", "aliases") if key not in semantics]
    if missing:
        raise SnapshotError(E_SNAPSHOT_MISSING_FIELD, f"semantics 缺少字段：{missing}")

    raw_pages = list(semantics["pages"] or ())
    for entry in raw_pages:
        if not isinstance(entry, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "pages 条目必须是映射")
        _require_keys(entry, PAGE_ENTRY_KEYS, f"page {entry.get('page_id')!r}")
    ranks = _order_ranks(raw_pages)

    pages: list[dict[str, Any]] = []
    for entry in sorted(raw_pages, key=lambda item: str(item["page_id"])):
        page_id = str(entry["page_id"])
        content = entry["content"]
        if not isinstance(content, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, f"page {page_id} 的 content 必须是映射")
        if content.get("schema") != ast.CONTENT_SCHEMA:
            raise SnapshotError(
                E_SNAPSHOT_SCHEMA,
                f"page {page_id} 的 content.schema 必须是 {ast.CONTENT_SCHEMA}，实际 {content.get('schema')!r}",
            )
        pages.append(
            {
                "page_id": page_id,
                "parent_id": entry["parent_id"],
                "order_rank": ranks[page_id],
                "title": entry["title"],
                "content_profile": entry["content_profile"],
                "content": dict(content),
                "file_ids": list(entry["file_ids"] or ()),
            }
        )

    files: list[dict[str, Any]] = []
    for entry in semantics["files"] or ():
        if not isinstance(entry, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "files 条目必须是映射")
        _require_keys(entry, FILE_ENTRY_KEYS, f"file {entry.get('file_id')!r}")
        files.append({key: entry[key] for key in FILE_ENTRY_KEYS})
    files.sort(key=lambda item: str(item["file_id"]))

    relations: list[dict[str, Any]] = []
    for entry in semantics["relations"] or ():
        if not isinstance(entry, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "relations 条目必须是映射")
        _require_keys(entry, RELATION_ENTRY_KEYS, f"relation {entry.get('relation_id')!r}")
        relations.append({key: entry[key] for key in RELATION_ENTRY_KEYS})
    relations.sort(key=lambda item: str(item["relation_id"]))

    aliases: list[dict[str, Any]] = []
    for entry in semantics["aliases"] or ():
        if not isinstance(entry, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "aliases 条目必须是映射")
        _require_keys(entry, ALIAS_ENTRY_KEYS, f"alias {entry.get('alias')!r}")
        aliases.append({key: entry[key] for key in ALIAS_ENTRY_KEYS})
    aliases.sort(key=lambda item: (str(item["scope"]), str(item["alias"]), str(item["target"])))

    return {
        "space_id": semantics["space_id"],
        "root_page_id": semantics["root_page_id"],
        "pages": pages,
        "files": files,
        "relations": relations,
        "aliases": aliases,
    }


def semantic_hash_of(semantics: Mapping[str, Any]) -> str:
    """语义投影的 `tree_hash`（契约 §3）。"""

    return tree_hash(project_semantics(semantics))


def objects_of(semantics: Mapping[str, Any]) -> tuple[str, ...]:
    """`recovery_payload.objects`：按文件顺序保序去重的字节摘要（P14-3）。

    File 的 `sha256` 就是它字节在 CAS 里的摘要（P13-4 派生修订同源），所以快照动作
    「内容按 sha256 入池」= 把这些 blob put 进池；账本行只需登记它们让 GC 有根。
    """

    seen: dict[str, None] = {}
    for entry in semantics.get("files") or ():
        digest = entry.get("sha256")
        if isinstance(digest, str):
            seen.setdefault(digest, None)
    return tuple(seen)


# ---------------------------------------------------------------------------
# 快照文档
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SnapshotDocument:
    """一次快照的产物（信封 + 摘要 + 可入账本的恢复载荷）。

    - `document`：**落盘字节**的等价映射（`ENVELOPE_KEYS`，无 `recovery_payload`）；
    - `document_bytes` / `document_digest`：`semantic_bytes(document)` 及其 SHA-256；
    - `semantic_hash`：语义投影的 `tree_hash`（与文档自身摘要**分开**，01 §2.5）；
    - `objects`：blob 摘要清单（保序去重）；
    - `payload`：P14-3 的 `{snapshot_document, objects}`，可直接喂
      `ledger.append_snapshot(..., recovery_payload=RecoveryPayload(**payload))`。
    """

    document: Mapping[str, Any]
    semantic_hash: str
    objects: tuple[str, ...]
    document_bytes: bytes
    document_digest: str

    # -- 便捷读取 ----------------------------------------------------------
    @property
    def schema(self) -> str:
        return str(self.document["schema"])

    @property
    def semantics(self) -> Mapping[str, Any]:
        return self.document["semantics"]

    @property
    def space_id(self) -> str:
        return str(self.document["space_id"])

    @property
    def snap_id(self) -> str:
        """`snap_<摘要前 16>`（tech-deep-dive §1.3 的建议形态，账本 `snap_id` 正则可容纳）。"""

        return f"snap_{self.document_digest[:16]}"

    # -- 形状 --------------------------------------------------------------
    def payload(self) -> dict[str, Any]:
        """P14-3 恢复载荷（键集**精确** `{snapshot_document, objects}`）。"""

        return {"snapshot_document": self.document_digest, "objects": list(self.objects)}

    def to_dict(self) -> dict[str, Any]:
        """落盘文档的映射形态（与 `document_bytes` 等价，不含便利字段）。"""

        return dict(self.document)

    def as_view(self) -> dict[str, Any]:
        """带 `recovery_payload` 便利字段的**视图**（不落盘，仅人读/调试）。"""

        view = dict(self.document)
        view["recovery_payload"] = self.payload()
        return view

    # -- 读回 --------------------------------------------------------------
    @classmethod
    def from_bytes(cls, data: bytes, *, verify: bool = True) -> "SnapshotDocument":
        """从 CAS 字节重建（校验 schema/字段集/摘要），供链回读与导入复核。"""

        payload = loads_checked(data)
        if not isinstance(payload, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "快照文档必须是 JSON 对象")
        return cls.from_mapping(payload, verify=verify)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any], *, verify: bool = True) -> "SnapshotDocument":
        if not isinstance(payload, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, f"快照文档必须是映射：{type(payload).__name__}")
        schema = payload.get("schema")
        if schema != SNAPSHOT_SCHEMA:
            raise SnapshotError(
                E_SNAPSHOT_SCHEMA, f"快照文档 schema 必须是 {SNAPSHOT_SCHEMA}，实际 {schema!r}"
            )
        _require_keys(payload, ENVELOPE_KEYS, "snapshot document")
        semantics = payload["semantics"]
        if not isinstance(semantics, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "semantics 必须是映射")
        if semantics.get("space_id") != payload["space_id"]:
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"信封 space_id={payload['space_id']!r} 与 semantics.space_id="
                f"{semantics.get('space_id')!r} 不一致",
            )
        raw_hash = payload["semantic_hash"]
        computed = semantic_hash_of(semantics)
        if verify and raw_hash != computed:
            raise SnapshotError(
                E_SNAPSHOT_HASH,
                f"文档 semantic_hash={raw_hash!r} 与复算 {computed!r} 不一致（语义投影被改动）",
            )
        data = semantic_bytes(payload)
        return cls(
            document=dict(payload),
            semantic_hash=raw_hash if verify else computed,
            objects=objects_of(semantics),
            document_bytes=data,
            document_digest=sha256_hex(data),
        )


def snapshot_document(
    model: SpaceModel,
    *,
    parent: str | None = None,
    trigger: str = DEFAULT_TRIGGER,
    created_at: str | None = None,
    consistency: Mapping[str, Any] | str | None = None,
    coverage: Mapping[str, Any] | None = None,
    degradations: Iterable[Mapping[str, Any]] = (),
    unresolved: Iterable[Any] = (),
) -> SnapshotDocument:
    """SpaceModel → 快照文档（契约 §1 + 01 §2.5 的信封）。

    `parent` / `trigger` / `created_at` / `consistency` / `coverage` / 诊断**都不进**
    `semantic_hash`：链上位置与观测证据不是语义内容（契约 §1 明文）。同一语义在不同时刻
    打两次快照，`semantic_hash` 相同、`document_digest` 不同——这正是「语义哈希与快照
    自身哈希分开」的可观察形态。
    """

    if not isinstance(model, SpaceModel):
        raise SnapshotError(E_SNAPSHOT_SHAPE, f"snapshot_document 需要 SpaceModel：{type(model).__name__}")
    semantics = snapshot_semantics(
        model,
        consistency=consistency,
        coverage=coverage,
        degradations=degradations,
        unresolved=unresolved,
    )
    computed = semantic_hash_of(semantics)
    document: dict[str, Any] = {
        "schema": SNAPSHOT_SCHEMA,
        "space_id": model.space_id,
        "created_at": created_at or utc_now(),
        "parent": parent,
        "trigger": trigger,
        "semantics": semantics,
        "semantic_hash": computed,
    }
    data = semantic_bytes(document)
    return SnapshotDocument(
        document=document,
        semantic_hash=computed,
        objects=objects_of(semantics),
        document_bytes=data,
        document_digest=sha256_hex(data),
    )


# ---------------------------------------------------------------------------
# 语义还原（本批只做「语义可重建」；restore 的 CLI 面归 P1.6）
# ---------------------------------------------------------------------------


def model_from_semantics(semantics: Mapping[str, Any]) -> SpaceModel:
    """从语义投影重建 `SpaceModel`（**只重建语义**，不碰物理世界）。

    口径（契约 BlockAST §5 + 本批边界）：

    - 每页正文还原为 `rich-block/v1` + 投影里的 AST。Plain 页在快照里只有**派生 AST**
      （正文权威 markdown 不在语义投影内），因此还原后以 rich 承载同一 AST——这是
      **能力升级而非内容损失**，`diff` 会在 metadata 维报 `content_profile_changed`。
    - `revision` 不进语义投影（P13-4 派生修订），还原时置空串；`locations` 不可重建
      （宿主物理事实），给 `locations_note` 说明字节须按 `sha256` 从 CAS 物化。
    """

    schema = semantics.get("schema")
    if schema != SEMANTICS_SCHEMA:
        raise SnapshotError(E_SNAPSHOT_SCHEMA, f"semantics.schema 必须是 {SEMANTICS_SCHEMA}，实际 {schema!r}")

    pages: list[PageRecord] = []
    for entry in semantics.get("pages") or ():
        document = ast.document_from_dict(entry["content"])
        pages.append(
            PageRecord(
                page_id=str(entry["page_id"]),
                parent_id=entry["parent_id"],
                order=str(entry["order"]),
                title=str(entry["title"]),
                content_profile=PROFILE_RICH,
                content=document,
                file_ids=tuple(entry.get("file_ids") or ()),
                aliases=(),
                revision="",
            )
        )
    files = [
        FileRecord(
            file_id=str(entry["file_id"]),
            owner_page_id=str(entry["owner_page_id"]),
            filename=str(entry["filename"]),
            media_type=str(entry["media_type"]),
            size=int(entry["size"]),
            sha256=str(entry["sha256"]),
            locations=(),
            revision="",
            locations_note="snapshot 还原：字节按 sha256 从 CAS 物化",
        )
        for entry in semantics.get("files") or ()
    ]
    relations = [
        RelationRecord(
            relation_id=str(entry["relation_id"]),
            source=str(entry["source"]),
            target=str(entry["target"]),
            type=str(entry["type"]),
            anchor=entry.get("anchor"),
        )
        for entry in semantics.get("relations") or ()
    ]
    aliases = [
        AliasRecord(scope=str(entry["scope"]), alias=str(entry["alias"]), target=str(entry["target"]))
        for entry in semantics.get("aliases") or ()
    ]
    return build_space(
        str(semantics["space_id"]),
        str(semantics["root_page_id"]),
        pages,
        files=files,
        relations=relations,
        aliases=aliases,
        revision="",
    )


__all__ = [
    "ALIAS_ENTRY_KEYS",
    "CONSISTENCY_ATOMIC",
    "CONSISTENCY_KINDS",
    "CONSISTENCY_MIXED",
    "CONSISTENCY_OBSERVED",
    "DEFAULT_TRIGGER",
    "DIMENSIONS",
    "ENVELOPE_KEYS",
    "FILE_ENTRY_KEYS",
    "PAGE_ENTRY_KEYS",
    "PROFILE_PLAIN",
    "PROFILE_RICH",
    "RELATION_ENTRY_KEYS",
    "SEMANTICS_KEYS",
    "SEMANTICS_SCHEMA",
    "SNAPSHOT_SCHEMA",
    "SPEC_VERSION",
    "ContentProjection",
    "SnapshotDocument",
    "alias_entries",
    "content_projection",
    "file_entry",
    "model_from_semantics",
    "objects_of",
    "page_entry",
    "project_semantics",
    "relation_entry",
    "semantic_hash_of",
    "snapshot_document",
    "snapshot_semantics",
    "utc_now",
]

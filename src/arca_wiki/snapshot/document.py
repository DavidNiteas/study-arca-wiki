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

import copy
import datetime
import re
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping, Sequence

from ..core.content import ast
from ..core.content.alias import AliasRecord
from ..core.content.file import FileRecord
from ..core.content.page import PROFILE_PLAIN, PROFILE_RICH, PageRecord
from ..core.content.relation import (
    KIND_BLOCK,
    KIND_FILE,
    KIND_PAGE,
    RelationRecord,
    parse_reference,
)
from ..core.errors import SEVERITY_UNRESOLVED, InvalidReference, Violation, errors
from ..core.space.invariants import validate_space
from ..core.space.model import SpaceModel, build_space, descendants
from .canonical import canonical_json, loads_checked, semantic_bytes, sha256_hex, tree_hash
from .errors import (
    E_INVALID_TREE,
    E_SNAPSHOT_EXTENSION,
    E_SNAPSHOT_HASH,
    E_SNAPSHOT_MISSING_FIELD,
    E_SNAPSHOT_SCHEMA,
    E_SNAPSHOT_SHAPE,
    CanonicalError,
    SnapshotError,
)

#: 信封 schema（01 §2.5 的快照文档）
SNAPSHOT_SCHEMA = "arca-wiki/snapshot/v1"
#: 语义投影 schema（契约 Snapshot §1）
SEMANTICS_SCHEMA = "wiki-snapshot/v2"
#: 契约 §1 的 spec_version 字面值
SPEC_VERSION = "1"

#: 快照 scope（P1.10 R1）：`full` = 全 Space；`subtree:<page_id>` = 只冻结该 Page 子树
SCOPE_FULL = "full"
SCOPE_SUBTREE_PREFIX = "subtree:"
SCOPE_RE = re.compile(r"^(?:full|subtree:[A-Za-z0-9][A-Za-z0-9_.:-]{0,63})$")


def subtree_scope(page_id: str) -> str:
    """子树 scope 字面值（`subtree:<page_id>`）。"""

    return f"{SCOPE_SUBTREE_PREFIX}{page_id}"


def normalize_scope(scope: str | None) -> str:
    """scope 形态校验（默认 full）；非法即 `SnapshotError`。"""

    value = SCOPE_FULL if scope in (None, "") else str(scope)
    if not SCOPE_RE.match(value):
        raise SnapshotError(
            E_SNAPSHOT_SHAPE, f"scope 必须是 full 或 subtree:<page_id>：{value!r}"
        )
    return value


def scope_page_id(scope: str) -> str | None:
    """`subtree:<page_id>` → page_id；`full` → None。"""

    value = normalize_scope(scope)
    if value == SCOPE_FULL:
        return None
    return value[len(SCOPE_SUBTREE_PREFIX) :]

#: 三维对账维度（契约 §4 / §7）
DIMENSIONS: tuple[str, ...] = ("shelf", "content_files", "metadata")

#: 一致性三值（契约 §2）
CONSISTENCY_ATOMIC = "atomic"
CONSISTENCY_OBSERVED = "observed"
CONSISTENCY_MIXED = "mixed"
CONSISTENCY_KINDS: tuple[str, ...] = (CONSISTENCY_ATOMIC, CONSISTENCY_OBSERVED, CONSISTENCY_MIXED)

#: 业务默认触发词（01 §2.4 显式版本法：触发归上游业务，库只记词）
DEFAULT_TRIGGER = "manual"

#: `semantics.unresolved` 的两种形状（P15-20）：统一用 `kind` 区分，消费方不必猜字段名
#:
#: - `derived_reference`：Plain 派生解析时未解析的逻辑引用
#:   `{kind, page_id, reference}`（BlockAST §7 的 `unresolved_references`）；
#: - `structural`：`validate_space` 的 unresolved 级 Violation（Relation 端点/alias 目标悬空）
#:   `{kind, object_id, code, detail}`（契约 Adapter §2「不可读不等于不存在」）。
UNRESOLVED_DERIVED_REFERENCE = "derived_reference"
UNRESOLVED_STRUCTURAL = "structural"
UNRESOLVED_KINDS: tuple[str, ...] = (UNRESOLVED_DERIVED_REFERENCE, UNRESOLVED_STRUCTURAL)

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
    "extensions",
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

#: Native Extension 条目字段集（P15-15：**不**进 `tree_hash`，单列 extension_hash）
#:
#: - `path`：块在页 AST 里的 JSON-pointer 路径（`/blocks/0/children/1`），保留块序位置；
#: - `block_id`：Rich 块的稳定锚点 id（Plain 解析所得是临时编号，恒为 `null`）——契约 §3
#:   「受承诺的 Rich 锚点不可剔除」：不存它，指向 `block:<page>:<id>` 的引用往返即断（R1 回归）；
#: - `payload`：宿主数据的**JCS 文本**（不是映射）——语义投影禁浮点，而宿主 payload
#:   可能含浮点；转成规范化文本既保真又不把浮点带进文档数值空间；
#: - `extension_hash`：`SHA256(JCS({extension_type, native_version, payload}))`（契约 §3）。
EXTENSION_ENTRY_KEYS: tuple[str, ...] = (
    "page_id",
    "path",
    "block_id",
    "extension_type",
    "native_version",
    "payload",
    "extension_hash",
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

#: `wiki-content/v1` 里承载**块数组**的键（扩展 path 只能落在这些数组里）。
#: `inlines` / `caption` 承载 inline，`rows` 承载行×单元格——都不是块数组（R2）。
BLOCK_ARRAY_KEYS: tuple[str, ...] = ("blocks", "children", "items")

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
    """一页正文的 Portable Core 投影 + 扩展单列 + 派生诊断（契约 BlockAST §5/§7）。"""

    content: Mapping[str, Any]
    extensions: tuple[Mapping[str, Any], ...] = ()
    degradations: tuple[Mapping[str, Any], ...] = ()
    unresolved: tuple[str, ...] = ()


def _extension_record(
    extension_type: str,
    native_version: str,
    payload: Any,
    *,
    path: str,
    block_id: str | None = None,
) -> dict[str, Any]:
    """一条单列扩展记录（契约 §3「Native Extension 单独形成 extension_hash」）。

    payload 用 `canonical_json`（JCS，允许浮点）——它是宿主数据，不是语义投影；
    越界整数/非有限浮点/孤立代理/不可 JSON 化的类型仍由 JCS 拒绝（fail-closed，不静默丢）。

    `block_id` 原样保留：Rich 的块锚点是**承诺语义**（契约 §3 / BlockAST §1），
    指向 `block:<page_id>:<block_id>` 的 Relation 必须能在还原后照旧解析。
    """

    try:
        payload_text = canonical_json(payload).decode("utf-8")
        digest = sha256_hex(
            canonical_json(
                {
                    "extension_type": extension_type,
                    "native_version": native_version,
                    "payload": payload,
                }
            )
        )
    except CanonicalError as exc:
        raise SnapshotError(
            E_SNAPSHOT_EXTENSION, f"Native Extension payload 不可规范化（{extension_type}）：{exc}"
        ) from exc
    return {
        "path": path,
        "block_id": block_id,
        "extension_type": extension_type,
        "native_version": native_version,
        "payload": payload_text,
        "extension_hash": digest,
    }


def _split_extensions(node: Any, path: str = "", records: list[dict[str, Any]] | None = None) -> tuple[Any, list[dict[str, Any]]]:
    """把 `native_extension` 块从 Portable Core 中剥出，按块路径单列（契约 §3 边界）。

    `path` 是 JSON-pointer 形态的块位置（`/blocks/0/children/1`），因此「扩展块的存在、
    顺序与位置」仍可从 `extensions` 复原，而 payload **不进** Portable Core 哈希。
    `fallback` 是展示用替身（BlockAST §4「不替代 canonical」），随块一起剥离、不入文档。
    """

    records = [] if records is None else records
    if isinstance(node, list):
        core: list[Any] = []
        for index, item in enumerate(node):
            child_path = f"{path}/{index}"
            if isinstance(item, Mapping) and item.get("type") == "native_extension":
                payload = item.get("payload")
                block_id = item.get("id")
                records.append(
                    _extension_record(
                        str(item.get("extension_type") or ""),
                        str(item.get("native_version") or ""),
                        {} if payload is None else payload,
                        path=child_path,
                        block_id=None if block_id is None else str(block_id),
                    )
                )
                continue
            cleaned, _ = _split_extensions(item, child_path, records)
            core.append(cleaned)
        return core, records
    if isinstance(node, Mapping):
        out: dict[str, Any] = {}
        for key, value in node.items():
            if isinstance(value, (list, Mapping)):
                cleaned, _ = _split_extensions(value, f"{path}/{key}", records)
                out[key] = cleaned
            else:
                out[key] = value
        return out, records
    return node, records


def _as_block_dict(raw: Mapping[str, Any]) -> dict[str, Any]:
    """扩展条目 → `wiki-content/v1` 的 native_extension 块（还原方向用）。

    `block_id` 回填到块的 `id`：Rich 锚点是承诺语义，往返必须保住（R1）。
    """

    block: dict[str, Any] = {"type": "native_extension"}
    block_id = raw.get("block_id")
    if block_id is not None:
        block["id"] = str(block_id)
    block["extension_type"] = raw["extension_type"]
    block["native_version"] = raw["native_version"]
    block["payload"] = loads_extension_payload(raw["payload"])
    return block


def loads_extension_payload(text: Any) -> Any:
    """把单列保存的 payload 文本读回宿主对象（JCS 文本，**允许有限浮点**）。

    与写侧同口径的严格读：重复键、`NaN`/`Infinity`、越界整数、超深嵌套一律拒绝
    （R2：宽松 `json.loads` 会把 `NaN` 读成 `float('nan')`，那是 JSON 规范外的值）。
    """

    if not isinstance(text, str):
        raise SnapshotError(E_SNAPSHOT_EXTENSION, f"扩展 payload 必须是文本：{type(text).__name__}")
    try:
        return loads_checked(text, allow_float=True)
    except CanonicalError as exc:
        raise SnapshotError(E_SNAPSHOT_EXTENSION, f"扩展 payload 不是合法 JCS 文本：{exc}") from exc


def _reference_resolver(model: SpaceModel) -> Any:
    """给 Plain 派生解析用的绑定判定（BlockAST §7 的 `resolver`）。

    只判**核心引用**（`page:` / `file:` / `block:`）是否在本 Space 内可解析；外部地址与
    其它形态一律视为「可解析」（不是核心引用，不参与 unresolved）。这样 `semantics.unresolved`
    的 `derived_reference` 形状才是真的在做事的字段，而不是永不出现的形式主义。
    """

    def resolve(reference: str) -> bool:
        if not isinstance(reference, str) or not reference.startswith(("page:", "file:", "block:")):
            return True
        try:
            parsed = parse_reference(reference)
        except InvalidReference:
            return False
        if parsed.kind == KIND_PAGE:
            return parsed.id in model.pages
        if parsed.kind == KIND_FILE:
            return parsed.id in model.files
        if parsed.kind == KIND_BLOCK:
            page = model.pages.get(parsed.page_id or "")
            if page is None:
                return False
            # P1.6 批首修：rich 页按**权威内容**判锚点（与 validate_space 同口径）。
            # 旧实现走 content_projection，而 Native Extension 块被剥进 `extensions`，
            # 于是「Plain 正文链接到 rich 扩展块锚点」被误报 unresolved。
            if page.content_profile == PROFILE_RICH and isinstance(page.content, ast.Document):
                return ast.contains_block(page.content, parsed.block_id)
            # Plain 页保持现行为：块号由派生解析临时生成，不跨编辑承诺稳定
            document = content_projection(page, model=None).content
            return any(
                block.get("id") == parsed.block_id
                for block in _iter_block_dicts(document)
            )
        return True

    return resolve


def _iter_block_dicts(content: Mapping[str, Any]) -> Any:
    """遍历 `wiki-content/v1` 字典形态里的全部块（含嵌套），用于锚点解析。"""

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            for item in node:
                yield from walk(item)
            return
        if isinstance(node, Mapping):
            if "type" in node and node.get("type") in ast.BLOCK_TYPES:
                yield node
            for value in node.values():
                yield from walk(value)

    yield from walk(content.get("blocks") or ())


def content_projection(record: PageRecord, model: SpaceModel | None = None) -> ContentProjection:
    """Page → `wiki-content/v1` 规范化 AST（Plain 走派生解析、Rich 直接取权威 AST）。

    Native Extension 块从 Portable Core 中剥出、单列进 `extensions`（P2-1 / P15-15）。
    `model` 只用于给 Plain 派生解析提供绑定判定（核心引用是否可解析，P15-20）。
    """

    if record.content_profile == PROFILE_RICH:
        if not isinstance(record.content, ast.Document):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"rich 页 {record.page_id} 的 content 不是 ast.Document：{type(record.content).__name__}",
            )
        core, extensions = _split_extensions(ast.document_to_dict(record.content))
        return ContentProjection(content=core, extensions=tuple(extensions))
    if record.content_profile == PROFILE_PLAIN:
        if not isinstance(record.content, str):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"plain 页 {record.page_id} 的 content 不是 str：{type(record.content).__name__}",
            )
        result = ast.convert_markdown(
            record.content, resolver=None if model is None else _reference_resolver(model)
        )
        core, extensions = _split_extensions(_strip_block_ids(ast.document_to_dict(result.document)))
        return ContentProjection(
            content=core,
            extensions=tuple(extensions),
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


def _reference_within(
    reference: str, page_ids: frozenset[str], file_ids: frozenset[str]
) -> bool:
    """一条 core 引用是否落在子树内（外部地址一律视为「在」——它不是子树归属问题）。"""

    try:
        parsed = parse_reference(reference)
    except InvalidReference:
        return False
    if parsed.kind == KIND_PAGE:
        return parsed.id in page_ids
    if parsed.kind == KIND_FILE:
        return parsed.id in file_ids
    if parsed.kind == KIND_BLOCK:
        return (parsed.page_id or "") in page_ids
    return True


def subtree_model(model: SpaceModel, page_id: str) -> SpaceModel:
    """把一个 `SpaceModel` 收窄成以 `page_id` 为根的**子树模型**（R1 语义投影的输入）。

    过滤口径（写明边界，不靠调用方猜）：

    - `pages`：该页 + 全部子孙（`parent_id` 派生）；
    - `files`：owner 落在子树内的文件；
    - `relations`：**两端都在子树内**（外部地址视为「在」）的关系；跨边界关系被排除
      （子树快照不替外部对象作证，也不把悬空端点带进 `unresolved`）；
    - `aliases`：目标落在子树内的独立别名；Page 自带别名随 Page 携带；
    - 子树根在收窄模型里**按根处理**（`parent_id=None`）——否则单根不变量不成立。
      这是一次有意的边界归一：子树快照描述的是「这棵子树」，不描述它挂在哪。

    `page_id` 不在模型里即 `SnapshotError`（不能对不存在的子树签发凭证）。
    """

    if page_id not in model.pages:
        raise SnapshotError(E_SNAPSHOT_SHAPE, f"子树根页不存在：{page_id!r}")
    keep_pages = frozenset(
        {page_id, *(record.page_id for record in descendants(model, page_id))}
    )
    pages: list[PageRecord] = []
    for current in keep_pages:
        record = model.pages[current]
        if current == page_id and record.parent_id is not None:
            record = replace(record, parent_id=None)
        pages.append(record)
    files = [record for record in model.files.values() if record.owner_page_id in keep_pages]
    keep_files = frozenset(record.file_id for record in files)
    relations = [
        record
        for record in model.relations
        if _reference_within(record.source, keep_pages, keep_files)
        and _reference_within(record.target, keep_pages, keep_files)
    ]
    aliases = [
        record
        for record in model.aliases
        if _reference_within(record.target, keep_pages, keep_files)
    ]
    return build_space(
        model.space_id,
        page_id,
        pages,
        files=files,
        relations=relations,
        aliases=aliases,
        revision=model.revision,
    )


_ORDER_RE = re.compile(r"^\d{6}$")



def _path_segments(path: str) -> list[Any]:
    """JSON-pointer 路径 → 段序列（`/blocks/0/children/1` → `["blocks", 0, "children", 1]`）。"""

    segments: list[Any] = []
    for part in str(path).split("/"):
        if not part:
            continue
        segments.append(int(part) if part.isdigit() else part)
    return segments


def _path_sort_key(path: str) -> tuple[tuple[int, int, str], ...]:
    """路径排序键：同一父列表内按**数字**索引升序（字符串序会把 10 排到 2 前面）。"""

    return tuple(
        (0, segment, "") if isinstance(segment, int) else (1, 0, segment)
        for segment in _path_segments(path)
    )


def _require_order(value: Any, page_id: str) -> str:
    """`order` 必须是六位非负整数字符串（契约 Page与File §2），否则拒收。"""

    if not isinstance(value, str) or not _ORDER_RE.match(value):
        raise SnapshotError(
            E_SNAPSHOT_SHAPE,
            f"页 {page_id} 的 order 必须是六位非负整数字符串：{value!r}"
            "（外来文档/手写模型常见形态外错误，不接受排序键字面值比较）",
        )
    return value


def order_ranks(entries: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """同级组内排名：同一 parent 下按 `(order, page_id)` 升序的名次（契约 §7）。

    **全仓唯一实现**（P3-6）：`document.snapshot_semantics`/`project_semantics` 与
    `diff._ranks` 都走这里，避免两份排序口径漂移。

    `order` 形态非法（整数、None、非六位串）一律 `SnapshotError`（P3-1）：
    「9」与「10」按字面比会把次序排反，而语义哈希必须反映**可观察先后**。
    """

    groups: dict[Any, list[Mapping[str, Any]]] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, f"page 条目必须是映射：{type(entry).__name__}")
        page_id = str(entry.get("page_id") or "")
        _require_order(entry.get("order"), page_id)
        groups.setdefault(entry.get("parent_id"), []).append(entry)
    ranks: dict[str, int] = {}
    for group in groups.values():
        ordered = sorted(group, key=lambda item: (str(item["order"]), str(item["page_id"])))
        for index, item in enumerate(ordered):
            ranks[str(item["page_id"])] = index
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


def validate_model_for_snapshot(model: SpaceModel) -> tuple[Violation, ...]:
    """`SpaceModel` 的快照前置校验（P2-3）：结构错误即拒收，未解析引用照实登记。

    - **error 级** Violation（单根/父悬空/环/不可达/同级 order 冲突/file_ids 悬空/
      归属不一致/重复 relation_id/同 scope alias 冲突…）→ 抛 `SnapshotError`
      （`invalid_tree` 语义：不能对一棵自相矛盾的树签发无损凭证）；
    - **unresolved 级**（Relation 端点、alias 目标指向不存在对象）→ 收集返回，由调用方
      写进快照 `unresolved`（契约 Adapter §2「不可读不等于不存在」；`diff` 侧一律 unproven）。
    """

    found = validate_space(model)
    blocking = errors(found)
    if blocking:
        detail = "; ".join(f"{item.code}: {item.message}" for item in blocking[:5])
        raise SnapshotError(
            E_INVALID_TREE,
            f"Space 结构不合法，拒绝签发快照（{len(blocking)} 项）：{detail}",
        )
    return tuple(item for item in found if item.severity == SEVERITY_UNRESOLVED)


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

    前置：`validate_model_for_snapshot`（结构错误拒收；未解析引用并入 `unresolved`）。
    扩展（Native Extension）单列进 `extensions`，**不参与** `tree_hash`（P15-15）。
    """

    for item in validate_model_for_snapshot(model):
        unresolved = (
            *unresolved,
            {
                "kind": UNRESOLVED_STRUCTURAL,
                "object_id": item.object_id,
                "code": item.code,
                "detail": item.message,
            },
        )

    pages: list[dict[str, Any]] = []
    derived: list[dict[str, Any]] = []
    unresolved_refs: list[Any] = []
    extensions: list[dict[str, Any]] = []
    for record in sorted(model.pages.values(), key=lambda item: item.page_id):
        projection = content_projection(record, model=model)
        pages.append(page_entry(record, projection))
        for item in projection.extensions:
            extensions.append({"page_id": record.page_id, **dict(item)})
        for item in projection.degradations:
            derived.append({**dict(item), "object_id": record.page_id})
        for reference in projection.unresolved:
            unresolved_refs.append(
                {
                    "kind": UNRESOLVED_DERIVED_REFERENCE,
                    "page_id": record.page_id,
                    "reference": reference,
                }
            )

    extensions.sort(key=lambda item: (item["page_id"], _path_sort_key(item["path"])))
    ordered_extensions = [{key: item[key] for key in EXTENSION_ENTRY_KEYS} for item in extensions]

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
        "extensions": ordered_extensions,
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
    ranks = order_ranks(raw_pages)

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
    def scope(self) -> str:
        """`full` 或 `subtree:<page_id>`（信封里省略 scope = full）。"""

        return str(self.document.get("scope", SCOPE_FULL))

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
        # `scope` 是 P1.10 的可选增补：缺它 = full（老快照照常读）
        allowed = set(ENVELOPE_KEYS) | {"scope"}
        actual = set(payload)
        if actual != allowed and actual != set(ENVELOPE_KEYS):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"snapshot document 字段集必须是 {sorted(ENVELOPE_KEYS)}"
                f"（子树快照可增 'scope'），实际 {sorted(actual)}",
            )
        scope = normalize_scope(payload.get("scope", SCOPE_FULL))
        semantics = payload["semantics"]
        if not isinstance(semantics, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "semantics 必须是映射")
        if semantics.get("space_id") != payload["space_id"]:
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"信封 space_id={payload['space_id']!r} 与 semantics.space_id="
                f"{semantics.get('space_id')!r} 不一致",
            )
        root_of_scope = scope_page_id(scope)
        if root_of_scope is not None and semantics.get("root_page_id") != root_of_scope:
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"scope={scope!r} 与 semantics.root_page_id={semantics.get('root_page_id')!r} "
                "不一致（子树快照的语义根必须等于子树根）",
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
    scope: str | None = None,
) -> SnapshotDocument:
    """SpaceModel → 快照文档（契约 §1 + 01 §2.5 的信封）。

    `parent` / `trigger` / `created_at` / `consistency` / `coverage` / 诊断**都不进**
    `semantic_hash`：链上位置与观测证据不是语义内容（契约 §1 明文）。同一语义在不同时刻
    打两次快照，`semantic_hash` 相同、`document_digest` 不同——这正是「语义哈希与快照
    自身哈希分开」的可观察形态。

    `scope`（P1.10 R1）：缺省 `full`（全 Space）。`subtree:<page_id>` 时先收窄为子树模型
    （见 `subtree_model`），`semantic_hash` 按**子树**计算；信封增写 `scope` 字段
    （full 省略，保持既有快照字节不变）。
    """

    if not isinstance(model, SpaceModel):
        raise SnapshotError(E_SNAPSHOT_SHAPE, f"snapshot_document 需要 SpaceModel：{type(model).__name__}")
    normalized_scope = normalize_scope(scope)
    projection_model = model
    if normalized_scope != SCOPE_FULL:
        projection_model = subtree_model(model, scope_page_id(normalized_scope) or "")
    semantics = snapshot_semantics(
        projection_model,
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
    if normalized_scope != SCOPE_FULL:
        document["scope"] = normalized_scope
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


#: 还原产物的修订占位值。`revision` 不进语义投影（P13-4 派生修订），还原时给一个
#: **非空哨兵**（记录层要求 revision 非空），它不会影响任何哈希或对账结论。
RESTORED_REVISION = "rev-snapshot"


def _navigate(content: Any, segments: Sequence[Any], raw_path: str) -> Any:
    """沿 path 段导航（fail-closed：缺键 / 越界 / 类型不符一律报错，R2）。"""

    current: Any = content
    for depth, segment in enumerate(segments):
        if isinstance(segment, int):
            if not isinstance(current, list):
                raise SnapshotError(
                    E_SNAPSHOT_SHAPE,
                    f"扩展 path 段 {depth} 期望块数组，实际 {type(current).__name__}：{raw_path!r}",
                )
            if not 0 <= segment < len(current):
                raise SnapshotError(
                    E_SNAPSHOT_SHAPE,
                    f"扩展 path 越界（第 {depth} 段索引 {segment}，长度 {len(current)}）：{raw_path!r}",
                )
            current = current[segment]
            continue
        if not isinstance(current, Mapping):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"扩展 path 段 {depth} 期望对象，实际 {type(current).__name__}：{raw_path!r}",
            )
        if segment not in current:
            raise SnapshotError(
                E_SNAPSHOT_SHAPE, f"扩展 path 含不存在的键 {segment!r}：{raw_path!r}"
            )
        current = current[segment]
    return current


def _insert_extensions(content: Mapping[str, Any], records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把单列的扩展按块路径插回 AST（还原方向；`fallback` 不入文档，BlockAST §4）。

    path 必须是「父块数组 + 插入位」：`/blocks/<i>` 或 `/blocks/<i>/items/<j>/<k>` 这类
    **块数组**（键为 `blocks` 或 `items`）的子项，插入位是**原文档里的位置**，因此允许
    `0 <= index <= len(list)`（等于 len = 追加到末尾）。越界/类型不符/缺键/指到 inline 数组
    一律 `SnapshotError`——外来文档不得靠「越界即 append」悄悄改变块序（R2）。
    """

    data = copy.deepcopy(dict(content))
    for record in sorted(records, key=lambda item: _path_sort_key(item["path"])):
        raw_path = str(record["path"])
        if not raw_path.startswith("/"):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE, f"扩展 path 必须是 JSON-pointer（以 / 开头）：{raw_path!r}"
            )
        segments = _path_segments(raw_path)
        if not segments or not isinstance(segments[-1], int):
            raise SnapshotError(E_SNAPSHOT_SHAPE, f"扩展 path 形态非法（末段必须是块索引）：{raw_path!r}")
        container_keys = [segment for segment in segments[:-1] if isinstance(segment, str)]
        if not container_keys or container_keys[-1] not in BLOCK_ARRAY_KEYS:
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"扩展 path 必须落在块数组（键 {'/'.join(BLOCK_ARRAY_KEYS)}）里，"
                f"实际最近的键 {container_keys[-1] if container_keys else None!r}：{raw_path!r}",
            )
        parent = _navigate(data, segments[:-1], raw_path)
        if not isinstance(parent, list):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE, f"扩展 path 的父容器不是块数组：{raw_path!r}"
            )
        index = int(segments[-1])
        if not 0 <= index <= len(parent):
            raise SnapshotError(
                E_SNAPSHOT_SHAPE,
                f"扩展 path 插入位越界（索引 {index}，块数 {len(parent)}）：{raw_path!r}",
            )
        parent.insert(index, _as_block_dict(record))
    return data


def model_from_semantics(semantics: Mapping[str, Any]) -> SpaceModel:
    """从语义投影重建 `SpaceModel`（**只重建语义**，不碰物理世界）。

    口径（契约 BlockAST §5 + 本批边界）：

    - 每页正文还原为 `rich-block/v1` + 投影里的 AST；Native Extension 按 `path` 插回原位
      （payload 从 JCS 文本读回；`fallback` 是展示替身，不重建）。
    - Plain 页在快照里只有**派生 AST**（正文权威 markdown 不在语义投影内），因此还原后以
      rich 承载同一 AST——这是**能力升级而非内容损失**，`diff` 按「plain→rich 预期升级」
      处理（P2-4 / P15-16）：不算元信息差异，也不阻断等价。
    - `revision` 不进语义投影（P13-4 派生修订），还原时置空串；`locations` 不可重建
      （宿主物理事实），给 `locations_note` 说明字节须按 `sha256` 从 CAS 物化；
      `projected` 同理不继承（始终 False，P15-14）。
    """

    schema = semantics.get("schema")
    if schema != SEMANTICS_SCHEMA:
        raise SnapshotError(E_SNAPSHOT_SCHEMA, f"semantics.schema 必须是 {SEMANTICS_SCHEMA}，实际 {schema!r}")

    by_page: dict[str, list[Mapping[str, Any]]] = {}
    for record in semantics.get("extensions") or ():
        if not isinstance(record, Mapping):
            raise SnapshotError(E_SNAPSHOT_SHAPE, "extensions 条目必须是映射")
        _require_keys(record, EXTENSION_ENTRY_KEYS, f"extension {record.get('path')!r}")
        by_page.setdefault(str(record["page_id"]), []).append(record)

    pages: list[PageRecord] = []
    seen_pages: set[str] = set()
    for entry in semantics.get("pages") or ():
        page_id = str(entry["page_id"])
        seen_pages.add(page_id)
        content = _insert_extensions(entry["content"], by_page.get(page_id, ()))
        pages.append(
            PageRecord(
                page_id=page_id,
                parent_id=entry["parent_id"],
                order=str(entry["order"]),
                title=str(entry["title"]),
                content_profile=PROFILE_RICH,
                content=ast.document_from_dict(content),
                file_ids=tuple(entry.get("file_ids") or ()),
                aliases=(),
                revision=RESTORED_REVISION,
            )
        )
    orphan_pages = sorted(set(by_page) - seen_pages)
    if orphan_pages:
        raise SnapshotError(
            E_SNAPSHOT_SHAPE,
            f"extensions 引用了不存在的页：{orphan_pages}（扩展不得悬空，R2 fail-closed）",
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
            revision=RESTORED_REVISION,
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
        revision=RESTORED_REVISION,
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
    "SCOPE_FULL",
    "SCOPE_RE",
    "SCOPE_SUBTREE_PREFIX",
    "SNAPSHOT_SCHEMA",
    "SPEC_VERSION",
    "ContentProjection",
    "SnapshotDocument",
    "alias_entries",
    "content_projection",
    "file_entry",
    "model_from_semantics",
    "normalize_scope",
    "objects_of",
    "page_entry",
    "project_semantics",
    "relation_entry",
    "scope_page_id",
    "semantic_hash_of",
    "snapshot_document",
    "snapshot_semantics",
    "subtree_model",
    "subtree_scope",
    "utc_now",
]

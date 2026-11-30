"""`wiki-diff/v1` 三维对账（契约 Snapshot §4/§6/§7）。

三件事必须同时成立才算等价（契约 §4 的 equivalent 条件逐条落码）：

| 维度 | 比什么 | 落在哪个列表 |
|---|---|---|
| `shelf` 书架 | space/root、PageId、parent、同级相对次序（**排名**不是字面 order）、文件归属、独立导航关系 | `structure_diff` / `relation_diff` |
| `content_files` 内容与文件 | Portable Core AST、有序 `file_ids`、文件名/类型/长度/字节哈希 | `content_diff` / `file_diff` |
| `metadata` 承诺元信息 | 标题、`content_profile`（承诺的可承诺能力）、别名（scope + 解析目标） | `metadata_diff` |

外加：**无未预期降级**（`unexpected_degradations`）、**无未解析核心引用**、
**两个快照均非 mixed**（`consistency_warnings`）。任一分项未证明时不得报整体等价（§7）。

## 为什么多了 `metadata_diff` 与 `expected_degradations`

契约 §4 的输出原先只列六个列表：既没有 metadata 的归属列表（而 §7 要求「报告分开给出书架、
内容/文件与承诺元信息三项结论」），也没有承载「已声明的预期损失」的字段（而正文要求「必须在
expected_degradations 中逐项声明」）。两处都已按治理「取代关系」**修订归档契约**（P15-13 / P15-19b）：
新增 `metadata_diff` 与 `expected_degradations`。每个条目都带 `dimension` 标签，消费方可按维度
过滤而不必猜列表。

`expected_degradations` 与 `unexpected_degradations` 成对：前者是双方已逐项声明的预期损失
（Native Extension 能力差异、plain→rich 能力升级），**可见但不阻断**等价；后者是未声明的损失，
阻断等价。

## 维度结论怎么来

- `different`：该维度有实测差异条目；
- `unproven`：该维度在 `coverage.unobserved` 里被声明未观察（含「旧样本没有 coverage
  声明」——契约 §1「未独立证实的维度一律 unproven」）；
- `equal`：既无差异、也无未证明。
- `overall` 取最坏：有 `different` → different；否则有 unproven / mixed / 未声明降级 /
  未解析引用 → unproven；否则 equal。`equivalent = (overall == "equal")`。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from .canonical import semantic_bytes, sha256_hex
from .document import (
    CONSISTENCY_ATOMIC,
    CONSISTENCY_MIXED,
    CONSISTENCY_OBSERVED,
    DIMENSIONS,
    PROFILE_PLAIN,
    PROFILE_RICH,
    SCOPE_FULL,
    SEMANTICS_SCHEMA,
    SNAPSHOT_SCHEMA,
    SnapshotDocument,
    order_ranks,
)
from .errors import E_DIFF_INPUT, E_SNAPSHOT_SCHEMA, SnapshotError

DIFF_SCHEMA = "wiki-diff/v1"

EQUAL = "equal"
DIFFERENT = "different"
UNPROVEN = "unproven"

DIMENSION_SHELF = "shelf"
DIMENSION_CONTENT = "content_files"
DIMENSION_METADATA = "metadata"

_NON_PROVING_KINDS = (CONSISTENCY_MIXED,)
_PROVING_KINDS = (CONSISTENCY_ATOMIC, CONSISTENCY_OBSERVED)


# ---------------------------------------------------------------------------
# 结果
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiffResult:
    """一次对账的完整结论（`to_dict()` 即 `wiki-diff/v1` 报告正文）。

    `extensions_diff` 是**进程内**的扩展审计信息（不序列化）：扩展差异已分别体现在
    `expected_degradations`（双方已声明）或 `unexpected_degradations`（未声明）里，
    这里额外给出 `(path, block_id, extension_hash)` 的前后对照便于排障（P15-15）。
    """

    equivalent: bool
    overall: str
    dimensions: Mapping[str, str]
    structure_diff: tuple[dict[str, Any], ...] = ()
    metadata_diff: tuple[dict[str, Any], ...] = ()
    content_diff: tuple[dict[str, Any], ...] = ()
    file_diff: tuple[dict[str, Any], ...] = ()
    relation_diff: tuple[dict[str, Any], ...] = ()
    unexpected_degradations: tuple[dict[str, Any], ...] = ()
    expected_degradations: tuple[dict[str, Any], ...] = ()
    consistency_warnings: tuple[dict[str, Any], ...] = ()
    semantic_hash_a: str | None = None
    semantic_hash_b: str | None = None
    consistency: Mapping[str, str] = field(default_factory=dict)
    extensions_diff: tuple[dict[str, Any], ...] = ()

    # -- 便捷读取 ----------------------------------------------------------
    def dimension(self, name: str) -> str:
        if name not in DIMENSIONS:
            raise SnapshotError(E_DIFF_INPUT, f"未知维度：{name!r}（合法值 {DIMENSIONS}）")
        return str(self.dimensions[name])

    def differed(self, name: str) -> bool:
        return self.dimension(name) == DIFFERENT

    def unproven(self, name: str) -> bool:
        return self.dimension(name) == UNPROVEN

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": DIFF_SCHEMA,
            "equivalent": self.equivalent,
            "overall": self.overall,
            "dimensions": dict(self.dimensions),
            "structure_diff": list(self.structure_diff),
            "metadata_diff": list(self.metadata_diff),
            "content_diff": list(self.content_diff),
            "file_diff": list(self.file_diff),
            "relation_diff": list(self.relation_diff),
            "unexpected_degradations": list(self.unexpected_degradations),
            "expected_degradations": list(self.expected_degradations),
            "consistency_warnings": list(self.consistency_warnings),
        }


# ---------------------------------------------------------------------------
# 输入归一
# ---------------------------------------------------------------------------


def _semantics_of(value: Any) -> Mapping[str, Any]:
    if isinstance(value, SnapshotDocument):
        return value.semantics
    if not isinstance(value, Mapping):
        raise SnapshotError(
            E_DIFF_INPUT,
            f"diff 输入必须是 SnapshotDocument / 快照文档映射 / 语义投影映射：{type(value).__name__}",
        )
    schema = value.get("schema")
    if schema == SNAPSHOT_SCHEMA:
        semantics = value.get("semantics")
        if not isinstance(semantics, Mapping):
            raise SnapshotError(E_DIFF_INPUT, "快照文档缺少 semantics 映射")
        return semantics
    if schema == SEMANTICS_SCHEMA:
        return value
    raise SnapshotError(E_SNAPSHOT_SCHEMA, f"diff 输入 schema 不认识：{schema!r}")


def _semantic_hash_of(value: Any) -> str | None:
    if isinstance(value, SnapshotDocument):
        return value.semantic_hash
    if isinstance(value, Mapping) and value.get("schema") == SNAPSHOT_SCHEMA:
        raw = value.get("semantic_hash")
        return str(raw) if isinstance(raw, str) else None
    return None


def _scope_of(value: Any) -> str | None:
    """输入声明的快照 scope；裸语义投影（无信封）返回 None = 未知、不参与 scope 判定。"""

    if isinstance(value, SnapshotDocument):
        return value.scope
    if isinstance(value, Mapping) and value.get("schema") == SNAPSHOT_SCHEMA:
        return str(value.get("scope", SCOPE_FULL))
    return None


def _scope_mismatch_result(
    a: Mapping[str, Any],
    b: Mapping[str, Any],
    left: Any,
    right: Any,
    scope_a: str,
    scope_b: str,
) -> "DiffResult":
    """scope 不同（子树 vs 全树 / 两棵不同子树）→ 不可对账。

    两类快照覆盖的对象集合本来就不同（子树快照里没有全树的页），按字段直接比会产生
    大量 `page_removed` / `content_changed` 假差异。诚实结论：所有维度 **unproven**，
    报告里给 `scope_mismatch` 告警并列出两侧 scope；不产出任何 diff 列表。
    """

    kinds: dict[str, str] = {}
    warnings: list[dict[str, Any]] = []
    for side, semantics in (("a", a), ("b", b)):
        raw = semantics.get("consistency")
        kind = raw.get("kind") if isinstance(raw, Mapping) else None
        kinds[side] = str(kind) if kind is not None else ""
        if kind is None:
            warnings.append(
                {
                    "code": "consistency_missing",
                    "side": side,
                    "detail": "快照未声明 consistency（无法证明读取一致性）",
                }
            )
        elif kind not in _PROVING_KINDS:
            warnings.append(
                {
                    "code": "consistency_not_lossless",
                    "side": side,
                    "kind": str(kind),
                    "detail": "一致性等级不是 atomic/observed：允许诊断，不得作为无损迁移成功依据",
                }
            )
    warnings.append(
        {
            "code": "scope_mismatch",
            "a": scope_a,
            "b": scope_b,
            "detail": "两份快照覆盖范围不同（full vs subtree / 不同子树），不可按字段对账",
        }
    )
    return DiffResult(
        equivalent=False,
        overall=UNPROVEN,
        dimensions={name: UNPROVEN for name in DIMENSIONS},
        consistency_warnings=tuple(warnings),
        semantic_hash_a=_semantic_hash_of(left),
        semantic_hash_b=_semantic_hash_of(right),
        consistency=kinds,
    )


# ---------------------------------------------------------------------------
# Portable Core / Native Extension 分离（契约 §3 末段：扩展不能悄悄混入核心）
# ---------------------------------------------------------------------------


def _strip_inline_extensions(node: Any) -> Any:
    """防御性剥离：若外部文档把 `native_extension` 块留在正文里，比较前先剔掉。

    本库自己生成的投影里扩展已单列（`semantics.extensions`），这里只防「外部导入的
    文档混入」——Portable Core 的口径必须与来源无关。
    """

    if isinstance(node, list):
        return [
            _strip_inline_extensions(item)
            for item in node
            if not (isinstance(item, Mapping) and item.get("type") == "native_extension")
        ]
    if isinstance(node, Mapping):
        return {key: _strip_inline_extensions(value) for key, value in node.items()}
    return node


def _extension_index(semantics: Mapping[str, Any]) -> dict[str, tuple[tuple[str, str, str], ...]]:
    """page_id → 该页扩展的 ((path, block_id, extension_hash), …)（按 path 排序）。

    `block_id` 进比较键（R1）：受承诺的 Rich 锚点变化即扩展变化——只比 payload 哈希会
    让「锚点被换掉」看起来没有任何差异（指向它的 Relation 会靠 `unresolved` 才暴露）。
    """

    index: dict[str, list[tuple[str, str, str]]] = {}
    for item in semantics.get("extensions") or ():
        if not isinstance(item, Mapping):
            continue
        block_id = item.get("block_id")
        index.setdefault(str(item.get("page_id") or ""), []).append(
            (
                str(item.get("path") or ""),
                "" if block_id is None else str(block_id),
                str(item.get("extension_hash") or ""),
            )
        )
    return {page_id: tuple(sorted(records)) for page_id, records in index.items()}


def _extension_triples(records: tuple[tuple[str, str, str], ...]) -> list[dict[str, Any]]:
    return [
        {"path": path, "block_id": block_id or None, "extension_hash": digest}
        for path, block_id, digest in records
    ]


def _digest(value: Any) -> str:
    return sha256_hex(semantic_bytes(value))


def _ranks(semantics: Mapping[str, Any]) -> dict[str, int]:
    """同级排名（与 `document.order_ranks` 同一实现，P3-6）。"""

    return order_ranks(list(semantics.get("pages") or ()))


def _declared_extension_loss(semantics: Mapping[str, Any], page_id: str) -> bool:
    """该快照是否**逐项声明**了「本页扩展能力缺失/不同」的降级（契约 §4，P2-2）。

    判定口径（P15-12 修订）：

    - `degradations[].kind` 必须以 `native_extension` 开头；
    - 目标页**精确匹配**：`object_id == page_id`，或结构化字段
      `pages: [page_id, …]` 里含该 id。

    **不做 detail 子串匹配**：`page_a1` 的声明曾因 `"page_a" in "page_a1 …"` 被顶给
    `page_a`，把未声明的损失洗成已声明。detail 只给人看，不参与判定。
    """

    for item in semantics.get("degradations") or ():
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "")
        if not kind.startswith("native_extension"):
            continue
        if str(item.get("object_id") or "") == page_id:
            return True
        pages = item.get("pages")
        if isinstance(pages, (list, tuple)) and any(str(entry) == page_id for entry in pages):
            return True
    return False


def _degradation_key(item: Any) -> tuple[str, str, str]:
    if isinstance(item, Mapping):
        return (
            str(item.get("kind") or ""),
            str(item.get("object_id") or ""),
            str(item.get("detail") or ""),
        )
    return (str(item), "", "")


# ---------------------------------------------------------------------------
# 对账
# ---------------------------------------------------------------------------


def diff(left: Any, right: Any) -> DiffResult:
    """对两个快照做三维对账。

    `left` / `right` 可以是 `SnapshotDocument`、`arca-wiki/snapshot/v1` 文档映射，
    或裸的 `wiki-snapshot/v2` 语义投影映射（便于只比语义而不关心信封）。
    """

    a = _semantics_of(left)
    b = _semantics_of(right)

    scope_a = _scope_of(left)
    scope_b = _scope_of(right)
    if scope_a is not None and scope_b is not None and scope_a != scope_b:
        return _scope_mismatch_result(a, b, left, right, scope_a, scope_b)

    structure: list[dict[str, Any]] = []
    metadata: list[dict[str, Any]] = []
    content: list[dict[str, Any]] = []
    files: list[dict[str, Any]] = []
    relations: list[dict[str, Any]] = []
    unexpected: list[dict[str, Any]] = []
    expected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    # -- 一致性证据（不是语义内容，但必须分别报告；mixed 不得作为无损依据）--
    kinds: dict[str, str] = {}
    mixed = False
    for side, semantics in (("a", a), ("b", b)):
        raw = semantics.get("consistency")
        kind = raw.get("kind") if isinstance(raw, Mapping) else None
        kinds[side] = str(kind) if kind is not None else ""
        if kind is None:
            mixed = True
            warnings.append(
                {
                    "code": "consistency_missing",
                    "side": side,
                    "detail": "快照未声明 consistency（无法证明读取一致性）",
                }
            )
        elif kind not in _PROVING_KINDS:
            if kind in _NON_PROVING_KINDS:
                mixed = True
            else:
                mixed = True
            warnings.append(
                {
                    "code": "consistency_not_lossless",
                    "side": side,
                    "kind": str(kind),
                    "detail": "一致性等级不是 atomic/observed：允许诊断，不得作为无损迁移成功依据"
                    if kind == CONSISTENCY_MIXED
                    else f"未知一致性等级 {kind!r}（按 mixed 处理）",
                }
            )

    # -- 覆盖声明（未观察的维度一律 unproven）------------------------------
    unproven_reasons: dict[str, list[str]] = {name: [] for name in DIMENSIONS}
    for side, semantics in (("a", a), ("b", b)):
        coverage = semantics.get("coverage")
        if not isinstance(coverage, Mapping):
            for name in DIMENSIONS:
                unproven_reasons[name].append(f"coverage_missing:{side}")
            continue
        for item in coverage.get("unobserved") or ():
            field = item.get("field") if isinstance(item, Mapping) else item
            field_text = str(field)
            scopes = DIMENSIONS if field_text in ("*", "all", "") else (
                (field_text,) if field_text in DIMENSIONS else ()
            )
            for name in scopes:
                unproven_reasons[name].append(f"unobserved:{field_text}:{side}")

    # -- 未解析核心引用（契约 §4：不得报等价）------------------------------
    unresolved_a = list(a.get("unresolved") or ())
    unresolved_b = list(b.get("unresolved") or ())
    if unresolved_a or unresolved_b:
        warnings.append(
            {
                "code": "unresolved_reference",
                "a": len(unresolved_a),
                "b": len(unresolved_b),
                "detail": "存在未解析核心引用：不得报整体等价",
            }
        )

    # -- 空间与根 ---------------------------------------------------------
    # spec_version：版本不同的两份投影不可直接按字段比（P3-2）
    spec_a = str(a.get("spec_version") or "")
    spec_b = str(b.get("spec_version") or "")
    spec_mismatch = spec_a != spec_b
    if spec_mismatch:
        warnings.append(
            {
                "code": "spec_version_mismatch",
                "a": spec_a,
                "b": spec_b,
                "detail": "语义投影 spec_version 不一致：字段含义无法对齐，只能报未证明",
            }
        )

    if a.get("space_id") != b.get("space_id"):
        structure.append(
            {
                "kind": "space_changed",
                "dimension": DIMENSION_SHELF,
                "before": a.get("space_id"),
                "after": b.get("space_id"),
            }
        )
    if a.get("root_page_id") != b.get("root_page_id"):
        structure.append(
            {
                "kind": "root_changed",
                "dimension": DIMENSION_SHELF,
                "before": a.get("root_page_id"),
                "after": b.get("root_page_id"),
            }
        )

    # -- 页：归属 / 次序 / 标题 / 承诺能力 / 正文 -------------------------
    pages_a = {str(entry["page_id"]): entry for entry in a.get("pages") or ()}
    pages_b = {str(entry["page_id"]): entry for entry in b.get("pages") or ()}
    ranks_a = _ranks(a)
    ranks_b = _ranks(b)
    for page_id in sorted(set(pages_a) | set(pages_b)):
        if page_id not in pages_b:
            structure.append({"kind": "page_removed", "dimension": DIMENSION_SHELF, "page_id": page_id})
            continue
        if page_id not in pages_a:
            structure.append({"kind": "page_added", "dimension": DIMENSION_SHELF, "page_id": page_id})
            continue
        ea, eb = pages_a[page_id], pages_b[page_id]

        if ea.get("parent_id") != eb.get("parent_id"):
            structure.append(
                {
                    "kind": "parent_changed",
                    "dimension": DIMENSION_SHELF,
                    "page_id": page_id,
                    "before": ea.get("parent_id"),
                    "after": eb.get("parent_id"),
                }
            )
        if ranks_a.get(page_id) != ranks_b.get(page_id):
            structure.append(
                {
                    "kind": "sibling_order_changed",
                    "dimension": DIMENSION_SHELF,
                    "page_id": page_id,
                    "before_rank": ranks_a.get(page_id),
                    "after_rank": ranks_b.get(page_id),
                    # 字面 order 只作诊断（契约 §7）
                    "before_order": ea.get("order"),
                    "after_order": eb.get("order"),
                }
            )
        if ea.get("title") != eb.get("title"):
            metadata.append(
                {
                    "kind": "title_changed",
                    "dimension": DIMENSION_METADATA,
                    "page_id": page_id,
                    "before": ea.get("title"),
                    "after": eb.get("title"),
                }
            )
        if ea.get("content_profile") != eb.get("content_profile"):
            if ea.get("content_profile") == PROFILE_PLAIN and eb.get("content_profile") == PROFILE_RICH:
                # P2-4 / P15-16：快照只保存 Plain 的派生 AST，还原必然以 rich 承载同一 AST。
                # plain→rich 是**预期内的能力升级**（不丢内容、不阻断等价）；rich→plain 不是。
                expected.append(
                    {
                        "kind": "content_profile_upgrade",
                        "dimension": DIMENSION_METADATA,
                        "page_id": page_id,
                        "before": ea.get("content_profile"),
                        "after": eb.get("content_profile"),
                        "detail": "plain→rich：快照语义不含正文 markdown，还原以派生 AST 承载",
                    }
                )
            else:
                metadata.append(
                    {
                        "kind": "content_profile_changed",
                        "dimension": DIMENSION_METADATA,
                        "page_id": page_id,
                        "before": ea.get("content_profile"),
                        "after": eb.get("content_profile"),
                    }
                )

        core_digest_a = _digest(_strip_inline_extensions(ea.get("content")))
        core_digest_b = _digest(_strip_inline_extensions(eb.get("content")))
        if core_digest_a != core_digest_b:
            content.append(
                {
                    "kind": "content_changed",
                    "dimension": DIMENSION_CONTENT,
                    "page_id": page_id,
                    "before": core_digest_a,
                    "after": core_digest_b,
                }
            )

        if list(ea.get("file_ids") or ()) != list(eb.get("file_ids") or ()):
            files.append(
                {
                    "kind": "page_file_ids_changed",
                    "dimension": DIMENSION_CONTENT,
                    "page_id": page_id,
                    "before": list(ea.get("file_ids") or ()),
                    "after": list(eb.get("file_ids") or ()),
                }
            )

    # -- Native Extension：单列 (path, block_id, extension_hash) 比对（契约 §3 边界）--
    # 扩展不进 Portable Core、不进 tree_hash：已声明 ⇒ 只记审计、不阻断等价（P2-1）。
    ext_a = _extension_index(a)
    ext_b = _extension_index(b)
    extensions_diff: list[dict[str, Any]] = []
    for page_id in sorted(set(ext_a) | set(ext_b)):
        before = ext_a.get(page_id, ())
        after = ext_b.get(page_id, ())
        if before == after:
            continue
        before_triples = _extension_triples(before)
        after_triples = _extension_triples(after)
        extensions_diff.append(
            {
                "kind": "extensions_changed",
                "dimension": DIMENSION_CONTENT,
                "page_id": page_id,
                "before": before_triples,
                "after": after_triples,
            }
        )
        if _declared_extension_loss(a, page_id) and _declared_extension_loss(b, page_id):
            expected.append(
                {
                    "kind": "native_extension_declared",
                    "dimension": DIMENSION_CONTENT,
                    "page_id": page_id,
                    "before": before_triples,
                    "after": after_triples,
                    "detail": "两侧 degradations 已逐项声明本页扩展能力差异（契约 §4）",
                }
            )
        else:
            unexpected.append(
                {
                    "code": "native_extension_undeclared",
                    "page_id": page_id,
                    "before": before_triples,
                    "after": after_triples,
                    "detail": "Native Extension 差异未在两侧 degradations 中逐项声明（契约 §4）",
                }
            )

    # -- 文件：归属进书架，元信息/字节进内容与文件 ------------------------
    files_a = {str(entry["file_id"]): entry for entry in a.get("files") or ()}
    files_b = {str(entry["file_id"]): entry for entry in b.get("files") or ()}
    for file_id in sorted(set(files_a) | set(files_b)):
        if file_id not in files_b:
            files.append({"kind": "file_removed", "dimension": DIMENSION_CONTENT, "file_id": file_id})
            continue
        if file_id not in files_a:
            files.append({"kind": "file_added", "dimension": DIMENSION_CONTENT, "file_id": file_id})
            continue
        fa, fb = files_a[file_id], files_b[file_id]
        if fa.get("owner_page_id") != fb.get("owner_page_id"):
            structure.append(
                {
                    "kind": "file_owner_changed",
                    "dimension": DIMENSION_SHELF,
                    "file_id": file_id,
                    "before": fa.get("owner_page_id"),
                    "after": fb.get("owner_page_id"),
                }
            )
        if fa.get("sha256") != fb.get("sha256"):
            files.append(
                {
                    "kind": "file_bytes_changed",
                    "dimension": DIMENSION_CONTENT,
                    "file_id": file_id,
                    "before": fa.get("sha256"),
                    "after": fb.get("sha256"),
                }
            )
        for name in ("filename", "media_type", "size"):
            if fa.get(name) != fb.get(name):
                files.append(
                    {
                        "kind": "file_meta_changed",
                        "dimension": DIMENSION_CONTENT,
                        "file_id": file_id,
                        "field": name,
                        "before": fa.get(name),
                        "after": fb.get(name),
                    }
                )

    # -- 独立导航关系（正文引用从 AST 解出，不在 relations 里）------------
    rel_a = {str(entry["relation_id"]): entry for entry in a.get("relations") or ()}
    rel_b = {str(entry["relation_id"]): entry for entry in b.get("relations") or ()}
    for relation_id in sorted(set(rel_a) | set(rel_b)):
        if relation_id not in rel_b:
            relations.append(
                {"kind": "relation_removed", "dimension": DIMENSION_SHELF, "relation_id": relation_id}
            )
            continue
        if relation_id not in rel_a:
            relations.append(
                {"kind": "relation_added", "dimension": DIMENSION_SHELF, "relation_id": relation_id}
            )
            continue
        ra, rb = rel_a[relation_id], rel_b[relation_id]
        for name in ("source", "target", "type", "anchor"):
            if ra.get(name) != rb.get(name):
                relations.append(
                    {
                        "kind": "relation_changed",
                        "dimension": DIMENSION_SHELF,
                        "relation_id": relation_id,
                        "field": name,
                        "before": ra.get(name),
                        "after": rb.get(name),
                    }
                )

    # -- 别名（元信息：作用域 + 解析目标）---------------------------------
    alias_a = {(str(entry["scope"]), str(entry["alias"])): str(entry["target"]) for entry in a.get("aliases") or ()}
    alias_b = {(str(entry["scope"]), str(entry["alias"])): str(entry["target"]) for entry in b.get("aliases") or ()}
    for key in sorted(set(alias_a) | set(alias_b)):
        scope, alias = key
        if key not in alias_b:
            metadata.append(
                {
                    "kind": "alias_removed",
                    "dimension": DIMENSION_METADATA,
                    "scope": scope,
                    "alias": alias,
                    "before": alias_a[key],
                    "after": None,
                }
            )
            continue
        if key not in alias_a:
            metadata.append(
                {
                    "kind": "alias_added",
                    "dimension": DIMENSION_METADATA,
                    "scope": scope,
                    "alias": alias,
                    "before": None,
                    "after": alias_b[key],
                }
            )
            continue
        if alias_a[key] != alias_b[key]:
            metadata.append(
                {
                    "kind": "alias_target_changed",
                    "dimension": DIMENSION_METADATA,
                    "scope": scope,
                    "alias": alias,
                    "before": alias_a[key],
                    "after": alias_b[key],
                }
            )

    # -- 降级：两侧都声明的才算「已知损失」-------------------------------
    degradation_keys_a = {_degradation_key(item) for item in a.get("degradations") or ()}
    degradation_keys_b = {_degradation_key(item) for item in b.get("degradations") or ()}
    for kind, object_id, detail in sorted(degradation_keys_a - degradation_keys_b):
        unexpected.append(
            {
                "code": "degradation_only_in_a",
                "kind": kind,
                "object_id": object_id,
                "detail": detail,
            }
        )
    for kind, object_id, detail in sorted(degradation_keys_b - degradation_keys_a):
        unexpected.append(
            {
                "code": "degradation_only_in_b",
                "kind": kind,
                "object_id": object_id,
                "detail": detail,
            }
        )

    # -- 维度结论 ---------------------------------------------------------
    dimensions = {name: EQUAL for name in DIMENSIONS}
    if structure or relations:
        dimensions[DIMENSION_SHELF] = DIFFERENT
    if content or files:
        dimensions[DIMENSION_CONTENT] = DIFFERENT
    if metadata:
        dimensions[DIMENSION_METADATA] = DIFFERENT
    for name, reasons in unproven_reasons.items():
        if dimensions[name] == EQUAL and reasons:
            dimensions[name] = UNPROVEN

    if DIFFERENT in dimensions.values():
        overall = DIFFERENT
    elif (
        UNPROVEN in dimensions.values()
        or mixed
        or unexpected
        or unresolved_a
        or unresolved_b
        or spec_mismatch
    ):
        overall = UNPROVEN
    else:
        overall = EQUAL

    return DiffResult(
        equivalent=overall == EQUAL,
        overall=overall,
        dimensions=dimensions,
        structure_diff=tuple(structure),
        metadata_diff=tuple(metadata),
        content_diff=tuple(content),
        file_diff=tuple(files),
        relation_diff=tuple(relations),
        unexpected_degradations=tuple(unexpected),
        consistency_warnings=tuple(warnings),
        semantic_hash_a=_semantic_hash_of(left),
        semantic_hash_b=_semantic_hash_of(right),
        consistency=kinds,
        expected_degradations=tuple(expected),
        extensions_diff=tuple(extensions_diff),
    )


__all__ = [
    "DIFF_SCHEMA",
    "DIFFERENT",
    "DIMENSIONS",
    "DIMENSION_CONTENT",
    "DIMENSION_METADATA",
    "DIMENSION_SHELF",
    "EQUAL",
    "UNPROVEN",
    "DiffResult",
    "diff",
]

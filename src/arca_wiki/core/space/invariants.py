"""Space 不变量（契约 Page与File §2/§3/§4/§5 全量）。

`validate_space(model)` 一次给出全部诊断，分两级：

- **error**（结构冲突）：单根违反、父不可解析、环、不可达、同级 order 冲突、
  悬空/重复 file_ids、文件归属不一致、重复 relation_id、同 scope alias 冲突。
- **unresolved**（未解析引用）：Relation 端点、alias 目标指向不存在的对象。
  契约 Adapter §2：「不可读不等于不存在」——悬空引用不是结构错误，收集而不报错，
  由调用方决定是补对象还是删引用。

逐条对应：

| 契约条款 | 检查 | violation code |
|---|---|---|
| 单 Space 单根 | parent_id 为 None 的 Page 恰一个且等于 root_page_id | root_missing / root_multiple / root_mismatch |
| 无环 | 沿 parent 链走最多 n 步 | page_cycle |
| 无不可达 Page | 从根沿归属关系反向可达 | page_unreachable |
| parent_id 必须先于子可解析 | parent_id ∈ pages | parent_missing |
| 同级 order 唯一 | 同一 parent 分组内 order 不重复 | duplicate_sibling_order |
| file_ids 有序无重复且全部存在 | 记录层查重复，space 层查存在 | duplicate_file_id / dangling_file_id |
| File.owner_page_id 指向存在 Page | owner ∈ pages | dangling_file_owner |
| file_ids 成员由 owner 派生（§4） | 列表成员与 owner 双向一致 | file_ownership_mismatch / file_not_listed_by_owner |
| Relation 端点（悬空 → unresolved） | page/file/block 逐类解析 | unresolved_reference / unresolved_block_anchor |
| 不按 (source,target) 去重 | 只在 relation_id 上查重 | duplicate_relation_id |
| alias 同 scope 唯一 | scope→alias→目标 分组 | alias_conflict / root_alias_conflict |
"""

from __future__ import annotations

from typing import Iterable

from ..content import ast
from ..content.alias import validate_alias
from ..content.file import validate_file
from ..content.page import PageRecord, validate_page
from ..content.relation import (
    KIND_BLOCK,
    KIND_FILE,
    KIND_PAGE,
    TargetRef,
    parse_reference,
    validate_relation,
)
from ..errors import SEVERITY_UNRESOLVED, InvalidId, Violation, errors
from ..identity.ids import validate_id
from .model import SpaceModel, reachable_page_ids


def _v(code: str, message: str, object_id: str = "", severity: str = "error") -> Violation:
    return Violation(code=code, message=message, object_id=object_id, severity=severity)


def _sorted_pages(model: SpaceModel) -> list[PageRecord]:
    return [model.pages[key] for key in sorted(model.pages)]


def _check_records(model: SpaceModel, found: list[Violation]) -> None:
    for record in _sorted_pages(model):
        found.extend(validate_page(record))
    for key in sorted(model.files):
        found.extend(validate_file(model.files[key]))
    for record in model.relations:
        found.extend(validate_relation(record))
    for record in model.aliases:
        found.extend(validate_alias(record))


def _check_root(model: SpaceModel, found: list[Violation]) -> None:
    roots = sorted(record.page_id for record in model.pages.values() if record.parent_id is None)
    if model.root_page_id not in model.pages:
        found.append(_v("root_missing", f"root_page_id 不在 pages 中：{model.root_page_id}", model.root_page_id))
    if not roots:
        found.append(_v("root_missing", "没有根页（parent_id 为 None 的 Page 必须恰有一个）", model.space_id))
        return
    if len(roots) > 1:
        found.append(
            _v("root_multiple", f"单 Space 单根被违反，出现多个无父页：{roots}", model.space_id)
        )
        return
    if roots[0] != model.root_page_id:
        found.append(
            _v(
                "root_mismatch",
                f"声明的根 {model.root_page_id} 与实际无父页 {roots[0]} 不一致",
                roots[0],
            )
        )


def _check_parents(model: SpaceModel, found: list[Violation]) -> None:
    for record in _sorted_pages(model):
        if record.parent_id is not None and record.parent_id not in model.pages:
            found.append(
                _v(
                    "parent_missing",
                    f"parent_id 不可解析：{record.parent_id}（parent 必须先于子可解析）",
                    record.page_id,
                )
            )


def _check_cycles(model: SpaceModel, found: list[Violation]) -> None:
    reported: set[frozenset[str]] = set()
    for record in _sorted_pages(model):
        chain: list[str] = []
        seen: dict[str, int] = {}
        current: str | None = record.page_id
        while current is not None:
            if current in seen:
                cycle = tuple(chain[seen[current] :])
                if frozenset(cycle) not in reported:
                    reported.add(frozenset(cycle))
                    found.append(
                        _v("page_cycle", f"Page 树存在环：{' → '.join(cycle)}", cycle[0])
                    )
                break
            seen[current] = len(chain)
            chain.append(current)
            node = model.pages.get(current)
            current = node.parent_id if node is not None else None


def _check_reachability(model: SpaceModel, found: list[Violation]) -> None:
    reachable = reachable_page_ids(model)
    if not reachable:
        return
    for record in _sorted_pages(model):
        if record.page_id not in reachable:
            found.append(
                _v("page_unreachable", "Page 无法从根沿归属关系到达", record.page_id)
            )


def _check_sibling_orders(model: SpaceModel, found: list[Violation]) -> None:
    groups: dict[str | None, list[PageRecord]] = {}
    for record in _sorted_pages(model):
        groups.setdefault(record.parent_id, []).append(record)
    for parent_id, group in groups.items():
        if parent_id is None:
            continue  # 根组只有一根，不存在同级
        seen: dict[str, str] = {}
        for record in group:
            if record.order in seen:
                found.append(
                    _v(
                        "duplicate_sibling_order",
                        f"同级 order 冲突：{record.order} 同时属于 {seen[record.order]} 与 {record.page_id}",
                        record.page_id,
                    )
                )
            else:
                seen[record.order] = record.page_id


def _check_files(model: SpaceModel, found: list[Violation]) -> None:
    for record in _sorted_pages(model):
        for file_id in record.file_ids:
            if file_id not in model.files:
                found.append(
                    _v("dangling_file_id", f"file_ids 中有不存在的 File：{file_id}", record.page_id)
                )

    for key in sorted(model.files):
        record = model.files[key]
        if record.owner_page_id not in model.pages:
            found.append(
                _v(
                    "dangling_file_owner",
                    f"owner_page_id 不存在：{record.owner_page_id}",
                    record.file_id,
                )
            )
            continue
        # §4：file_ids 是所有权派生视图——不得借改排列移交文件
        owner = model.pages[record.owner_page_id]
        if record.file_id not in owner.file_ids:
            found.append(
                _v(
                    "file_not_listed_by_owner",
                    f"owner {owner.page_id} 的 file_ids 未列出该文件",
                    record.file_id,
                )
            )

    for record in _sorted_pages(model):
        for file_id in record.file_ids:
            owned = model.files.get(file_id)
            if owned is not None and owned.owner_page_id != record.page_id:
                found.append(
                    _v(
                        "file_ownership_mismatch",
                        f"{file_id} 的 owner 是 {owned.owner_page_id}，却被 {record.page_id} 列为附属文件"
                        "（排列不得暗中移交文件）",
                        record.page_id,
                    )
                )


def _check_block_anchor(model: SpaceModel, page_id: str, block_id: str, object_id: str, found: list[Violation]) -> None:
    page = model.pages.get(page_id)
    if page is None:
        found.append(
            _v("unresolved_reference", f"块引用所属页不存在：{page_id}", object_id, SEVERITY_UNRESOLVED)
        )
        return
    if not isinstance(page.content, ast.Document):
        # 契约 §1：Plain 解析所得块标识只在本次解析有效，不承诺跨编辑的块级引用
        return
    if not ast.contains_block(page.content, block_id):
        found.append(
            _v(
                "unresolved_block_anchor",
                f"块锚点不存在：block:{page_id}:{block_id}",
                object_id,
                SEVERITY_UNRESOLVED,
            )
        )


def _check_reference(model: SpaceModel, ref: TargetRef, object_id: str, found: list[Violation]) -> None:
    if ref.kind == KIND_PAGE:
        if ref.id not in model.pages:
            found.append(
                _v("unresolved_reference", f"Page 引用未解析：{ref.value}", object_id, SEVERITY_UNRESOLVED)
            )
    elif ref.kind == KIND_FILE:
        if ref.id not in model.files:
            found.append(
                _v("unresolved_reference", f"File 引用未解析：{ref.value}", object_id, SEVERITY_UNRESOLVED)
            )
    elif ref.kind == KIND_BLOCK:
        assert ref.page_id is not None and ref.block_id is not None
        _check_block_anchor(model, ref.page_id, ref.block_id, object_id, found)


def _check_relations(model: SpaceModel, found: list[Violation]) -> None:
    seen: dict[str, int] = {}
    for record in model.relations:
        seen[record.relation_id] = seen.get(record.relation_id, 0) + 1
    for relation_id, count in sorted(seen.items()):
        if count > 1:
            found.append(
                _v(
                    "duplicate_relation_id",
                    f"relation_id 重复 {count} 次（并存条目靠 relation_id 区分，不得重用）",
                    relation_id,
                )
            )

    for record in model.relations:
        for raw in (record.source, record.target):
            try:
                ref = parse_reference(raw)
            except Exception:  # 形状错误已由记录层校验报告
                continue
            _check_reference(model, ref, record.relation_id, found)


def _check_aliases(model: SpaceModel, found: list[Violation]) -> None:
    claims = alias_claims(model)
    for scope, alias in sorted(claims):
        claimants = claims[(scope, alias)]
        if len(claimants) < 2:
            continue
        found.append(
            _v(
                "alias_conflict",
                f"同一 scope({scope}) 内 alias 重复：{alias!r} 声明者 {sorted(claimants)}",
                f"{scope}:{alias}",
            )
        )
        root = model.pages.get(model.root_page_id)
        if root is not None and alias in root.aliases:
            found.append(
                _v(
                    "root_alias_conflict",
                    f"根页声明的别名 {alias!r} 在 scope({scope}) 内被其他对象占用",
                    f"{scope}:{alias}",
                )
            )

    for record in model.aliases:
        try:
            ref = parse_reference(record.target)
        except Exception:
            continue
        if ref.kind not in (KIND_PAGE, KIND_FILE):
            continue
        exists = ref.id in (model.pages if ref.kind == KIND_PAGE else model.files)
        if not exists:
            found.append(
                _v(
                    "unresolved_alias_target",
                    f"alias 目标未解析：{record.target}",
                    f"{record.scope}:{record.alias}",
                    SEVERITY_UNRESOLVED,
                )
            )


def alias_claims(model: SpaceModel) -> dict[tuple[str, str], tuple[str, ...]]:
    """(scope, alias) → 声明者列表。**写入面与校验面共用这一份口径**。

        `Page.aliases` 没有 scope 字段，按 Space scope（`model.space_id`）计入；
        `AliasRecord.scope` 原样使用。声明者用 `page:<id>` / AliasRecord 的 target 表示。

        唯一性判定（`alias_conflict`）就在这个集合上做：命令层 `AddAlias`/`CreatePage(aliases=)`
        必须先查同一份 claims，否则「写入放行、校验报错」两边打架。
        
    """

    claims: dict[tuple[str, str], list[str]] = {}
    for record in model.aliases:
        claims.setdefault((record.scope, record.alias), []).append(record.target)
    for record in _sorted_pages(model):
        for alias in record.aliases:
            claims.setdefault((model.space_id, alias), []).append(f"page:{record.page_id}")
    return {key: tuple(value) for key, value in claims.items()}


def validate_space(model: SpaceModel) -> list[Violation]:
    """契约不变量全量校验；返回诊断列表（error = 结构冲突，unresolved = 未解析引用）。"""

    found: list[Violation] = []

    try:
        validate_id(model.space_id, "space")
    except InvalidId as exc:
        found.append(_v("invalid_space_id", str(exc), model.space_id))

    _check_records(model, found)
    _check_root(model, found)
    _check_parents(model, found)
    _check_cycles(model, found)
    _check_reachability(model, found)
    _check_sibling_orders(model, found)
    _check_files(model, found)
    _check_relations(model, found)
    _check_aliases(model, found)
    return found


def structural_errors(violations: Iterable[Violation]) -> list[Violation]:
    return errors(list(violations))


def unresolved_references(violations: Iterable[Violation]) -> list[Violation]:
    return [item for item in violations if item.severity == SEVERITY_UNRESOLVED]


def is_valid_space(model: SpaceModel) -> bool:
    """无结构错误即为合法（未解析引用不算）。"""

    return not structural_errors(validate_space(model))

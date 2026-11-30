"""SpaceModel：一个 Space 的纯语义聚合（契约 Page与File §2/§3/§4/§5）。

聚合内容（全部为不可变视图）：

- `pages`: page_id → PageRecord（**唯一**的树归属权威是 Page.parent_id）
- `files`: file_id → FileRecord（**唯一**的文件归属权威是 File.owner_page_id）
- `relations`: RelationRecord 有序元组（去重键是 relation_id，不按端点）
- `aliases`: AliasRecord 有序元组（同 scope 唯一由 invariants 判）

`children` 是**派生视图**（契约 §2 不变量：「children 是派生视图，不得作为第二份可写
权威」）——本模块只提供由 parent_id 计算出的只读视图，模型里不存子页列表。

不可变性：`pages`/`files` 在 `__post_init__` 里冻结为 `MappingProxyType`；
写入一律经 `commands.apply_command` 生成**新**模型，不原地改。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, ClassVar, Iterable, Iterator, Mapping

from ..content.alias import AliasRecord
from ..content.file import FileRecord
from ..content.page import PageRecord
from ..content.relation import RelationRecord

SPACE_SCHEMA = "wiki-space/v2"


def _freeze(mapping: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class SpaceModel:
    """一个 Space 的语义状态快照（不可变）。"""

    space_id: str
    root_page_id: str
    pages: Mapping[str, PageRecord]
    files: Mapping[str, FileRecord] = field(default_factory=dict)
    relations: tuple[RelationRecord, ...] = ()
    aliases: tuple[AliasRecord, ...] = ()
    revision: str = ""

    schema: ClassVar[str] = SPACE_SCHEMA

    def __post_init__(self) -> None:
        object.__setattr__(self, "pages", _freeze(self.pages))
        object.__setattr__(self, "files", _freeze(self.files))
        object.__setattr__(self, "relations", tuple(self.relations))
        object.__setattr__(self, "aliases", tuple(self.aliases))

    # -- 便捷读取 ---------------------------------------------------------
    def page(self, page_id: str) -> PageRecord | None:
        return self.pages.get(page_id)

    def file(self, file_id: str) -> FileRecord | None:
        return self.files.get(file_id)

    def relation(self, relation_id: str) -> RelationRecord | None:
        for record in self.relations:
            if record.relation_id == relation_id:
                return record
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SPACE_SCHEMA,
            "space_id": self.space_id,
            "root_page_id": self.root_page_id,
            "revision": self.revision,
            "pages": [record.to_dict() for record in self.pages.values()],
            "files": [record.to_dict() for record in self.files.values()],
            "relations": [record.to_dict() for record in self.relations],
            "aliases": [record.to_dict() for record in self.aliases],
        }


def build_space(
    space_id: str,
    root_page_id: str,
    pages: Iterable[PageRecord],
    *,
    files: Iterable[FileRecord] = (),
    relations: Iterable[RelationRecord] = (),
    aliases: Iterable[AliasRecord] = (),
    revision: str = "rev-1",
) -> SpaceModel:
    """从记录集构建聚合。重复 ID 直接抛错（结构的非法性由 invariants 报告，这里只拒绝有损装配）。"""

    page_map: dict[str, PageRecord] = {}
    for record in pages:
        if record.page_id in page_map:
            raise ValueError(f"page_id 重复：{record.page_id}")
        page_map[record.page_id] = record
    file_map: dict[str, FileRecord] = {}
    for record in files:
        if record.file_id in file_map:
            raise ValueError(f"file_id 重复：{record.file_id}")
        file_map[record.file_id] = record
    return SpaceModel(
        space_id=space_id,
        root_page_id=root_page_id,
        pages=page_map,
        files=file_map,
        relations=tuple(relations),
        aliases=tuple(aliases),
        revision=revision,
    )


# ---------------------------------------------------------------------------
# 派生视图（只读；不落第二份可写权威）
# ---------------------------------------------------------------------------


def children(model: SpaceModel, parent_id: str) -> tuple[PageRecord, ...]:
    """某页的子页，按 (order, page_id) 升序。"""

    items = [record for record in model.pages.values() if record.parent_id == parent_id]
    return tuple(sorted(items, key=lambda record: (record.order, record.page_id)))


def children_map(model: SpaceModel) -> dict[str | None, tuple[PageRecord, ...]]:
    grouped: dict[str | None, list[PageRecord]] = {}
    for record in model.pages.values():
        grouped.setdefault(record.parent_id, []).append(record)
    return {
        key: tuple(sorted(items, key=lambda record: (record.order, record.page_id)))
        for key, items in grouped.items()
    }


def siblings(model: SpaceModel, page_id: str) -> tuple[PageRecord, ...]:
    record = model.pages.get(page_id)
    if record is None:
        return ()
    if record.parent_id is None:
        return (record,)
    return children(model, record.parent_id)


def parent_of(model: SpaceModel, page_id: str) -> PageRecord | None:
    record = model.pages.get(page_id)
    if record is None or record.parent_id is None:
        return None
    return model.pages.get(record.parent_id)


def ancestors(model: SpaceModel, page_id: str) -> tuple[PageRecord, ...]:
    """从父到根的祖先链（不含自身）。遇到环即停（环由 invariants 报告）。"""

    chain: list[PageRecord] = []
    seen: set[str] = {page_id}
    current = model.pages.get(page_id)
    while current is not None and current.parent_id is not None:
        parent = model.pages.get(current.parent_id)
        if parent is None or parent.page_id in seen:
            break
        chain.append(parent)
        seen.add(parent.page_id)
        current = parent
    return tuple(chain)


def descendants(model: SpaceModel, page_id: str) -> tuple[PageRecord, ...]:
    """深度优先的子孙页（不含自身）。环上按 visited 收敛（坏结构不制造无限遍历）。"""

    result: list[PageRecord] = []
    stack = list(reversed(children(model, page_id)))
    visited: set[str] = {page_id}
    while stack:
        record = stack.pop()
        if record.page_id in visited:
            continue
        visited.add(record.page_id)
        result.append(record)
        stack.extend(reversed(children(model, record.page_id)))
    return tuple(result)


def path_to_root(model: SpaceModel, page_id: str) -> tuple[str, ...]:
    """从该页到根的 PageId 序列（含自身）。"""

    path: list[str] = []
    seen: set[str] = set()
    current = model.pages.get(page_id)
    while current is not None and current.page_id not in seen:
        path.append(current.page_id)
        seen.add(current.page_id)
        current = model.pages.get(current.parent_id) if current.parent_id else None
    return tuple(path)


def reachable_page_ids(model: SpaceModel) -> frozenset[str]:
    """从根出发沿 parent_id 反向可达的 Page 集合（只看归属，不跟引用）。"""

    if model.root_page_id not in model.pages:
        return frozenset()
    seen: set[str] = {model.root_page_id}
    stack = [model.root_page_id]
    grouped = children_map(model)
    while stack:
        current = stack.pop()
        for record in grouped.get(current, ()):
            if record.page_id not in seen:
                seen.add(record.page_id)
                stack.append(record.page_id)
    return frozenset(seen)


def files_owned_by(model: SpaceModel, page_id: str) -> tuple[FileRecord, ...]:
    return tuple(record for record in model.files.values() if record.owner_page_id == page_id)


def relations_of(model: SpaceModel, reference: str) -> tuple[RelationRecord, ...]:
    """端点恰好等于该引用的关系（入边 + 出边）。"""

    return tuple(
        record for record in model.relations if record.source == reference or record.target == reference
    )


def relations_by_type(model: SpaceModel, relation_type: str) -> tuple[RelationRecord, ...]:
    return tuple(record for record in model.relations if record.type == relation_type)


def aliases_in_scope(model: SpaceModel, scope: str) -> tuple[AliasRecord, ...]:
    return tuple(record for record in model.aliases if record.scope == scope)


def iter_pages(model: SpaceModel) -> Iterator[PageRecord]:
    return iter(model.pages.values())


# ---------------------------------------------------------------------------
# 不可变更新（commands 的落点）
# ---------------------------------------------------------------------------

_MISSING = object()


def replace_space(
    model: SpaceModel,
    *,
    pages: Mapping[str, PageRecord] | object = _MISSING,
    files: Mapping[str, FileRecord] | object = _MISSING,
    relations: tuple[RelationRecord, ...] | object = _MISSING,
    aliases: tuple[AliasRecord, ...] | object = _MISSING,
    revision: str | object = _MISSING,
    space_id: str | object = _MISSING,
    root_page_id: str | object = _MISSING,
) -> SpaceModel:
    """返回替换了指定成员的新模型（未指定成员原样保留）。"""

    return SpaceModel(
        space_id=model.space_id if space_id is _MISSING else space_id,  # type: ignore[arg-type]
        root_page_id=model.root_page_id if root_page_id is _MISSING else root_page_id,  # type: ignore[arg-type]
        pages=model.pages if pages is _MISSING else pages,  # type: ignore[arg-type]
        files=model.files if files is _MISSING else files,  # type: ignore[arg-type]
        relations=model.relations if relations is _MISSING else relations,  # type: ignore[arg-type]
        aliases=model.aliases if aliases is _MISSING else aliases,  # type: ignore[arg-type]
        revision=model.revision if revision is _MISSING else revision,  # type: ignore[arg-type]
    )


def with_page(model: SpaceModel, record: PageRecord) -> SpaceModel:
    pages = dict(model.pages)
    pages[record.page_id] = record
    return replace_space(model, pages=pages)


def without_page(model: SpaceModel, page_id: str) -> SpaceModel:
    pages = dict(model.pages)
    pages.pop(page_id, None)
    return replace_space(model, pages=pages)


def with_file(model: SpaceModel, record: FileRecord) -> SpaceModel:
    files = dict(model.files)
    files[record.file_id] = record
    return replace_space(model, files=files)


def without_file(model: SpaceModel, file_id: str) -> SpaceModel:
    files = dict(model.files)
    files.pop(file_id, None)
    return replace_space(model, files=files)

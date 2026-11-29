"""P1.2 测试夹具：合法记录 / 聚合 / 结构投影。

只放构造器与投影函数，不放断言——断言留在各 test_*.py，便于逐条对照契约条款。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from arca_wiki.core.content import ast
from arca_wiki.core.content.alias import AliasRecord
from arca_wiki.core.content.file import FileRecord
from arca_wiki.core.content.page import PROFILE_PLAIN, PROFILE_RICH, PageRecord
from arca_wiki.core.content.relation import RelationRecord
from arca_wiki.core.errors import Violation
from arca_wiki.core.space.model import SpaceModel, build_space

SPACE_ID = "space_test"

#: 合法裸 64 位小写 hex
SHA = "0" * 64
SHA_ALT = "a" * 64


def page(
    page_id: str = "page_a",
    parent_id: str | None = None,
    order: str = "000000",
    title: str = "",
    content: str = "",
    *,
    profile: str = PROFILE_PLAIN,
    file_ids: Sequence[str] = (),
    aliases: Sequence[str] = (),
    revision: str = "rev-1",
) -> PageRecord:
    return PageRecord(
        page_id=page_id,
        parent_id=parent_id,
        order=order,
        title=title,
        content_profile=profile,
        content=content,
        file_ids=tuple(file_ids),
        aliases=tuple(aliases),
        revision=revision,
    )


def rich_page(
    page_id: str = "page_a",
    blocks: Sequence[ast.Block] = (),
    parent_id: str | None = None,
    order: str = "000000",
    title: str = "",
    *,
    file_ids: Sequence[str] = (),
    aliases: Sequence[str] = (),
    revision: str = "rev-1",
) -> PageRecord:
    return page(
        page_id,
        parent_id,
        order,
        title,
        ast.Document(blocks=tuple(blocks)),
        profile=PROFILE_RICH,
        file_ids=file_ids,
        aliases=aliases,
        revision=revision,
    )


def file_record(
    file_id: str = "file_1",
    owner_page_id: str = "page_a",
    filename: str = "a.md",
    media_type: str = "text/markdown",
    size: int = 3,
    sha256: str = SHA,
    *,
    locations: Sequence[Mapping[str, Any]] = (),
    locations_note: str | None = "managed by adapter",
    revision: str = "rev-1",
    source_page_id: str | None = None,
    source_revision: str | None = None,
) -> FileRecord:
    return FileRecord(
        file_id=file_id,
        owner_page_id=owner_page_id,
        filename=filename,
        media_type=media_type,
        size=size,
        sha256=sha256,
        locations=tuple(locations),
        revision=revision,
        locations_note=locations_note,
        source_page_id=source_page_id,
        source_revision=source_revision,
    )


def relation(
    relation_id: str = "rel_1",
    source: str = "page:page_a",
    target: str = "page:page_b",
    relation_type: str = "references",
    anchor: str | None = None,
) -> RelationRecord:
    return RelationRecord(
        relation_id=relation_id, source=source, target=target, type=relation_type, anchor=anchor
    )


def alias(scope: str = SPACE_ID, name: str = "old", target: str = "page:page_a") -> AliasRecord:
    return AliasRecord(scope=scope, alias=name, target=target)


def space(
    pages: Iterable[PageRecord],
    root_page_id: str = "page_root",
    *,
    files: Iterable[FileRecord] = (),
    relations: Iterable[RelationRecord] = (),
    aliases: Iterable[AliasRecord] = (),
    space_id: str = SPACE_ID,
    revision: str = "rev-1",
) -> SpaceModel:
    return build_space(
        space_id,
        root_page_id,
        pages,
        files=files,
        relations=relations,
        aliases=aliases,
        revision=revision,
    )


def simple_space() -> SpaceModel:
    """root + 一个子页，合法最小 Space。"""

    return space([page("page_root", None, "000000", "根"), page("page_a", "page_root", "000000", "A")])


def codes(violations: Iterable[Violation]) -> set[str]:
    return {item.code for item in violations}


def of_severity(violations: Iterable[Violation], severity: str) -> list[Violation]:
    return [item for item in violations if item.severity == severity]


def bookshelf(model: SpaceModel) -> dict[str, Any]:
    """**书架**结构投影：对象、归属、关系（类型/方向/端点）、承诺的顺序。

    刻意不含标题与正文——判例 3 要求「书架相同、完整 Wiki 不同」。
    """

    return {
        "space_id": model.space_id,
        "root": model.root_page_id,
        "pages": sorted(
            (record.page_id, record.parent_id, record.order) for record in model.pages.values()
        ),
        "files": sorted(
            (record.file_id, record.owner_page_id) for record in model.files.values()
        ),
        "relations": sorted(
            (record.relation_id, record.type, record.source, record.target)
            for record in model.relations
        ),
        "aliases": sorted((record.scope, record.alias, record.target) for record in model.aliases),
    }


def full_wiki(model: SpaceModel) -> dict[str, Any]:
    """完整 Wiki 投影：书架 + 标题/正文/文件元信息（含 sha256）。"""

    data = bookshelf(model)
    data["titles"] = sorted((record.page_id, record.title) for record in model.pages.values())
    data["content"] = sorted(
        (record.page_id, record.content if isinstance(record.content, str) else ast.document_to_dict(record.content))
        for record in model.pages.values()
    )
    data["file_meta"] = sorted(
        (record.file_id, record.filename, record.size, record.sha256)
        for record in model.files.values()
    )
    return data


def judgment_start() -> SpaceModel:
    """01 §2.2 三个判例的共同起点。

    根 R 的子页依次为 A、C；B 是 A 的子页；C 的正文引用 B；B 的正文结论为「支持」。
    """

    root = page("page_root", None, "000000", "R", "根页")
    a = page("page_a", "page_root", "000000", "A", "A 的正文")
    c = rich_page(
        "page_c",
        (
            ast.Paragraph(
                (
                    ast.Text(text="见 "),
                    ast.Link(target="page:page_b", children=(ast.Text(text="B"),)),
                    ast.Text(text=" 的结论。"),
                ),
                block_id="b_c1",
            ),
        ),
        "page_root",
        "000010",
        "C",
    )
    b = page("page_b", "page_a", "000000", "B", "结论：支持")
    return space([root, a, c, b])

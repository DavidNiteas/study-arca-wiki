"""`wiki-page/v1` PageRecord（契约 Page与File §2）。

本层只校验**单条记录**是否合法：order 形状、content_profile 取值、content 与 profile
是否匹配、file_ids 是否有序 FileId 列表且无重复、aliases 是否字符串数组。
跨记录语义（单根/单父/无环/可达/同级 order 唯一/归属一致）由 `space/invariants` 承担
（契约把 `children` 定义为派生视图，不在这里存第二份可写权威）。

`content` 取 `str`（plain-markdown/v1）或 `Document`（rich-block/v1）——同一 Page 只有
一个 content_profile 和一个正文权威（契约 §2 不变量最后一条）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Sequence

from ..errors import InvalidId, Violation
from ..identity.ids import validate_file_id, validate_id
from ..identity.order import is_valid_order
from . import ast

PAGE_SCHEMA = "wiki-page/v1"

#: Plain Page：正文权威是 Markdown 文本（物理上 __index__.md）
PROFILE_PLAIN = "plain-markdown/v1"
#: Rich Page：正文权威是 wiki-content/v1 AST（物理上 __content__.json）
PROFILE_RICH = "rich-block/v1"

CONTENT_PROFILES: tuple[str, ...] = (PROFILE_PLAIN, PROFILE_RICH)


@dataclass(frozen=True)
class PageRecord:
    """一条 Page 记录。字段与契约 §2 字段表逐一对应。"""

    page_id: str
    parent_id: str | None
    order: str
    title: str
    content_profile: str
    content: str | ast.Document
    file_ids: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    revision: str = ""
    #: 生成视图标记：True = 该页由投影/聚合生成，人改正文属「改生成物」，
    #: 下一次受管写入会按投影重生成（load 仍如实报告当前字节）。不进语义投影与哈希。
    generated: bool = False

    schema: ClassVar[str] = PAGE_SCHEMA

    @property
    def is_root(self) -> bool:
        return self.parent_id is None

    def to_dict(self) -> dict[str, Any]:
        """schema 形状（物理载体由 adapters 决定，core 不关心）。

        plain 的 content 用裸字符串（契约只规定「当前 Profile 的逻辑正文」，未规定
        JSON 载体；rich 用 wiki-content/v1 文档）。见偏离记录 D3。
        `generated` 只在 True 时出现（保持既有 __page__.json 字节不动）。
        """

        if self.content_profile == PROFILE_RICH and isinstance(self.content, ast.Document):
            content: Any = ast.document_to_dict(self.content)
        else:
            content = self.content
        data: dict[str, Any] = {
            "schema": PAGE_SCHEMA,
            "page_id": self.page_id,
            "parent_id": self.parent_id,
            "order": self.order,
            "title": self.title,
            "content_profile": self.content_profile,
            "content": content,
            "file_ids": list(self.file_ids),
            "aliases": list(self.aliases),
            "revision": self.revision,
        }
        if self.generated:
            data["generated"] = True
        return data


def _violation(code: str, message: str, object_id: str) -> Violation:
    return Violation(code=code, message=message, object_id=object_id)


def validate_page(record: PageRecord) -> list[Violation]:
    """单条 Page 记录校验；返回全部诊断（不抛异常）。"""

    found: list[Violation] = []
    object_id = getattr(record, "page_id", "") or ""

    try:
        validate_id(record.page_id, "page")
    except InvalidId as exc:
        found.append(_violation("invalid_page_id", str(exc), object_id))

    if record.parent_id is not None:
        try:
            validate_id(record.parent_id, "page")
        except InvalidId as exc:
            found.append(_violation("invalid_parent_id", str(exc), object_id))
        else:
            if record.parent_id == record.page_id:
                found.append(
                    _violation("invalid_parent_id", "parent_id 不能指向自身（自环）", object_id)
                )

    if not is_valid_order(record.order):
        found.append(
            _violation("invalid_order", f"order 必须是六位非负整数字符串：{record.order!r}", object_id)
        )

    if not isinstance(record.title, str):
        found.append(_violation("invalid_title", "title 必须是字符串（可为空串）", object_id))

    profile = record.content_profile
    if profile not in CONTENT_PROFILES:
        found.append(
            _violation(
                "invalid_content_profile",
                f"content_profile 必须是 {CONTENT_PROFILES} 之一：{profile!r}",
                object_id,
            )
        )
    elif profile == PROFILE_PLAIN:
        if not isinstance(record.content, str):
            found.append(
                _violation(
                    "content_profile_mismatch",
                    f"plain-markdown/v1 的 content 必须是 str，实际 {type(record.content).__name__}",
                    object_id,
                )
            )
    else:  # PROFILE_RICH
        if not isinstance(record.content, ast.Document):
            found.append(
                _violation(
                    "content_profile_mismatch",
                    f"rich-block/v1 的 content 必须是 ast.Document，实际 {type(record.content).__name__}",
                    object_id,
                )
            )
        else:
            found.extend(ast.validate_document(record.content))

    if not isinstance(record.file_ids, (tuple, list)):
        found.append(_violation("invalid_file_ids", "file_ids 必须是有序 FileId 列表", object_id))
    else:
        seen: set[str] = set()
        for file_id in record.file_ids:
            try:
                validate_file_id(file_id)
            except InvalidId as exc:
                found.append(_violation("invalid_file_id", str(exc), object_id))
                continue
            if file_id in seen:
                found.append(
                    _violation("duplicate_file_id", f"file_ids 重复：{file_id}", object_id)
                )
            seen.add(file_id)

    if not isinstance(record.aliases, (tuple, list)):
        found.append(_violation("invalid_aliases", "aliases 必须是字符串数组", object_id))
    else:
        for alias in record.aliases:
            if not isinstance(alias, str):
                found.append(_violation("invalid_alias", f"alias 必须是字符串：{alias!r}", object_id))
            elif not alias:
                found.append(_violation("invalid_alias", "alias 不能为空字符串", object_id))

    if not isinstance(record.revision, str) or not record.revision:
        found.append(
            _violation("empty_revision", "revision 由 Backend 生成且不可省略（不透明修订值）", object_id)
        )

    if not isinstance(record.generated, bool):
        found.append(
            _violation(
                "invalid_generated_flag",
                f"generated 必须是 bool（生成视图标记）：{record.generated!r}",
                object_id,
            )
        )

    return found


def content_text(record: PageRecord) -> str | None:
    """plain 记录直接给正文；rich 记录返回 None（须显式投影，见 ast.to_markdown）。"""

    return record.content if isinstance(record.content, str) else None


def ordered_file_ids(record: PageRecord) -> Sequence[str]:
    """附属文件的排列视图（成员由 File.owner_page_id 派生，排列由本字段维护）。"""

    return tuple(record.file_ids)

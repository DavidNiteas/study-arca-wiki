"""wiki-content/v1 块模型 + 规范化 + Plain↔Rich 受限子集转换（契约 BlockAST）。

三段职责：

1. **块模型**（§1–§4）：`Document(blocks)`，Inline（text / link / hard_break），核心块
   （heading / paragraph / quote / code / list / table / image / audio / video / file /
   math / divider），Native Extension（native_extension）。
2. **规范化**（§6）：`normalize(document)` 把 marks 排序去重（不 trim 文本、不合并相邻
   text inline）；序列化时「空可选数组 → 省略」（`marks`/`caption`/`fallback`），
   语义数组（`blocks`/`inlines`/`rows`/`items`）永远保留。
3. **转换**（§5/§7）：`convert_markdown(text)` 手写受限解析器；`to_markdown(document)`
   写回。两者都返回「结果 + 诊断」，绝不只返回正文（§7 最后一条）。

声明子集（可证明无损）：ATX 标题、段落、有序/无序列表（含 2 空格缩进嵌套）、
GFM 管道表格（列数一致、单行单元格）、围栏代码块、独立图片行、分隔线、引用块。
声明之外的语法（Raw HTML、数学、行内图片、缩进代码、setext 标题、复杂表格…）
一律进 `degradations`，原文照旧留在正文里，**绝不静默丢弃**。

块 id：Rich 权威 AST 中 block.id 在 Page 内稳定唯一；Plain 解析所得 id 只是本次解析
的临时编号（`b1..bn`），不承诺跨编辑的块级引用（契约 §1）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, ClassVar, Iterable, Mapping, Sequence

from ..errors import Violation

CONTENT_SCHEMA = "wiki-content/v1"

#: 行内标记（契约 §2 Text.marks）
MARK_BOLD = "bold"
MARK_ITALIC = "italic"
MARK_CODE = "code"
MARK_UNDERLINE = "underline"
MARK_STRIKETHROUGH = "strikethrough"

MARKS: tuple[str, ...] = (MARK_BOLD, MARK_ITALIC, MARK_CODE, MARK_UNDERLINE, MARK_STRIKETHROUGH)

#: 支持写回 Markdown 的标记（underline 无 Markdown 语法 → 诊断）
WRITABLE_MARKS: tuple[str, ...] = (MARK_BOLD, MARK_ITALIC, MARK_CODE, MARK_STRIKETHROUGH)

# ---------------------------------------------------------------------------
# Inline（契约 §2）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Text:
    """文本。`text` 原样保存，类似 HTML 的字符串不解释为标签。"""

    text: str = ""
    marks: tuple[str, ...] = ()

    kind: ClassVar[str] = "text"


@dataclass(frozen=True)
class Link:
    """链接。显示文本（children）与目标（target）分离。"""

    target: str = ""
    children: tuple["Inline", ...] = ()

    kind: ClassVar[str] = "link"


@dataclass(frozen=True)
class HardBreak:
    kind: ClassVar[str] = "hard_break"


Inline = Text | Link | HardBreak

# ---------------------------------------------------------------------------
# Block（契约 §3 / §4）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Paragraph:
    inlines: tuple[Inline, ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "paragraph"


@dataclass(frozen=True)
class Heading:
    level: int = 1
    inlines: tuple[Inline, ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "heading"


@dataclass(frozen=True)
class Quote:
    children: tuple["Block", ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "quote"


@dataclass(frozen=True)
class Code:
    language: str | None = None
    text: str = ""
    block_id: str | None = None

    kind: ClassVar[str] = "code"


@dataclass(frozen=True)
class ListBlock:
    """有序列表项，每项是 blocks；禁止把缩进字符串作为层级权威。"""

    ordered: bool = False
    start: int | None = None
    items: tuple[tuple["Block", ...], ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "list"


@dataclass(frozen=True)
class TableCell:
    """表格单元格：可含多行内容（blocks）。"""

    blocks: tuple["Block", ...] = ()


@dataclass(frozen=True)
class Table:
    rows: tuple[tuple[TableCell, ...], ...] = ()
    header_rows: int = 1
    block_id: str | None = None

    kind: ClassVar[str] = "table"


@dataclass(frozen=True)
class Image:
    file_id: str = ""
    alt: str = ""
    caption: tuple[Inline, ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "image"


@dataclass(frozen=True)
class Audio:
    file_id: str = ""
    caption: tuple[Inline, ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "audio"


@dataclass(frozen=True)
class Video:
    file_id: str = ""
    poster_file_id: str | None = None
    caption: tuple[Inline, ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "video"


@dataclass(frozen=True)
class FileBlock:
    file_id: str = ""
    caption: tuple[Inline, ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "file"


@dataclass(frozen=True)
class Math:
    format: str = "latex"
    text: str = ""
    display: bool = False
    block_id: str | None = None

    kind: ClassVar[str] = "math"


@dataclass(frozen=True)
class Divider:
    block_id: str | None = None

    kind: ClassVar[str] = "divider"


@dataclass(frozen=True)
class NativeExtension:
    extension_type: str = ""
    native_version: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    fallback: tuple["Block", ...] = ()
    block_id: str | None = None

    kind: ClassVar[str] = "native_extension"


Block = Paragraph | Heading | Quote | Code | ListBlock | Table | Image | Audio | Video | FileBlock | Math | Divider | NativeExtension

BLOCK_TYPES: tuple[str, ...] = (
    "heading",
    "paragraph",
    "quote",
    "code",
    "list",
    "table",
    "image",
    "audio",
    "video",
    "file",
    "math",
    "divider",
    "native_extension",
)

#: 携带 file_id 的块（供 File 引用检查）
_FILE_BLOCK_TYPES = (Image, Audio, Video, FileBlock)


@dataclass(frozen=True)
class Document:
    """`wiki-content/v1` 文档：有序块数组。"""

    blocks: tuple[Block, ...] = ()

    schema: ClassVar[str] = CONTENT_SCHEMA


#: 空文档（契约 §5：空正文用空文档而非省略）
EMPTY_DOCUMENT = Document(blocks=())


# ---------------------------------------------------------------------------
# 规范化（契约 §6）
# ---------------------------------------------------------------------------


def _mark_rank(mark: str) -> int:
    try:
        return MARKS.index(mark)
    except ValueError:
        return len(MARKS)


def normalize_marks(marks: Iterable[str]) -> tuple[str, ...]:
    """marks 排序去重（契约 §6.3）。未知标记保留在末尾，由校验报告。"""

    seen: dict[str, None] = {}
    for mark in marks:
        seen.setdefault(mark, None)
    return tuple(sorted(seen, key=lambda mark: (_mark_rank(mark), mark)))


def _normalize_inline(node: Inline) -> Inline:
    if isinstance(node, Text):
        return Text(text=node.text, marks=normalize_marks(node.marks))
    if isinstance(node, Link):
        return Link(target=node.target, children=tuple(_normalize_inline(child) for child in node.children))
    return node


def _normalize_block(node: Block) -> Block:
    if isinstance(node, Paragraph):
        return Paragraph(inlines=tuple(_normalize_inline(item) for item in node.inlines), block_id=node.block_id)
    if isinstance(node, Heading):
        return Heading(
            level=node.level,
            inlines=tuple(_normalize_inline(item) for item in node.inlines),
            block_id=node.block_id,
        )
    if isinstance(node, Quote):
        return Quote(children=tuple(_normalize_block(item) for item in node.children), block_id=node.block_id)
    if isinstance(node, ListBlock):
        return ListBlock(
            ordered=node.ordered,
            start=node.start,
            items=tuple(tuple(_normalize_block(item) for item in group) for group in node.items),
            block_id=node.block_id,
        )
    if isinstance(node, Table):
        return Table(
            rows=tuple(
                tuple(TableCell(blocks=tuple(_normalize_block(item) for item in cell.blocks)) for cell in row)
                for row in node.rows
            ),
            header_rows=node.header_rows,
            block_id=node.block_id,
        )
    if isinstance(node, Image):
        return Image(
            file_id=node.file_id,
            alt=node.alt,
            caption=tuple(_normalize_inline(item) for item in node.caption),
            block_id=node.block_id,
        )
    if isinstance(node, Audio):
        return Audio(
            file_id=node.file_id,
            caption=tuple(_normalize_inline(item) for item in node.caption),
            block_id=node.block_id,
        )
    if isinstance(node, Video):
        return Video(
            file_id=node.file_id,
            poster_file_id=node.poster_file_id,
            caption=tuple(_normalize_inline(item) for item in node.caption),
            block_id=node.block_id,
        )
    if isinstance(node, FileBlock):
        return FileBlock(
            file_id=node.file_id,
            caption=tuple(_normalize_inline(item) for item in node.caption),
            block_id=node.block_id,
        )
    if isinstance(node, NativeExtension):
        return NativeExtension(
            extension_type=node.extension_type,
            native_version=node.native_version,
            payload=node.payload,
            fallback=tuple(_normalize_block(item) for item in node.fallback),
            block_id=node.block_id,
        )
    return node


def normalize(document: Document) -> Document:
    """返回规范化后的新 Document（不 trim 文本、不合并相邻 text inline）。"""

    return Document(blocks=tuple(_normalize_block(item) for item in document.blocks))


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------


def _inlines_violations(inlines: Sequence[Inline], block_id: str) -> list[Violation]:
    found: list[Violation] = []
    for node in inlines:
        if isinstance(node, Text):
            for mark in node.marks:
                if mark not in MARKS:
                    found.append(
                        Violation("invalid_mark", f"未知行内标记：{mark!r}", block_id)
                    )
        elif isinstance(node, Link):
            if not node.target:
                found.append(Violation("empty_link_target", "link.target 不能为空", block_id))
            found.extend(_inlines_violations(node.children, block_id))
    return found


def _block_violations(block: Block, block_ids: set[str], found: list[Violation]) -> None:
    label = block.block_id or ""
    if block.block_id is not None:
        if block.block_id in block_ids:
            found.append(Violation("duplicate_block_id", f"block id 重复：{block.block_id}", label))
        else:
            block_ids.add(block.block_id)

    if isinstance(block, Paragraph):
        found.extend(_inlines_violations(block.inlines, label))
    elif isinstance(block, Heading):
        if not 1 <= block.level <= 6:
            found.append(Violation("invalid_heading_level", f"heading level 必须 1–6：{block.level}", label))
        found.extend(_inlines_violations(block.inlines, label))
    elif isinstance(block, Quote):
        for child in block.children:
            _block_violations(child, block_ids, found)
    elif isinstance(block, ListBlock):
        if block.start is not None:
            if not isinstance(block.start, int) or isinstance(block.start, bool) or block.start < 0:
                found.append(Violation("invalid_list_start", f"list.start 必须是非负整数：{block.start!r}", label))
        for group in block.items:
            for child in group:
                _block_violations(child, block_ids, found)
    elif isinstance(block, Table):
        if block.header_rows < 0:
            found.append(Violation("invalid_header_rows", f"header_rows 不能为负：{block.header_rows}", label))
        widths = {len(row) for row in block.rows}
        if len(widths) > 1:
            found.append(
                Violation(
                    "table_not_rectangular",
                    f"表格列数不一致：{sorted(widths)}（扩展须显式建模，不靠 | 解析）",
                    label,
                )
            )
        for row in block.rows:
            for cell in row:
                for child in cell.blocks:
                    _block_violations(child, block_ids, found)
    elif isinstance(block, (Image, Audio, Video, FileBlock)):
        if not block.file_id:
            found.append(Violation("missing_file_id", f"{block.kind} 块必须携带 file_id", label))
        if isinstance(block, Video) and block.poster_file_id == "":
            found.append(Violation("invalid_poster_file_id", "poster_file_id 不能为空字符串（缺省请用 None）", label))
        caption = block.caption
        found.extend(_inlines_violations(caption, label))
    elif isinstance(block, Math):
        if not block.format:
            found.append(Violation("invalid_math_format", "math.format 必须显式声明", label))
    elif isinstance(block, NativeExtension):
        if not block.extension_type:
            found.append(Violation("missing_extension_type", "native_extension.extension_type 不能为空", label))
        for child in block.fallback:
            _block_violations(child, block_ids, found)


def validate_document(document: Document) -> list[Violation]:
    """块模型自身的结构校验（不含跨对象引用）。"""

    if not isinstance(document, Document):
        return [Violation("invalid_document", f"document 必须是 Document：{type(document).__name__}")]
    found: list[Violation] = []
    block_ids: set[str] = set()
    for block in document.blocks:
        _block_violations(block, block_ids, found)
    return found


# ---------------------------------------------------------------------------
# 查询辅助（派生视图，不写第二份权威）
# ---------------------------------------------------------------------------


def _iter_blocks(blocks: Sequence[Block]) -> Iterable[Block]:
    for block in blocks:
        yield block
        if isinstance(block, Quote):
            yield from _iter_blocks(block.children)
        elif isinstance(block, ListBlock):
            for group in block.items:
                yield from _iter_blocks(group)
        elif isinstance(block, Table):
            for row in block.rows:
                for cell in row:
                    yield from _iter_blocks(cell.blocks)
        elif isinstance(block, NativeExtension):
            yield from _iter_blocks(block.fallback)


def iter_blocks(document: Document) -> Iterable[Block]:
    """深度优先遍历全部块（含嵌套）。"""

    return _iter_blocks(document.blocks)


def block_ids(document: Document) -> tuple[str, ...]:
    """文档中出现的全部 block id（按出现顺序，可能含 None 之外的全部）。"""

    return tuple(block.block_id for block in iter_blocks(document) if block.block_id is not None)


def file_ids_in_document(document: Document) -> tuple[str, ...]:
    """正文中引用的 FileId（去重保序）。供 File 引用/删除前置检查。"""

    found: dict[str, None] = {}
    for block in iter_blocks(document):
        if isinstance(block, _FILE_BLOCK_TYPES):
            found.setdefault(block.file_id, None)
        if isinstance(block, Video) and block.poster_file_id:
            found.setdefault(block.poster_file_id, None)
    return tuple(found)


def contains_block(document: Document, target_id: str) -> bool:
    return any(item == target_id for item in block_ids(document))


def _iter_inlines(inlines: Sequence[Inline]) -> Iterable[Inline]:
    for node in inlines:
        yield node
        if isinstance(node, Link):
            yield from _iter_inlines(node.children)


def iter_inlines(document: Document) -> Iterable[Inline]:
    """深度优先遍历全部 inline（含 link 子节点与 caption）。"""

    for block in iter_blocks(document):
        if isinstance(block, (Paragraph, Heading)):
            yield from _iter_inlines(block.inlines)
        elif isinstance(block, (Image, Audio, Video, FileBlock)):
            yield from _iter_inlines(block.caption)


def link_targets(document: Document) -> tuple[str, ...]:
    """正文中出现的全部链接目标（按出现顺序）。"""

    return tuple(node.target for node in iter_inlines(document) if isinstance(node, Link))


# ---------------------------------------------------------------------------
# 序列化（schema 层形状；物理载体归 adapters）
# ---------------------------------------------------------------------------


def _inline_to_dict(node: Inline) -> dict[str, Any]:
    if isinstance(node, Text):
        data: dict[str, Any] = {"type": "text", "text": node.text}
        if node.marks:
            data["marks"] = list(node.marks)
        return data
    if isinstance(node, Link):
        data = {"type": "link", "target": node.target}
        if node.children:
            data["children"] = [_inline_to_dict(child) for child in node.children]
        return data
    return {"type": "hard_break"}


def _cell_to_dict(cell: TableCell) -> dict[str, Any]:
    return {"blocks": [_block_to_dict(item) for item in cell.blocks]}


def _block_to_dict(block: Block) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if block.block_id is not None:
        data["id"] = block.block_id
    data["type"] = block.kind

    if isinstance(block, Paragraph):
        data["inlines"] = [_inline_to_dict(item) for item in block.inlines]
    elif isinstance(block, Heading):
        data["level"] = block.level
        data["inlines"] = [_inline_to_dict(item) for item in block.inlines]
    elif isinstance(block, Quote):
        data["children"] = [_block_to_dict(item) for item in block.children]
    elif isinstance(block, Code):
        if block.language:
            data["language"] = block.language
        data["text"] = block.text
    elif isinstance(block, ListBlock):
        data["ordered"] = block.ordered
        if block.start is not None:
            data["start"] = block.start
        data["items"] = [[_block_to_dict(item) for item in group] for group in block.items]
    elif isinstance(block, Table):
        data["rows"] = [[_cell_to_dict(cell) for cell in row] for row in block.rows]
        data["header_rows"] = block.header_rows
    elif isinstance(block, Image):
        data["file_id"] = block.file_id
        if block.alt:
            data["alt"] = block.alt
        if block.caption:
            data["caption"] = [_inline_to_dict(item) for item in block.caption]
    elif isinstance(block, Audio):
        data["file_id"] = block.file_id
        if block.caption:
            data["caption"] = [_inline_to_dict(item) for item in block.caption]
    elif isinstance(block, Video):
        data["file_id"] = block.file_id
        if block.poster_file_id:
            data["poster_file_id"] = block.poster_file_id
        if block.caption:
            data["caption"] = [_inline_to_dict(item) for item in block.caption]
    elif isinstance(block, FileBlock):
        data["file_id"] = block.file_id
        if block.caption:
            data["caption"] = [_inline_to_dict(item) for item in block.caption]
    elif isinstance(block, Math):
        data["format"] = block.format
        data["text"] = block.text
        data["display"] = block.display
    elif isinstance(block, Divider):
        pass
    elif isinstance(block, NativeExtension):
        data["extension_type"] = block.extension_type
        if block.native_version:
            data["native_version"] = block.native_version
        data["payload"] = dict(block.payload)
        if block.fallback:
            data["fallback"] = {"blocks": [_block_to_dict(item) for item in block.fallback]}
    return data


def document_to_dict(document: Document) -> dict[str, Any]:
    """规范化后的 schema 形状（空可选数组省略，契约 §6.3）。"""

    normalized = normalize(document)
    return {"schema": CONTENT_SCHEMA, "blocks": [_block_to_dict(item) for item in normalized.blocks]}


def _inline_from_dict(data: Mapping[str, Any]) -> Inline:
    kind = data.get("type")
    if kind == "text":
        return Text(text=str(data.get("text", "")), marks=tuple(data.get("marks") or ()))
    if kind == "link":
        return Link(
            target=str(data.get("target", "")),
            children=tuple(_inline_from_dict(item) for item in data.get("children") or ()),
        )
    if kind == "hard_break":
        return HardBreak()
    raise ValueError(f"未知 inline 类型：{kind!r}")


def _block_from_dict(data: Mapping[str, Any]) -> Block:
    kind = data.get("type")
    block_id = data.get("id")
    if kind == "paragraph":
        return Paragraph(inlines=tuple(_inline_from_dict(item) for item in data.get("inlines") or ()), block_id=block_id)
    if kind == "heading":
        return Heading(
            level=int(data.get("level", 1)),
            inlines=tuple(_inline_from_dict(item) for item in data.get("inlines") or ()),
            block_id=block_id,
        )
    if kind == "quote":
        return Quote(children=tuple(_block_from_dict(item) for item in data.get("children") or ()), block_id=block_id)
    if kind == "code":
        return Code(language=data.get("language"), text=str(data.get("text", "")), block_id=block_id)
    if kind == "list":
        return ListBlock(
            ordered=bool(data.get("ordered", False)),
            start=data.get("start"),
            items=tuple(tuple(_block_from_dict(item) for item in group) for group in data.get("items") or ()),
            block_id=block_id,
        )
    if kind == "table":
        return Table(
            rows=tuple(
                tuple(TableCell(blocks=tuple(_block_from_dict(item) for item in (cell or {}).get("blocks") or ())) for cell in row)
                for row in data.get("rows") or ()
            ),
            header_rows=int(data.get("header_rows", 1)),
            block_id=block_id,
        )
    if kind == "image":
        return Image(
            file_id=str(data.get("file_id", "")),
            alt=str(data.get("alt", "")),
            caption=tuple(_inline_from_dict(item) for item in data.get("caption") or ()),
            block_id=block_id,
        )
    if kind == "audio":
        return Audio(
            file_id=str(data.get("file_id", "")),
            caption=tuple(_inline_from_dict(item) for item in data.get("caption") or ()),
            block_id=block_id,
        )
    if kind == "video":
        return Video(
            file_id=str(data.get("file_id", "")),
            poster_file_id=data.get("poster_file_id"),
            caption=tuple(_inline_from_dict(item) for item in data.get("caption") or ()),
            block_id=block_id,
        )
    if kind == "file":
        return FileBlock(
            file_id=str(data.get("file_id", "")),
            caption=tuple(_inline_from_dict(item) for item in data.get("caption") or ()),
            block_id=block_id,
        )
    if kind == "math":
        return Math(
            format=str(data.get("format", "")),
            text=str(data.get("text", "")),
            display=bool(data.get("display", False)),
            block_id=block_id,
        )
    if kind == "divider":
        return Divider(block_id=block_id)
    if kind == "native_extension":
        fallback = data.get("fallback") or {}
        return NativeExtension(
            extension_type=str(data.get("extension_type", "")),
            native_version=str(data.get("native_version", "")),
            payload=dict(data.get("payload") or {}),
            fallback=tuple(_block_from_dict(item) for item in fallback.get("blocks") or ()),
            block_id=block_id,
        )
    raise ValueError(f"未知 block 类型：{kind!r}")


def document_from_dict(data: Mapping[str, Any]) -> Document:
    schema = data.get("schema")
    if schema != CONTENT_SCHEMA:
        raise ValueError(f"schema 必须是 {CONTENT_SCHEMA}，实际 {schema!r}")
    return normalize(Document(blocks=tuple(_block_from_dict(item) for item in data.get("blocks") or ())))


# ---------------------------------------------------------------------------
# 转换结果（契约 §7）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Degradation:
    """一次有意损失：`kind` 机器可判，`detail` 给人看。"""

    kind: str
    detail: str
    line: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "detail": self.detail, "line": self.line}


@dataclass(frozen=True)
class ConversionResult:
    """转换结果：document + degradations + unresolved_references + source_revision。

    支持三元解包（`document, degradations, unresolved = convert_markdown(text)`）。
    """

    document: Document
    degradations: tuple[Degradation, ...] = ()
    unresolved_references: tuple[str, ...] = ()
    source_revision: str | None = None

    def __iter__(self):  # type: ignore[override]
        yield self.document
        yield self.degradations
        yield self.unresolved_references

    @property
    def lossless(self) -> bool:
        return not self.degradations and not self.unresolved_references

    def to_dict(self) -> dict[str, Any]:
        return {
            "document": document_to_dict(self.document),
            "degradations": [item.to_dict() for item in self.degradations],
            "unresolved_references": list(self.unresolved_references),
            "source_revision": self.source_revision,
        }


@dataclass(frozen=True)
class MarkdownProjection:
    """AST → Markdown 投影结果（投影不成为正文权威，契约 §5）。"""

    text: str
    degradations: tuple[Degradation, ...] = ()

    @property
    def lossless(self) -> bool:
        return not self.degradations


# ---------------------------------------------------------------------------
# Markdown → AST：手写受限解析器
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*)$")
_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)[ \t]*$")
_DIVIDER_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_QUOTE_RE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
_ITEM_RE = re.compile(r"^(\s*)([-*+]|(\d{1,9})[.)])[ \t]+(.*)$")
_IMAGE_RE = re.compile(r"^ {0,3}!\[([^\]]*)\]\(\s*([^)\s]+)\s*\)\s*$")
_LINK_RE = re.compile(r"\[([^\[\]]*)\]\(\s*([^)\s]+)\s*\)")
_INLINE_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(\s*([^)\s]+)\s*\)")
_HTML_RE = re.compile(r"</?[A-Za-z][^>]*>|<!--.*?-->")
_MATH_RE = re.compile(r"\$[^$\n]+\$")
_TABLE_DELIM_CELL_RE = re.compile(r"^:?-+:?$")

#: 声明外语法（终修轮 C5）：命中即降级，原文进 Degradation.detail
_SETEXT_UNDERLINE_RE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
_FOOTNOTE_DEF_RE = re.compile(r"^ {0,3}\[\^([^\]]+)\]:[ \t]*(.*)$")
_FOOTNOTE_REF_RE = re.compile(r"\[\^[^\]]+\]")
_REF_DEF_RE = re.compile(r"^ {0,3}\[([^\[\]^][^\]]*)\]:[ \t]*(\S.*)$")
_REFERENCE_LINK_RE = re.compile(r"\[[^\[\]]*\]\[[^\[\]]*\]")
_TASK_ITEM_RE = re.compile(r"^\[[ xX]\](?:[ \t]|$)")

_ESCAPABLE = set("\\`*_{}[]()#+-.!|~<>")

#: 声明支持的链接协议（其余进 diagnostics）
_LOGICAL_PREFIXES = ("page:", "file:", "block:")


def _split_row(line: str) -> list[str]:
    body = line.strip()
    if body.startswith("|"):
        body = body[1:]
    if body.endswith("|") and not body.endswith("\\|"):
        body = body[:-1]
    return [cell.strip() for cell in body.split("|")]


def _is_table_delimiter(line: str) -> bool:
    if "|" not in line:
        return False
    cells = _split_row(line)
    return bool(cells) and all(_TABLE_DELIM_CELL_RE.match(cell) for cell in cells)


def _is_indented(line: str) -> bool:
    """缩进代码块的判定：≥4 空格或制表符起头。"""

    return len(line) - len(line.lstrip(" \t")) >= 4


class _Parser:
    def __init__(self, resolver: Callable[[str], bool] | None = None) -> None:
        self.degradations: list[Degradation] = []
        self.unresolved: list[str] = []
        self.resolver = resolver
        self._block_counter = 0

    # -- ids ---------------------------------------------------------------
    def _next_id(self) -> str:
        self._block_counter += 1
        return f"b{self._block_counter}"

    def _degrade(self, kind: str, detail: str, line: int = 0) -> None:
        self.degradations.append(Degradation(kind=kind, detail=detail, line=line))

    # -- blocks ------------------------------------------------------------
    def parse(self, text: str) -> tuple[Block, ...]:
        return self.parse_lines(text.splitlines())

    def parse_lines(self, lines: Sequence[str], *, base_line: int = 0) -> tuple[Block, ...]:
        blocks: list[Block] = []
        index = 0
        total = len(lines)
        while index < total:
            raw = lines[index]
            lineno = base_line + index + 1
            if not raw.strip():
                index += 1
                continue

            # 围栏代码
            fence = _FENCE_OPEN_RE.match(raw)
            if fence:
                index = self._parse_code_fence(lines, index, fence, blocks, base_line)
                continue

            # YAML frontmatter（只在文档最开头；声明外语法 → 降级 + 原文保留）
            if base_line == 0 and index == 0 and raw.strip() in ("---", "+++"):
                consumed = self._parse_frontmatter(lines, index, blocks, lineno)
                if consumed:
                    index = consumed
                    continue

            # ATX 标题
            heading = _HEADING_RE.match(raw)
            if heading:
                level = len(heading.group(1))
                content = re.sub(r"[ \t]+#+[ \t]*$", "", heading.group(2)).strip()
                blocks.append(
                    Heading(level=level, inlines=self.parse_inlines(content, lineno), block_id=self._next_id())
                )
                index += 1
                continue

            # 缩进代码块（4 空格 / 制表符）：声明外语法 → 降级为 Code，原文进 detail
            if _is_indented(raw):
                index = self._parse_indented_code(lines, index, blocks, lineno)
                continue

            # 分隔线
            if _DIVIDER_RE.match(raw):
                blocks.append(Divider(block_id=self._next_id()))
                index += 1
                continue

            # 引用块
            if _QUOTE_RE.match(raw):
                collected: list[str] = []
                while index < total and _QUOTE_RE.match(lines[index]):
                    collected.append(_QUOTE_RE.match(lines[index]).group(1))  # type: ignore[union-attr]
                    index += 1
                blocks.append(
                    Quote(children=self.parse_lines(collected, base_line=lineno - 1), block_id=self._next_id())
                )
                continue

            # 表格（当前行 + 下一行分隔行）
            if "|" in raw and index + 1 < total and _is_table_delimiter(lines[index + 1]):
                consumed = self._parse_table(lines, index, blocks, lineno)
                if consumed:
                    index = consumed
                    continue

            # 列表
            item = _ITEM_RE.match(raw)
            if item:
                index = self._parse_list(lines, index, blocks, base_line)
                continue

            # 独立图片行
            image = _IMAGE_RE.match(raw)
            if image:
                alt, target = image.group(1), image.group(2)
                if target.startswith("file:") and target[5:]:
                    blocks.append(
                        Image(file_id=target[5:], alt=alt, block_id=self._next_id())
                    )
                else:
                    self._degrade(
                        "image_target_not_file",
                        f"图片块必须引用 file:<FileId>，实际 {target!r}（已按段落原文保留）",
                        lineno,
                    )
                    blocks.append(
                        Paragraph(inlines=self.parse_inlines(raw.strip(), lineno), block_id=self._next_id())
                    )
                index += 1
                continue

            # Raw HTML
            if raw.lstrip().startswith("<"):
                self._degrade("raw_html", f"Raw HTML 不在无损子集内：{raw.strip()[:60]}", lineno)
                blocks.append(Paragraph(inlines=(Text(text=raw.strip()),), block_id=self._next_id()))
                index += 1
                continue

            # 脚注定义（先于引用式链接定义判定：[^1]: 两者都匹配）
            footnote_def = _FOOTNOTE_DEF_RE.match(raw)
            if footnote_def:
                self._degrade(
                    "footnote",
                    f"脚注定义不在无损子集内：{raw.strip()}（脚注 {footnote_def.group(1)!r}）",
                    lineno,
                )
                blocks.append(self._raw_paragraph([raw]))
                index += 1
                continue

            # 引用式链接定义
            ref_def = _REF_DEF_RE.match(raw)
            if ref_def:
                self._degrade(
                    "reference_link",
                    f"引用式链接定义不在无损子集内：{raw.strip()}（标签 {ref_def.group(1)!r}）",
                    lineno,
                )
                blocks.append(self._raw_paragraph([raw]))
                index += 1
                continue

            # 块级数学 $$ … $$
            if raw.lstrip().startswith("$$"):
                index = self._parse_block_math(lines, index, blocks, lineno)
                continue

            # 段落
            index = self._parse_paragraph(lines, index, blocks, base_line)
        return tuple(blocks)

    # -- 声明外语法的降级解析（终修轮 C5） --------------------------------
    def _raw_paragraph(self, raw_lines: Sequence[str]) -> Paragraph:
        """原文照旧留在正文里（按 HardBreak 分行），供降级语法使用。"""

        inlines: list[Inline] = []
        for offset, text in enumerate(raw_lines):
            if offset:
                inlines.append(HardBreak())
            inlines.append(Text(text=text.strip()))
        return Paragraph(inlines=tuple(inlines), block_id=self._next_id())

    def _parse_frontmatter(
        self, lines: Sequence[str], index: int, blocks: list[Block], lineno: int
    ) -> int:
        opener = lines[index].strip()
        closer = "---" if opener == "---" else "+++"
        end: int | None = None
        for cursor in range(index + 1, min(len(lines), index + 64)):
            if lines[cursor].strip() in (closer, "..."):
                end = cursor
                break
        if end is None:
            return 0  # 没有闭合行：按分隔线/原文处理，不猜
        body = [line for line in lines[index + 1 : end] if line.strip()]
        # 只有整块都像 YAML/TOML 键值行时才认定为 frontmatter，避免误吞正文
        looks_like_meta = bool(body) and all(
            ":" in line or line.lstrip().startswith(("-", "#", "[")) for line in body
        )
        if not looks_like_meta:
            return 0
        raw = lines[index : end + 1]
        self._degrade(
            "frontmatter",
            "YAML/TOML frontmatter 不在无损子集内：\n" + "\n".join(raw),
            lineno,
        )
        blocks.append(self._raw_paragraph(raw))
        return end + 1

    def _parse_indented_code(self, lines: Sequence[str], index: int, blocks: list[Block], lineno: int) -> int:
        collected: list[str] = []
        cursor = index
        while cursor < len(lines):
            line = lines[cursor]
            if not line.strip():
                look = cursor + 1
                while look < len(lines) and not lines[look].strip():
                    look += 1
                if look < len(lines) and _is_indented(lines[look]):
                    collected.append("")
                    cursor += 1
                    continue
                break
            if not _is_indented(line):
                break
            collected.append(line[4:] if line.startswith("    ") else line.lstrip("\t"))
            cursor += 1
        self._degrade(
            "indented_code",
            "缩进代码块（4 空格/制表符）不在无损子集内：" + (collected[0] if collected else ""),
            lineno,
        )
        blocks.append(Code(language=None, text="\n".join(collected), block_id=self._next_id()))
        return cursor

    def _parse_block_math(self, lines: Sequence[str], index: int, blocks: list[Block], lineno: int) -> int:
        raw_lines = [lines[index]]
        cursor = index + 1
        single_line = lines[index].strip().endswith("$$") and len(lines[index].strip()) > 2
        if not single_line:
            while cursor < len(lines):
                raw_lines.append(lines[cursor])
                if lines[cursor].strip().endswith("$$"):
                    cursor += 1
                    break
                cursor += 1
        self._degrade(
            "block_math",
            "块级数学（$$ … $$）不在无损子集内：\n" + "\n".join(raw_lines),
            lineno,
        )
        blocks.append(self._raw_paragraph(raw_lines))
        return cursor

    def _parse_code_fence(
        self,
        lines: Sequence[str],
        index: int,
        fence: re.Match[str],
        blocks: list[Block],
        base_line: int,
    ) -> int:
        marker = fence.group(1)
        language = fence.group(2) or None
        char = marker[0]
        minimum = len(marker)
        collected: list[str] = []
        cursor = index + 1
        closed = False
        while cursor < len(lines):
            line = lines[cursor]
            stripped = line.strip()
            if stripped and set(stripped) == {char} and len(stripped) >= minimum:
                closed = True
                cursor += 1
                break
            collected.append(line)
            cursor += 1
        if not closed:
            self._degrade(
                "unterminated_code_fence",
                f"围栏代码块未闭合（{marker}），已按剩余全文收为代码块",
                base_line + index + 1,
            )
        blocks.append(
            Code(language=language, text="\n".join(collected), block_id=self._next_id())
        )
        return cursor

    def _parse_table(self, lines: Sequence[str], index: int, blocks: list[Block], lineno: int) -> int:
        header = _split_row(lines[index])
        width = len(header)
        body_rows: list[list[str]] = []
        cursor = index + 2
        mismatch = False
        while cursor < len(lines):
            line = lines[cursor]
            if not line.strip() or "|" not in line:
                break
            if _HEADING_RE.match(line) or _FENCE_OPEN_RE.match(line) or _DIVIDER_RE.match(line):
                break
            cells = _split_row(line)
            if len(cells) != width:
                mismatch = True
                break
            body_rows.append(cells)
            cursor += 1

        if mismatch:
            # 复杂表格：显式报告，原文按段落保留（绝不静默丢弃）
            raw_lines = lines[index:cursor]
            self._degrade(
                "table_column_mismatch",
                f"表格列数不一致（表头 {width} 列），不在无损子集内：已按段落原文保留",
                lineno,
            )
            inlines: list[Inline] = []
            for offset, text in enumerate(raw_lines):
                if offset:
                    inlines.append(HardBreak())
                inlines.append(Text(text=text.strip()))
            blocks.append(Paragraph(inlines=tuple(inlines), block_id=self._next_id()))
            return cursor

        rows: list[tuple[TableCell, ...]] = [
            tuple(TableCell(blocks=(Paragraph(inlines=self.parse_inlines(cell, lineno), block_id=self._next_id()),)) for cell in header)
        ]
        for row in body_rows:
            rows.append(
                tuple(
                    TableCell(blocks=(Paragraph(inlines=self.parse_inlines(cell, lineno), block_id=self._next_id()),))
                    for cell in row
                )
            )
        blocks.append(Table(rows=tuple(rows), header_rows=1, block_id=self._next_id()))
        return cursor

    def _parse_list(self, lines: Sequence[str], index: int, blocks: list[Block], base_line: int) -> int:
        first = _ITEM_RE.match(lines[index])
        assert first is not None
        base_indent = len(first.group(1))
        ordered = first.group(3) is not None
        start = int(first.group(3)) if ordered else None
        items: list[tuple[Block, ...]] = []
        cursor = index

        while cursor < len(lines):
            match = _ITEM_RE.match(lines[cursor])
            if not match:
                break
            indent = len(match.group(1))
            if indent != base_indent:
                break
            is_ordered = match.group(3) is not None
            if is_ordered != ordered:
                self._degrade(
                    "mixed_list_markers",
                    "同一列表内混用有序/无序标记，已在此处断开列表",
                    base_line + cursor + 1,
                )
                break
            first_line = match.group(4)
            item_lineno = base_line + cursor + 1
            # 任务列表复选框：声明外语法 → 降级（原文仍留在列表项文本里，终修轮 C5）
            if _TASK_ITEM_RE.match(first_line):
                self._degrade(
                    "task_list",
                    f"任务列表复选框不在无损子集内：{first_line}",
                    item_lineno,
                )
            cursor += 1
            content_lines = [first_line]
            while cursor < len(lines):
                line = lines[cursor]
                if not line.strip():
                    # 空行：若下一行仍属于本项（更深缩进）则继续，否则结束列表
                    lookahead = cursor + 1
                    if lookahead < len(lines):
                        next_match = _ITEM_RE.match(lines[lookahead])
                        next_indent = len(next_match.group(1)) if next_match else len(lines[lookahead]) - len(
                            lines[lookahead].lstrip()
                        )
                        if next_indent > base_indent:
                            content_lines.append("")
                            cursor += 1
                            continue
                    break
                next_match = _ITEM_RE.match(line)
                if next_match and len(next_match.group(1)) <= base_indent:
                    break
                if not next_match:
                    indent_of_line = len(line) - len(line.lstrip())
                    if indent_of_line <= base_indent:
                        break
                strip_width = min(base_indent + 2, len(line) - len(line.lstrip()))
                content_lines.append(line[strip_width:])
                cursor += 1
            children = self.parse_lines(content_lines, base_line=base_line + cursor - len(content_lines))
            if not children:
                children = (Paragraph(inlines=(), block_id=self._next_id()),)
            items.append(children)
            # 空行分隔：只有「同缩进、同标记类型」的下一项才继续本列表；
            # 否则列表到此结束（空行后的另一种列表是**新块**，不算混用标记）。
            blank_seen = False
            while cursor < len(lines) and not lines[cursor].strip():
                blank_seen = True
                cursor += 1
            if blank_seen:
                following = _ITEM_RE.match(lines[cursor]) if cursor < len(lines) else None
                same_kind = bool(
                    following
                    and len(following.group(1)) == base_indent
                    and (following.group(3) is not None) == ordered
                )
                if not same_kind:
                    break

        blocks.append(ListBlock(ordered=ordered, start=start, items=tuple(items), block_id=self._next_id()))
        return cursor

    def _parse_paragraph(self, lines: Sequence[str], index: int, blocks: list[Block], base_line: int) -> int:
        collected: list[str] = []
        first_lineno = base_line + index + 1
        cursor = index
        while cursor < len(lines):
            line = lines[cursor]
            if not line.strip():
                break
            # setext 标题下划线（=== / ---）单独成行：声明外语法，就地转标题并降级（终修轮 C5）
            if collected and _SETEXT_UNDERLINE_RE.match(line):
                break
            if collected and self._starts_block(lines, cursor):
                break
            collected.append(line.strip())
            cursor += 1

        if collected and cursor < len(lines):
            underline = _SETEXT_UNDERLINE_RE.match(lines[cursor])
            if underline:
                marks = underline.group(1)
                level = 1 if marks.startswith("=") else 2
                raw = "\n".join(collected) + "\n" + lines[cursor]
                self._degrade(
                    "setext_heading",
                    f"setext 标题不在无损子集内（已按 level {level} 标题识别）：\n{raw}",
                    first_lineno,
                )
                inlines: list[Inline] = []
                for offset, text in enumerate(collected):
                    if offset:
                        inlines.append(HardBreak())
                    inlines.extend(self.parse_inlines(text, first_lineno + offset))
                blocks.append(Heading(level=level, inlines=tuple(inlines), block_id=self._next_id()))
                return cursor + 1

        inlines = []
        for offset, text in enumerate(collected):
            if offset:
                inlines.append(HardBreak())
            inlines.extend(self.parse_inlines(text, first_lineno + offset))
        blocks.append(Paragraph(inlines=tuple(inlines), block_id=self._next_id()))
        return cursor

    def _starts_block(self, lines: Sequence[str], index: int) -> bool:
        line = lines[index]
        if _FENCE_OPEN_RE.match(line) or _HEADING_RE.match(line) or _DIVIDER_RE.match(line):
            return True
        if _QUOTE_RE.match(line) or _ITEM_RE.match(line) or _IMAGE_RE.match(line):
            return True
        if line.lstrip().startswith("<"):
            return True
        return "|" in line and index + 1 < len(lines) and _is_table_delimiter(lines[index + 1])

    # -- inlines -----------------------------------------------------------
    def parse_inlines(self, text: str, line: int = 0) -> tuple[Inline, ...]:
        out: list[Inline] = []
        buffer: list[str] = []

        def flush() -> None:
            if buffer:
                out.append(Text(text="".join(buffer)))
                buffer.clear()

        index = 0
        length = len(text)
        while index < length:
            char = text[index]

            if char == "\\" and index + 1 < length and text[index + 1] in _ESCAPABLE:
                buffer.append(text[index + 1])
                index += 2
                continue

            if char == "`":
                closing = text.find("`", index + 1)
                if closing == -1:
                    self._degrade("unclosed_code_span", f"未闭合行内代码：{text[index:][:40]}", line)
                    buffer.append(char)
                    index += 1
                    continue
                flush()
                out.append(Text(text=text[index + 1 : closing], marks=(MARK_CODE,)))
                index = closing + 1
                continue

            if text.startswith("**", index) or text.startswith("__", index):
                delimiter = text[index : index + 2]
                if delimiter == "__" and index > 0 and text[index - 1].isalnum():
                    buffer.append(char)
                    index += 1
                    continue
                closing = text.find(delimiter, index + 2)
                if closing <= index + 2:
                    buffer.append(delimiter)
                    index += 2
                    continue
                inner = self.parse_inlines(text[index + 2 : closing], line)
                flush()
                out.extend(_apply_mark(inner, MARK_BOLD))
                index = closing + 2
                continue

            if char in "*_":
                if char == "_" and index > 0 and text[index - 1].isalnum():
                    buffer.append(char)
                    index += 1
                    continue
                closing = text.find(char, index + 1)
                if closing <= index + 1:
                    buffer.append(char)
                    index += 1
                    continue
                inner = self.parse_inlines(text[index + 1 : closing], line)
                flush()
                out.extend(_apply_mark(inner, MARK_ITALIC))
                index = closing + 1
                continue

            if text.startswith("~~", index):
                closing = text.find("~~", index + 2)
                if closing <= index + 2:
                    buffer.append("~~")
                    index += 2
                    continue
                inner = self.parse_inlines(text[index + 2 : closing], line)
                flush()
                out.extend(_apply_mark(inner, MARK_STRIKETHROUGH))
                index = closing + 2
                continue

            if text.startswith("![", index):
                match = _INLINE_IMAGE_RE.match(text, index)
                if match:
                    self._degrade(
                        "inline_image_not_block",
                        f"行内图片不在无损子集内（image 是块级）：{match.group(0)}",
                        line,
                    )
                    buffer.append(match.group(0))
                    index = match.end()
                    continue

            if char == "[":
                footnote = _FOOTNOTE_REF_RE.match(text, index)
                if footnote:
                    self._degrade(
                        "footnote",
                        f"脚注引用不在无损子集内：{footnote.group(0)}",
                        line,
                    )
                    buffer.append(footnote.group(0))
                    index = footnote.end()
                    continue
                reference_link = _REFERENCE_LINK_RE.match(text, index)
                if reference_link:
                    self._degrade(
                        "reference_link",
                        f"引用式链接不在无损子集内：{reference_link.group(0)}",
                        line,
                    )
                    buffer.append(reference_link.group(0))
                    index = reference_link.end()
                    continue
                match = _LINK_RE.match(text, index)
                if match:
                    target = match.group(2)
                    flush()
                    out.append(
                        Link(target=target, children=self.parse_inlines(match.group(1), line))
                    )
                    if self.resolver is not None and target.startswith(_LOGICAL_PREFIXES):
                        if not self.resolver(target):
                            self.unresolved.append(target)
                    index = match.end()
                    continue
                buffer.append(char)
                index += 1
                continue

            if char == "<":
                match = _HTML_RE.match(text, index)
                if match:
                    self._degrade("raw_html_inline", f"Raw HTML 不在无损子集内：{match.group(0)}", line)
                    buffer.append(match.group(0))
                    index = match.end()
                    continue

            if char == "$":
                match = _MATH_RE.match(text, index)
                if match:
                    self._degrade(
                        "unsupported_math", f"数学不在无损子集内：{match.group(0)}", line
                    )
                    buffer.append(match.group(0))
                    index = match.end()
                    continue

            buffer.append(char)
            index += 1

        flush()
        return tuple(out)


def _apply_mark(inlines: Sequence[Inline], mark: str) -> list[Inline]:
    result: list[Inline] = []
    for node in inlines:
        if isinstance(node, Text):
            result.append(Text(text=node.text, marks=tuple(node.marks) + (mark,)))
        elif isinstance(node, Link):
            result.append(Link(target=node.target, children=tuple(_apply_mark(node.children, mark))))
        else:
            result.append(node)
    return result


def convert_markdown(
    text: str,
    *,
    source_revision: str | None = None,
    resolver: Callable[[str], bool] | None = None,
) -> ConversionResult:
    """Plain Markdown → AST（受限子集），同时返回诊断（契约 §7）。

    - 声明子集外的语法进 `degradations`，原文仍留在正文里（不静默丢弃）。
    - `resolver(ref) -> bool`：可选，给逻辑引用做绑定判定；返回 False 的引用进
      `unresolved_references`（core 不猜绑定，跨 Space 引用交由适配器/互操作层）。
    """

    if not isinstance(text, str):
        raise TypeError(f"convert_markdown 只接受 str，实际 {type(text).__name__}")
    parser = _Parser(resolver=resolver)
    blocks = parser.parse(text)
    document = normalize(Document(blocks=blocks))
    return ConversionResult(
        document=document,
        degradations=tuple(parser.degradations),
        unresolved_references=tuple(dict.fromkeys(parser.unresolved)),
        source_revision=source_revision,
    )


# ---------------------------------------------------------------------------
# AST → Markdown：投影（有损时报告）
# ---------------------------------------------------------------------------

_ESCAPE_CHARS = set("\\`*[]~_")


def _escape(text: str, *, table: bool = False) -> str:
    out: list[str] = []
    for char in text:
        if char in _ESCAPE_CHARS:
            out.append("\\" + char)
        elif table and char == "|":
            out.append("\\|")
        else:
            out.append(char)
    return "".join(out)


def _render_inlines(inlines: Sequence[Inline], degradations: list[Degradation], *, table: bool = False) -> str:
    parts: list[str] = []
    for node in inlines:
        if isinstance(node, Text):
            body = node.text
            if MARK_CODE in node.marks:
                body = f"`{body}`"
                marks = tuple(mark for mark in node.marks if mark != MARK_CODE)
            else:
                body = _escape(body, table=table)
                marks = node.marks
            for mark in marks:
                if mark == MARK_BOLD:
                    body = f"**{body}**"
                elif mark == MARK_ITALIC:
                    body = f"*{body}*"
                elif mark == MARK_STRIKETHROUGH:
                    body = f"~~{body}~~"
                elif mark == MARK_UNDERLINE:
                    degradations.append(
                        Degradation("mark_not_expressible", "underline 无 Markdown 语法，已按普通文本写出")
                    )
                else:
                    degradations.append(Degradation("invalid_mark", f"未知行内标记：{mark!r}"))
            parts.append(body)
        elif isinstance(node, Link):
            label = _render_inlines(node.children, degradations, table=table)
            parts.append(f"[{label}]({node.target})")
        else:
            parts.append("  \n")
    return "".join(parts)


def _table_is_expressible(block: Table) -> bool:
    if block.header_rows != 1 or not block.rows:
        return False
    widths = {len(row) for row in block.rows}
    if len(widths) != 1:
        return False
    for row in block.rows:
        for cell in row:
            if len(cell.blocks) > 1:
                return False
            if cell.blocks and not isinstance(cell.blocks[0], Paragraph):
                return False
    return True


def _render_block(block: Block, degradations: list[Degradation], indent: int = 0) -> str:
    pad = "  " * indent
    if isinstance(block, Paragraph):
        return pad + _render_inlines(block.inlines, degradations)
    if isinstance(block, Heading):
        body = _render_inlines(block.inlines, degradations)
        return pad + "#" * max(1, min(6, block.level)) + " " + body
    if isinstance(block, Quote):
        inner = "\n".join(_render_block(child, degradations, 0) for child in block.children)
        return "\n".join(("> " + line) if line else ">" for line in inner.split("\n"))
    if isinstance(block, Code):
        fence = "```"
        body = block.text
        language = block.language or ""
        return pad + fence + language + "\n" + body + ("" if body.endswith("\n") or not body else "\n") + fence
    if isinstance(block, ListBlock):
        lines: list[str] = []
        for position, group in enumerate(block.items):
            if block.ordered:
                start = block.start if block.start is not None else 1
                marker = f"{start + position}. "
            else:
                marker = "- "
            rendered = [_render_block(child, degradations, 0) for child in group]
            body = "\n".join(rendered) if rendered else ""
            body_lines = body.split("\n") if body else [""]
            lines.append(pad + marker + body_lines[0])
            for extra in body_lines[1:]:
                lines.append(pad + "  " + extra)
        return "\n".join(lines)
    if isinstance(block, Table):
        if not _table_is_expressible(block):
            degradations.append(
                Degradation(
                    "table_not_expressible",
                    "表格不在 Markdown 无损子集内（仅支持单行单元格、单表头行、等列数）",
                )
            )
            return ""
        header = block.rows[0]
        header_text = "| " + " | ".join(
            _render_inlines(cell.blocks[0].inlines if cell.blocks else (), degradations, table=True)
            for cell in header
        ) + " |"
        delimiter = "| " + " | ".join("---" for _ in header) + " |"
        body_rows = [
            "| " + " | ".join(
                _render_inlines(cell.blocks[0].inlines if cell.blocks else (), degradations, table=True)
                for cell in row
            ) + " |"
            for row in block.rows[1:]
        ]
        return "\n".join([header_text, delimiter, *body_rows])
    if isinstance(block, Image):
        return pad + f"![{_escape(block.alt)}](file:{block.file_id})"
    if isinstance(block, Divider):
        return pad + "---"
    if isinstance(block, NativeExtension):
        degradations.append(
            Degradation(
                "native_extension_projected",
                f"Native Extension（{block.extension_type}）payload 不参与 Portable Core，已按 fallback 投影",
            )
        )
        return "\n\n".join(
            text for text in (_render_block(child, degradations, indent) for child in block.fallback) if text
        )
    if isinstance(block, Math):
        degradations.append(Degradation("unsupported_math", "数学块不在 Markdown 无损子集内，已略去"))
        return ""
    degradations.append(
        Degradation("block_not_expressible", f"{block.kind} 块无法用受限 Markdown 表达，已略去")
    )
    return ""


def to_markdown(document: Document) -> MarkdownProjection:
    """AST → Markdown 投影。诊断非空即表示该投影不是无损写回。"""

    degradations: list[Degradation] = []
    rendered = [_render_block(block, degradations) for block in normalize(document).blocks]
    text = "\n\n".join(item for item in rendered if item)
    return MarkdownProjection(text=text, degradations=tuple(degradations))

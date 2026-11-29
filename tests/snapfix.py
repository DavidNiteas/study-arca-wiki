"""snapshot 层测试夹具（P1.5）。

只放构造器，不放断言（断言留在各 test_*.py，便于逐条对照契约条款）。
`wikifx` 的构造器继续复用；这里只补「快照侧」的固定口径。
"""

from __future__ import annotations

from typing import Any, Iterable

import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.core.content.alias import AliasRecord
from arca_wiki.core.content.file import FileRecord
from arca_wiki.core.content.page import PageRecord
from arca_wiki.core.space.model import SpaceModel
from arca_wiki.snapshot import SnapshotDocument, snapshot_document

#: 固定时间戳：让 `document_bytes` 可复现（created_at 不进语义哈希，但进信封字节）
CREATED_AT = "2026-11-29T00:00:00+00:00"

#: 纯内存模型的诚实等级：整棵树是一个不可变值 → 单逻辑时刻
ATOMIC: dict[str, Any] = {"kind": "atomic", "source_revisions": {}, "registry_revision": 0}


def snap(model: SpaceModel, **kwargs: Any) -> SnapshotDocument:
    """带固定时间与 atomic 等级的快照（判例/对账用例的默认入口）。"""

    kwargs.setdefault("consistency", ATOMIC)
    kwargs.setdefault("created_at", CREATED_AT)
    return snapshot_document(model, **kwargs)


def rich_space(pages: Iterable[PageRecord] | None = None) -> SpaceModel:
    """全 rich 页的最小 Space（还原方向可逐字段恒等）。"""

    records = list(pages or ())
    return fx.space(records, root_page_id="page_root")


def shelf_space() -> SpaceModel:
    """根 R + 子页 A、C（C 正文引用 B）+ A 的子页 B —— 与判例起点同形但全 rich。"""

    root = fx.rich_page("page_root", (ast.Paragraph((ast.Text(text="根页"),)),), None, "000000", "R")
    a = fx.rich_page("page_a", (ast.Paragraph((ast.Text(text="A 的正文"),)),), "page_root", "000000", "A")
    c = fx.rich_page(
        "page_c",
        (
            ast.Paragraph(
                (
                    ast.Text(text="见 "),
                    ast.Link(target="page:page_b", children=(ast.Text(text="B"),)),
                ),
                block_id="b_c1",
            ),
        ),
        "page_root",
        "000010",
        "C",
    )
    b = fx.rich_page(
        "page_b",
        (ast.Paragraph((ast.Text(text="结论：支持"),), block_id="b_b1"),),
        "page_a",
        "000000",
        "B",
    )
    return fx.space([root, a, c, b])


def space_with_files() -> SpaceModel:
    """带两个附属文件的 Space（文件字节用固定摘要，便于对账断言）。"""

    root = fx.page("page_root", None, "000000", "根")
    a = fx.page("page_a", "page_root", "000000", "A", "A", file_ids=("file_1", "file_2"))
    files = (
        fx.file_record("file_1", "page_a", "图.png", "image/png", 12, fx.SHA),
        fx.file_record("file_2", "page_a", "文.md", "text/markdown", 3, fx.SHA_ALT),
    )
    return fx.space([root, a], files=files)


def space_with_blobs(blobs: dict[str, bytes]):
    """File 的 `sha256` = 给定字节的真实摘要（供「内容入池」用例）。

    `blobs` 的键是短名（生成 `file_<name>` 与 `<name>.bin`），值是要放进 CAS 的字节。
    """

    import hashlib

    files = []
    for name, data in blobs.items():
        files.append(
            fx.file_record(
                f"file_{name}",
                "page_a",
                f"{name}.bin",
                "application/octet-stream",
                len(data),
                hashlib.sha256(data).hexdigest(),
            )
        )
    page_a = fx.page("page_a", "page_root", "000000", "A", "A", file_ids=[f"file_{name}" for name in blobs])
    return fx.space(
        [fx.page("page_root", None, "000000", "根"), page_a],
        files=files,
        root_page_id="page_root",
    )


def extension_page(
    extension_type: str = "feishu:unknown-block",
    payload: dict | None = None,
    *,
    page_id: str = "page_a",
    parent_id: str | None = "page_root",
    with_extension: bool = True,
) -> PageRecord:
    """带（或不带）Native Extension 块的 rich 页；payload 默认是嵌套 dict。"""

    blocks: list[ast.Block] = [ast.Paragraph((ast.Text(text="正文"),), block_id="b_p1")]
    if with_extension:
        blocks.append(
            ast.NativeExtension(
                extension_type=extension_type,
                native_version="1",
                payload={"v": {"a": [1, 2.5, None]}} if payload is None else payload,
                fallback=(ast.Paragraph((ast.Text(text="回退展示"),)),),
                block_id="b_ext",
            )
        )
    return fx.rich_page(page_id, tuple(blocks), parent_id, "000000", "A")


def alias_record(name: str = "old-a", target: str = "page:page_a") -> AliasRecord:
    return AliasRecord(scope=fx.SPACE_ID, alias=name, target=target)


def file_record(**kwargs: Any) -> FileRecord:
    return fx.file_record(**kwargs)


__all__ = [
    "ATOMIC",
    "CREATED_AT",
    "alias_record",
    "extension_page",
    "file_record",
    "rich_space",
    "shelf_space",
    "snap",
    "space_with_blobs",
    "space_with_files",
]

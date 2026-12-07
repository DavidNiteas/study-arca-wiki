""" 物理层测试夹具：**直接手写磁盘**，不经过 adapter 的写入面。

为什么不用 `save_space` 造夹具：手工编辑类的用例（`test_hand_edits.py`）要证明的正是
「磁盘上被改成什么样，扫描能否如实报告」。如果夹具本身依赖被测的写入面，一个写入 bug
会伪装成读取 bug。所以这里只有 `write_*` 三个原子操作 + 一棵写死的标准树。

标准树（`make_space`）：

```text
<root>/            page_root  "根"   plain  "根页正文"
├── .wiki/space.json / relations.json
├── __page__.json, __index__.md
├── alpha/          page_a   "Alpha"  plain  "A 的正文"
│  ├── __page__.json, __index__.md
│  ├── __files__/{manifest.json, report.md}
│  └── beta/         page_b   "Beta"  plain  "B 的结论：支持"
│    └── __page__.json, __index__.md
└── gamma/          page_c   "Gamma"  rich  引用 page:page_b
  ├── __page__.json, __index__.md, __content__.json
```

关系：`rel_nav`（page:page_root → page:page_a，navigation_entry）
别名：`page_a.aliases = ["old-alpha"]`
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.core.content import ast

SPACE_ID = "space_test"
ROOT_ID = "page_root"
ALPHA_ID = "page_a"
BETA_ID = "page_b"
GAMMA_ID = "page_c"
FILE_ID = "file_report"

REPORT_BYTES = b"# report\n\nreport body\n"
REPORT_SHA = hashlib.sha256(REPORT_BYTES).hexdigest()

ROOT_BODY = "根页正文\n"
ALPHA_BODY = "A 的正文\n"
BETA_BODY = "B 的结论：支持\n"


# ---------------------------------------------------------------------------
# 原子写入（只用字节，绝不让 Windows 把 \n 翻成 \r\n）
# ---------------------------------------------------------------------------


def write_bytes(root: Path | str, relative: str, data: bytes) -> Path:
    target = Path(root) / relative.replace("/", os.sep)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


def write_text(root: Path | str, relative: str, text: str) -> Path:
    return write_bytes(root, relative, text.encode("utf-8"))


def write_json(root: Path | str, relative: str, data: object) -> Path:
    return write_bytes(root, relative, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def read_bytes(root: Path | str, relative: str) -> bytes:
    return (Path(root) / relative.replace("/", os.sep)).read_bytes()


def read_text(root: Path | str, relative: str) -> str:
    return read_bytes(root, relative).decode("utf-8")


def read_json(root: Path | str, relative: str) -> dict:
    return json.loads(read_text(root, relative))


def rmtree_force(path: Path | str) -> None:
    r"""删除整棵树——**长路径也必须能删**：`shutil.rmtree` 不给顶层加前缀会在
    >260 字符的中间层 `WinError 3`（实测），所以这里强制给顶层加 `\\?\`。"""

    import shutil

    from arca_wiki import fsops as _paths

    shutil.rmtree(_paths.to_api_path(str(path)), ignore_errors=True)


# ---------------------------------------------------------------------------
# 标准树
# ---------------------------------------------------------------------------


def space_meta(
    *, space_id: str = SPACE_ID, root_page_id: str = ROOT_ID, profile: str = "plain-markdown/v1"
) -> dict:
    return {
        "schema": "wiki-space/v2",
        "space_id": space_id,
        "root_page_id": root_page_id,
        "default_content_profile": profile,
    }


def page_meta(
    page_id: str,
    *,
    title: str = "",
    order: str = "000000",
    profile: str = "plain-markdown/v1",
    aliases: list[str] | None = None,
    schema: str = "wiki-page/v1",
) -> dict:
    return {
        "schema": schema,
        "page_id": page_id,
        "title": title or page_id,
        "order": order,
        "content_profile": profile,
        "aliases": list(aliases or []),
    }


def rich_document() -> dict:
    return ast.document_to_dict(
        ast.Document(
            (
                ast.Paragraph(
                    (
                        ast.Text(text="见 "),
                        ast.Link(target="page:page_b", children=(ast.Text(text="B"),)),
                        ast.Text(text=" 的结论。"),
                    ),
                    block_id="b_c1",
                ),
            )
        )
    )


def manifest(entries: list[dict] | None = None, *, schema: str = "wiki-files/v1") -> dict:
    if entries is None:
        entries = [
            {
                "file_id": FILE_ID,
                "path": "report.md",
                "media_type": "text/markdown",
                "sha256": REPORT_SHA,
                "size": len(REPORT_BYTES),
            }
        ]
    return {"schema": schema, "files": entries}


def make_space(root: Path | str, *, with_files: bool = True, with_relations: bool = True) -> Path:
    """写出标准树；返回根路径。"""

    base = Path(root)
    base.mkdir(parents=True, exist_ok=True)
    write_json(base, ".wiki/space.json", space_meta())
    write_json(base, L.page_meta_rel(""), page_meta(ROOT_ID, title="根"))
    write_text(base, L.plain_body_rel(""), ROOT_BODY)

    write_json(base, L.page_meta_rel("alpha"), page_meta(ALPHA_ID, title="Alpha", aliases=["old-alpha"]))
    write_text(base, L.plain_body_rel("alpha"), ALPHA_BODY)

    write_json(
        base,
        L.page_meta_rel("alpha/beta"),
        page_meta(BETA_ID, title="Beta", order="000010"),
    )
    write_text(base, L.plain_body_rel("alpha/beta"), BETA_BODY)

    write_json(
        base,
        L.page_meta_rel("gamma"),
        page_meta(GAMMA_ID, title="Gamma", order="000020", profile="rich-block/v1"),
    )
    write_json(base, L.rich_body_rel("gamma"), rich_document())
    write_text(base, L.plain_body_rel("gamma"), "见 [B](page:page_b) 的结论。\n")

    if with_files:
        write_json(base, L.manifest_rel("alpha"), manifest())
        write_bytes(base, L.space_relative_file_path("alpha", "report.md"), REPORT_BYTES)

    if with_relations:
        write_json(
            base,
            ".wiki/relations.json",
            {
                "schema": "wiki-relations/v1",
                "relations": [
                    {
                        "relation_id": "rel_nav",
                        "source": "page:page_root",
                        "target": "page:page_a",
                        "type": "navigation_entry",
                        "anchor": None,
                    }
                ],
            },
        )
    return base


def codes(items) -> set[str]:
    return {item.code for item in items}


def notice_codes(result) -> set[str]:
    return {item.code for item in result.notices}


def violation_codes(result) -> set[str]:
    return {item.code for item in result.violations}

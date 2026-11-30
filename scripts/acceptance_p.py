"""P1.7 · P 轨验收（同一 Wiki 的物理实现往返验证）。

权威规程：`_dev/archive/wiki-foundation/source/_dev/wiki-foundation/验收规程-物理实现与框架互译.md`

* §1 独立判据：先冻结事实（Space S），再跑转换。预期事实由本脚本**硬编码**，
  不从被测导出器推导；计数只用于发现遗漏，逐项匹配才算数。
* §2 P 轨：P1 三站往返 / P2 反例 / P3 能力与故障。

执行边界（本批）：

* P1 站：**目录站 + SQLite 站**（`adapters/filesystem`、`adapters/sqlite` + `store`）；
  P2/P3 反例与故障注入仍只跑目录站；MongoDB 站未排期——报告中显式登记为 `not_covered`。
* T 轨（飞书互操作）不在本批。
* 站点等价只在 **observed**（声明独占读窗口 + 指纹未变 + 无受管写入）或 `atomic`
  上报告；`mixed` 一律只作诊断。SQLite 站同理：声明无外部写者 + 事务内
  `PRAGMA data_version` 未变才是 observed。
* 库当前**没有** `import_snapshot` 入口（契约 Adapter §3 的接口，P1.3/P1.4 未落地）。
  因此导入用「公开 API 组合」实现，并在报告中把该缺口显式登记：
  1. 语义包路径（标准证明路径的近似）：`snapshot semantics` + CAS 字节 →
     `model_from_semantics` → `save_space`。plain 页会升级为 rich（预期能力升级，
     由 diff 的 `expected_degradations` 逐项声明）。
  2. 权威载荷包路径（契约 §1「完整可恢复导入包」）：再加 Page 正文权威字节
     （index.md / content.json）与 profile → 重建模型 → `save_space`；此路径无降级。
  两条路径都跑，结论分开登记，不互相抵销。

产物（默认 `%TEMP%\\p17-acceptance\\`，重跑前清空）：

```text
source/S/…                 判据 Space S 的物理树
station/target/…           S → T 导入目标
station/restore/…          T → R 还原（隔离的空源端副本）
station/package-*/…        导入包（semantics + 权威字节 + 字节对象）
station/snapshots/*.json   三站快照文档
station/diffs/*.json       三维差异报告
p2/<case>/…                反例变体树 + 差异
p3/<case>/…                故障注入现场、面包屑、恢复后树
logs/cli-*.json            CLI 回执原文
report.json / report.md    本次报告（JSON 另抄一份到仓库 docs/）
```

用法：

```powershell
.venv\\Scripts\\python.exe scripts\\acceptance_p.py
.venv\\Scripts\\python.exe scripts\\acceptance_p.py --workdir D:\\tmp\\p17 --no-clean
```
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# 报告含中文/↔ 等字符；Windows 控制台默认 GBK 会在 print 阶段炸掉（报告已落盘）。
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):  # pragma: no cover - 老终端
        pass

from arca_wiki import fsops  # noqa: E402
from arca_wiki import store as S  # noqa: E402
from arca_wiki.actions import materialize_blobs  # noqa: E402
from arca_wiki.adapters.filesystem import backend as B  # noqa: E402
from arca_wiki.adapters.filesystem import consistency, layout  # noqa: E402
from arca_wiki.adapters.filesystem.errors import AdapterRejected  # noqa: E402
from arca_wiki.adapters.sqlite import backend as SB  # noqa: E402
from arca_wiki.core.content import ast  # noqa: E402
from arca_wiki.core.content.alias import AliasRecord  # noqa: E402
from arca_wiki.core.content.file import FileRecord  # noqa: E402
from arca_wiki.core.content.page import (  # noqa: E402
    PROFILE_PLAIN,
    PROFILE_RICH,
    PageRecord,
)
from arca_wiki.core.content.relation import NAVIGATION_ENTRY, RelationRecord  # noqa: E402
from arca_wiki.core.space import commands as cmds  # noqa: E402
from arca_wiki.core.space.model import build_space, children  # noqa: E402
from arca_wiki.snapshot import diff, model_from_semantics, snapshot_document  # noqa: E402

# ---------------------------------------------------------------------------
# 冻结判据（§1）：期望事实由本脚本硬编码
# ---------------------------------------------------------------------------

SPACE_ID = "space_p17"
ROOT_ID = "page_root"
A_ID = "page_a"
B_ID = "page_b"
C_ID = "page_c"
F_ID = "file_f"
G_ID = "file_g"
REL_ENTRY = "rel_entry"
OLD_NAME = "old-b"
LITERAL = "<model>.tsv"

F_BYTES = b"abc"
F_SHA = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"

CREATED_AT = "2026-11-30T00:00:00+00:00"

#: §1 期望事实（逐项匹配；计数只用于发现遗漏）
EXPECTED = {
    "page_count": 4,
    "edges": {("page_root", "page_a"), ("page_root", "page_c"), ("page_a", "page_b")},
    "file_count": 2,
    "file_ids": {F_ID, G_ID},
    "file_sha": {F_ID: F_SHA, G_ID: F_SHA},
    "display_blocks": [(B_ID, F_ID, "输入"), (B_ID, F_ID, "对照")],
    "display_target_count": 1,
    "content_refs": {(C_ID, "page_b")},
    "entries": {(A_ID, B_ID, NAVIGATION_ENTRY)},
    "alias": (SPACE_ID, OLD_NAME, f"page:{B_ID}"),
    "literal": (B_ID, LITERAL),
    "same_title_pair": (A_ID, C_ID),
}

BODY_ROOT = "根页正文"
BODY_A = "A 的正文"
CONCLUSION = "结论：支持"
CAPTION_1 = "输入"
CAPTION_2 = "对照"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# 记录器
# ---------------------------------------------------------------------------


class Audit:
    """把每个判据记成 {id, title, status, expected, actual, evidence}。"""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def check(
        self,
        cid: str,
        title: str,
        ok: bool,
        expected: Any,
        actual: Any,
        *,
        evidence: Any = None,
    ) -> bool:
        self.items.append(
            {
                "id": cid,
                "title": title,
                "status": "pass" if ok else "fail",
                "expected": expected,
                "actual": actual,
                "evidence": evidence,
            }
        )
        return ok

    def skipped(self, cid: str, title: str, reason: str) -> None:
        self.items.append(
            {"id": cid, "title": title, "status": "skipped", "reason": reason}
        )

    def not_covered(self, cid: str, title: str, reason: str) -> None:
        self.items.append(
            {"id": cid, "title": title, "status": "not_covered", "reason": reason}
        )

    def aux(self, cid: str, title: str, ok: bool, expected: Any, actual: Any) -> None:
        """辅助证据：记录但不计入 pass（初审建议：P1-08 产物存在性不构成验收判据）。"""

        self.items.append(
            {
                "id": cid,
                "title": title,
                "status": "aux",
                "ok": ok,
                "expected": expected,
                "actual": actual,
            }
        )

    def failed(self, cid: str, title: str, error: BaseException) -> None:
        self.items.append(
            {
                "id": cid,
                "title": title,
                "status": "fail",
                "error": f"{type(error).__name__}: {error}",
                "traceback": traceback.format_exc(),
            }
        )

    def count(self, status: str) -> int:
        return sum(1 for item in self.items if item["status"] == status)

    def all_ok(self) -> bool:
        return self.count("fail") == 0


# ---------------------------------------------------------------------------
# 通用 IO
# ---------------------------------------------------------------------------


def write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def read_json_file(root: Path, relative: str) -> Any:
    return json.loads((root / relative.replace("/", os.sep)).read_text(encoding="utf-8"))


def read_bytes_file(root: Path, relative: str) -> bytes:
    return (root / relative.replace("/", os.sep)).read_bytes()


# ---------------------------------------------------------------------------
# 判据 Space S 的构造（公开 core 记录 + 公开写入面 save_space）
# ---------------------------------------------------------------------------


def criteria_model() -> Any:
    """§1 的 Space S（唯一权威构造）。

    4 页：根 R 的子页依次 A、C；B 在 A 下；A/C 同标题不同身份。
    A 拥有 F/G（utf-8 `abc`，同字节不同 FileId/文件名）；B 两处展示 F（输入/对照）；
    C 正文引用 B；独立入口 A→B；B 有旧名 old-b 与待保留字面文本 `<model>.tsv`。
    """

    root = PageRecord(
        ROOT_ID, None, "000000", "根", PROFILE_PLAIN, BODY_ROOT, revision="rev-1"
    )
    a = PageRecord(
        A_ID,
        ROOT_ID,
        "000000",
        "同名页",
        PROFILE_PLAIN,
        BODY_A,
        file_ids=(F_ID, G_ID),
        revision="rev-1",
    )
    c = PageRecord(
        C_ID,
        ROOT_ID,
        "000010",
        "同名页",
        PROFILE_RICH,
        ast.Document(
            (
                ast.Paragraph(
                    (
                        ast.Text(text="见 "),
                        ast.Link(target=f"page:{B_ID}", children=(ast.Text(text="B"),)),
                        ast.Text(text=" 的结论。"),
                    ),
                    block_id="b_c1",
                ),
            )
        ),
        revision="rev-1",
    )
    b = PageRecord(
        B_ID,
        A_ID,
        "000000",
        "B",
        PROFILE_RICH,
        ast.Document(
            (
                ast.Paragraph((ast.Text(text=CONCLUSION),), block_id="b_b1"),
                ast.Image(file_id=F_ID, alt=CAPTION_1, block_id="b_img1"),
                ast.Image(file_id=F_ID, alt=CAPTION_2, block_id="b_img2"),
                ast.Paragraph((ast.Text(text=LITERAL),), block_id="b_lit"),
            )
        ),
        aliases=(OLD_NAME,),
        revision="rev-1",
    )
    files = (
        FileRecord(
            F_ID,
            A_ID,
            "f.txt",
            "text/plain",
            len(F_BYTES),
            F_SHA,
            locations_note="acceptance fixture: bytes supplied through blobs",
            revision="rev-1",
        ),
        FileRecord(
            G_ID,
            A_ID,
            "g.txt",
            "text/plain",
            len(F_BYTES),
            F_SHA,
            locations_note="acceptance fixture: bytes supplied through blobs",
            revision="rev-1",
        ),
    )
    relations = (RelationRecord(REL_ENTRY, f"page:{A_ID}", f"page:{B_ID}", NAVIGATION_ENTRY, None),)
    return build_space(
        SPACE_ID, ROOT_ID, [root, a, c, b], files=files, relations=relations
    )


def write_space(model: Any, root: Path, blobs: Mapping[str, bytes]) -> Any:
    return B.save_space(model, str(root), blobs=dict(blobs))


# ---------------------------------------------------------------------------
# 观测式读取 + 快照导出（observed 是唯一可用的无损等级；atomic 需卷快照）
# ---------------------------------------------------------------------------


def observed_load(root: Path) -> tuple[Any, dict[str, Any]]:
    """声明独占读窗口（隔离目录，无外部写者）→ 期望 observed。

    返回 (LoadResult, 证据 dict)。不把 mixed 当证明。
    """

    tracker = consistency.ConsistencyTracker(str(root), trusted_window=True)
    result = B.load_space(str(root), tracker=tracker)
    outcome = tracker.outcomes[-1]
    evidence = {
        "consistency": result.consistency,
        "reason": result.consistency_reason,
        "trusted_window": True,
        "changed_paths": list(outcome.changed),
        "wrote_during_window": outcome.wrote_during_window,
        "usable": result.usable,
        "errors": [item.to_dict() for item in result.errors],
        "notices": [item.to_dict() for item in result.notices],
    }
    return result, evidence


def export_observed(
    root: Path,
    store_dir: Path,
    label: str,
    *,
    parent: str | None = None,
) -> tuple[Any, Any, Any, dict[str, Any]]:
    """observed 快照：语义投影 + 文档入 CAS + 声明字节入 CAS + 账本追加。

    与 `actions.snapshot_into_store` 同构，但**显式声明**独占读窗口——动作层/CLI
    目前没有这个入口（报告里登记为缺口：`aw snapshot create` 恒为 mixed）。
    """

    store = S.FilesystemStore.open(str(store_dir if store_dir != root else root)).create()
    result, evidence = observed_load(root)
    if not result.usable or result.model is None:
        raise RuntimeError(f"树不可用，拒绝导出：{evidence}")
    document = snapshot_document(
        result.model,
        parent=parent,
        trigger=json.dumps({"kind": "acceptance", "label": label}, ensure_ascii=False),
        created_at=CREATED_AT,
        consistency=result.consistency,
    )
    store.cas.put(document.document_bytes)
    digests = materialize_blobs(store, result)
    if set(digests.values()) != set(document.objects):
        raise RuntimeError("附件字节未覆盖快照文档的 blob_manifest")
    record = store.ledger.append_snapshot(
        snap_id=document.snap_id,
        label=label,
        trigger=document.document["trigger"],
        semantic_hash=document.semantic_hash,
        recovery_payload=S.RecoveryPayload(**document.payload()),
        parent=parent,
    )
    evidence["snap_id"] = record.snap_id
    evidence["seq"] = record.seq
    evidence["semantic_hash"] = record.semantic_hash
    evidence["document_digest"] = document.document_digest
    evidence["objects"] = list(document.objects)
    evidence["blob_digests"] = dict(digests)
    return document, record, result, evidence


# ---------------------------------------------------------------------------
# 导入包（契约 §1「完整可恢复导入包」在库缺少 import_snapshot 时的验收侧实现）
# ---------------------------------------------------------------------------


def build_package(
    document: Any,
    source_root: Path,
    store: Any,
    package_dir: Path,
) -> dict[str, Any]:
    """语义 + 正文 Profile/权威字节 + 文件字节 → 自包含导入包。"""

    dest = package_dir
    if dest.exists():
        shutil.rmtree(dest)
    (dest / "authority").mkdir(parents=True)
    (dest / "objects").mkdir(parents=True)

    result = B.load_space(str(source_root), trusted_window=True)
    if result.model is None:
        raise RuntimeError("源树不可读，无法组装导入包")
    model = result.model

    authority: list[dict[str, Any]] = []
    for entry in document.semantics["pages"]:
        page_id = str(entry["page_id"])
        profile = str(entry["content_profile"])
        relative = result.page_paths[page_id]
        body_rel = (
            layout.plain_body_rel(relative)
            if profile == PROFILE_PLAIN
            else layout.rich_body_rel(relative)
        )
        data = fsops.read_guarded(str(source_root), body_rel).data
        name = "authority/" + page_id + (".md" if profile == PROFILE_PLAIN else ".json")
        (dest / name).write_bytes(data)
        authority.append(
            {
                "page_id": page_id,
                "profile": profile,
                "path": name,
                "sha256": _sha(data),
                "size": len(data),
            }
        )

    files: list[dict[str, Any]] = []
    for entry in document.semantics["files"]:
        digest = str(entry["sha256"])
        data = store.cas.get(digest)
        (dest / "objects" / digest).write_bytes(data)
        files.append(
            {
                "file_id": str(entry["file_id"]),
                "sha256": digest,
                "size": len(data),
                "media_type": str(entry["media_type"]),
                "filename": str(entry["filename"]),
                "owner_page_id": str(entry["owner_page_id"]),
            }
        )

    manifest = {
        "schema": "arca-wiki/acceptance-import-package/1",
        "space_id": document.semantics["space_id"],
        "root_page_id": document.semantics["root_page_id"],
        "snapshot": {
            "snap_id": document.snap_id,
            "semantic_hash": document.semantic_hash,
            "document_digest": document.document_digest,
            "consistency": document.semantics["consistency"],
            "coverage": document.semantics["coverage"],
        },
        "semantics": document.semantics,
        "authority": authority,
        "page_aliases": {
            page_id: list(record.aliases)
            for page_id, record in sorted(model.pages.items())
            if record.aliases
        },
        "files": files,
        "created_at": CREATED_AT,
    }
    write_json(dest / "package.json", manifest)
    return manifest


def _verify_package(package_dir: Path) -> dict[str, Any]:
    manifest = read_json(package_dir / "package.json")
    for item in manifest["authority"]:
        data = (package_dir / item["path"]).read_bytes()
        if _sha(data) != item["sha256"] or len(data) != item["size"]:
            raise RuntimeError(f"权威字节摘要不符：{item['page_id']}")
    for item in manifest["files"]:
        data = (package_dir / "objects" / item["sha256"]).read_bytes()
        if _sha(data) != item["sha256"]:
            raise RuntimeError(f"文件字节摘要不符：{item['file_id']}")
    return manifest


def import_package(package_dir: Path, target_root: Path) -> tuple[Any, dict[str, Any]]:
    """按导入包重建模型并物化到空目标（公开 core + save_space）。

    语义来自快照文档；profile 与正文权威来自包内字节；文件字节来自包内对象。
    先验证版本、范围、根/身份、引用策略与必要字节摘要，再写入（契约 Adapter §3）。
    """

    manifest = _verify_package(package_dir)
    semantics = manifest["semantics"]
    authority = {item["page_id"]: item for item in manifest["authority"]}
    page_aliases = manifest.get("page_aliases") or {}

    pages: list[PageRecord] = []
    for entry in semantics["pages"]:
        page_id = str(entry["page_id"])
        profile = str(entry["content_profile"])
        body = (package_dir / authority[page_id]["path"]).read_bytes()
        if profile == PROFILE_PLAIN:
            content: Any = body.decode("utf-8")
        else:
            parsed = ast.document_from_dict(json.loads(body.decode("utf-8")))
            expected_ast = ast.document_from_dict(entry["content"])
            if parsed != expected_ast:
                raise RuntimeError(f"{page_id} 的 content.json 权威与快照 AST 不一致")
            content = parsed
        pages.append(
            PageRecord(
                page_id=page_id,
                parent_id=entry["parent_id"],
                order=str(entry["order"]),
                title=str(entry["title"]),
                content_profile=profile,
                content=content,
                file_ids=tuple(entry.get("file_ids") or ()),
                aliases=tuple(page_aliases.get(page_id) or ()),
                revision="rev-restored",
            )
        )

    page_level = {(SPACE_ID, name) for names in page_aliases.values() for name in names}
    aliases = [
        AliasRecord(scope=str(item["scope"]), alias=str(item["alias"]), target=str(item["target"]))
        for item in semantics.get("aliases") or ()
        if (str(item["scope"]), str(item["alias"])) not in page_level
    ]
    files = [
        FileRecord(
            file_id=item["file_id"],
            owner_page_id=item["owner_page_id"],
            filename=item["filename"],
            media_type=item["media_type"],
            size=int(item["size"]),
            sha256=item["sha256"],
            locations_note="snapshot package: bytes carried in package/objects",
            revision="rev-restored",
        )
        for item in manifest["files"]
    ]
    relations = [
        RelationRecord(
            relation_id=str(item["relation_id"]),
            source=str(item["source"]),
            target=str(item["target"]),
            type=str(item["type"]),
            anchor=item.get("anchor"),
        )
        for item in semantics.get("relations") or ()
    ]
    model = build_space(
        str(semantics["space_id"]),
        str(semantics["root_page_id"]),
        pages,
        files=files,
        relations=relations,
        aliases=aliases,
    )
    blobs = {
        item["file_id"]: (package_dir / "objects" / item["sha256"]).read_bytes()
        for item in manifest["files"]
    }
    save = write_space(model, target_root, blobs)
    return model, {
        "package": str(package_dir),
        "snapshot_semantic_hash": manifest["snapshot"]["semantic_hash"],
        "published": len(save.published),
        "files": len(manifest["files"]),
        "authority": len(manifest["authority"]),
    }


# ---------------------------------------------------------------------------
# 独立抽取（只看磁盘字节，不经过被测导出器）
# ---------------------------------------------------------------------------


def _page_meta_dirs(root: Path) -> dict[str, dict[str, Any]]:
    """扫描物理页面目录 → {page_id: 元信息 + 相对路径}。"""

    found: dict[str, dict[str, Any]] = {}
    for meta_path in root.rglob("page.json"):
        relative = meta_path.parent.relative_to(root).as_posix()
        if relative.startswith(".wiki"):
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        found[str(meta["page_id"])] = {
            "relative": "" if relative == "." else relative,
            "title": meta.get("title"),
            "order": meta.get("order"),
            "profile": meta.get("content_profile"),
            "aliases": list(meta.get("aliases") or []),
        }
    return found


def _doc_of(root: Path, page: Mapping[str, Any]) -> ast.Document | None:
    if page["profile"] != PROFILE_RICH:
        return None
    relative = page["relative"]
    body = layout.rich_body_rel(relative)
    return ast.document_from_dict(read_json_file(root, body))


def _walk_inlines(inlines: Any) -> list[Any]:
    seen: list[Any] = []
    for inline in inlines:
        seen.append(inline)
        children = getattr(inline, "children", None)
        if children:
            seen.extend(_walk_inlines(children))
    return seen


def _walk_blocks(blocks: Any) -> list[Any]:
    seen: list[Any] = []
    for block in blocks:
        seen.append(block)
        inlines = getattr(block, "inlines", None)
        if inlines:
            seen.extend(_walk_inlines(inlines))
        for name in ("children", "items"):
            value = getattr(block, name, None)
            if not value:
                continue
            if name == "items":
                for item in value:
                    seen.extend(_walk_blocks(item))
            else:
                seen.extend(_walk_blocks(value))
        rows = getattr(block, "rows", None)
        if rows:
            for row in rows:
                for cell in row:
                    seen.extend(_walk_blocks(getattr(cell, "blocks", ())))
    return seen


def raw_facts(root: Path) -> dict[str, Any]:
    """从磁盘独立抽取事实：父链 / FileId 字节 / 展示 / 引用 / 入口 / 旧名 / 字面文本。"""

    metas = _page_meta_dirs(root)
    by_relative = {info["relative"]: page_id for page_id, info in metas.items()}

    edges: set[tuple[str, str]] = set()
    for page_id, info in metas.items():
        relative = info["relative"]
        if not relative:
            continue
        parent_rel = relative.rsplit("/", 1)[0] if "/" in relative else ""
        parent = by_relative.get(parent_rel)
        if parent is not None:
            edges.add((parent, page_id))

    files: dict[str, dict[str, Any]] = {}
    for page_id, info in metas.items():
        relative = info["relative"]
        manifest_rel = layout.manifest_rel(relative)
        if not (root / manifest_rel.replace("/", os.sep)).is_file():
            continue
        manifest = read_json_file(root, manifest_rel)
        for entry in manifest.get("files") or []:
            space_rel = layout.space_relative_file_path(relative, entry["path"])
            data = read_bytes_file(root, space_rel)
            files[str(entry["file_id"])] = {
                "filename": str(entry["path"]).split("/")[-1],
                "owner_page_id": page_id,
                "sha256": _sha(data),
                "size": len(data),
                "manifest_sha256": entry.get("sha256"),
            }

    displays: list[tuple[str, str, str]] = []
    refs: set[tuple[str, str]] = set()
    literals: dict[str, list[str]] = {}
    for page_id, info in metas.items():
        document = _doc_of(root, info)
        if document is None:
            continue
        for block in _walk_blocks(document.blocks):
            if isinstance(block, ast.Image):
                displays.append((page_id, block.file_id, block.alt))
            if isinstance(block, ast.Link):
                target = block.target
                if target.startswith("page:"):
                    refs.add((page_id, target[len("page:"):]))
            if isinstance(block, ast.Text):
                if LITERAL in block.text:
                    literals.setdefault(page_id, []).append(block.text)

    relations: list[tuple[str, str, str]] = []
    relations_path = root / layout.SPACE_DIR / layout.RELATIONS_NAME
    if relations_path.is_file():
        for item in read_json(relations_path).get("relations") or []:
            relations.append((str(item["source"]), str(item["target"]), str(item["type"])))

    aliases: list[tuple[str, str, str]] = []
    for page_id, info in metas.items():
        for name in info["aliases"]:
            aliases.append((SPACE_ID, name, f"page:{page_id}"))
    aliases_path = root / layout.SPACE_DIR / layout.ALIASES_NAME
    if aliases_path.is_file():
        for item in read_json(aliases_path).get("aliases") or []:
            aliases.append((str(item["scope"]), str(item["alias"]), str(item["target"])))

    return {
        "page_ids": set(metas),
        "titles": {page_id: info["title"] for page_id, info in metas.items()},
        "profiles": {page_id: info["profile"] for page_id, info in metas.items()},
        "orders": {page_id: info["order"] for page_id, info in metas.items()},
        "edges": edges,
        "files": files,
        "displays": displays,
        "refs": refs,
        "relations": sorted(relations),
        "aliases": sorted(set(aliases)),
        "literals": literals,
    }


def compare_facts(facts: Mapping[str, Any]) -> dict[str, tuple[bool, Any, Any]]:
    """逐项对照 §1 的期望事实（不靠计数代替匹配）。"""

    a_title, c_title = facts["titles"].get(A_ID), facts["titles"].get(C_ID)
    display_targets = {item[1] for item in facts["displays"]}
    return {
        "page_count": (len(facts["page_ids"]) == EXPECTED["page_count"], 4, len(facts["page_ids"])),
        "page_ids": (facts["page_ids"] == {ROOT_ID, A_ID, B_ID, C_ID}, sorted({ROOT_ID, A_ID, B_ID, C_ID}), sorted(facts["page_ids"])),
        "parent_edges": (facts["edges"] == EXPECTED["edges"], sorted(EXPECTED["edges"]), sorted(facts["edges"])),
        "same_title_distinct_identity": (
            a_title == c_title and A_ID != C_ID and A_ID in facts["page_ids"] and C_ID in facts["page_ids"],
            {"titles_equal": True, "ids_distinct": True, "titles": a_title},
            {"a_title": a_title, "c_title": c_title},
        ),
        "file_ids": (set(facts["files"]) == EXPECTED["file_ids"], sorted(EXPECTED["file_ids"]), sorted(facts["files"])),
        "file_bytes_sha": (
            all(facts["files"][fid]["sha256"] == F_SHA for fid in EXPECTED["file_ids"])
            and all(facts["files"][fid]["manifest_sha256"] == F_SHA for fid in EXPECTED["file_ids"]),
            {fid: F_SHA for fid in sorted(EXPECTED["file_ids"])},
            {fid: facts["files"][fid]["sha256"] for fid in sorted(facts["files"])},
        ),
        "display_blocks": (
            [tuple(item) for item in facts["displays"]] == EXPECTED["display_blocks"],
            [list(item) for item in EXPECTED["display_blocks"]],
            [list(item) for item in facts["displays"]],
        ),
        "display_target_count": (
            len(display_targets) == EXPECTED["display_target_count"],
            1,
            sorted(display_targets),
        ),
        "content_refs": (facts["refs"] == EXPECTED["content_refs"], sorted(EXPECTED["content_refs"]), sorted(facts["refs"])),
        "entries": (
            set(facts["relations"]) == {(f"page:{A_ID}", f"page:{B_ID}", NAVIGATION_ENTRY)},
            [f"page:{A_ID} -> page:{B_ID} ({NAVIGATION_ENTRY})"],
            [list(item) for item in facts["relations"]],
        ),
        "alias_old_name": (
            EXPECTED["alias"] in set(facts["aliases"]),
            [list(EXPECTED["alias"])],
            [list(item) for item in facts["aliases"]],
        ),
        "literal_text": (
            LITERAL in facts["literals"].get(B_ID, []),
            {B_ID: LITERAL},
            facts["literals"],
        ),
    }


def facts_ok(comparison: Mapping[str, tuple[bool, Any, Any]]) -> bool:
    return all(ok for ok, _, _ in comparison.values())


def _collect_json_texts(value: Any) -> list[str]:
    """递归收集 JSON 里的全部字符串（只用于正文权威回读，不做解释）。"""

    found: list[str] = []
    if isinstance(value, str):
        found.append(value)
    elif isinstance(value, Mapping):
        for item in value.values():
            found.extend(_collect_json_texts(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_collect_json_texts(item))
    return found


def facts_report(comparison: Mapping[str, tuple[bool, Any, Any]]) -> dict[str, Any]:
    return {
        key: {"ok": ok, "expected": expected, "actual": actual}
        for key, (ok, expected, actual) in comparison.items()
    }


# ---------------------------------------------------------------------------
# CLI（公开命令面）
# ---------------------------------------------------------------------------


def _aw_exe() -> list[str]:
    candidate = REPO / ".venv" / "Scripts" / "aw.exe"
    if candidate.is_file():
        return [str(candidate)]
    return [sys.executable, "-m", "arca_wiki.cli"]


def aw(*args: str, timeout: int = 120) -> tuple[int, dict[str, Any], str]:
    """跑一条 `aw` 命令，返回 (退出码, 回执, stderr)。"""

    completed = subprocess.run(
        [*_aw_exe(), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    receipt = json.loads(lines[0]) if lines else {}
    return completed.returncode, receipt, completed.stderr


# ---------------------------------------------------------------------------
# P1：三站往返（目录站）
# ---------------------------------------------------------------------------


def run_p1(work: Path, audit: Audit, artifacts: dict[str, Any]) -> dict[str, Any]:
    section: dict[str, Any] = {"stations": {}, "diff_samples": {}}
    source_root = work / "source" / "S"
    station = work / "station"
    target_root = station / "target"
    restore_root = station / "restore"

    model = criteria_model()
    write_space(model, source_root, {F_ID: F_BYTES, G_ID: F_BYTES})

    # --- P1-01 源站：直接检查物理存储与基线相符 -------------------------------
    facts = raw_facts(source_root)
    comparison = compare_facts(facts)
    audit.check(
        "P1-01",
        "源站 S：磁盘事实逐项与冻结判据相符",
        facts_ok(comparison),
        "§1 全部 12 项期望事实",
        facts_report(comparison),
        evidence=str(source_root),
    )
    section["criteria_facts"] = {
        "source": facts_report(comparison),
        "raw": {
            "titles": facts["titles"],
            "profiles": facts["profiles"],
            "edges": sorted(facts["edges"]),
            "files": facts["files"],
            "displays": facts["displays"],
            "refs": sorted(facts["refs"]),
            "relations": facts["relations"],
            "aliases": facts["aliases"],
            "literals": facts["literals"],
        },
    }
    section["space_construction"] = {
        "title_authority": {"page_a": facts["titles"].get(A_ID), "page_c": facts["titles"].get(C_ID)},
        "physical_paths": {page_id: _page_meta_dirs(source_root)[page_id]["relative"] for page_id in sorted(facts["page_ids"])},
        "expected_vs_actual": {
            "pages": [4, len(facts["page_ids"])],
            "parent_edges": [3, len(facts["edges"])],
            "file_ids": [2, len(facts["files"])],
            "display_blocks": [2, len(facts["displays"])],
            "display_targets": [1, len({item[1] for item in facts["displays"]})],
            "content_refs": [1, len(facts["refs"])],
            "entries": [1, len(facts["relations"])],
            "aliases": [1, len(facts["aliases"])],
        },
    }

    # --- P1-02 CLI 公开面可用性 ------------------------------------------------
    cli_evidence: dict[str, Any] = {}
    code, receipt, stderr = aw("space", "inspect", str(source_root))
    cli_evidence["space inspect"] = {"code": code, "status": receipt.get("status"), "usable": receipt.get("result", {}).get("usable")}
    write_json(work / "logs" / "cli-space-inspect.json", receipt)
    code, receipt, stderr = aw("verify", str(source_root))
    cli_evidence["verify"] = {"code": code, "status": receipt.get("status"), "usable": receipt.get("result", {}).get("usable")}
    write_json(work / "logs" / "cli-verify-source.json", receipt)
    code, receipt, stderr = aw("page", "list", str(source_root))
    cli_evidence["page list"] = {"code": code, "count": receipt.get("result", {}).get("count"), "ids": [row["page_id"] for row in receipt.get("result", {}).get("pages", [])]}
    write_json(work / "logs" / "cli-page-list-source.json", receipt)
    code, receipt, stderr = aw("file", "list", str(source_root), "--page", A_ID)
    cli_evidence["file list"] = {"code": code, "count": receipt.get("result", {}).get("count"), "file_ids": [row["file_id"] for row in receipt.get("result", {}).get("files", [])], "sha256": [row["sha256"] for row in receipt.get("result", {}).get("files", [])]}
    write_json(work / "logs" / "cli-file-list-source.json", receipt)
    code, receipt, stderr = aw("content", "read", str(source_root), "--page", B_ID)
    content_result = receipt.get("result", {})
    cli_evidence["content read"] = {"code": code, "profile": content_result.get("content_profile"), "authority": content_result.get("authority")}
    write_json(work / "logs" / "cli-content-read-b.json", receipt)
    audit.check(
        "P1-02",
        "源站 CLI 读取面（inspect/verify/page list/file list/content read）与基线一致",
        cli_evidence["space inspect"]["usable"] is True
        and cli_evidence["verify"]["usable"] is True
        and cli_evidence["page list"]["count"] == 4
        and cli_evidence["file list"]["count"] == 2
        and set(cli_evidence["file list"]["sha256"]) == {F_SHA}
        and cli_evidence["content read"]["profile"] == PROFILE_RICH,
        "usable=true / 4 页 / 2 文件（同 sha）/ B=rich",
        cli_evidence,
    )
    section["cli"] = cli_evidence

    # --- P1-03 源站导出（observed） ------------------------------------------
    source_store_dir = source_root
    doc_s, record_s, result_s, ev_s = export_observed(source_root, source_store_dir, "p1-source")
    write_json(station / "snapshots" / "source.json", doc_s.to_dict())
    consistency_ok = ev_s["consistency"] in ("observed", "atomic")
    audit.check(
        "P1-03",
        "源站导出：一致性等级是 observed（声明独占窗口 + 指纹未变 + 无受管写入）",
        consistency_ok and ev_s["usable"],
        {"kind": "observed|atomic", "usable": True},
        {"kind": ev_s["consistency"], "reason": ev_s["reason"], "usable": ev_s["usable"], "snap_id": record_s.snap_id},
        evidence=ev_s,
    )
    section["stations"]["source"] = {
        "snap_id": record_s.snap_id,
        "semantic_hash": record_s.semantic_hash,
        "document_digest": record_s.recovery_payload.snapshot_document,
        "consistency": ev_s["consistency"],
        "consistency_reason": ev_s["reason"],
    }

    # --- P1-04 语义包路径：S → T（semantics + CAS 字节 + save_space） ----------
    semantic_target = station / "target-semantic"
    semantic_target.mkdir(parents=True, exist_ok=True)
    store_s = S.FilesystemStore.open(str(source_store_dir))
    semantics_model = model_from_semantics(doc_s.semantics)
    file_entries = {item["file_id"]: item for item in doc_s.semantics["files"]}
    semantic_blobs = {fid: store_s.cas.get(item["sha256"]) for fid, item in file_entries.items()}
    write_space(semantics_model, semantic_target, semantic_blobs)
    doc_ts, record_ts, result_ts, ev_ts = export_observed(semantic_target, semantic_target, "p1-target-semantic")
    write_json(station / "snapshots" / "target-semantic.json", doc_ts.to_dict())
    diff_ts = diff(doc_s, doc_ts)
    write_json(station / "diffs" / "source-target-semantic.json", diff_ts.to_dict())
    upgrade_pages = sorted({item["page_id"] for item in diff_ts.expected_degradations if item.get("kind") == "content_profile_upgrade"})
    audit.check(
        "P1-04",
        "语义包往返 S→T：三维等价；plain→rich 预期升级逐项声明（不伪装为无损字节恢复）",
        diff_ts.equivalent
        and dict(diff_ts.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
        and not diff_ts.unexpected_degradations
        and upgrade_pages == sorted([ROOT_ID, A_ID]),
        {
            "equivalent": True,
            "dimensions": {"shelf": "equal", "content_files": "equal", "metadata": "equal"},
            "expected_degradations": [f"content_profile_upgrade:{ROOT_ID}", f"content_profile_upgrade:{A_ID}"],
            "unexpected_degradations": [],
        },
        {
            "equivalent": diff_ts.equivalent,
            "dimensions": dict(diff_ts.dimensions),
            "expected_degradations": [f"{item['kind']}:{item.get('page_id')}" for item in diff_ts.expected_degradations],
            "unexpected_degradations": diff_ts.unexpected_degradations,
        },
        evidence=str(station / "diffs" / "source-target-semantic.json"),
    )
    section["stations"]["target_semantic"] = {
        "snap_id": record_ts.snap_id,
        "semantic_hash": record_ts.semantic_hash,
        "consistency": ev_ts["consistency"],
        "profiles": {page_id: result_ts.model.pages[page_id].content_profile for page_id in sorted(result_ts.model.pages)},
    }
    section["diff_samples"]["source-target-semantic"] = diff_ts.to_dict()

    # --- P1-05 权威载荷包路径：S → T2（profile + 正文权威 + 字节） ------------
    package_s = station / "package-s-to-t"
    manifest_s = build_package(doc_s, source_root, store_s, package_s)
    imported_model, import_evidence = import_package(package_s, target_root)
    doc_t, record_t, result_t, ev_t = export_observed(target_root, target_root, "p1-target")
    write_json(station / "snapshots" / "target.json", doc_t.to_dict())
    diff_st = diff(doc_s, doc_t)
    write_json(station / "diffs" / "source-target.json", diff_st.to_dict())
    audit.check(
        "P1-05",
        "权威载荷包往返 S→T：三维等价且无任何降级（profile 与正文权威字节随包）",
        diff_st.equivalent
        and dict(diff_st.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
        and not diff_st.expected_degradations
        and not diff_st.unexpected_degradations,
        {
            "equivalent": True,
            "dimensions": {"shelf": "equal", "content_files": "equal", "metadata": "equal"},
            "degradations": [],
        },
        {
            "equivalent": diff_st.equivalent,
            "dimensions": dict(diff_st.dimensions),
            "expected_degradations": list(diff_st.expected_degradations),
            "unexpected_degradations": list(diff_st.unexpected_degradations),
            "package_pages": len(manifest_s["authority"]),
            "package_objects": len(manifest_s["files"]),
            "import": import_evidence,
        },
        evidence=str(station / "diffs" / "source-target.json"),
    )
    section["stations"]["target"] = {
        "snap_id": record_t.snap_id,
        "semantic_hash": record_t.semantic_hash,
        "consistency": ev_t["consistency"],
        "profiles": {page_id: result_t.model.pages[page_id].content_profile for page_id in sorted(result_t.model.pages)},
    }
    section["diff_samples"]["source-target"] = diff_st.to_dict()

    # --- P1-06 反向：T → R（还原到隔离的空源端副本） --------------------------
    store_t = S.FilesystemStore.open(str(target_root))
    package_t = station / "package-t-to-r"
    build_package(doc_t, target_root, store_t, package_t)
    import_package(package_t, restore_root)
    doc_r, record_r, result_r, ev_r = export_observed(restore_root, restore_root, "p1-restore")
    write_json(station / "snapshots" / "restore.json", doc_r.to_dict())
    diff_tr = diff(doc_t, doc_r)
    diff_sr = diff(doc_s, doc_r)
    write_json(station / "diffs" / "target-restore.json", diff_tr.to_dict())
    write_json(station / "diffs" / "source-restore.json", diff_sr.to_dict())
    audit.check(
        "P1-06",
        "反向 T→R：还原到空源端副本后，T↔R 与 S↔R 均三维等价、无降级",
        diff_tr.equivalent
        and diff_sr.equivalent
        and not diff_tr.unexpected_degradations
        and not diff_sr.unexpected_degradations
        and not diff_sr.expected_degradations,
        {"target_restore": "equal", "source_restore": "equal", "degradations": []},
        {
            "target_restore": {"equivalent": diff_tr.equivalent, "dimensions": dict(diff_tr.dimensions)},
            "source_restore": {"equivalent": diff_sr.equivalent, "dimensions": dict(diff_sr.dimensions), "expected": list(diff_sr.expected_degradations)},
        },
        evidence=str(station / "diffs" / "target-restore.json"),
    )
    section["stations"]["restore"] = {
        "snap_id": record_r.snap_id,
        "semantic_hash": record_r.semantic_hash,
        "consistency": ev_r["consistency"],
    }
    section["diff_samples"]["target-restore"] = diff_tr.to_dict()
    section["diff_samples"]["source-restore"] = diff_sr.to_dict()

    # --- P1-07 独立抽取（目标与还原站） ---------------------------------------
    facts_t = raw_facts(target_root)
    facts_r = raw_facts(restore_root)
    cmp_t = compare_facts(facts_t)
    cmp_r = compare_facts(facts_r)
    audit.check(
        "P1-07",
        "独立抽取：目标站与还原站的父链/FileId 字节/展示/引用/入口/旧名/字面文本逐项相符",
        facts_ok(cmp_t) and facts_ok(cmp_r),
        {"target": "§1 全部事实", "restore": "§1 全部事实"},
        {"target": facts_report(cmp_t), "restore": facts_report(cmp_r)},
    )
    section["independent_extraction"] = {
        "target": facts_report(cmp_t),
        "restore": facts_report(cmp_r),
        "target_raw": {
            "displays": facts_t["displays"],
            "edges": sorted(facts_t["edges"]),
            "aliases": facts_t["aliases"],
            "relations": facts_t["relations"],
        },
    }

    # --- P1-08 产物落盘 --------------------------------------------------------
    expected_artifacts = [
        station / "snapshots" / "source.json",
        station / "snapshots" / "target.json",
        station / "snapshots" / "restore.json",
        station / "diffs" / "source-target.json",
        station / "diffs" / "target-restore.json",
        station / "package-s-to-t" / "package.json",
        station / "package-t-to-r" / "package.json",
    ]
    audit.aux(
        "P1-08",
        "每站产物落盘（快照文档 / 差异报告 / 还原树 / 导入包）——辅助证据，不计 pass",
        all(path.exists() for path in expected_artifacts) and restore_root.exists(),
        [str(path.relative_to(work)) for path in expected_artifacts],
        [str(path.relative_to(work)) for path in expected_artifacts if path.exists()],
    )

    # --- P1-11 三站语义哈希显式相等（不只靠 diff 字段间接保证） ----------------
    hashes = {
        "source": record_s.semantic_hash,
        "target": record_t.semantic_hash,
        "restore": record_r.semantic_hash,
    }
    hash_ok = hashes["source"] == hashes["target"] == hashes["restore"]
    audit.check(
        "P1-11",
        "三站 semantic_hash 显式相等（源 = 权威包目标 = 还原；diff equal 之外的独立判据）",
        hash_ok,
        {"source == target == restore": record_s.semantic_hash},
        hashes,
        evidence=str(station / "snapshots"),
    )
    section["hash_chain"] = {"equal": hash_ok, **hashes}

    # --- P1-09 SQLite 站往返（P1.9 补测：目录 → SQLite → 目录） ----------------
    sqlite_dir = station / "sqlite"
    sqlite_db = sqlite_dir / "space.db"
    sqlite_blobs = {F_ID: F_BYTES, G_ID: F_BYTES}
    SB.save_space(model, str(sqlite_db), blobs=sqlite_blobs)
    sqlite_load = SB.load_space(str(sqlite_db), trusted_window=True)
    doc_db = snapshot_document(
        sqlite_load.model,
        trigger=json.dumps({"kind": "acceptance", "label": "p1-sqlite"}, ensure_ascii=False),
        created_at=CREATED_AT,
        consistency=sqlite_load.consistency,
    )
    sqlite_store = S.SqliteStore.create(str(sqlite_db))
    sqlite_store.cas.put(doc_db.document_bytes)
    for data in SB.read_blob_map(str(sqlite_db)).values():
        sqlite_store.cas.put(data)
    record_db = sqlite_store.ledger.append_snapshot(
        snap_id=doc_db.snap_id,
        label="p1-sqlite",
        trigger=doc_db.document["trigger"],
        semantic_hash=doc_db.semantic_hash,
        recovery_payload=S.RecoveryPayload(**doc_db.payload()),
    )
    write_json(station / "snapshots" / "sqlite.json", doc_db.to_dict())
    diff_s_db = diff(doc_s, doc_db)
    write_json(station / "diffs" / "source-sqlite.json", diff_s_db.to_dict())

    sqlite_restore = station / "sqlite-restore"
    B.save_space(sqlite_load.model, str(sqlite_restore), blobs=SB.read_blob_map(str(sqlite_db)))
    doc_sr, record_sr, result_sr, ev_sr = export_observed(sqlite_restore, sqlite_restore, "p1-sqlite-restore")
    write_json(station / "snapshots" / "sqlite-restore.json", doc_sr.to_dict())
    diff_db_r = diff(doc_db, doc_sr)
    diff_s_r = diff(doc_s, doc_sr)
    write_json(station / "diffs" / "sqlite-restore.json", diff_db_r.to_dict())
    write_json(station / "diffs" / "source-sqlite-restore.json", diff_s_r.to_dict())
    sqlite_hashes = {
        "source": record_s.semantic_hash,
        "sqlite": record_db.semantic_hash,
        "sqlite_restore": record_sr.semantic_hash,
    }
    sqlite_dims_ok = all(
        dict(item.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
        for item in (diff_s_db, diff_db_r, diff_s_r)
    )
    sqlite_roundtrip_ok = (
        sqlite_load.usable
        and sqlite_load.consistency == "observed"
        and diff_s_db.equivalent
        and diff_db_r.equivalent
        and diff_s_r.equivalent
        and sqlite_dims_ok
        and not diff_s_db.expected_degradations
        and not diff_db_r.expected_degradations
        and not diff_s_r.expected_degradations
        and not diff_s_db.unexpected_degradations
        and not diff_db_r.unexpected_degradations
        and not diff_s_r.unexpected_degradations
        and len(set(sqlite_hashes.values())) == 1
        and [path.name for path in sqlite_dir.iterdir()] == ["space.db"]
    )
    audit.check(
        "P1-09",
        "SQLite 站往返：判据 Space → SQLite 库 → 目录站；三维等价且 semantic_hash 相等",
        sqlite_roundtrip_ok,
        {
            "dimensions": {"shelf": "equal", "content_files": "equal", "metadata": "equal"},
            "semantic_hash": "source == sqlite == restore",
            "consistency": "observed",
            "files": "单文件 space.db（无 -wal/-shm 旁文件）",
        },
        {
            "source_sqlite": {"equivalent": diff_s_db.equivalent, "dimensions": dict(diff_s_db.dimensions)},
            "sqlite_restore": {"equivalent": diff_db_r.equivalent, "dimensions": dict(diff_db_r.dimensions)},
            "source_restore": {"equivalent": diff_s_r.equivalent, "dimensions": dict(diff_s_r.dimensions)},
            "hashes": sqlite_hashes,
            "consistency": sqlite_load.consistency,
            "files": [path.name for path in sqlite_dir.iterdir()],
            "snap_id": record_db.snap_id,
            "seq": record_db.seq,
        },
        evidence=str(station / "diffs" / "source-sqlite.json"),
    )
    section["stations"]["sqlite"] = {
        "status": "completed",
        "snap_id": record_db.snap_id,
        "semantic_hash": record_db.semantic_hash,
        "consistency": sqlite_load.consistency,
        "restore_snap_id": record_sr.snap_id,
        "single_file": str(sqlite_db.relative_to(work)),
    }
    section["diff_samples"]["source-sqlite"] = diff_s_db.to_dict()
    section["diff_samples"]["sqlite-restore"] = diff_db_r.to_dict()

    # --- P1-10 未覆盖站 --------------------------------------------------------
    audit.not_covered(
        "P1-10",
        "MongoDB 站往返",
        "无声明支持的 MongoDB 部署与预算；未排期（§2 要求「在声明支持的部署上」建立材料）。"
        "说明：P1-10 是 MongoDB not_covered 编号；SQLite 子树快照为 pytest 验收级用例"
        "（tests/test_sqlite_subtree.py / test_sqlite_acceptance.py），不占 P1 站编号。",
    )
    section["stations"]["mongodb"] = {"status": "not_covered", "reason": "未排期"}

    # --- 发现：CLI snapshot create 无「声明独占读窗口」入口 --------------------
    probe = work / "station" / "cli-probe"
    if probe.exists():
        shutil.rmtree(probe)
    shutil.copytree(source_root, probe)
    code, receipt, stderr = aw("snapshot", "create", str(probe), "--label", "cli-probe")
    write_json(work / "logs" / "cli-snapshot-create-probe.json", receipt)
    cli_consistency = receipt.get("result", {}).get("consistency")
    section["cli_snapshot_probe"] = {
        "code": code,
        "status": receipt.get("status"),
        "consistency": cli_consistency,
        "note": "CLI 无 trusted_window 入口；开放目录下恒为 mixed → 不能用于无损证明",
    }
    artifacts["cli_snapshot_probe"] = section["cli_snapshot_probe"]

    return section


# ---------------------------------------------------------------------------
# P2：反例五项（+ 规程 §2 的「删 F 第一次展示」）
# ---------------------------------------------------------------------------


def _apply(model: Any, command: Any) -> Any:
    updated, _receipt = cmds.apply_command(
        model,
        command,
        revisions=cmds.revision_sequence_for(model),
        id_source=cmds.SequenceIdSource(),
    )
    return updated


def _replace_page(model: Any, page_id: str, **changes: Any) -> Any:
    from arca_wiki.core.space import model as sm

    return sm.with_page(model, replace(model.pages[page_id], **changes))


def _new_b_document(*, conclusion: str, literal: str, images: list[tuple[str, str]]) -> Any:
    blocks: list[Any] = [ast.Paragraph((ast.Text(text=conclusion),), block_id="b_b1")]
    for index, (file_id, alt) in enumerate(images, start=1):
        blocks.append(ast.Image(file_id=file_id, alt=alt, block_id=f"b_img{index}"))
    blocks.append(ast.Paragraph((ast.Text(text=literal),), block_id="b_lit"))
    return ast.Document(tuple(blocks))


def run_p2(work: Path, audit: Audit, baseline_doc: Any, blobs: Mapping[str, bytes]) -> dict[str, Any]:
    section: dict[str, Any] = {"cases": {}, "diff_samples": {}}
    root = work / "p2"
    base_model = B.load_space(str(work / "source" / "S"), trusted_window=True).model
    assert base_model is not None

    def build(name: str, mutate: Callable[[Any], Any]) -> tuple[Any, Path]:
        model = mutate(base_model)
        directory = root / name
        write_space(model, directory, blobs)
        doc, record, result, evidence = export_observed(directory, directory, f"p2-{name}")
        write_json(root / name / "snapshot.json", doc.to_dict())
        return doc, directory

    def record_case(case_id: str, title: str, name: str, mutate: Callable[[Any], Any], assertions: Callable[[Any, Path], tuple[bool, dict[str, Any], dict[str, Any]]]) -> None:
        try:
            doc, directory = build(name, mutate)
            result = diff(baseline_doc, doc)
            write_json(root / name / "diff.json", result.to_dict())
            ok, expected, actual = assertions(result, directory)
            audit.check(case_id, title, ok, expected, actual, evidence=str(root / name / "diff.json"))
            section["cases"][case_id] = {
                "title": title,
                "status": "pass" if ok else "fail",
                "dimensions": dict(result.dimensions),
                "diff": result.to_dict(),
            }
            section["diff_samples"][case_id] = result.to_dict()
        except BaseException as error:  # noqa: BLE001 - 验收要记录现场，不中断整批
            audit.failed(case_id, title, error)
            section["cases"][case_id] = {"title": title, "status": "fail", "error": f"{type(error).__name__}: {error}"}

    # --- P2-01 移 B 到 C（C 同时包含与引用 B） --------------------------------
    def assert_move(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        structure = [dict(item) for item in result.structure_diff]
        parent = [item for item in structure if item["kind"] == "parent_changed"]
        reloaded = B.load_space(str(directory), trusted_window=True).model
        ok = (
            dict(result.dimensions) == {"shelf": "different", "content_files": "equal", "metadata": "equal"}
            and [item["kind"] for item in structure] == ["parent_changed"]
            and parent
            and (parent[0]["page_id"], parent[0]["before"], parent[0]["after"]) == (B_ID, A_ID, C_ID)
            and result.relation_diff == ()
            and set(reloaded.pages) == {ROOT_ID, A_ID, B_ID, C_ID}
            and reloaded.pages[B_ID].parent_id == C_ID
            and ast.link_targets(reloaded.pages[C_ID].content) == (f"page:{B_ID}",)
        )
        return (
            ok,
            {
                "shelf": "different",
                "parent_changed": {"page_id": B_ID, "before": A_ID, "after": C_ID},
                "page_count": 4,
                "c_reference_still": f"page:{B_ID}",
            },
            {
                "dimensions": dict(result.dimensions),
                "structure_diff": structure,
                "relation_diff": list(result.relation_diff),
                "page_count": len(reloaded.pages),
                "b_parent": reloaded.pages[B_ID].parent_id,
                "c_links": list(ast.link_targets(reloaded.pages[C_ID].content)),
            },
        )

    record_case(
        "P2-01",
        "移 B 到 C：归属边 A→B 变 C→B，C 的正文引用仍在，不新建 B",
        "move-b-to-c",
        lambda model: _apply(model, cmds.MovePage(page_id=B_ID, new_parent_id=C_ID)),
        assert_move,
    )

    # --- P2-02 删 A 的入口后 B 仍在 ------------------------------------------
    def assert_remove_entry(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        reloaded = B.load_space(str(directory), trusted_window=True).model
        kinds = [item["kind"] for item in result.relation_diff]
        ok = (
            dict(result.dimensions) == {"shelf": "different", "content_files": "equal", "metadata": "equal"}
            and kinds == ["relation_removed"]
            and B_ID in reloaded.pages
            and reloaded.pages[B_ID].parent_id == A_ID
            and all(item.relation_id != REL_ENTRY for item in reloaded.relations)
        )
        return (
            ok,
            {"relation_removed": REL_ENTRY, "b_still_present": True, "b_parent": A_ID},
            {
                "dimensions": dict(result.dimensions),
                "relation_diff": [dict(item) for item in result.relation_diff],
                "pages": sorted(reloaded.pages),
                "b_parent": reloaded.pages[B_ID].parent_id,
                "relations": [item.relation_id for item in reloaded.relations],
            },
        )

    record_case(
        "P2-02",
        "删 A 的独立入口后 B 仍在（入口不是归属）",
        "remove-entry",
        lambda model: _apply(model, cmds.RemoveRelation(relation_id=REL_ENTRY)),
        assert_remove_entry,
    )

    # --- P2-03 只改结论 ------------------------------------------------------
    def change_conclusion(model: Any) -> Any:
        document = _new_b_document(
            conclusion="结论：不支持",
            literal=LITERAL,
            images=[(F_ID, CAPTION_1), (F_ID, CAPTION_2)],
        )
        return _apply(
            model,
            cmds.WriteContent(page_id=B_ID, content_profile=PROFILE_RICH, content=document),
        )

    def assert_content_only(expected_text: str, forbidden_text: str) -> Callable[[Any, Path], tuple[bool, dict[str, Any], dict[str, Any]]]:
        """正文差异 + **从磁盘回读 B 的正文权威**逐字核对（不只信 diff 布尔）。

        `content.json` 是 Rich 页正文权威；这里同时核对解析后的 AST 文本节点与
        权威文件 JSON 里的字符串，确保落盘形态与预期逐字一致。
        """

        def assertions(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
            entries = [dict(item) for item in result.content_diff]
            reloaded = B.load_space(str(directory), trusted_window=True).model
            page = reloaded.pages[B_ID]
            assert isinstance(page.content, ast.Document)
            ast_texts = [
                block.text for block in _walk_blocks(page.content.blocks) if isinstance(block, ast.Text)
            ]
            relative = _page_meta_dirs(directory)[B_ID]["relative"]
            authority = read_json_file(directory, layout.rich_body_rel(relative))
            raw_texts = _collect_json_texts(authority)
            ok = (
                dict(result.dimensions) == {"shelf": "equal", "content_files": "different", "metadata": "equal"}
                and [item["kind"] for item in entries] == ["content_changed"]
                and entries[0]["page_id"] == B_ID
                and result.structure_diff == ()
                and result.file_diff == ()
                and result.relation_diff == ()
                and result.metadata_diff == ()
                and expected_text in ast_texts
                and expected_text in raw_texts
                and forbidden_text not in ast_texts
            )
            return (
                ok,
                {
                    "content_changed": B_ID,
                    "shelf": "equal",
                    "metadata": "equal",
                    "files": "equal",
                    "readback_text": expected_text,
                    "readback_source": "content.json（正文权威）",
                },
                {
                    "dimensions": dict(result.dimensions),
                    "content_diff": entries,
                    "file_diff": list(result.file_diff),
                    "ast_texts": ast_texts,
                    "authority_texts": raw_texts,
                },
            )

        return assertions

    record_case(
        "P2-03",
        "只改 B 的结论：仅相应正文不同；回读权威逐字为「结论：不支持」",
        "change-conclusion",
        change_conclusion,
        assert_content_only("结论：不支持", CONCLUSION),
    )

    # --- P2-04 只改字面文本 --------------------------------------------------
    def change_literal(model: Any) -> Any:
        document = _new_b_document(
            conclusion=CONCLUSION,
            literal="<model>.tsv.bak",
            images=[(F_ID, CAPTION_1), (F_ID, CAPTION_2)],
        )
        return _apply(
            model,
            cmds.WriteContent(page_id=B_ID, content_profile=PROFILE_RICH, content=document),
        )

    record_case(
        "P2-04",
        "只改待保留字面文本：仅相应正文不同；回读权威逐字为 `<model>.tsv.bak`",
        "change-literal",
        change_literal,
        assert_content_only("<model>.tsv.bak", LITERAL),
    )

    # --- P2-05 先后不变的 order 重编号等价 ------------------------------------
    def renumber(model: Any) -> Any:
        return _replace_page(
            _replace_page(
                _replace_page(model, A_ID, order="102400"),
                C_ID,
                order="204800",
            ),
            B_ID,
            order="000000",
        )

    def assert_renumber(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        reloaded = B.load_space(str(directory), trusted_window=True).model
        ok = (
            result.equivalent
            and dict(result.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
            and [record.page_id for record in children(reloaded, ROOT_ID)] == [A_ID, C_ID]
            and reloaded.pages[A_ID].order == "102400"
            and reloaded.pages[C_ID].order == "204800"
        )
        return (
            ok,
            {"equivalent": True, "sibling_sequence": [A_ID, C_ID], "literal_orders": ["102400", "204800"]},
            {
                "equivalent": result.equivalent,
                "dimensions": dict(result.dimensions),
                "sibling_sequence": [record.page_id for record in children(reloaded, ROOT_ID)],
                "literal_orders": [reloaded.pages[A_ID].order, reloaded.pages[C_ID].order],
            },
        )

    record_case(
        "P2-05",
        "同级 order 重编号但先后不变：书架等价（不按字面排序键判语义）",
        "renumber-order",
        renumber,
        assert_renumber,
    )

    # --- P2-06 颠倒 A、C 次序不等价 ------------------------------------------
    def swap(model: Any) -> Any:
        return _replace_page(
            _replace_page(model, A_ID, order="000010"),
            C_ID,
            order="000000",
        )

    def assert_swap(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        entries = [dict(item) for item in result.structure_diff]
        ranks = sorted(
            (item["page_id"], item["before_rank"], item["after_rank"])
            for item in entries
            if item["kind"] == "sibling_order_changed"
        )
        ok = (
            dict(result.dimensions) == {"shelf": "different", "content_files": "equal", "metadata": "equal"}
            and result.equivalent is False
            and ranks == [(A_ID, 0, 1), (C_ID, 1, 0)]
        )
        return (
            ok,
            {"shelf": "different", "ranks": [[A_ID, 0, 1], [C_ID, 1, 0]]},
            {"dimensions": dict(result.dimensions), "structure_diff": entries, "ranks": ranks},
        )

    record_case(
        "P2-06",
        "颠倒 A、C 次序：书架不同（与重编号等价相反）",
        "swap-order",
        swap,
        assert_swap,
    )

    # --- P2-07 删 old-b：元信息不同 ------------------------------------------
    def drop_alias(model: Any) -> Any:
        return _replace_page(model, B_ID, aliases=())

    def assert_alias_drop(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        entries = [dict(item) for item in result.metadata_diff]
        reloaded = B.load_space(str(directory), trusted_window=True).model
        resolved = {name for record in [reloaded.pages[B_ID]] for name in record.aliases}
        ok = (
            dict(result.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "different"}
            and [item["kind"] for item in entries] == ["alias_removed"]
            and entries[0]["alias"] == OLD_NAME
            and entries[0]["scope"] == SPACE_ID
            and OLD_NAME not in resolved
            and reloaded.pages[B_ID].content_profile == PROFILE_RICH
        )
        return (
            ok,
            {"metadata": "different", "alias_removed": [SPACE_ID, OLD_NAME], "old_name_resolves": False},
            {"dimensions": dict(result.dimensions), "metadata_diff": entries, "aliases": sorted(resolved)},
        )

    record_case(
        "P2-07",
        "删除旧名 old-b：仅元信息不同，旧名不再解析到 B",
        "drop-alias",
        drop_alias,
        assert_alias_drop,
    )

    # --- P2-08 删 F 的第一次展示：不删 F，也不删第二处展示 --------------------
    def drop_first_display(model: Any) -> Any:
        document = _new_b_document(
            conclusion=CONCLUSION,
            literal=LITERAL,
            images=[(F_ID, CAPTION_2)],
        )
        return _apply(
            model,
            cmds.WriteContent(page_id=B_ID, content_profile=PROFILE_RICH, content=document),
        )

    def assert_drop_display(result: Any, directory: Path) -> tuple[bool, dict[str, Any], dict[str, Any]]:
        reloaded = B.load_space(str(directory), trusted_window=True).model
        facts = raw_facts(directory)
        images = [block for block in _walk_blocks(reloaded.pages[B_ID].content.blocks) if isinstance(block, ast.Image)]
        ok = (
            dict(result.dimensions) == {"shelf": "equal", "content_files": "different", "metadata": "equal"}
            and [item["kind"] for item in result.content_diff] == ["content_changed"]
            and result.content_diff[0]["page_id"] == B_ID
            and result.file_diff == ()
            and F_ID in reloaded.files
            and reloaded.files[F_ID].owner_page_id == A_ID
            and reloaded.pages[A_ID].file_ids == (F_ID, G_ID)
            and [(item.file_id, item.alt) for item in images] == [(F_ID, CAPTION_2)]
            and facts["files"][F_ID]["sha256"] == F_SHA
        )
        return (
            ok,
            {
                "content_changed": B_ID,
                "file_diff": [],
                "file_f_kept": True,
                "remaining_display": [(F_ID, CAPTION_2)],
                "owner_file_ids": [F_ID, G_ID],
            },
            {
                "dimensions": dict(result.dimensions),
                "content_diff": [dict(item) for item in result.content_diff],
                "file_diff": list(result.file_diff),
                "files": sorted(reloaded.files),
                "owner_file_ids": list(reloaded.pages[A_ID].file_ids),
                "remaining_image": [(item.file_id, item.alt) for item in images],
                "f_sha": facts["files"][F_ID]["sha256"],
            },
        )

    record_case(
        "P2-08",
        "删 F 的第一次展示：F 与第二处展示均保留，仅正文改变",
        "drop-first-display",
        drop_first_display,
        assert_drop_display,
    )

    return section


# ---------------------------------------------------------------------------
# P3：能力与故障
# ---------------------------------------------------------------------------


def _stamp(root: Path) -> Any:
    return consistency.stamp(str(root))


def run_p3(work: Path, audit: Audit, blobs: Mapping[str, bytes]) -> dict[str, Any]:
    section: dict[str, Any] = {"cases": {}, "operations": []}
    root = work / "p3"
    base_model = B.load_space(str(work / "source" / "S"), trusted_window=True).model
    assert base_model is not None

    # --- P3-01 中断：准备后/部分发布后中断 → indeterminate + 面包屑 + 恢复 ----
    interruption_dir = root / "interrupt"
    write_space(base_model, interruption_dir, blobs)
    moved_model = _apply(base_model, cmds.MovePage(page_id=B_ID, new_parent_id=C_ID))
    real_publish = fsops.publish_staged
    calls = {"n": 0}

    def flaky_publish(staged: str, target: str) -> None:
        calls["n"] += 1
        if calls["n"] == 3:
            raise fsops.PathGuardError(
                fsops.E_PATH_INVALID, "验收注入：第 3 个发布点中断", str(target)
            )
        real_publish(staged, target)

    injected_error: AdapterRejected | None = None
    try:
        fsops.publish_staged = flaky_publish  # type: ignore[assignment]
        try:
            B.save_space(moved_model, str(interruption_dir), blobs=dict(blobs), prune=True)
        except AdapterRejected as exc:
            injected_error = exc
    finally:
        fsops.publish_staged = real_publish  # type: ignore[assignment]

    breadcrumb_path = interruption_dir / ".wiki" / B.BREADCRUMB_NAME
    breadcrumb = read_json(breadcrumb_path) if breadcrumb_path.is_file() else None
    reloaded = B.load_space(str(interruption_dir), trusted_window=True)
    strict_rejected: AdapterRejected | None = None
    try:
        B.load_space_model(str(interruption_dir))
    except AdapterRejected as exc:
        strict_rejected = exc

    interrupted_ok = (
        injected_error is not None
        and injected_error.status == "indeterminate"
        and injected_error.code == "write_indeterminate"
        and len(injected_error.published) == 2
        and breadcrumb is not None
        and breadcrumb.get("published") == list(injected_error.published)
        and "post_publish_mixed_state" in {item.code for item in reloaded.notices}
        and strict_rejected is not None
        and strict_rejected.status == "indeterminate"
    )
    audit.check(
        "P3-01a",
        "中断注入：部分发布 → indeterminate（不是 committed），面包屑记录已发布前缀，严格入口拒绝",
        interrupted_ok,
        {
            "status": "indeterminate",
            "code": "write_indeterminate",
            "published_count": 2,
            "breadcrumb": True,
            "strict_entry": "indeterminate",
        },
        {
            "status": None if injected_error is None else injected_error.status,
            "code": None if injected_error is None else injected_error.code,
            "published": None if injected_error is None else list(injected_error.published),
            "breadcrumb": breadcrumb,
            "notices": [item.code for item in reloaded.notices],
            "strict_entry": None if strict_rejected is None else {"status": strict_rejected.status, "code": strict_rejected.code},
        },
        evidence=str(interruption_dir),
    )
    section["cases"]["P3-01a"] = {
        "title": "中断注入",
        "status": "pass" if interrupted_ok else "fail",
        "injected_at": 3,
        "published": None if injected_error is None else list(injected_error.published),
        "breadcrumb": breadcrumb,
        "strict_entry": None if strict_rejected is None else {"status": strict_rejected.status, "code": strict_rejected.code},
    }

    # 恢复：按原计划再跑一次（显式、幂等补齐），面包屑清除，恢复后快照可对账
    B.save_space(moved_model, str(interruption_dir), blobs=dict(blobs), prune=True)
    recovered = B.load_space(str(interruption_dir), trusted_window=True)
    doc_recovered, record_recovered, _result_recovered, ev_recovered = export_observed(
        interruption_dir, interruption_dir, "p3-interrupt-recovered"
    )
    write_json(root / "interrupt" / "snapshot-recovered.json", doc_recovered.to_dict())
    reference_dir = root / "interrupt-reference"
    write_space(moved_model, reference_dir, blobs)
    doc_reference, _rec_ref, _res_ref, _ev_ref = export_observed(reference_dir, reference_dir, "p3-interrupt-reference")
    diff_recovered = diff(doc_reference, doc_recovered)
    write_json(root / "interrupt" / "diff-recovered.json", diff_recovered.to_dict())
    recovered_ok = (
        not breadcrumb_path.exists()
        and recovered.usable
        and diff_recovered.equivalent
        and dict(diff_recovered.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
    )
    audit.check(
        "P3-01b",
        "恢复：重新执行同一次写入后无混合态、面包屑清除，恢复后快照与参考树等价",
        recovered_ok,
        {"breadcrumb": False, "usable": True, "diff": "equal"},
        {
            "breadcrumb_exists": breadcrumb_path.exists(),
            "usable": recovered.usable,
            "equivalent": diff_recovered.equivalent,
            "dimensions": dict(diff_recovered.dimensions),
            "semantic_hash": record_recovered.semantic_hash,
        },
        evidence=str(root / "interrupt" / "diff-recovered.json"),
    )
    section["cases"]["P3-01b"] = {
        "title": "中断后恢复",
        "status": "pass" if recovered_ok else "fail",
        "recovered_snapshot": record_recovered.snap_id,
        "semantic_hash": record_recovered.semantic_hash,
        "consistency": ev_recovered["consistency"],
    }
    section["operations"].append(
        {
            "case": "P3-01",
            "operation_id": None,
            "operation_id_note": "目录后端未实现 operation_id / 恢复日志（契约 Adapter §2；P1.3/P1.4 仅面包屑）",
            "commit_evidence": {
                "interrupted_status": None if injected_error is None else injected_error.status,
                "published_prefix": None if injected_error is None else list(injected_error.published),
                "breadcrumb": breadcrumb,
            },
            "recovery_snapshot": {"snap_id": record_recovered.snap_id, "semantic_hash": record_recovered.semantic_hash},
        }
    )

    # --- P3-02 重复操作：同一次写入执行两次 → 幂等（无重复对象/无新页） --------
    repeat_dir = root / "repeat"
    write_space(base_model, repeat_dir, blobs)
    doc_first, record_first, _r1, _e1 = export_observed(repeat_dir, repeat_dir, "p3-repeat-first")
    B.save_space(base_model, str(repeat_dir), blobs=dict(blobs))
    reloaded_repeat = B.load_space(str(repeat_dir), trusted_window=True)
    doc_second, record_second, _r2, _e2 = export_observed(repeat_dir, repeat_dir, "p3-repeat-second")
    repeat_ok = (
        reloaded_repeat.usable
        and len(reloaded_repeat.model.pages) == 4
        and set(reloaded_repeat.model.files) == {F_ID, G_ID}
        and len(reloaded_repeat.model.aliases) == 0
        and [record.page_id for record in children(reloaded_repeat.model, ROOT_ID)] == [A_ID, C_ID]
        and record_second.semantic_hash == record_first.semantic_hash
    )
    audit.check(
        "P3-02",
        "重复执行同一次写入：不重复创建页/文件，语义哈希稳定（幂等；无 operation_id 可核对同号异请求）",
        repeat_ok,
        {"page_count": 4, "file_ids": [F_ID, G_ID], "semantic_hash": "same as first"},
        {
            "page_count": len(reloaded_repeat.model.pages),
            "file_ids": sorted(reloaded_repeat.model.files),
            "sibling_sequence": [record.page_id for record in children(reloaded_repeat.model, ROOT_ID)],
            "semantic_hash_first": record_first.semantic_hash,
            "semantic_hash_second": record_second.semantic_hash,
        },
        evidence=str(repeat_dir),
    )
    section["cases"]["P3-02"] = {
        "title": "重复操作",
        "status": "pass" if repeat_ok else "fail",
        "semantic_hash": record_second.semantic_hash,
        "operation_id_supported": False,
    }
    section["operations"].append(
        {
            "case": "P3-02",
            "operation_id": None,
            "operation_id_note": "同上：无同号幂等/异请求拒绝判例；以「重复写入后树不变」作为弱证据",
            "commit_evidence": {"semantic_hash_first": record_first.semantic_hash, "semantic_hash_second": record_second.semantic_hash},
            "recovery_snapshot": None,
        }
    )

    # --- P3-03 并发写：同一 Space 已有受管写入在途 → 拒绝，现场不变 -----------
    concurrent_dir = root / "concurrent"
    write_space(base_model, concurrent_dir, blobs)
    before_stamp = _stamp(concurrent_dir)
    tracker = consistency.ConsistencyTracker(str(concurrent_dir), trusted_window=True)
    window = tracker.begin_write()
    concurrent_error: Exception | None = None
    try:
        B.save_space(_apply(base_model, cmds.RenamePage(page_id=B_ID, title="B2")), str(concurrent_dir), blobs=dict(blobs), tracker=tracker)
    except Exception as exc:  # noqa: BLE001 - 记录域内异常类型
        concurrent_error = exc
    finally:
        tracker.end_write(window, committed=False)
    after_stamp = _stamp(concurrent_dir)
    concurrent_ok = (
        concurrent_error is not None
        and getattr(concurrent_error, "code", None) == "capability_unsupported"
        and before_stamp == after_stamp
        and B.load_space(str(concurrent_dir), trusted_window=True).model.pages[B_ID].title == "B"
    )
    audit.check(
        "P3-03",
        "并发写：同一 Space 已有受管写入在途 → capability_unsupported，且现场一字节未变",
        concurrent_ok,
        {"error": "capability_unsupported", "tree_unchanged": True},
        {
            "error": None if concurrent_error is None else f"{type(concurrent_error).__name__}: {concurrent_error}",
            "code": None if concurrent_error is None else getattr(concurrent_error, "code", None),
            "tree_unchanged": before_stamp == after_stamp,
            "b_title": B.load_space(str(concurrent_dir), trusted_window=True).model.pages[B_ID].title,
        },
        evidence=str(concurrent_dir),
    )
    section["cases"]["P3-03"] = {
        "title": "并发写拒绝",
        "status": "pass" if concurrent_ok else "fail",
        "error": None if concurrent_error is None else f"{type(concurrent_error).__name__}: {concurrent_error}",
    }
    section["operations"].append(
        {
            "case": "P3-03",
            "operation_id": None,
            "commit_evidence": {
                "status": "rejected",
                "code": None if concurrent_error is None else getattr(concurrent_error, "code", None),
                "tree_unchanged": before_stamp == after_stamp,
            },
            "recovery_snapshot": None,
        }
    )

    # --- P3-04 成环（重解析点回路）：扫描不展开、不递归、仍可用 ----------------
    cycle_dir = root / "cycle"
    write_space(base_model, cycle_dir, blobs)
    link = cycle_dir / "loop"
    junction_ok = _junction(link, cycle_dir)
    if not junction_ok:
        audit.skipped("P3-04", "成环（junction 回路）", "本机无法创建 junction（mklink /J 失败）")
        section["cases"]["P3-04"] = {"title": "成环", "status": "skipped"}
    else:
        started = time.perf_counter()
        cycle_result = B.load_space(str(cycle_dir), trusted_window=True)
        elapsed = time.perf_counter() - started
        codes = {item.code for item in cycle_result.notices}
        cycle_ok = (
            elapsed < 30
            and cycle_result.usable
            and "page_dir_unscanned" in codes
            and len(cycle_result.model.pages) == 4
        )
        doc_cycle, _rc, _rr, _re = export_observed(cycle_dir, cycle_dir, "p3-cycle")
        audit.check(
            "P3-04",
            "成环注入（junction 回路）：扫描不展开重解析点，不递归、不并入结构，树仍可用",
            cycle_ok,
            {"page_dir_unscanned": True, "page_count": 4, "usable": True, "elapsed_s": "<30"},
            {
                "elapsed_s": round(elapsed, 3),
                "usable": cycle_result.usable,
                "page_count": len(cycle_result.model.pages),
                "notices": sorted(codes),
                "snapshot_semantic_hash": doc_cycle.semantic_hash,
            },
            evidence=str(cycle_dir),
        )
        section["cases"]["P3-04"] = {
            "title": "成环（junction）",
            "status": "pass" if cycle_ok else "fail",
            "elapsed_s": round(elapsed, 3),
            "notices": sorted(codes),
        }
        section["operations"].append(
            {
                "case": "P3-04",
                "operation_id": None,
                "commit_evidence": {
                    "scan_notices": sorted(codes),
                    "page_count": len(cycle_result.model.pages),
                    "elapsed_s": round(elapsed, 3),
                },
                "recovery_snapshot": {"snap_id": _rc.snap_id, "semantic_hash": doc_cycle.semantic_hash},
            }
        )

    # --- P3-05 不可读文件：占位族码单列；严格写拒绝，不写半套 ------------------
    unreadable_dir = root / "unreadable"
    write_space(base_model, unreadable_dir, blobs)
    before_unreadable = _stamp(unreadable_dir)
    real_read = fsops.read_guarded

    def placeholder_read(directory: str, value: str, **kwargs: Any) -> Any:
        if str(value).endswith("f.txt"):
            raise fsops.PathGuardError(fsops.E_OFFLINE_PLACEHOLDER, "验收注入：模拟云占位不可读", str(value))
        return real_read(directory, value, **kwargs)

    fsops.read_guarded = placeholder_read  # type: ignore[assignment]
    try:
        unreadable = B.load_space(str(unreadable_dir), trusted_window=True)
        strict_write_error: Exception | None = None
        try:
            B.load_space_model(str(unreadable_dir))
        except Exception as exc:  # noqa: BLE001
            strict_write_error = exc
    finally:
        fsops.read_guarded = real_read  # type: ignore[assignment]
    violation_codes = {item.code for item in unreadable.violations}
    unreadable_ok = (
        unreadable.model is not None
        and "file_bytes_unavailable" in violation_codes
        and not unreadable.usable
        and strict_write_error is not None
        and _stamp(unreadable_dir) == before_unreadable
        and not (unreadable_dir / ".wiki" / "ledger.jsonl").exists()
    )
    audit.check(
        "P3-05",
        "不可读文件：单列 file_bytes_unavailable，树仍可部分读，严格入口拒绝且不落半套",
        unreadable_ok,
        {"violation": "file_bytes_unavailable", "usable": False, "writes": 0},
        {
            "violations": sorted(violation_codes),
            "usable": unreadable.usable,
            "model_present": unreadable.model is not None,
            "export_error": None if strict_write_error is None else f"{type(strict_write_error).__name__}: {strict_write_error}",
            "ledger_created": (unreadable_dir / ".wiki" / "ledger.jsonl").exists(),
            "tree_unchanged": _stamp(unreadable_dir) == before_unreadable,
        },
        evidence=str(unreadable_dir),
    )
    section["cases"]["P3-05"] = {
        "title": "不可读文件",
        "status": "pass" if unreadable_ok else "fail",
        "violations": sorted(violation_codes),
        "export_error": None if strict_write_error is None else f"{type(strict_write_error).__name__}: {strict_write_error}",
    }
    section["operations"].append(
        {
            "case": "P3-05",
            "operation_id": None,
            "commit_evidence": {
                "status": "rejected",
                "code": None if strict_write_error is None else getattr(strict_write_error, "code", None),
                "violations": sorted(violation_codes),
                "ledger_created": (unreadable_dir / ".wiki" / "ledger.jsonl").exists(),
            },
            "recovery_snapshot": None,
        }
    )

    # --- P3-06 修订冲突（条件写）：弱保证后端必须拒绝 --------------------------
    revision_dir = root / "revision-conflict"
    write_space(base_model, revision_dir, blobs)
    before_revision = _stamp(revision_dir)
    revision_error: Exception | None = None
    try:
        B.save_space(base_model, str(revision_dir), blobs=dict(blobs), expected_revision="rev-stale-000")
    except Exception as exc:  # noqa: BLE001
        revision_error = exc
    capability = B.inspect(str(revision_dir))
    revision_ok = (
        revision_error is not None
        and getattr(revision_error, "code", None) == "capability_unsupported"
        and capability.conditional_write == "unsupported"
        and _stamp(revision_dir) == before_revision
    )
    audit.check(
        "P3-06",
        "修订冲突（条件写）：无排他保证 → capability_unsupported，拒绝判例成立（不取得强写能力认证）",
        revision_ok,
        {"error": "capability_unsupported", "conditional_write": "unsupported", "tree_unchanged": True},
        {
            "error": None if revision_error is None else f"{type(revision_error).__name__}: {revision_error}",
            "code": None if revision_error is None else getattr(revision_error, "code", None),
            "conditional_write": capability.conditional_write,
            "tree_unchanged": _stamp(revision_dir) == before_revision,
        },
        evidence=str(revision_dir),
    )
    section["cases"]["P3-06"] = {
        "title": "修订冲突拒绝",
        "status": "pass" if revision_ok else "fail",
        "error": None if revision_error is None else f"{type(revision_error).__name__}: {revision_error}",
        "strong_write_certified": False,
        "note": "拒绝不支持的条件写属于正确行为，不等于实现该操作（规程 §4）",
    }
    section["operations"].append(
        {
            "case": "P3-06",
            "operation_id": None,
            "commit_evidence": {
                "status": "rejected",
                "code": None if revision_error is None else getattr(revision_error, "code", None),
                "conditional_write": capability.conditional_write,
                "tree_unchanged": before_revision == _stamp(revision_dir),
            },
            "recovery_snapshot": None,
        }
    )

    # --- P3-07 重复身份（手工复制同 ID）：拒绝形成有效快照，不重复创建 ---------
    duplicate_dir = root / "duplicate-id"
    write_space(base_model, duplicate_dir, blobs)
    page_b_dir = duplicate_dir / _page_meta_dirs(duplicate_dir)[B_ID]["relative"]
    shutil.copytree(page_b_dir, duplicate_dir / "page-b-copy")
    duplicate = B.load_space(str(duplicate_dir), trusted_window=True)
    duplicate_codes = {item.code for item in duplicate.notices}
    strict_duplicate: Exception | None = None
    try:
        export_observed(duplicate_dir, duplicate_dir, "p3-duplicate")
    except Exception as exc:  # noqa: BLE001
        strict_duplicate = exc
    duplicate_ok = (
        duplicate.model is None
        and {"duplicate_page_id", "snapshot_refused"} <= duplicate_codes
        and strict_duplicate is not None
        and not (duplicate_dir / ".wiki" / "ledger.jsonl").exists()
    )
    audit.check(
        "P3-07",
        "手工复制同 ID：拒绝形成有效快照并列出重复位置，不按名字选赢家、不重复创建",
        duplicate_ok,
        {"model": None, "notices": ["duplicate_page_id", "snapshot_refused"], "snapshot": "refused"},
        {
            "model_present": duplicate.model is not None,
            "notices": sorted(duplicate_codes),
            "snapshot_error": None if strict_duplicate is None else f"{type(strict_duplicate).__name__}: {strict_duplicate}",
        },
        evidence=str(duplicate_dir),
    )
    section["cases"]["P3-07"] = {
        "title": "重复身份",
        "status": "pass" if duplicate_ok else "fail",
        "notices": sorted(duplicate_codes),
    }
    section["operations"].append(
        {
            "case": "P3-07",
            "operation_id": None,
            "commit_evidence": {
                "status": "rejected",
                "notices": sorted(duplicate_codes),
                "ledger_created": (duplicate_dir / ".wiki" / "ledger.jsonl").exists(),
            },
            "recovery_snapshot": None,
        }
    )

    # --- P3-08 不覆盖第三方现场内容：未登记用户文件 + 人工投影稿 ---------------
    thirdparty_dir = root / "third-party"
    write_space(base_model, thirdparty_dir, blobs)
    extra = thirdparty_dir / _page_meta_dirs(thirdparty_dir)[A_ID]["relative"] / "notes.txt"
    extra.write_bytes("用户自己的草稿\n".encode("utf-8"))
    rich_relative = _page_meta_dirs(thirdparty_dir)[C_ID]["relative"]
    projection = thirdparty_dir / rich_relative / layout.PLAIN_BODY_NAME
    manual_bytes = projection.read_bytes() + "\n人工补充的一行\n".encode("utf-8")
    projection.write_bytes(manual_bytes)
    B.save_space(base_model, str(thirdparty_dir), blobs=dict(blobs), prune=True)
    archive = thirdparty_dir / rich_relative / layout.MANUAL_ARCHIVE_NAME
    thirdparty_ok = (
        extra.is_file()
        and extra.read_bytes() == "用户自己的草稿\n".encode("utf-8")
        and archive.is_file()
        and archive.read_bytes() == manual_bytes
        and B.load_space(str(thirdparty_dir), trusted_window=True).usable
    )
    audit.check(
        "P3-08",
        "第三方现场内容：未登记用户文件不被删；Rich 页人工投影稿另存 index.manual.md，不被覆盖",
        thirdparty_ok,
        {"user_file": "kept", "manual_projection": "archived-not-overwritten", "usable": True},
        {
            "user_file_kept": extra.is_file() and extra.read_bytes() == "用户自己的草稿\n".encode("utf-8"),
            "manual_archive": archive.is_file(),
            "archive_matches_manual": archive.is_file() and archive.read_bytes() == manual_bytes,
            "usable": B.load_space(str(thirdparty_dir), trusted_window=True).usable,
        },
        evidence=str(thirdparty_dir),
    )
    section["cases"]["P3-08"] = {
        "title": "第三方现场内容保护",
        "status": "pass" if thirdparty_ok else "fail",
    }
    section["operations"].append(
        {
            "case": "P3-08",
            "operation_id": None,
            "commit_evidence": {
                "status": "committed",
                "user_file_kept": extra.is_file(),
                "manual_archive": archive.is_file(),
                "prune": True,
            },
            "recovery_snapshot": None,
        }
    )

    # --- 能力声明（如实登记：不支持强写，不取得认证） --------------------------
    section["capabilities"] = {
        "kind": capability.kind,
        "conditional_write": capability.conditional_write,
        "consistency": dict(capability.consistency),
        "atomic_commit_scope": capability.atomic_commit_scope,
        "operation_id_supported": False,
        "strong_write_certified": False,
    }
    return section


def _junction(link: Path, target: Path) -> bool:
    if os.name != "nt":
        return False
    completed = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    return completed.returncode == 0 and link.exists()


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------


def summarize(p1: dict[str, Any], p2: dict[str, Any], p3: dict[str, Any], audit: Audit) -> dict[str, Any]:
    return {
        "checks": len(audit.items),
        "pass": audit.count("pass"),
        "fail": audit.count("fail"),
        "skipped": audit.count("skipped"),
        "aux": audit.count("aux"),
        "not_covered": audit.count("not_covered"),
        "p1_stations": {name: value.get("status", "completed") for name, value in p1.get("stations", {}).items()},
        "p2_cases": {name: value.get("status") for name, value in p2.get("cases", {}).items()},
        "p3_cases": {name: value.get("status") for name, value in p3.get("cases", {}).items()},
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# P1.7 · P 轨验收报告（目录站 + SQLite 站）",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 运行目录：`{report['environment']['workdir']}`",
        f"- 结论：pass {summary['pass']} / fail {summary['fail']} / aux {summary.get('aux', 0)} / skipped {summary['skipped']} / not_covered {summary['not_covered']}",
        "",
        "## 判据 Space 构造核对（§1）",
        "",
        "| 项 | 期望 | 实测 |",
        "|---|---|---|",
    ]
    for key, pair in report["criteria_space"]["counts"].items():
        lines.append(f"| {key} | {pair[0]} | {pair[1]} |")
    lines += [
        "",
        f"- 待保留字面文本：`{report['criteria_space']['literal_text']}`（B 页 AST 逐字节保留）",
        f"- 旧名：`{report['criteria_space']['old_name']}` → `page:page_b`（目标与还原站均可解析）",
        f"- 两文件 SHA-256：`{report['criteria_space']['file_sha256']}`（F/G 同字节、不同 FileId）",
        "",
        "## 三维差异表样例（关键摘录）",
        "",
    ]
    for label, diff_sample in report.get("diff_samples", {}).items():
        if not isinstance(diff_sample, dict) or "dimensions" not in diff_sample:
            continue
        lines.append(f"### {label}")
        lines.append("")
        lines.append(f"- overall = `{diff_sample.get('overall')}`，equivalent = `{diff_sample.get('equivalent')}`")
        lines.append(f"- dimensions = `{json.dumps(diff_sample.get('dimensions'), ensure_ascii=False)}`")
        for field in ("structure_diff", "metadata_diff", "content_diff", "file_diff", "relation_diff", "expected_degradations", "unexpected_degradations"):
            entries = diff_sample.get(field) or []
            if not entries:
                continue
            kinds = sorted({str(item.get("kind") or item.get("code")) for item in entries})
            lines.append(f"- {field}: {len(entries)} 条（{', '.join(kinds)}）")
        lines.append("")
    lines += [
        "",
        "## P1 站（目录站 + SQLite 站）",
        "",
        "| 判据 | 结论 | 说明 |",
        "|---|---|---|",
    ]
    for item in report["checks"]:
        if item["id"].startswith("P1"):
            lines.append(f"| {item['id']} | {item['status']} | {item['title']} |")
    lines += [
        "",
        "## P2 反例",
        "",
        "| 判据 | 结论 | 说明 |",
        "|---|---|---|",
    ]
    for item in report["checks"]:
        if item["id"].startswith("P2"):
            lines.append(f"| {item['id']} | {item['status']} | {item['title']} |")
    lines += [
        "",
        "## P3 能力与故障",
        "",
        "| 判据 | 结论 | 说明 |",
        "|---|---|---|",
    ]
    for item in report["checks"]:
        if item["id"].startswith("P3"):
            lines.append(f"| {item['id']} | {item['status']} | {item['title']} |")
    lines += [
        "",
        "## 未覆盖 / 偏离",
        "",
    ]
    for item in report["deviations"]:
        lines.append(f"- {item}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P1.7 P 轨验收（目录站 + SQLite 站）")
    parser.add_argument(
        "--workdir",
        default=str(Path(os.environ.get("TEMP", ".")) / "p17-acceptance"),
        help="产物目录（默认 %%TEMP%%\\p17-acceptance）",
    )
    parser.add_argument("--no-clean", action="store_true", help="保留上次产物")
    parser.add_argument(
        "--out",
        default=str(REPO / "docs" / "acceptance-p-track.json"),
        help="报告 JSON 输出路径",
    )
    args = parser.parse_args(argv)

    work = Path(args.workdir)
    if work.exists() and not args.no_clean:
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    (work / "logs").mkdir(parents=True, exist_ok=True)

    audit = Audit()
    artifacts: dict[str, Any] = {}
    started = time.perf_counter()
    p1_section: dict[str, Any] = {}
    p2_section: dict[str, Any] = {}
    p3_section: dict[str, Any] = {}

    try:
        p1_section = run_p1(work, audit, artifacts)
        baseline_doc = None
        source_dir = work / "source" / "S"
        baseline_doc, _record, _result, _evidence = export_observed(source_dir, source_dir, "p2-baseline")
        blob_bytes = {F_ID: F_BYTES, G_ID: F_BYTES}
        p2_section = run_p2(work, audit, baseline_doc, blob_bytes)
        p3_section = run_p3(work, audit, blob_bytes)
    except BaseException as error:  # noqa: BLE001 - 顶层兜底：报告必须落盘
        audit.failed("RUN", "验收运行未完成", error)

    report = {
        "schema": "arca-wiki/acceptance-p-track/1",
        "batch": "P1.7",
        "track": "P",
        "station_scope": ["local-directory", "sqlite"],
        "generated_at": _utc_now(),
        "environment": {
            "workdir": str(work),
            "repo": str(REPO),
            "python": sys.version,
            "platform": sys.platform,
            "isolated_directory": True,
            "external_writers": "none (acceptance owns the whole tree)",
            "trusted_window_declared": True,
            "elapsed_s": None,
        },
        "criteria_space": {
            "space_id": SPACE_ID,
            "expected_facts": p1_section.get("criteria_facts", {}),
            "counts": p1_section.get("space_construction", {}).get("expected_vs_actual", {}),
            "construction_check": p1_section.get("space_construction", {}),
            "literal_text": LITERAL,
            "old_name": OLD_NAME,
            "file_sha256": F_SHA,
        },
        "p1": p1_section,
        "p2": p2_section,
        "p3": p3_section,
        "diff_samples": {
            "p1_source_target": p1_section.get("diff_samples", {}).get("source-target"),
            "p1_source_target_semantic": p1_section.get("diff_samples", {}).get("source-target-semantic"),
            "p1_target_restore": p1_section.get("diff_samples", {}).get("target-restore"),
            "p1_source_sqlite": p1_section.get("diff_samples", {}).get("source-sqlite"),
            "p1_sqlite_restore": p1_section.get("diff_samples", {}).get("sqlite-restore"),
            "p2": p2_section.get("diff_samples", {}),
        },
        "checks": audit.items,
        "summary": {},
        "deviations": [
            "SQLite 站已补（P1-09）：adapters/sqlite 最小读写 + 目录→SQLite→目录往返；P3 故障注入仍只跑目录站（SQLite 事务边界由 P1.9 单测覆盖）。",
            "SQLite 一致性诚实声明：单库事务 = 结构写原子（transaction-atomic）；读取等级 atomic 恒 False，observed 需调用方声明无外部写者（验收用 trusted_window=True），默认 mixed。",
            "SQLite 别名物理住址归一：页别名落 aliases 表，读回统一为 AliasRecord（语义合表相等；与目录站「.wiki/aliases.json vs page.json」的同款归一）。",
            "SQLite 不落派生索引（P14-14）；CAS/账本/pins 的库内实现在 store/sqlite_impl.py（adapters 与 store 互不 import；共享 DDL 在 arca_wiki/sqlite_schema.py）。",
            "SQLite BLOB 上限 100 MiB：超限输入拒绝（object_write_failed），不截断、不写半份；journal_mode=DELETE 保单文件可移植。",
            "MongoDB 站未覆盖：无声明支持的部署与预算，未排期。P1-10 是 MongoDB not_covered 编号；SQLite 子树快照为 pytest 验收级用例（tests/test_sqlite_subtree.py / test_sqlite_acceptance.py）。",
            "库未实现 import_snapshot（契约 Adapter §3）：导入用公开 API 组合（语义包 / 权威载荷包），验收侧组装包；两条路径分开登记，语义包路径含 plain→rich 预期升级。",
            "目录后端未实现 operation_id / 恢复日志（契约 Adapter §2）：P3 的「操作号/同号异请求/同号续作」判例无法执行，只能以面包屑 + 状态判定作为弱证据。",
            "CLI / actions 层无「声明独占读窗口」入口：aw snapshot create 在开放目录恒为 mixed，不能用于无损证明；本验收用 backend.load_space(trusted_window=True) 声明隔离读窗口。",
            "条件写（expected_revision）不支持：P3 只取得「拒绝判例通过」，不取得强写能力认证（规程 §4）。",
            "别名物理住址归一：导入包把 page.json 的 aliases 优先恢复到 page.json；语义包路径则落在 .wiki/aliases.json（语义层合表，diff 判等）。",
            "注入层级（透明性登记）：P3-01 中断与 P3-05 不可读为**进程内函数级注入**（替换 fsops.publish_staged / fsops.read_guarded），非 OS 级故障；P3-04 成环为 OS 级（mklink /J）。OS 级中断未覆盖；OS 级不可读已由初审 attrib +O 探针证明可行，登记为后续强化项。",
            "aw snapshot create 的帮助文案与 mixed 行为不一致：登记库侧 backlog（P1.8 前修），本批不改码。",
        ],
        "uncovered_p3_judgments": [
            "operation_id 同号同请求返回原回执 / 同号异请求拒绝 / 同号续作（后端无该接口）",
            "SQLite 站事务边界故障注入（P1.9 单测已覆盖回滚/条件写/外键；P 轨 P3 仍只覆盖目录站）",
            "并发外部写者在读窗口内改动 → mixed（本批目录隔离，未构造外部写者）",
            "OS 级中断注入（本批中断为进程内函数级注入；OS 级故障注入登记为后续强化项）",
        ],
    }
    report["environment"]["elapsed_s"] = round(time.perf_counter() - started, 3)
    report["summary"] = summarize(p1_section, p2_section, p3_section, audit)

    out_json = Path(args.out)
    write_json(out_json, report)
    write_json(work / "report.json", report)
    markdown = render_markdown(report)
    (work / "report.md").write_text(markdown, encoding="utf-8")
    out_md = out_json.with_suffix(".md")
    out_md.write_text(markdown, encoding="utf-8")

    print(markdown)
    print(f"报告：{out_json}")
    return 0 if audit.all_ok() else 1


if __name__ == "__main__":
    raise SystemExit(main())

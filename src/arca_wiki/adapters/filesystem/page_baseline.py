"""页面正文基线（1.0.1 维护批）：`.wiki/page-baseline.json` 的读取、比对、背书。

**它是什么**：每个 Page 一行 `{page_id, path, body_sha256, endorsed_at}`，`body_sha256`
是**逻辑正文**的摘要（plain 页 = 解码后的 `__index__.md` 文本；rich 页 = AST 的规范 JSON）。
它与 `.wiki/catalog.json` 的根本区别是**写的时机**：

- catalog 是**观测缓存**：任何读路径都会刷新它（「磁盘现在是什么」），因此读一次就能把
  篡改吸收成新事实——它证明不了「以前是什么」；
- 本基线是**期望声明**：只有 `save_space`（受管写）成功发布之后才写（「受管写背书过
  什么」）。读路径永远不刷新它，所以「手改 → 读一次 → 结论被同化」的自证漏洞不存在。

**检出语义（诚实口径，铁律 6）**：

- load 时把模型里每页的逻辑正文摘要与基线比对；不一致 → `page_body_drift`（Notice，
  不升级成 `Violation`）。**手改是产品允许的编辑方式**（plain 页的 `__index__.md` 就是正文
  权威），所以不能把「与上次背书不同」硬判成结构错误：本层只如实报告差异。
- 下一次受管写把当前磁盘内容（含手改）作为新基线写入，回执给 `drifted_before` 计数——
  「静默接受」由此变成「显式背书」。
- 基线缺失（1.0.1 之前的旧 Space / 首次启用）→ `absent`，不报 drift，提示跑一次受管写
  建立；基线损坏 / schema 不符 → `unusable`，同样不阻断读取，下一次受管写重建。
- 比较的是**逻辑正文**：CRLF 归一与 mtime 都不算篡改（与契约 §9「mtime 只用于缓存」
  同口径），rich 页的 Markdown 投影不进本摘要（投影漂移由 `projection_drift` 单独报告）。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ... import fsops
from ...core.content import ast as ast_mod
from . import layout as layout_mod
from .errors import Notice, notice

BASELINE_NAME = "page-baseline.json"
BASELINE_SCHEMA = "wiki-page-baseline/v1"
#: 基线文件的 Space 相对路径（逻辑 POSIX 形态）
BASELINE_REL = f".wiki/{BASELINE_NAME}"

STATUS_OK = "ok"
STATUS_ABSENT = "absent"
STATUS_UNUSABLE = "unusable"

_NOTE = (
    "页面正文基线（期望声明）：只由 save_space 在成功发布之后背书，读路径不刷新。"
    "与上次背书不同 = 手改或篡改（本层如实报告，不判死）；下一次受管写把当前态背书为新基线。"
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def body_digest(content: Any) -> str:
    """逻辑正文摘要（plain 页 = 文本；rich 页 = AST 规范 JSON）。

    与 `layout.decode_text` 的 CRLF 归一同口径：`PageRecord.content` 已经是解码后的
    逻辑文本，所以这里不再处理行尾；调用方传进来的若已是 AST（rich），走规范 JSON。
    """

    digest = hashlib.sha256()
    if isinstance(content, ast_mod.Document):
        digest.update(b"rich\0")
        digest.update(layout_mod.dump_json(ast_mod.document_to_dict(content)))
    else:
        digest.update(b"plain\0")
        digest.update(("" if content is None else str(content)).encode("utf-8"))
    return digest.hexdigest()


@dataclass(frozen=True)
class BaselineEntry:
    page_id: str
    path: str
    body_sha256: str
    endorsed_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_id": self.page_id,
            "path": self.path,
            "body_sha256": self.body_sha256,
            "endorsed_at": self.endorsed_at,
        }


@dataclass
class PageBaseline:
    """一份页面正文基线。`status` 如实描述来源：absent / ok / unusable。"""

    entries: dict[str, BaselineEntry] = field(default_factory=dict)
    status: str = STATUS_ABSENT
    reason: str = ""
    space_id: str = ""
    endorsed_at: str = ""


def load_baseline(root: str) -> PageBaseline:
    """读基线。**任何**异常都退化为「没有基线」，绝不阻断读取。"""

    try:
        raw = fsops.read_guarded(root, BASELINE_REL).data
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return PageBaseline(status=STATUS_ABSENT)
        return PageBaseline(status=STATUS_UNUSABLE, reason=exc.code)

    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, Mapping) or data.get("schema") != BASELINE_SCHEMA:
            raise ValueError("schema")
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise ValueError("entries")
        entries: dict[str, BaselineEntry] = {}
        for item in raw_entries:
            if not isinstance(item, Mapping):
                raise ValueError("entry")
            page_id = item.get("page_id")
            body_sha = item.get("body_sha256")
            if not isinstance(page_id, str) or not page_id:
                raise ValueError("page_id")
            if not isinstance(body_sha, str) or len(body_sha) != 64:
                raise ValueError("body_sha256")
            if page_id in entries:
                raise ValueError("duplicate_page_id")
            entries[page_id] = BaselineEntry(
                page_id=page_id,
                path=str(item.get("path") or ""),
                body_sha256=body_sha,
                endorsed_at=str(item.get("endorsed_at") or ""),
            )
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return PageBaseline(status=STATUS_UNUSABLE, reason="invalid_baseline")

    return PageBaseline(
        entries=entries,
        status=STATUS_OK,
        space_id=str(data.get("space_id") or ""),
        endorsed_at=str(data.get("endorsed_at") or ""),
    )


def compare(
    baseline: PageBaseline, model: Any, page_paths: Mapping[str, str] | None = None
) -> tuple[tuple[Notice, ...], dict[str, Any]]:
    """模型 ↔ 基线：返回 `(notices, summary)`。基线不可用时不出 notice。"""

    paths = dict(page_paths or {})
    summary: dict[str, Any] = {
        "status": baseline.status,
        "path": BASELINE_REL,
        "checked": 0,
        "drifted": 0,
        "unendorsed": 0,
        "stale": 0,
        "drifted_pages": [],
        "endorsed_at": baseline.endorsed_at or None,
        "note": _NOTE,
    }
    if baseline.status == STATUS_ABSENT:
        summary["note"] = (
            "页面正文基线未建立（上一次受管写未登记）：当前无法按基线检出正文漂移；"
            "跑一次受管写（如 sa project view）即建立"
        )
        return (), summary
    if baseline.status != STATUS_OK:
        summary["note"] = (
            f"页面正文基线不可读（{baseline.reason or 'unknown'}）：本次不比对；"
            "下一次受管写会重建"
        )
        summary["reason"] = baseline.reason
        return (), summary

    notices: list[Notice] = []
    seen: set[str] = set()
    for page_id in sorted(model.pages):
        record = model.pages[page_id]
        seen.add(page_id)
        summary["checked"] += 1
        entry = baseline.entries.get(page_id)
        digest = body_digest(record.content)
        path = paths.get(page_id, "")
        if entry is None:
            summary["unendorsed"] += 1
            notices.append(
                notice(
                    "page_body_unendorsed",
                    f"页面正文未在基线中登记（新增页或基线建立前创建）：{path or page_id}；"
                    "下一次受管写会背书",
                    page_id,
                )
            )
            continue
        if entry.body_sha256 != digest:
            summary["drifted"] += 1
            if len(summary["drifted_pages"]) < 5:
                summary["drifted_pages"].append(page_id)
            notices.append(
                notice(
                    "page_body_drift",
                    f"页面正文与上次受管写背书不一致：{path or page_id}"
                    f"（背书 {entry.body_sha256[:12]}… / 当前 {digest[:12]}…）；"
                    "手改则下一次受管写会按当前态重新背书",
                    page_id,
                )
            )

    for page_id in sorted(baseline.entries):
        if page_id in seen:
            continue
        summary["stale"] += 1
        entry = baseline.entries[page_id]
        notices.append(
            notice(
                "page_body_baseline_stale",
                f"基线保留了已不在树中的页面：{entry.path or page_id}；下一次受管写会清理",
                page_id,
            )
        )
    return tuple(notices), summary


def endorse(
    root: str,
    model: Any,
    page_paths: Mapping[str, str] | None = None,
    *,
    previous: PageBaseline | None = None,
) -> tuple[dict[str, Any], tuple[Notice, ...]]:
    """受管写成功后把当前模型态背书为新基线；返回 `(summary, notices)`。

    `previous` 用来（1）沿用未变条目的 `endorsed_at`（让 diff 只反映真实的正文变化），
    （2）给出 `drifted_before` / `unendorsed` / `stale`——这些就是「本次受管写吞下了
    哪些与上次背书不一致的正文」。写失败**不影响**写入结果（与 catalog 同口径）：
    返回 `status=failed`，下一次受管写会重试。
    """

    paths = dict(page_paths or {})
    previous = previous or load_baseline(root)
    now = _now()
    prior = previous.entries if previous.status == STATUS_OK else {}
    entries: list[BaselineEntry] = []
    drifted = 0
    unendorsed = 0
    for page_id in sorted(model.pages):
        record = model.pages[page_id]
        digest = body_digest(record.content)
        path = paths.get(page_id, "")
        old = prior.get(page_id)
        if old is None:
            unendorsed += 1
        elif old.body_sha256 != digest:
            drifted += 1
        stamp = old.endorsed_at if (old is not None and old.body_sha256 == digest) else now
        entries.append(
            BaselineEntry(
                page_id=page_id, path=path, body_sha256=digest, endorsed_at=stamp
            )
        )
    stale = sum(1 for page_id in prior if page_id not in model.pages)

    status = _write(root, str(getattr(model, "space_id", "")), entries, now)
    summary: dict[str, Any] = {
        "status": status,
        "path": BASELINE_REL,
        "endorsed": len(entries),
        "endorsed_at": now,
        "drifted_before": drifted,
        "unendorsed": unendorsed,
        "stale": stale,
        "previous": previous.status,
    }
    notices: list[Notice] = []
    if drifted or unendorsed:
        notices.append(
            notice(
                "page_body_reendorsed",
                f"本次受管写把 {drifted + unendorsed} 个页面正文背书为新基线"
                f"（与上次背书不一致 {drifted} 页、未登记 {unendorsed} 页；手改即在此被显式接受）",
                "",
            )
        )
    return summary, tuple(notices)


def write_entries(root: str, *, space_id: str, entries: Iterable[BaselineEntry]) -> str:
    """低层入口（`init_space` 用）：直接写一组条目。返回写入状态。"""

    now = _now()
    stamped = [
        entry if entry.endorsed_at else dataclasses.replace(entry, endorsed_at=now)
        for entry in entries
    ]
    return _write(root, space_id, stamped, now)


def _semantic_payload(raw: bytes) -> Any:
    """解析基线并剔除时间戳字段（`endorsed_at`）；不可解析返回哨兵。"""

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _UNPARSABLE
    if not isinstance(data, dict):
        return _UNPARSABLE
    data.pop("endorsed_at", None)
    entries = data.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict):
                entry.pop("endorsed_at", None)
    return data


_UNPARSABLE = object()


def _same_semantics(left: bytes, right: bytes) -> bool:
    left_value = _semantic_payload(left)
    if left_value is _UNPARSABLE:
        return left == right
    return left_value == _semantic_payload(right)


def _write(root: str, space_id: str, entries: list[BaselineEntry], endorsed_at: str) -> str:
    payload = _to_bytes(space_id, entries, endorsed_at)
    try:
        existing = fsops.read_guarded(root, BASELINE_REL).data
    except fsops.PathGuardError:
        existing = None
    if existing is not None and _same_semantics(existing, payload):
        return "unchanged"
    try:
        fsops.write_guarded(root, BASELINE_REL, payload)
    except (fsops.PathGuardError, OSError):
        return "failed"
    return "written"


def _to_bytes(space_id: str, entries: list[BaselineEntry], endorsed_at: str) -> bytes:
    payload = {
        "schema": BASELINE_SCHEMA,
        "note": _NOTE,
        "space_id": space_id,
        "endorsed_at": endorsed_at,
        "entries": [
            entry.to_dict() for entry in sorted(entries, key=lambda item: item.page_id)
        ],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


__all__ = [
    "BASELINE_NAME",
    "BASELINE_REL",
    "BASELINE_SCHEMA",
    "BaselineEntry",
    "PageBaseline",
    "body_digest",
    "compare",
    "endorse",
    "load_baseline",
    "write_entries",
]

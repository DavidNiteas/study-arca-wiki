"""Page 折叠锚点 `<page>/__files__/folds.json`（version-chain M1-D，进 git 文本域）。

一个 fold 记录一次「把若干对象从本 commit 的可用集合里折叠出去」的决定。它是
`history-only` 判定的**唯一凭证**：对象字节可能已被 GC 删除，但 fold 的 `drop`
（或 `keep`）仍证明它们属于历史，而不是损坏。

`objects_digest` 是该 fold 内容的自证摘要：
`sha256("\n".join(sorted(keep 键) + sorted(drop)))`（UTF-8 hex）。读侧复算；不符即把
该 fold 标为**不可信**（`trusted=False`），其 sha 不享受 `history-only` 降级——
宁可保守判 broken，也不让一次手改锚点把损坏洗成历史。

fail-closed：schema / 字段集 / 形态不对一律 `StructureError`（明确 detail_code），不静默。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ... import fsops
from . import layout
from .errors import StructureError

FOLDS_SCHEMA = "arca-wiki/folds/v1"
#: 单条 fold 的字段集（写入形态；`trusted` 是读侧派生，不落盘）
FOLD_KEYS: tuple[str, ...] = (
    "fold_id",
    "created_at",
    "reason",
    "keep",
    "drop",
    "objects_digest",
)
FOLD_REASONS = frozenset({"gc", "manual"})
#: `fold_<16 hex>`
FOLD_ID_RE = re.compile(r"^fold_[0-9a-f]{16}\Z")

E_INVALID_FOLDS = "invalid_folds_manifest"
E_FOLDS_UNSUPPORTED = "unsupported_schema"


@dataclass(frozen=True)
class Fold:
    """一条折叠锚点。`trusted` 由读侧按 `objects_digest` 复算得出，不序列化。"""

    fold_id: str
    created_at: str
    reason: str
    keep: Mapping[str, int] = field(default_factory=dict)
    drop: tuple[str, ...] = ()
    objects_digest: str = ""
    trusted: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold_id": self.fold_id,
            "created_at": self.created_at,
            "reason": self.reason,
            "keep": {key: int(self.keep[key]) for key in sorted(self.keep)},
            "drop": list(self.drop),
            "objects_digest": self.objects_digest,
        }

    def to_integrity_anchor(self) -> Any:
        """转成 `integrity.FoldAnchor`（避免 integrity 依赖 adapters）。"""

        from ...integrity import FoldAnchor

        return FoldAnchor(
            fold_id=self.fold_id,
            keep=dict(self.keep),
            drop=tuple(self.drop),
            trusted=self.trusted,
        )


@dataclass(frozen=True)
class Folds:
    """一页的全部折叠锚点（保持文件顺序）。"""

    entries: tuple[Fold, ...] = ()

    def all_keep(self) -> frozenset[str]:
        return frozenset(key for fold in self.entries for key in fold.keep)

    def trusted_drops(self) -> dict[str, str]:
        """`sha256 -> fold_id`，只收**可信** fold 的 `drop`（purge 的唯一授权来源）。"""

        mapping: dict[str, str] = {}
        for fold in self.entries:
            if not fold.trusted:
                continue
            for sha in fold.drop:
                mapping.setdefault(sha, fold.fold_id)
        return mapping

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": FOLDS_SCHEMA,
            "folds": [fold.to_dict() for fold in self.entries],
        }


def objects_digest(keep: Mapping[str, Any] | Iterable[str], drop: Iterable[str]) -> str:
    """折叠清单的自证摘要：`sorted(keep 键) + sorted(drop)` 以换行拼接后 sha256。"""

    keep_keys = sorted(str(key) for key in keep)
    drop_keys = sorted(str(item) for item in drop)
    payload = "\n".join(keep_keys + drop_keys).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _fold_fields(
    fold_id: Any,
    created_at: Any,
    reason: Any,
    keep: Any,
    drop: Any,
    *,
    subject: str,
    index: int,
) -> tuple[str, str, str, dict[str, int], tuple[str, ...]]:
    """写读**共用**的字段校验（形状不合一律 `invalid_folds_manifest`）。

    返回规范化后的 `(fold_id, created_at, reason, keep, drop)`；不校验摘要本身
    （读侧比对 declared，写侧重算，调用方不能伪造自证）。
    """

    def fail(message: str) -> StructureError:
        return StructureError(
            "invalid_tree", E_INVALID_FOLDS, f"folds[{index}] {message}", subject=subject
        )

    if not isinstance(fold_id, str) or not FOLD_ID_RE.match(fold_id):
        raise fail(f"fold_id 必须是 fold_<16 位小写 hex>：{fold_id!r}")
    if not isinstance(created_at, str) or not created_at:
        raise fail(f"created_at 必须是非空字符串：{created_at!r}")
    if reason not in FOLD_REASONS:
        raise fail(f"reason 必须是 {sorted(FOLD_REASONS)} 之一：{reason!r}")

    if not isinstance(keep, Mapping):
        raise fail(f"keep 必须是对象：{type(keep).__name__}")
    normalized_keep: dict[str, int] = {}
    for sha, size in keep.items():
        if not isinstance(sha, str) or not layout.is_valid_sha256(sha):
            raise fail(f"keep 的键必须是裸 64 位小写 hex：{sha!r}")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise fail(f"keep[{sha}] 的 size 必须是非负整数：{size!r}")
        normalized_keep[sha] = size

    if not isinstance(drop, (list, tuple)):
        raise fail(f"drop 必须是数组：{type(drop).__name__}")
    normalized_drop: list[str] = []
    for sha in drop:
        if not isinstance(sha, str) or not layout.is_valid_sha256(sha):
            raise fail(f"drop 项必须是裸 64 位小写 hex：{sha!r}")
        if sha in normalized_drop:
            raise fail(f"drop 有重复项：{sha}")
        normalized_drop.append(sha)
    return fold_id, created_at, reason, normalized_keep, tuple(normalized_drop)


def _parse_fold(raw: Any, subject: str, index: int) -> Fold:
    if not isinstance(raw, Mapping):
        raise StructureError(
            "invalid_tree",
            E_INVALID_FOLDS,
            f"folds[{index}] 必须是对象，实际 {type(raw).__name__}",
            subject=subject,
        )
    missing = [key for key in FOLD_KEYS if key not in raw]
    extra = sorted(set(raw) - set(FOLD_KEYS))
    if missing or extra:
        raise StructureError(
            "invalid_tree",
            E_INVALID_FOLDS,
            f"folds[{index}] 字段集不符（缺 {missing}，多 {extra}）：必须是 {list(FOLD_KEYS)}",
            subject=subject,
        )

    fold_id, created_at, reason, keep, drop = _fold_fields(
        raw["fold_id"],
        raw["created_at"],
        raw["reason"],
        raw["keep"],
        raw["drop"],
        subject=subject,
        index=index,
    )
    declared = raw["objects_digest"]
    if not isinstance(declared, str) or not layout.is_valid_sha256(declared):
        raise StructureError(
            "invalid_tree",
            E_INVALID_FOLDS,
            f"folds[{index}] objects_digest 必须是裸 64 位小写 hex：{declared!r}",
            subject=subject,
        )
    computed = objects_digest(keep, drop)
    return Fold(
        fold_id=fold_id,
        created_at=created_at,
        reason=reason,
        keep=keep,
        drop=drop,
        objects_digest=declared,
        trusted=(computed == declared),
    )


def _normalise_for_write(fold: Fold, subject: str, index: int) -> Fold:
    """写入口：与 `_parse_fold` **同一套**字段校验 + **重算** `objects_digest`。

    调用方传入的 `objects_digest` 不被信任（自证摘要不能由调用方伪造）；`trusted`
    由写入方置 True。任何不合规字段立即抛 `StructureError`，**不落盘**。
    """

    fold_id, created_at, reason, keep, drop = _fold_fields(
        fold.fold_id,
        fold.created_at,
        fold.reason,
        fold.keep,
        fold.drop,
        subject=subject,
        index=index,
    )
    declared = fold.objects_digest
    if declared and (not isinstance(declared, str) or not layout.is_valid_sha256(declared)):
        raise StructureError(
            "invalid_tree",
            E_INVALID_FOLDS,
            f"folds[{index}] objects_digest 必须是裸 64 位小写 hex：{declared!r}",
            subject=subject,
        )
    return Fold(
        fold_id=fold_id,
        created_at=created_at,
        reason=reason,
        keep=keep,
        drop=drop,
        objects_digest=objects_digest(keep, drop),
        trusted=True,
    )


def _normalise_table(entries: Iterable[Fold], subject: str) -> tuple[Fold, ...]:
    normalized: list[Fold] = []
    seen: set[str] = set()
    for index, fold in enumerate(entries):
        item = _normalise_for_write(fold, subject, index)
        if item.fold_id in seen:
            raise StructureError(
                "invalid_tree", E_INVALID_FOLDS, f"fold_id 重复：{item.fold_id}", subject=subject
            )
        seen.add(item.fold_id)
        normalized.append(item)
    return tuple(normalized)


def read_folds(root: str, page_rel: str) -> Folds:
    """读 `<page>/__files__/folds.json`；文件不存在 → 空。非法 shape 抛 `StructureError`。

    `objects_digest` 不符**不抛**：该 fold 标 `trusted=False`（判定侧保守处理）。
    """

    relative = layout.folds_rel(page_rel)
    try:
        data = fsops.read_guarded(root, relative).data
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return Folds()
        raise

    payload = layout.parse_json(data, subject=relative)
    if not isinstance(payload, Mapping):
        raise StructureError(
            "invalid_tree", E_INVALID_FOLDS, "folds.json 必须是对象", subject=relative
        )
    if payload.get("schema") != FOLDS_SCHEMA:
        raise StructureError(
            "invalid_tree",
            E_FOLDS_UNSUPPORTED,
            f"folds schema 必须是 {FOLDS_SCHEMA}，实际 {payload.get('schema')!r}",
            subject=relative,
        )
    raw_folds = payload.get("folds") or []
    if not isinstance(raw_folds, list):
        raise StructureError(
            "invalid_tree", E_INVALID_FOLDS, "folds 必须是数组", subject=relative
        )
    parsed = tuple(_parse_fold(item, relative, index) for index, item in enumerate(raw_folds))
    seen: set[str] = set()
    for fold in parsed:
        if fold.fold_id in seen:
            raise StructureError(
                "invalid_tree", E_INVALID_FOLDS, f"fold_id 重复：{fold.fold_id}", subject=relative
            )
        seen.add(fold.fold_id)
    return Folds(parsed)


def write_folds(root: str, page_rel: str, folds: "Folds | Iterable[Fold]") -> Folds:
    """整表写回 `folds.json`（受管写路径：同卷暂存 + 原子发布）。

    所有条目先过与读侧相同的一套校验并**重算** `objects_digest`；不合规立即抛错、
    一个字节都不写。返回规范化后的表（含重算摘要）。
    """

    relative = layout.folds_rel(page_rel)
    entries = folds.entries if isinstance(folds, Folds) else tuple(folds)
    normalized = Folds(_normalise_table(entries, relative))
    fsops.write_guarded(root, relative, layout.dump_json(normalized.to_dict()))
    return normalized


def append_fold(root: str, page_rel: str, fold: Fold) -> Folds:
    """在现有锚点后追加一条并写回；返回新表（写入口同样校验并重算摘要）。"""

    existing = read_folds(root, page_rel)
    return write_folds(root, page_rel, existing.entries + (fold,))

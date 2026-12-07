"""Page 自持对象 GC（version-chain M1-D / OP-5：**只交付库函数，不做 CLI**）。

范围与铁律：

- **只扫本 Page**（`<page>/__files__/objects/`）；零去重 ⇒ 无需跨页保护，不同 Page 的同
  sha 字节互不影响。
- 孤儿 = 对象区里**不被当前 manifest 引用**且**不在任何 fold 的 `keep`** 里的对象。
  已进入某个 fold `drop` 的对象仍会被 scan 列出（这样 `purge` 可以重算同一个 plan）；
  删除授权只看**可信 fold** 的 `drop`。
- 两阶段，顺序不可反：
  1. :func:`apply`：校验 `plan_hash` → 写一条 fold（sha 进 `drop`）→ 返回
     `pending_purge=True`，**不删字节**。调用方须先把 `folds.json` 提交（git commit），
     再调 :func:`purge`。
  2. :func:`purge`：重算 plan 并校验 `plan_hash` 未过期 → 复核 plan 的每个 sha 都在
     某条**可信** fold 的 `drop` 里 → 才删对象字节；未登记即拒绝 `E_FOLD_UNRECORDED`。
- 库无法判断 git 状态：`fold_committed` 恒为 `None`（由调用方负责），这是**调用方契约**。
- 不做 trash；fold 的 `drop` 记录就是唯一凭证。
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from . import folds as folds_mod
from . import layout, objects as objects_mod

#: plan_hash 与当前状态不符（fold 后有人又改了对象/清单）
E_PLAN_MISMATCH = "E_PLAN_MISMATCH"
#: purge 时发现 plan 里的 sha 没有出现在任何可信 fold 的 drop 里
E_FOLD_UNRECORDED = "E_FOLD_UNRECORDED"
#: apply 的 reason 非法（只接受 folds.FOLD_REASONS）
E_INVALID_REASON = "E_INVALID_REASON"


class PageGcError(Exception):
    """Page GC 的拒绝（`code` 是机器可判的短名）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Orphan:
    sha256: str
    size: int

    def to_dict(self) -> dict[str, Any]:
        return {"sha256": self.sha256, "size": self.size}


@dataclass(frozen=True)
class GcPlan:
    page_rel: str
    orphans: tuple[Orphan, ...]
    referenced: tuple[str, ...] = ()
    keep: tuple[str, ...] = ()
    plan_hash: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page_rel,
            "plan_hash": self.plan_hash,
            "orphans": [item.to_dict() for item in self.orphans],
            "referenced": list(self.referenced),
            "keep": list(self.keep),
        }


@dataclass(frozen=True)
class ApplyResult:
    fold_id: str
    plan_hash: str
    drop: tuple[str, ...]
    pending_purge: bool = True
    #: 库无法判断 git 状态；由调用方在 folds.json 提交后自行记录
    fold_committed: None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold_id": self.fold_id,
            "plan_hash": self.plan_hash,
            "drop": list(self.drop),
            "pending_purge": self.pending_purge,
            "fold_committed": self.fold_committed,
        }


@dataclass(frozen=True)
class PurgeResult:
    plan_hash: str
    removed: tuple[str, ...]
    absent: tuple[str, ...]
    fold_ids: tuple[str, ...] = ()
    fold_committed: None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_hash": self.plan_hash,
            "removed": list(self.removed),
            "absent": list(self.absent),
            "fold_ids": list(self.fold_ids),
            "fold_committed": self.fold_committed,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def plan_hash_for(sha256s: Iterable[str]) -> str:
    """孤儿 sha 排序后换行拼接再 sha256（与 :func:`scan` 同口径）。"""

    return hashlib.sha256("\n".join(sorted(str(item) for item in sha256s)).encode("ascii")).hexdigest()


def scan(root: str, page_rel: str) -> GcPlan:
    """枚举本 Page 的孤儿对象 + `plan_hash`（只读，不写盘）。

    `referenced` 取**所有** manifest 条目的 sha（含 `storage=text` 与 `ref` 条目），
    是保守口径：只要清单声明过就不算孤儿（P3-5）。`keep` 来自各 fold 的 `keep`。
    """

    entries, _ = layout.read_manifest(root, page_rel)
    referenced = frozenset(entry.sha256 for entry in entries)
    keep = folds_mod.read_folds(root, page_rel).all_keep()
    inventory = objects_mod.inventory(root, page_rel)
    orphans = tuple(
        sorted(
            (
                Orphan(sha256=item.sha256, size=item.size)
                for item in inventory
                if item.sha256 not in referenced and item.sha256 not in keep
            ),
            key=lambda item: item.sha256,
        )
    )
    return GcPlan(
        page_rel=page_rel,
        orphans=orphans,
        referenced=tuple(sorted(referenced)),
        keep=tuple(sorted(keep)),
        plan_hash=plan_hash_for(item.sha256 for item in orphans),
    )


def apply(
    root: str,
    page_rel: str,
    plan_hash: str,
    *,
    reason: str = "gc",
    created_at: str | None = None,
) -> ApplyResult:
    """第一阶段：校验 plan_hash → 写 fold（`drop` = 孤儿）→ **不删字节**。

        **调用方契约**：本函数返回后，调用方必须先提交 `folds.json`（git commit），
        再调用 :func:`purge`。库无法判断 git 状态，故 `fold_committed` 恒为 `None`。

        幂等语义（P3-4）：`scan` 不排除已在 fold `drop` 里的对象，因此对同一状态重复
        `apply` 会再写一条冗余 fold——可接受（purge 仍只删一次）；未额外去重。
    """

    if reason not in folds_mod.FOLD_REASONS:
        raise PageGcError(
            E_INVALID_REASON,
            f"reason 必须是 {sorted(folds_mod.FOLD_REASONS)} 之一：{reason!r}",
        )
    plan = scan(root, page_rel)
    if plan.plan_hash != plan_hash:
        raise PageGcError(
            E_PLAN_MISMATCH,
            f"plan_hash 与当前对象/清单状态不符（期望 {plan_hash[:12]}…，实际 {plan.plan_hash[:12]}…）；"
            "重新 scan 后再决定",
        )
    drop = tuple(item.sha256 for item in plan.orphans)
    fold = folds_mod.Fold(
        fold_id=f"fold_{secrets.token_hex(8)}",
        created_at=created_at or _utc_now(),
        reason=reason,
        # GC 不保留任何对象：keep 留空。该字段供手工/未来场景登记「折叠时仍在位、
        # 应继续保留」的对象（scan 据此把它们排除出孤儿；缺失时不得降级 history-only）。
        keep={},
        drop=drop,
        objects_digest=folds_mod.objects_digest({}, drop),
    )
    folds_mod.append_fold(root, page_rel, fold)
    return ApplyResult(fold_id=fold.fold_id, plan_hash=plan.plan_hash, drop=drop)


def purge(root: str, page_rel: str, plan_hash: str) -> PurgeResult:
    """第二阶段：plan 的每个 sha 都在可信 fold 的 `drop` 里才删对象字节。

        `folds.json` 是否已提交 git 由调用方保证；本函数不检查、也不返回 git 状态
        （`fold_committed=None`）。未登记就 purge → `E_FOLD_UNRECORDED`（一个字节都不删）。
    """

    plan = scan(root, page_rel)
    if plan.plan_hash != plan_hash:
        raise PageGcError(
            E_PLAN_MISMATCH,
            f"plan_hash 与当前状态不符（期望 {plan_hash[:12]}…，实际 {plan.plan_hash[:12]}…）",
        )
    authorized = folds_mod.read_folds(root, page_rel).trusted_drops()
    unrecorded = [item.sha256 for item in plan.orphans if item.sha256 not in authorized]
    if unrecorded:
        raise PageGcError(
            E_FOLD_UNRECORDED,
            f"{len(unrecorded)} 个对象没有登记在任何可信 fold 的 drop 里（拒绝删除）：{unrecorded[:3]}",
        )
    removed: list[str] = []
    absent: list[str] = []
    for item in plan.orphans:
        if objects_mod.remove(root, page_rel, item.sha256):
            removed.append(item.sha256)
        else:  # pragma: no cover - scan 刚看到它，通常不会消失
            absent.append(item.sha256)
    fold_ids = tuple(sorted({authorized[item.sha256] for item in plan.orphans}))
    return PurgeResult(
        plan_hash=plan.plan_hash,
        removed=tuple(removed),
        absent=tuple(absent),
        fold_ids=fold_ids,
    )


__all__ = [
    "ApplyResult",
    "E_FOLD_UNRECORDED",
    "E_INVALID_REASON",
    "E_PLAN_MISMATCH",
    "GcPlan",
    "Orphan",
    "PageGcError",
    "PurgeResult",
    "apply",
    "plan_hash_for",
    "purge",
    "scan",
]

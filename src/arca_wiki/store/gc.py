"""GC（显式三段式：scan → apply --plan-hash → purge）—— 只对对象域。

01 §2.4 的 GC 红线：**被活跃引用 / pin 引用的对象不可回收**。为了不靠错觉守这条线，
四类根在 `gc_roots()` 里**显式枚举**（函数上方有「改动须同步 01 §2.4 与测试」的告示），
代码里没有任何隐式根、没有「顺手多保护一点」的兜底——多保护的代价是对象池泄漏，
少保护的代价是证据不可追溯，两者都必须由显式清单 + 测试钉死。

四类根（统一口径，`GC_ROOT_KINDS` 的次序即 01 §2.4 的次序）：

| # | 常量 | 内容 |
|---|---|---|
| ① | `ledger_active` | 活跃账本引用：head 与全部 walk 可达（= 活跃链）快照的 recovery_payload 对象 |
| ② | `pin_snapshot` | 被 pin 的快照的 recovery_payload 对象 |
| ③ | `pin_object` | 被 pin 的直接对象 |
| ④ | `compress_terminal` | 压缩终态：**所有** compress 记录的 `folded_into` 快照的 recovery_payload 对象（含已被后续压缩折叠掉的老终态——它是区间等价性的审计锚点） |

apply 的防误删机制：`scan()` 产出的计划带哈希；`apply(plan_hash)` 会**重新扫一遍**，
哈希不符即拒绝（`PlanStale`）——「看旧报告删新状态」在结构上不可能发生。

trash：apply 只把对象移进 `.wiki/trash/<date>/`（同卷 `os.replace`），**不物理删除**；
30 天保留期由调用方管理，`purge(date)` 才是物理删除。store 没有定时器——
**显式版本法：永不自动跑任何一段**。
"""

from __future__ import annotations

import abc
import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from .cas import CasInventory, CasStore
from .ledger import ChainView, Ledger, chain_view
from .pins import TARGET_OBJECT, TARGET_SNAPSHOT, PinStore, Pins

GC_PLAN_SCHEMA = "wiki-gc-plan/v1"

#: 四类根（01 §2.4 统一口径；次序即文档次序）
ROOT_LEDGER_ACTIVE = "ledger_active"
ROOT_PIN_SNAPSHOT = "pin_snapshot"
ROOT_PIN_OBJECT = "pin_object"
ROOT_COMPRESS_TERMINAL = "compress_terminal"
GC_ROOT_KINDS: tuple[str, ...] = (
    ROOT_LEDGER_ACTIVE,
    ROOT_PIN_SNAPSHOT,
    ROOT_PIN_OBJECT,
    ROOT_COMPRESS_TERMINAL,
)

#: 孤儿判定理由
ORPHAN_UNREFERENCED = "unreferenced"
ORPHAN_FOLDED = "folded_range"

#: trash 保留期（供调用方决定何时 `purge`；store 自己不数天数）
TRASH_RETENTION_DAYS = 30

E_PLAN_STALE = "gc_plan_stale"
E_PLAN_PROBLEMS = "gc_plan_problems"
E_APPLY_INCOMPLETE = "gc_apply_incomplete"
E_TRASH_INVALID = "gc_trash_invalid"


class GcError(Exception):
    """GC 层错误基类。"""

    code = "gc_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.message = message
        super().__init__(f"{self.code}: {message}")


class PlanStale(GcError):
    """计划哈希与当前状态不符（状态在 scan 之后变了）。"""

    code = E_PLAN_STALE

    def __init__(self, expected: str, current: str) -> None:
        self.expected = expected
        self.current = current
        super().__init__(
            f"计划哈希不符（期望 {expected[:12]}…，当前 {current[:12]}…）：请重新 scan",
            code=E_PLAN_STALE,
        )


class PlanProblems(GcError):
    """计划里带诊断（账本坏行/缺失对象/pin 指向不存在…）→ 默认拒绝回收。

    D-2 裁定：GC 是删字节的动作，**任何诊断在场时默认停手**；要越过必须
    `apply(..., allow_problems=True)` 显式承担风险（plan-hash 已绑定 problems，
    所以「什么问题、什么时候的」是可复现的）。
    """

    code = E_PLAN_PROBLEMS

    def __init__(self, problems: tuple[str, ...]) -> None:
        self.problems = problems
        preview = "；".join(problems[:5])
        super().__init__(
            f"计划含 {len(problems)} 条诊断，默认拒绝回收（先修/确认，或显式 allow_problems=True）：{preview}",
            code=E_PLAN_PROBLEMS,
        )


class GcApplyIncomplete(GcError):
    """apply 中途失败：已移动的对象都在 trash 里（不丢），其余仍在池中。"""

    code = E_APPLY_INCOMPLETE

    def __init__(self, moved: tuple["Orphan", ...], failed: "Orphan", cause: BaseException) -> None:
        self.moved = moved
        self.failed = failed
        self.cause = cause
        super().__init__(
            f"移动到 trash 时失败于 {failed.digest[:12]}…（已移动 {len(moved)} 个）：{cause}",
            code=E_APPLY_INCOMPLETE,
        )


class TrashInvalid(GcError, ValueError):
    """trash 日期/条目形态非法。"""

    code = E_TRASH_INVALID


# ---------------------------------------------------------------------------
# 根的显式枚举
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RootClaim:
    """一条保护声明：某个摘要被哪一类根、经哪条引用保护。"""

    digest: str
    kind: str
    ref: str

    def to_dict(self) -> dict[str, str]:
        return {"digest": self.digest, "kind": self.kind, "ref": self.ref}


@dataclass(frozen=True)
class RootSet:
    """四类根的并集 + 枚举过程中的问题（pin 指向不存在的快照等）。"""

    claims: tuple[RootClaim, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def digests(self) -> frozenset[str]:
        return frozenset(claim.digest for claim in self.claims)

    def by_kind(self, kind: str) -> frozenset[str]:
        return frozenset(claim.digest for claim in self.claims if claim.kind == kind)

    def kinds_of(self, digest: str) -> tuple[str, ...]:
        seen: list[str] = []
        for claim in self.claims:
            if claim.digest == digest and claim.kind not in seen:
                seen.append(claim.kind)
        return tuple(seen)

    def counts(self) -> dict[str, int]:
        return {kind: len(self.by_kind(kind)) for kind in GC_ROOT_KINDS}


def gc_roots(view: ChainView, pins: Pins) -> RootSet:
    """显式枚举四类 GC 根（01 §2.4 唯一口径）。

    **改动此函数必须同步更新 `_dev/ark-refoundation/01-目标与设计.md` §2.4 与
    `tests/test_gc.py` 的根枚举对照表（每类根一条独立保护用例）。**
    禁止在此函数之外添加任何隐式根（例如「顺手保护最近 3 个快照」「保护 trash 里的」）。
    """

    claims: list[RootClaim] = []
    problems: list[str] = []

    # ① 活跃账本引用（head + walk 可达 = 活跃链）。
    #    注意：`view.active` 已经把 compress 解释进去了——被折叠的区间**不在**活跃链上，
    #    因此区间专属对象会转成孤儿候选（01 §2.4「压缩 = 合并」，这是设计意图）。
    for snap_id in view.active:
        record = view.snapshots[snap_id]
        for digest in sorted(record.recovery_payload.digests()):
            claims.append(RootClaim(digest, ROOT_LEDGER_ACTIVE, snap_id))

    # ② pin 的快照（含已被折叠的快照——pin 是显式保护，不看活跃性）。
    for entry in pins.of_kind(TARGET_SNAPSHOT):
        record = view.snapshots.get(entry.target.id)
        if record is None:
            problems.append(f"pin_snapshot_missing:{entry.target.id}")
            continue
        for digest in sorted(record.recovery_payload.digests()):
            claims.append(RootClaim(digest, ROOT_PIN_SNAPSHOT, entry.target.id))

    # ③ pin 的直接对象。
    for entry in pins.of_kind(TARGET_OBJECT):
        claims.append(RootClaim(entry.target.id, ROOT_PIN_OBJECT, entry.target.id))

    # ④ 压缩终态（所有 compress 记录的 folded_into，含被后续压缩折叠的老终态）。
    for record in view.compress_terminals():
        for digest in sorted(record.recovery_payload.digests()):
            claims.append(RootClaim(digest, ROOT_COMPRESS_TERMINAL, record.snap_id))

    return RootSet(claims=tuple(claims), problems=tuple(sorted(problems)))


# ---------------------------------------------------------------------------
# 计划（报告哈希 = canonical(plan)）
# ---------------------------------------------------------------------------


def _canonical_check(value: Any, path: str) -> None:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        raise GcError(f"计划里不允许浮点（{path}）：跨语言规范化会漂移", code="gc_plan_invalid")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise GcError(f"计划里的键必须是字符串（{path}）", code="gc_plan_invalid")
            _canonical_check(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _canonical_check(item, f"{path}[{index}]")
        return
    raise GcError(f"计划里有不可规范化类型 {type(value).__name__}（{path}）", code="gc_plan_invalid")


def canonical_json(value: Any) -> str:
    """最小规范化 JSON（键排序 + 紧凑分隔 + UTF-8 字符不转义 + 禁浮点）。

        与 的 rfc8785（JCS）对「字符串/整数/布尔/null/数组/对象」输出一致；
        计划里刻意不出现浮点（`_canonical_check` 硬拒），因此两套规范化的哈希相同—— 落地后可直接换用它而不破已发出的 plan-hash。
        
    """

    _canonical_check(value, "$")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


@dataclass(frozen=True)
class Orphan:
    """一个孤儿对象：可以回收，但必须先过 apply 的哈希绑定。"""

    digest: str
    size: int
    last_referenced_seq: int | None = None
    reason: str = ORPHAN_UNREFERENCED

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.digest,
            "size": self.size,
            "last_referenced_seq": self.last_referenced_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class GcPlan:
    """一次 scan 的完整结果（canonical 形式即报告正文）。"""

    schema: str = GC_PLAN_SCHEMA
    ledger_records: int = 0
    ledger_head_seq: int | None = None
    chain_head: str | None = None
    object_count: int = 0
    total_bytes: int = 0
    protected_count: int = 0
    roots_by_kind: Mapping[str, int] = field(default_factory=dict)
    orphans: tuple[Orphan, ...] = ()
    residue: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def reclaimable_bytes(self) -> int:
        return sum(orphan.size for orphan in self.orphans)

    def canonical(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "ledger": {"records": self.ledger_records, "head_seq": self.ledger_head_seq},
            "chain_head": self.chain_head,
            "objects": {"count": self.object_count, "bytes": self.total_bytes},
            "protected": {"count": self.protected_count, "by_kind": dict(self.roots_by_kind)},
            "orphans": [orphan.to_dict() for orphan in self.orphans],
            "residue": list(self.residue),
            # 「被引用但池子里没有」= 证据链断口（GC 不修、不删，只报）
            "missing": list(self.missing),
            "problems": list(self.problems),
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.canonical()
        payload["plan_hash"] = self.hash
        payload["reclaimable_bytes"] = self.reclaimable_bytes
        return payload

    @property
    def hash(self) -> str:
        return hashlib.sha256(canonical_json(self.canonical()).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class GcApplyResult:
    """apply 的结果（已移动清单；trash 位置是 `<date>/<sha256>`）。"""

    plan_hash: str
    moved: tuple[Orphan, ...] = ()

    @property
    def bytes_freed(self) -> int:
        return sum(orphan.size for orphan in self.moved)

    @property
    def digests(self) -> tuple[str, ...]:
        return tuple(orphan.digest for orphan in self.moved)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_hash": self.plan_hash,
            "moved": [orphan.to_dict() for orphan in self.moved],
            "bytes_freed": self.bytes_freed,
        }


# ---------------------------------------------------------------------------
# trash 接口
# ---------------------------------------------------------------------------


class GcTrash(abc.ABC):
    """trash 汇（FS = `.wiki/trash/<date>/<sha256>`；测试可用内存实现）。"""

    @abc.abstractmethod
    def sink(self, orphan: Orphan) -> str:
        """把一个孤儿对象移进 trash；返回 trash 条目 id（`<date>/<digest>`）。"""

    @abc.abstractmethod
    def entries(self, day: str | None = None) -> tuple[str, ...]:
        """某天（或全部）trash 条目。"""

    @abc.abstractmethod
    def dates(self) -> tuple[str, ...]:
        """trash 里出现过的日期（升序）。"""

    @abc.abstractmethod
    def purge(self, day: str | None = None) -> tuple[str, ...]:
        """物理删除某天（或全部）trash；返回被删除的条目 id。"""


def expired_dates(dates: Iterable[str], *, today: str | None = None, retention_days: int = TRASH_RETENTION_DAYS) -> tuple[str, ...]:
    """保留期之外、可由调用方 `purge` 的日期（store 不自动调用）。

    `today` 默认取 **UTC 今天**；日期口径与 trash 目录名一致（`YYYY-MM-DD`，同为 UTC）。
    """

    current = date.fromisoformat(today) if today else datetime.now(timezone.utc).date()
    cutoff = current - timedelta(days=retention_days)
    expired: list[str] = []
    for day in dates:
        try:
            parsed = date.fromisoformat(day)
        except ValueError:
            continue
        if parsed < cutoff:
            expired.append(day)
    return tuple(sorted(expired))


# ---------------------------------------------------------------------------
# 扫描器
# ---------------------------------------------------------------------------


def build_plan(cas: CasStore, ledger: Ledger, pins: PinStore) -> GcPlan:
    """纯函数式扫描（三件套 → 计划）。`GcScanner.scan()` 就是调它。"""

    read = ledger.read()
    view = chain_view(read)
    table = pins.load()
    roots = gc_roots(view, table)
    inventory: CasInventory = cas.inventory()
    references = view.references()

    orphans: list[Orphan] = []
    for digest, size in sorted(inventory.objects.items()):
        if digest in roots.digests:
            continue
        seqs = references.get(digest, ())
        reason = ORPHAN_UNREFERENCED
        if seqs:
            # 有引用却仍是孤儿 ⇒ 引用方全部不在活跃链上（被压缩折叠）。
            reason = ORPHAN_FOLDED
        orphans.append(
            Orphan(
                digest=digest,
                size=size,
                last_referenced_seq=seqs[-1] if seqs else None,
                reason=reason,
            )
        )

    problems = list(roots.problems) + [
        f"ledger:{issue.code}@{issue.line_number}" for issue in view.issues
    ]
    missing = tuple(sorted(roots.digests - set(inventory.objects)))
    problems.extend(f"missing_object:{digest}" for digest in missing)
    head = view.head
    return GcPlan(
        ledger_records=len(read.records),
        ledger_head_seq=read.head_seq,
        chain_head=head.snap_id if head else None,
        object_count=len(inventory.objects),
        total_bytes=inventory.total_bytes,
        protected_count=len(roots.digests),
        roots_by_kind=roots.counts(),
        orphans=tuple(orphans),
        residue=tuple(sorted(inventory.residue)),
        missing=missing,
        problems=tuple(problems),
    )


class GcScanner:
    """scan/apply/purge 三段式的执行体（无自动触发，全部显式调用）。"""

    def __init__(self, *, cas: CasStore, ledger: Ledger, pins: PinStore, trash: GcTrash) -> None:
        self.cas = cas
        self.ledger = ledger
        self.pins = pins
        self.trash = trash

    def scan(self) -> GcPlan:
        return build_plan(self.cas, self.ledger, self.pins)

    def apply(self, plan_hash: str, *, allow_problems: bool = False) -> GcApplyResult:
        """按计划哈希回收孤儿（进 trash）。

        两道闸（次序固定）：

        1. **哈希绑定**：重新扫一遍，哈希不符即 `PlanStale`——「看旧报告删新状态」不可能发生；
        2. **诊断停手**（D-2）：计划里 `problems` 非空 → `PlanProblems`，默认一个对象都不动。
           要越过必须 `allow_problems=True`（显式承担风险；problems 已绑定进 plan-hash）。
        """

        current = self.scan()
        if current.hash != plan_hash:
            raise PlanStale(expected=plan_hash, current=current.hash)
        if current.problems and not allow_problems:
            raise PlanProblems(current.problems)
        moved: list[Orphan] = []
        for orphan in current.orphans:
            try:
                self.trash.sink(orphan)
            except BaseException as exc:  # 含 KeyboardInterrupt：如实报告已移动部分
                raise GcApplyIncomplete(tuple(moved), orphan, exc) from exc
            moved.append(orphan)
        return GcApplyResult(plan_hash=plan_hash, moved=tuple(moved))

    def purge(self, day: str | None = None) -> tuple[str, ...]:
        """物理删除 trash（显式动作；保留期由调用方判断，见 `expired_dates`）。"""

        return self.trash.purge(day)


__all__ = [
    "E_APPLY_INCOMPLETE",
    "E_PLAN_PROBLEMS",
    "E_PLAN_STALE",
    "E_TRASH_INVALID",
    "GC_PLAN_SCHEMA",
    "GC_ROOT_KINDS",
    "ORPHAN_FOLDED",
    "ORPHAN_UNREFERENCED",
    "ROOT_COMPRESS_TERMINAL",
    "ROOT_LEDGER_ACTIVE",
    "ROOT_PIN_OBJECT",
    "ROOT_PIN_SNAPSHOT",
    "TRASH_RETENTION_DAYS",
    "GcApplyIncomplete",
    "GcApplyResult",
    "GcError",
    "GcPlan",
    "GcScanner",
    "GcTrash",
    "Orphan",
    "PlanProblems",
    "PlanStale",
    "RootClaim",
    "RootSet",
    "TrashInvalid",
    "build_plan",
    "canonical_json",
    "expired_dates",
    "gc_roots",
]

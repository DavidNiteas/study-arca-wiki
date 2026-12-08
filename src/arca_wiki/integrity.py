"""Page 完整性判定（version-chain 01 §2.8）：`complete / history-only / not_fetched / broken`。

把「Page manifest 声明的每个文件现在还能不能用」从 backend 的扫描细节里抽成一份
**纯判定**：输入是 manifest 条目序列 + 一个「字节探针」回调，输出逐条状态与整页汇总。

分层：本模块只依赖标准库与条目对象的字段（`file_id / path / sha256 / storage / ref`），
**不 import adapters 实现细节**。真正的物理探测（Page 自持对象区 / 物化视图 / catalog）
由 backend 提供门面，以 `probe(entry) -> ProbeOutcome` 的形式注入——这样判定逻辑可以脱机
单测，backend 也无需把布局知识泄漏到这里。

语义（§2.8 / §3）：

- `storage=objects`：权威字节在 `<page>/__files__/objects/ab/cd/<sha256>`；
- `storage=text`：权威字节是物化视图 `<page>/__files__/<path>`；
- `ref != None`：fork 得来的上游引用（数据不属于本 Page）→ `reference-only`，
  **不计入 broken**；
- `folds`：`<page>/__files__/folds.json` 的折叠锚点。条目字节**不在位**且 sha256 命中
  可信锚点的 **`drop`** → `history-only`（附 `fold_id`）；`keep` 表示折叠时仍保留、
  应仍在位，缺失即丢失（不降级）；不可信锚点不降级。
- `not_fetched`：字节落点是**未拉取的 LFS 指针文本**（blob-transport B1）——本地不可用，
  但可经 `git lfs pull` 恢复，**不是损坏**；页面聚合排在 `history-only` 之后、`broken` 之前。
  若同一 sha 命中可信折叠锚点 `drop`，仍按 `history-only` 处理（折叠语义优先）。

**深校验（是否重算 sha）由注入的探针决定**：本模块只消费 `ProbeOutcome.matches`，
不自己做 I/O。backend 的探针复用 `load_space` 的逐文件校验（stat 目录未命中即重算 sha；
`load_space(deep=True)` 强制全量重哈希），因此「默认按内容判定」由 backend 保证。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence

#: 整页汇总状态
COMPLETE = "complete"
HISTORY_ONLY = "history-only"
NOT_FETCHED = "not_fetched"
BROKEN = "broken"

#: 单条文件状态
STATE_OK = "ok"
STATE_REFERENCE_ONLY = "reference-only"
STATE_HISTORY_ONLY = "history-only"
STATE_NOT_FETCHED = "not_fetched"
STATE_BROKEN = "broken"
STATE_MISSING = "missing"

#: 页面判为 broken 的单条状态（字节不可用/对不上）
_INCOMPLETE_STATES = frozenset({STATE_BROKEN, STATE_MISSING})

#: 单条状态到整页状态的映射（用于 `counts` 的稳定键序）
_STATE_ORDER = (
    STATE_OK,
    STATE_REFERENCE_ONLY,
    STATE_HISTORY_ONLY,
    STATE_NOT_FETCHED,
    STATE_BROKEN,
    STATE_MISSING,
)


@dataclass(frozen=True)
class ProbeOutcome:
    """「一条 manifest 条目的权威字节现在怎样」的观测（由 backend 的探针返回）。

    - `present`：权威字节在位（对象区或 text 物化视图）；
    - `matches`：在位且字节 sha256 与 manifest 声明一致；
    - `reason`：机器可判的短名（`""` / `missing` / `sha_mismatch` / `not_fetched` /
      `bytes_unavailable` / `legacy_blob_location`…），会原样进逐条报告；
      `not_fetched` 表示落点是未拉取的 LFS 指针（`present=False`，不是损坏）；
    - `size`：实际字节大小（在位时）。
    """

    present: bool
    matches: bool
    reason: str = ""
    size: int = 0


#: 字节探针：输入一条 manifest 条目，返回该条目的字节观测。backend 负责绑定 Page/路径。
ByteProbe = Callable[[Any], ProbeOutcome | None]


@dataclass(frozen=True)
class EntryIntegrity:
    """一条 manifest 条目的完整性结论。"""

    file_id: str
    path: str
    sha256: str
    storage: str
    state: str
    reason: str = ""
    #: 因哪个折叠锚点降级为 `history-only`（其余状态为空）
    fold_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "path": self.path,
            "sha256": self.sha256,
            "storage": self.storage,
            "state": self.state,
            "reason": self.reason,
            "fold_id": self.fold_id,
        }


@dataclass(frozen=True)
class FoldAnchor:
    """一个折叠锚点（由 backend 从 `__files__/folds.json` 转来；本模块只消费形状）。

    - `keep`：折叠时**仍在位、被保留**的对象（`scan` 据此排除孤儿）——缺失即数据丢失，
      **不享受** history-only 降级；
    - `drop`：折叠时**已删除**的对象——唯一可把「缺失」降级为 history-only 的凭证；
    - `trusted`：`objects_digest` 校验通过。**不可信锚点一律不降级**。
    """

    fold_id: str
    keep: Mapping[str, Any] = field(default_factory=dict)
    drop: tuple[str, ...] = ()
    trusted: bool = True


@dataclass(frozen=True)
class PageIntegrity:
    """一页的完整性结论：整页状态 + 逐条明细。"""

    state: str
    entries: tuple[EntryIntegrity, ...] = ()
    reason: str = ""

    def counts(self) -> dict[str, int]:
        """按单条状态计数（固定键序，缺省 0）。"""

        tally = {state: 0 for state in _STATE_ORDER}
        for item in self.entries:
            tally[item.state] = tally.get(item.state, 0) + 1
        return tally

    def incomplete(self) -> tuple[EntryIntegrity, ...]:
        """判坏的逐条明细（`broken` / `missing`）——CLI 的「不完整明细」来源。"""

        return tuple(item for item in self.entries if item.state in _INCOMPLETE_STATES)

    def not_fetched(self) -> tuple[EntryIntegrity, ...]:
        """未拉取的 LFS 指针条目（本地不可用、可恢复，不是损坏）。"""

        return tuple(item for item in self.entries if item.state == STATE_NOT_FETCHED)

    def reference_only(self) -> tuple[EntryIntegrity, ...]:
        return tuple(item for item in self.entries if item.state == STATE_REFERENCE_ONLY)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "counts": self.counts(),
            "entries": [item.to_dict() for item in self.entries],
        }


def normalise_folds(
    folds: Iterable[str] | Mapping[str, Any] | Iterable[FoldAnchor] | FoldAnchor | None,
) -> tuple[FoldAnchor, ...]:
    """把 `folds` 规范成 `FoldAnchor` 元组。

    兼容三种形态：`None` / sha256 集合或映射（视为一个 trusted、drop-only 的 legacy 锚点）
    / `FoldAnchor` 序列（M1-D 的 `__files__/folds.json` 折叠锚点）。
    """

    if folds is None:
        return ()
    if isinstance(folds, FoldAnchor):
        return (folds,)
    if isinstance(folds, Mapping):
        return (FoldAnchor(fold_id="legacy", keep={}, drop=tuple(sorted(str(k) for k in folds))),)
    items = list(folds)
    if not items:
        return ()
    if all(isinstance(item, FoldAnchor) for item in items):
        return tuple(items)  # type: ignore[return-value]
    return (FoldAnchor(fold_id="legacy", keep={}, drop=tuple(sorted({str(item) for item in items}))),)


def _fold_index(anchors: Iterable[FoldAnchor]) -> dict[str, str]:
    """`sha256 -> fold_id`，只收**可信**锚点的 `drop`（`keep` 不降级）。

    `keep` = 折叠时保留、应仍在位：缺失是数据丢失，必须判 broken，不能洗成 history-only。
    同一 sha 出现在多个锚点时取第一个（稳定：按文件顺序）。
    """

    index: dict[str, str] = {}
    for anchor in anchors:
        if not anchor.trusted:
            continue
        for sha in anchor.drop:
            index.setdefault(str(sha), anchor.fold_id)
    return index


def judge(
    entries: Sequence[Any],
    probe: ByteProbe,
    *,
    folds: Iterable[str] | Mapping[str, Any] | Iterable[FoldAnchor] | FoldAnchor | None = None,
) -> PageIntegrity:
    """判定一页的完整性：逐条分类 → 汇总 `complete / history-only / not_fetched / broken`。

    `entries`：manifest 条目序列（读 `file_id / path / sha256 / storage / ref`）。
    `probe`：字节探针（backend 门面）；`ref` 条目**不会**触发探针。
    `folds`：折叠锚点（M1-D 的 `__files__/folds.json`）。

    降级规则（M1-D）：条目字节**不在位**、且 sha256 命中任一**可信**锚点的 `drop`
    → `history-only`（附 `fold_id`）。`keep` 是「折叠时仍在位、应保留」的对象，缺失
    即数据丢失，**不降级**（保守判 broken）。字节在位时照常判定（在 drop 里也不改变 ok）。
    不可信锚点（`objects_digest` 不符）一律不降级 → 保守判 broken。
    """

    fold_index = _fold_index(normalise_folds(folds))
    results: list[EntryIntegrity] = []
    for entry in entries:
        file_id = str(getattr(entry, "file_id", ""))
        path = str(getattr(entry, "path", ""))
        sha256 = str(getattr(entry, "sha256", ""))
        storage = str(getattr(entry, "storage", "text"))
        ref = getattr(entry, "ref", None)

        if ref is not None:
            results.append(
                EntryIntegrity(
                    file_id=file_id,
                    path=path,
                    sha256=sha256,
                    storage=storage,
                    state=STATE_REFERENCE_ONLY,
                    reason="upstream-reference",
                )
            )
            continue

        outcome = probe(entry)
        if (outcome is None or not outcome.present) and sha256 in fold_index:
            results.append(
                EntryIntegrity(
                    file_id=file_id,
                    path=path,
                    sha256=sha256,
                    storage=storage,
                    state=STATE_HISTORY_ONLY,
                    reason="folded-anchor",
                    fold_id=fold_index[sha256],
                )
            )
            continue
        state, reason = _classify(outcome)
        results.append(
            EntryIntegrity(
                file_id=file_id,
                path=path,
                sha256=sha256,
                storage=storage,
                state=state,
                reason=reason,
            )
        )
    return PageIntegrity(state=summarise(results), entries=tuple(results))


def _classify(outcome: ProbeOutcome | None) -> tuple[str, str]:
    """把一次字节观测折算成单条状态（`ok/broken/missing/not_fetched`）。"""

    if outcome is None:
        return STATE_MISSING, "unverified"
    if outcome.present and outcome.matches:
        return STATE_OK, outcome.reason
    if not outcome.present and outcome.reason == STATE_NOT_FETCHED:
        return STATE_NOT_FETCHED, STATE_NOT_FETCHED
    if outcome.present:
        return STATE_BROKEN, outcome.reason or "sha_mismatch"
    return STATE_MISSING, outcome.reason or "missing"


def empty_counts() -> dict[str, int]:
    """全零的单条状态计数（固定键序）——回执里「页不可判定」时用。"""

    return {state: 0 for state in _STATE_ORDER}


def summarise(entries: Sequence[EntryIntegrity]) -> str:
    """整页汇总：broken/missing → broken；否则 history-only；否则 not_fetched；否则 complete。"""

    states = {item.state for item in entries}
    if states & _INCOMPLETE_STATES:
        return BROKEN
    if STATE_HISTORY_ONLY in states:
        return HISTORY_ONLY
    if STATE_NOT_FETCHED in states:
        return NOT_FETCHED
    return COMPLETE


__all__ = [
    "BROKEN",
    "COMPLETE",
    "HISTORY_ONLY",
    "NOT_FETCHED",
    "ByteProbe",
    "EntryIntegrity",
    "FoldAnchor",
    "PageIntegrity",
    "ProbeOutcome",
    "STATE_BROKEN",
    "STATE_HISTORY_ONLY",
    "STATE_MISSING",
    "STATE_NOT_FETCHED",
    "STATE_OK",
    "STATE_REFERENCE_ONLY",
    "empty_counts",
    "judge",
    "normalise_folds",
    "summarise",
]

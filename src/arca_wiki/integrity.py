"""Page 完整性判定（version-chain 01 §2.8）：`complete / history-only / broken`。

把「Page manifest 声明的每个文件现在还能不能用」从 backend 的扫描细节里抽成一份
**纯判定**：输入是 manifest 条目序列 + 一个「字节探针」回调，输出逐条状态与整页汇总。

分层：本模块只依赖标准库与条目对象的字段（`file_id / path / sha256 / storage / ref`），
**不 import adapters 实现细节**。真正的物理探测（Page 自持对象区 / 物化视图 / catalog）
由 backend 提供门面，以 `probe(entry) -> ProbeOutcome` 的形式注入——这样判定逻辑可以脱机
单测，backend 也无需把布局知识泄漏到这里。

语义（§2.8 / §3）：

- `storage=objects`：权威字节在 `<page>/files/objects/ab/cd/<sha256>`；
- `storage=text`：权威字节是物化视图 `<page>/files/<path>`；
- `ref != None`：fork 得来的上游引用（数据不属于本 Page）→ `reference-only`，
  **不计入 broken**（M1-D 才细化上游校验；本片至少不判坏）；
- `folds`：M1-D 的折叠锚点集合（本片传 `None`）。命中即 `history-only`——字节按设计
  已不在本 commit 的对象区，但仍可从历史 commit 取回，不是损坏。

**深校验（是否重算 sha）由注入的探针决定**：本模块只消费 `ProbeOutcome.matches`，
不自己做 I/O。backend 的探针复用 `load_space` 的逐文件校验（stat 目录未命中即重算 sha；
`load_space(deep=True)` 强制全量重哈希），因此「默认按内容判定」由 backend 保证。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Sequence

#: 整页汇总状态
COMPLETE = "complete"
HISTORY_ONLY = "history-only"
BROKEN = "broken"

#: 单条文件状态
STATE_OK = "ok"
STATE_REFERENCE_ONLY = "reference-only"
STATE_HISTORY_ONLY = "history-only"
STATE_BROKEN = "broken"
STATE_MISSING = "missing"

#: 页面判为 broken 的单条状态（字节不可用/对不上）
_INCOMPLETE_STATES = frozenset({STATE_BROKEN, STATE_MISSING})

#: 单条状态到整页状态的映射（用于 `counts` 的稳定键序）
_STATE_ORDER = (
    STATE_OK,
    STATE_REFERENCE_ONLY,
    STATE_HISTORY_ONLY,
    STATE_BROKEN,
    STATE_MISSING,
)


@dataclass(frozen=True)
class ProbeOutcome:
    """「一条 manifest 条目的权威字节现在怎样」的观测（由 backend 的探针返回）。

    - `present`：权威字节在位（对象区或 text 物化视图）；
    - `matches`：在位且字节 sha256 与 manifest 声明一致；
    - `reason`：机器可判的短名（`""` / `missing` / `sha_mismatch` /
      `bytes_unavailable` / `legacy_blob_location`…），会原样进逐条报告；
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

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "path": self.path,
            "sha256": self.sha256,
            "storage": self.storage,
            "state": self.state,
            "reason": self.reason,
        }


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

    def reference_only(self) -> tuple[EntryIntegrity, ...]:
        return tuple(item for item in self.entries if item.state == STATE_REFERENCE_ONLY)

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "reason": self.reason,
            "counts": self.counts(),
            "entries": [item.to_dict() for item in self.entries],
        }


def _fold_keys(folds: Iterable[str] | Mapping[str, Any] | None) -> frozenset[str]:
    """把 `folds` 规范成「已折叠 sha256 集合」（本片传 `None`；M1-D 接入折叠锚点）。

    M1-D 的 `<page>/files/folds.json` 按 Page 折叠对象并登记锚点；判定只需要知道「这条
    条目的 sha256 是否已被折叠」，所以这里接受 digests 的可迭代对象或映射（取键）。
    """

    if folds is None:
        return frozenset()
    if isinstance(folds, Mapping):
        return frozenset(str(key) for key in folds)
    return frozenset(str(item) for item in folds)


def judge(
    entries: Sequence[Any],
    probe: ByteProbe,
    *,
    folds: Iterable[str] | Mapping[str, Any] | None = None,
) -> PageIntegrity:
    """判定一页的完整性：逐条分类 → 汇总 `complete / history-only / broken`。

    `entries`：manifest 条目序列（读 `file_id / path / sha256 / storage / ref`）。
    `probe`：字节探针（backend 门面）；`ref` 与折叠条目**不会**触发探针。
    `folds`：已折叠的 sha256 集合（预留，M1-D 落 `files/folds.json`）。
    """

    folded = _fold_keys(folds)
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
        if folded and sha256 in folded:
            results.append(
                EntryIntegrity(
                    file_id=file_id,
                    path=path,
                    sha256=sha256,
                    storage=storage,
                    state=STATE_HISTORY_ONLY,
                    reason="folded-anchor",
                )
            )
            continue

        outcome = probe(entry)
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
    """把一次字节观测折算成单条状态（`ok/broken/missing`）。"""

    if outcome is None:
        return STATE_MISSING, "unverified"
    if outcome.present and outcome.matches:
        return STATE_OK, outcome.reason
    if outcome.present:
        return STATE_BROKEN, outcome.reason or "sha_mismatch"
    return STATE_MISSING, outcome.reason or "missing"


def empty_counts() -> dict[str, int]:
    """全零的单条状态计数（固定键序）——回执里「页不可判定」时用。"""

    return {state: 0 for state in _STATE_ORDER}


def summarise(entries: Sequence[EntryIntegrity]) -> str:
    """整页汇总：任一 broken/missing → broken；否则有 history-only → history-only；否则 complete。"""

    states = {item.state for item in entries}
    if states & _INCOMPLETE_STATES:
        return BROKEN
    if STATE_HISTORY_ONLY in states:
        return HISTORY_ONLY
    return COMPLETE


__all__ = [
    "BROKEN",
    "COMPLETE",
    "HISTORY_ONLY",
    "ByteProbe",
    "EntryIntegrity",
    "PageIntegrity",
    "ProbeOutcome",
    "STATE_BROKEN",
    "STATE_HISTORY_ONLY",
    "STATE_MISSING",
    "STATE_OK",
    "STATE_REFERENCE_ONLY",
    "empty_counts",
    "judge",
    "summarise",
]

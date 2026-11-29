"""读取一致性等级与读窗口骨架（契约 §12.3）。

契约 §12.3 的三个等级，本机（开放目录 + 手工编辑）能诚实声明的只有两个：

| 等级 | 需要什么证据 | 本适配器 |
|---|---|---|
| `atomic` | 单时刻只读卷快照或等效保证（VSS / LVM 快照 / 只读挂载） | **不支持**，`capabilities` 里恒为 `False` |
| `observed` | 排除外部写者 + 锁住受管写入的完整读取 | 有条件：调用方**声明**独占读窗口，且期间无受管写入、指纹未变 |
| `mixed` | 无上述证据 | 默认；不得用于证明「无损」 |

为什么默认是 `mixed`：开放目录下「两轮文件哈希一致」也不能排除中途改动再还原（契约原文），
没有可信单调变化标记覆盖目录成员和全部权威内容时不能升级。`ConsistencyTracker`
因此**不自己猜**，它只把观察到的三件事记下来：窗口期间指纹是否变化、是否有受管写入、
调用方是否声明了独占窗口。

窗口指纹 = 整棵树的 `(相对路径, mtime_ns, size)`，覆盖目录成员（mtime）与文件（mtime+size）。
这是骨架级实现：每次 `begin_read`/`end_read` 各扫一次全树，P1.4 与 store 结合时换成
「受管写窗口 + 变更计数」的常数代价版本。
"""

from __future__ import annotations

import os
import shutil
import secrets
from dataclasses import dataclass

from ...core.errors import CommandRejected
from ... import fsops

LEVEL_ATOMIC = "atomic"
LEVEL_OBSERVED = "observed"
LEVEL_MIXED = "mixed"

LEVELS = (LEVEL_ATOMIC, LEVEL_OBSERVED, LEVEL_MIXED)

#: **写入侧**的诚实标签（不是 §12.3 的读取等级，故意用另一个词表）：逐文件 `os.replace`
#: 是原子的，整树不是——外部文件浏览器能看见中间态（契约 §12.2 原文）。整树原子切换需要
#: 卷快照，本后端不声明。
WRITE_PER_FILE_ATOMIC = "per-file-atomic"

#: 一致性等级的能力声明（`inspect` 直接用这张表，不另外编）
CONSISTENCY_CAPABILITY: dict[str, object] = {
    "atomic": False,
    "observed": "conditional",
    "mixed": True,
    "atomic_precondition": "需要单时刻只读卷快照（Volume Shadow Copy / LVM 快照 / 只读挂载）",
    "observed_precondition": "调用方声明独占读窗口，且窗口内无受管写入、指纹未变",
    "mixed_note": "开放手工编辑目录的默认等级；两轮哈希一致也不能排除中途改动再还原",
}

#: 扫描指纹时跳过的目录（暂存区不是语义内容）
_STAGE_MARKER = ".staging-"


@dataclass(frozen=True)
class TreeStamp:
    """整棵树的廉价指纹：文件条目（相对路径 + mtime + 大小）+ 目录成员清单。

    **刻意不含目录 mtime**：NTFS 的目录时间戳是延迟更新的（写入后要等一次句柄关闭/
    后续操作才稳定，实测同一次扫描连读两遍就会看到 `.wiki` 的 mtime 自己变了）。
    目录成员的增减本来就会被 `entries`（新增/删除文件）或 `dirs`（空目录增删）覆盖，
    所以只用成员清单判定，不用目录 mtime。
    """

    entries: tuple[tuple[str, int, int], ...] = ()
    dirs: tuple[str, ...] = ()

    def changed_from(self, other: "TreeStamp") -> tuple[str, ...]:
        """返回发生变化的相对路径（新增/删除/改写；空 = 未观察到变化）。"""

        before = {path: (mtime, size) for path, mtime, size in other.entries}
        after = {path: (mtime, size) for path, mtime, size in self.entries}
        touched: list[str] = []
        for path in sorted(set(before) | set(after)):
            if before.get(path) != after.get(path):
                touched.append(path)
        before_dirs = set(other.dirs)
        after_dirs = set(self.dirs)
        for path in sorted(before_dirs ^ after_dirs):
            touched.append(path + "/")
        return tuple(touched)


def stamp(root: str) -> TreeStamp:
    """扫一遍树取指纹（不跟随重解析点，不读文件内容）。"""

    base = fsops.strip_long_prefix(root)
    entries: list[tuple[str, int, int]] = []
    dirs: list[str] = []

    def walk(current: str, relative: str) -> None:
        try:
            children = fsops.iter_children(current)
        except fsops.PathGuardError:
            return
        for entry in children:
            child_relative = f"{relative}/{entry.name}" if relative else entry.name
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:  # pragma: no cover - 扫描期被并发删除
                continue
            if fsops.file_attributes(info) & fsops.FILE_ATTRIBUTE_REPARSE_POINT:
                # 重解析点不展开（内部链接的读取由 paths 逐组件审计负责）
                entries.append((child_relative, int(getattr(info, "st_mtime_ns", 0)), -1))
                continue
            if entry.is_dir(follow_symlinks=False):
                if _STAGE_MARKER in entry.name:
                    continue
                dirs.append(child_relative)
                walk(os.path.join(current, entry.name), child_relative)
            else:
                entries.append(
                    (child_relative, int(getattr(info, "st_mtime_ns", 0)), int(info.st_size))
                )

    walk(base, "")
    return TreeStamp(entries=tuple(sorted(entries)), dirs=tuple(sorted(dirs)))


@dataclass(frozen=True)
class ReadWindow:
    """一次读取的上下文（`begin_read` 的返回值）。"""

    seq: int
    root: str
    start: TreeStamp
    write_generation: int
    trusted: bool

    @property
    def handle(self) -> str:
        return f"read-{self.seq}"


@dataclass(frozen=True)
class ReadOutcome:
    """`end_read` 的判定。"""

    seq: int
    level: str
    reason: str
    changed: tuple[str, ...] = ()
    wrote_during_window: bool = False

    @property
    def proven_lossless(self) -> bool:
        """只有 `observed` 才能声称窗口内读到的是一致状态。"""

        return self.level in (LEVEL_OBSERVED, LEVEL_ATOMIC)


@dataclass
class WriteWindow:
    """受管写入窗口（§12.2 骨架：暂存目录 + 同卷校验 + 独占计数）。"""

    seq: int
    root: str
    stage_dir: str
    same_volume: bool
    operation_id: str | None = None  # 留 P1.4：恢复日志/幂等续做

    @property
    def handle(self) -> str:
        return f"write-{self.seq}"


class ConsistencyTracker:
    """一个 Space 根的一致性记账器（读窗口计数 + 写入窗口计数）。

    `trusted_window=True` 表示调用方声明「当前没有非协作写者（同步客户端/编辑器/virus
    scanner）」，这是 `observed` 的必要条件——本类自己**无法**证明这一点，所以只能由
    调用方声明，声明后仍要验「窗口内指纹未变 + 无受管写入」。
    """

    def __init__(self, root: str, *, trusted_window: bool = False) -> None:
        self.root = fsops.strip_long_prefix(root)
        self.trusted_window = trusted_window
        self._counter = 0
        self._active_reads: dict[int, ReadWindow] = {}
        self._active_writes: dict[int, WriteWindow] = {}
        self._write_generation = 0
        self.outcomes: list[ReadOutcome] = []

    # -- 读 ---------------------------------------------------------------
    def begin_read(self) -> ReadWindow:
        self._counter += 1
        window = ReadWindow(
            seq=self._counter,
            root=self.root,
            start=stamp(self.root),
            write_generation=self._write_generation,
            trusted=self.trusted_window,
        )
        self._active_reads[window.seq] = window
        return window

    def end_read(self, window: ReadWindow) -> ReadOutcome:
        if window.seq not in self._active_reads:
            raise CommandRejected(
                "usage_error",
                f"读窗口 {window.handle} 不属于本 tracker 或已结束（不允许拼接两轮分页）",
            )
        del self._active_reads[window.seq]
        changed = stamp(self.root).changed_from(window.start)
        wrote = self._write_generation != window.write_generation
        if changed:
            level, reason = LEVEL_MIXED, f"读窗口内观察到 {len(changed)} 处改动（{changed[0]}…）"
        elif wrote:
            level, reason = LEVEL_MIXED, "读窗口内有受管写入提交"
        elif not window.trusted:
            level, reason = LEVEL_MIXED, "开放目录：无法证明没有外部写者（未声明独占读窗口）"
        else:
            level, reason = LEVEL_OBSERVED, "声明独占读窗口 + 指纹未变 + 无受管写入"
        outcome = ReadOutcome(
            seq=window.seq,
            level=level,
            reason=reason,
            changed=changed,
            wrote_during_window=wrote,
        )
        self.outcomes.append(outcome)
        return outcome

    # -- 写 ---------------------------------------------------------------
    def begin_write(self, *, operation_id: str | None = None) -> WriteWindow:
        """开一个受管写入窗口（P1.3 只做骨架：独占计数 + 同卷暂存目录）。"""

        if self._active_writes:
            raise CommandRejected(
                "capability_unsupported",
                "同一 Space 已有受管写入在途：无法证明排他，拒绝并发写（§12.2）",
                hints=("等当前写入闭合后再试；并发的强制写需要卷级事务保证",),
            )
        self._counter += 1
        parent = os.path.dirname(os.path.abspath(self.root)) or "."
        name = f".{os.path.basename(self.root) or 'space'}{_STAGE_MARKER}{os.getpid()}-{secrets.token_hex(4)}"
        stage_dir = os.path.join(parent, name)
        try:
            os.makedirs(fsops.to_api_path(stage_dir), exist_ok=True)
        except OSError as exc:
            raise CommandRejected(
                "capability_unsupported", f"暂存目录不可建（{stage_dir}）：{exc}"
            ) from exc
        window = WriteWindow(
            seq=self._counter,
            root=self.root,
            stage_dir=stage_dir,
            same_volume=fsops.same_volume(stage_dir, self.root),
            operation_id=operation_id,
        )
        if not window.same_volume:
            shutil.rmtree(fsops.to_api_path(stage_dir), ignore_errors=True)
            raise CommandRejected(
                "capability_unsupported",
                f"暂存与 Space 不同卷（{stage_dir}）：跨卷无法原子替换（实测 EXDEV/winerror 17）",
            )
        self._active_writes[window.seq] = window
        return window

    def end_write(self, window: WriteWindow, *, committed: bool) -> None:
        if window.seq not in self._active_writes:
            raise CommandRejected("usage_error", f"写窗口 {window.handle} 不属于本 tracker")
        del self._active_writes[window.seq]
        if committed:
            self._write_generation += 1
        shutil.rmtree(fsops.to_api_path(window.stage_dir), ignore_errors=True)

    # -- 观察 -------------------------------------------------------------
    @property
    def active_reads(self) -> int:
        return len(self._active_reads)

    @property
    def active_writes(self) -> int:
        return len(self._active_writes)

    @property
    def write_generation(self) -> int:
        return self._write_generation

    def level(self) -> str:
        """当前能诚实声明的等级（不是历史最好成绩）。"""

        if self._active_writes:
            return LEVEL_MIXED
        if self.trusted_window and not self._active_reads:
            return LEVEL_OBSERVED
        return LEVEL_MIXED

    def observed_since(self, mark: int) -> bool:
        """自 `mark` 之后是否每次都拿到了 `observed`（供 P1.4 判定连续性）。"""

        return all(
            outcome.level == LEVEL_OBSERVED for outcome in self.outcomes[mark:]
        )

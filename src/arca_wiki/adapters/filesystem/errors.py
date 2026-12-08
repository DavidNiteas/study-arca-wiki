"""adapters 层的报告与拒绝类型（不发明第二套错误码词表）。

- **拒绝**复用 core 的 `CommandRejected`（Adapter 契约 §2 的 `rejected` 分支）：
  `capability_unsupported` / `invalid_tree` / `revision_conflict` 等都是 forge 词表的值（D8）。
- **诊断**用 core 的 `Violation`（code/message/object_id/severity）：物理层发现的
  结构错误也走同一形状，CLI 层不需要为「谁发现的」分叉。
- **报告**（非结构错误、不能当错误洗掉的观察）用本模块的 `Notice`：**故意**不复用
  `Violation`——`Violation` 是「诊断」（有 severity 语义、参与 `errors()`/`unresolved()`
  过滤），而 `Notice` 是「观察」。`severity` 的取值域由 core 定义
  ，
  本层只用 `error`/`unresolved`——往里塞 `notice` 会把观察伪装成诊断。

"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ...core.errors import CommandRejected, Violation

#: Adapter 契约 §2 的回执状态（`partial` 只用于显式分步批次，本层不产出）
STATUS_COMMITTED = "committed"
STATUS_REJECTED = "rejected"
STATUS_INDETERMINATE = "indeterminate"

#: 部分发布失败专用码
WRITE_INDETERMINATE = "write_indeterminate"

__all__ = [
    "AdapterRejected",
    "LoadResult",
    "Notice",
    "SaveResult",
    "STATUS_COMMITTED",
    "STATUS_INDETERMINATE",
    "STATUS_REJECTED",
    "StructureError",
    "WRITE_INDETERMINATE",
    "notice",
    "violation",
]


def violation(code: str, message: str, object_id: str = "", severity: str = "error") -> Violation:
    """物理层诊断（与 core 同形状）。"""

    return Violation(code=code, message=message, object_id=object_id, severity=severity)


@dataclass(frozen=True)
class Notice:
    """一条观察报告：**不是**结构错误，也不允许被一致性等级洗掉。

    `code` 是机器可判的短名（`duplicate_page_id` / `projection_drift` / `page_missing`…），
    `subject` 是逻辑 ID 或逻辑相对路径（**不写本机绝对路径**——契约 §8 明确 Binding 不记录
    本机绝对路径作为规范内容）。
    """

    code: str
    message: str
    subject: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "subject": self.subject}


def notice(code: str, message: str, subject: str = "") -> Notice:
    return Notice(code=code, message=message, subject=subject)


class AdapterRejected(CommandRejected):
    """带物理证据的拒绝（沿用 forge 词表的 code）。

    `status` 是 Adapter 契约 §2 的回执状态语义，**不是**错误码：

    - `rejected`（默认）：能证明本次命令**没有任何发布**。
    - `indeterminate`：写入可能已经部分生效而证据不足。这时 `published` 携带
      「已发布前缀清单」（按发布顺序排好的相对路径），调用方必须**重新 load 判定实际状态**，
      不得按号重试、也不得假设回滚已经发生。
    """

    status: str = STATUS_REJECTED
    published: tuple[str, ...] = ()

    def __init__(
        self,
        code: str,
        message: str,
        *,
        object_id: str = "",
        hints: tuple[str, ...] = (),
        status: str = STATUS_REJECTED,
        published: Iterable[str] = (),
    ) -> None:
        super().__init__(code, message, object_id=object_id, hints=hints)
        self.status = status
        self.published = tuple(published)


class StructureError(AdapterRejected):
    """物理树的结构错误：**回执码**用 forge 词表，**诊断码**更具体。

        两层码不是冗余：回执要能直接被 映射成退出码（`invalid_tree`），而诊断要能区分
        「缺正文权威」和「__page__.json 非法」——否则报告会退化成一句「树非法」。
        
    """

    def __init__(
        self,
        receipt_code: str,
        detail_code: str,
        message: str,
        *,
        subject: str = "",
        hints: tuple[str, ...] = (),
    ) -> None:
        super().__init__(receipt_code, message, object_id=subject, hints=hints)
        self.detail_code = detail_code
        self.subject = subject

    def to_violation(self) -> Violation:
        return Violation(
            code=self.detail_code, message=self.message, object_id=self.subject, severity="error"
        )


#: 结果类型在此声明、在 backend 里装配（避免 layout ↔ backend 的循环导入）
@dataclass(frozen=True)
class LoadResult:
    """一次 `load_space` 的完整结果。

    `model` 为 `None` 表示**拒绝形成有效快照**（例如两个目录带同一 PageId）：
    契约 §12.1 要求「列出重复位置」，而不是挑一个赢家。
    """

    space_ref: str
    model: Any = None
    page_paths: Any = ()
    file_paths: Any = ()
    violations: tuple[Violation, ...] = ()
    notices: tuple[Notice, ...] = ()
    consistency: str = "mixed"
    consistency_reason: str = ""
    #: 本次逐文件校验的口径（`mode` = full/catalog/skipped + hits/hashed/hash_at）。
    #: **不是**一致性等级，也不升级等级；只回答「这些 sha256 是刚算的，还是目录里记的」。
    file_verify: dict[str, Any] | None = None
    #: 1.0.1：页面正文基线比对口径（`status` = ok/absent/unusable + checked/drifted/
    #: unendorsed/stale）。基线是**期望声明**（只由 save_space 背书），不是观测缓存。
    page_verify: dict[str, Any] | None = None
    #: 1.3.0（M1-B）：完整性判定（`complete/history-only/not_fetched/broken` 按页汇总 +
    #: 不完整明细 + reference_only 单列）。只在 `load_space(integrity=True)` 时产出；
    #: 其余读取路径保持 `None`（不额外读字节）。
    integrity: dict[str, Any] | None = None

    @property
    def errors(self) -> tuple[Violation, ...]:
        return tuple(item for item in self.violations if item.severity == "error")

    @property
    def unresolved(self) -> tuple[Violation, ...]:
        return tuple(item for item in self.violations if item.severity == "unresolved")

    @property
    def usable(self) -> bool:
        return self.model is not None and not self.errors

    def codes(self) -> tuple[str, ...]:
        return tuple(sorted({item.code for item in self.violations} | {item.code for item in self.notices}))

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_ref": self.space_ref,
            "usable": self.usable,
            "consistency": self.consistency,
            "consistency_reason": self.consistency_reason,
            "model": self.model.to_dict() if self.model is not None else None,
            "page_paths": dict(self.page_paths),
            "file_paths": dict(self.file_paths),
            "violations": [item.to_dict() for item in self.violations],
            "notices": [item.to_dict() for item in self.notices],
            "file_verify": self.file_verify,
            "page_verify": self.page_verify,
            "integrity": self.integrity,
        }


@dataclass(frozen=True)
class SaveResult:
    """一次 `save_space` 的结果。

        `violations`：**已发布之后**才能确认的 error 级诊断。当前唯一来源是
        `prune_dir_kept`：被删页目录里还有非受管条目 → 目录按「用户文件优先」保留，但保留
        会导致下次 load 把它当页面目录而报 `missing_page_meta`（树不可用）。这类事实必须是
        **诊断**（有 severity、必须被处理），不能塞进 `notices` 伪装成观察。
        
    """

    space_ref: str
    published: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    notices: tuple[Notice, ...] = ()
    consistency: str = "mixed"
    stage_dir: str = ""
    blob_source: Any = ()
    violations: tuple[Violation, ...] = ()
    #: 本轮**跳过**的产物（字节与磁盘相同，未暂存、未发布、未回读校验）
    skipped: tuple[str, ...] = ()
    #: 增量写口径摘要（written/skipped/catalog_hits/rehashed/hash_at/force）
    file_verify: dict[str, Any] | None = None
    #: 1.0.1：本轮页面正文基线背书口径（status/endorsed/drifted_before/unendorsed/stale）
    page_verify: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "space_ref": self.space_ref,
            "published": list(self.published),
            "removed": list(self.removed),
            "skipped": list(self.skipped),
            "notices": [item.to_dict() for item in self.notices],
            "violations": [item.to_dict() for item in self.violations],
            "consistency": self.consistency,
            "blob_source": list(self.blob_source),
            "file_verify": self.file_verify,
            "page_verify": self.page_verify,
        }

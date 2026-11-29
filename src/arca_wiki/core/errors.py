"""core 的异常与诊断类型（P1.2 辅助结构）。

core 不产生协议回执：这里抛出的异常由 CLI 层（P1.6）映射为 forge 错误码词表
（`arca_forge.protocol.ErrorCode`）。`CommandRejected.code` 直接沿用该词表的字符串值
（revision_conflict / invalid_tree / alias_conflict / order_exhausted / duplicate_id /
page_not_found / file_not_found / capability_unsupported / unresolved_reference），
避免届时发明第三套错误名。

`Violation` 是**诊断**而非异常：不变量校验返回列表而不是抛错，以便一次性报告全部问题；
结构错误用 severity="error"，未解析引用用 severity="unresolved"（契约 Adapter §2
「不可读不等于不存在」——悬空引用不是结构错误）。

`severity="warning"`（P1.4 增，偏离登记 P14-20）：**可容忍但需要报告的**现象——
例如 store 账本里的半行/跳号/坏行。它与 `unresolved` 的区别是语义域：`unresolved`
专表「引用未解析」，`warning` 表「数据面有瑕疵但结构仍可用」。`errors()` 只取 error，
因此 warning 不参与写侧阻断（阻断与否由各层显式判断）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SEVERITY_ERROR = "error"
SEVERITY_WARNING = "warning"
SEVERITY_UNRESOLVED = "unresolved"

SEVERITIES = (SEVERITY_ERROR, SEVERITY_WARNING, SEVERITY_UNRESOLVED)


class CoreError(Exception):
    """core 层错误基类。"""

    code = "core_error"


class InvalidId(CoreError, ValueError):
    """ID 形状非法或命名空间不匹配。"""

    code = "invalid_id"


class InvalidOrder(CoreError, ValueError):
    """order 不是六位非负整数字符串。"""

    code = "invalid_order"


class OrderExhausted(CoreError):
    """同级 order 间隙不足；调用方须重编号（契约 Page §2 不变量）。"""

    code = "order_exhausted"


class InvalidReference(CoreError, ValueError):
    """类型化引用（page:/file:/block:/外部 URL）格式非法。"""

    code = "invalid_reference"


class RecordInvalid(CoreError, ValueError):
    """记录级校验未通过（`require_valid` 使用）。"""

    code = "record_invalid"

    def __init__(self, violations: "list[Violation]") -> None:
        self.violations = list(violations)
        detail = "; ".join(f"{item.code}: {item.message}" for item in self.violations)
        super().__init__(detail)


class CommandRejected(CoreError):
    """命令被前置校验拒绝（Adapter 契约 §2 的 rejected 分支）。"""

    def __init__(self, code: str, message: str, *, object_id: str = "", hints: tuple[str, ...] = ()) -> None:
        self.code = code
        self.message = message
        self.object_id = object_id
        self.hints = tuple(hints)
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class Violation:
    """一条诊断。severity ∈ {error, unresolved}。"""

    code: str
    message: str
    object_id: str = ""
    severity: str = SEVERITY_ERROR

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "object_id": self.object_id,
            "severity": self.severity,
        }


def errors(violations: "list[Violation] | tuple[Violation, ...]") -> list[Violation]:
    """只取结构错误（severity=error）。"""

    return [item for item in violations if item.severity == SEVERITY_ERROR]


def warnings(violations: "list[Violation] | tuple[Violation, ...]") -> list[Violation]:
    """只取可容忍诊断（severity=warning）。"""

    return [item for item in violations if item.severity == SEVERITY_WARNING]


def unresolved(violations: "list[Violation] | tuple[Violation, ...]") -> list[Violation]:
    """只取未解析引用（severity=unresolved）。"""

    return [item for item in violations if item.severity == SEVERITY_UNRESOLVED]


def require_valid(violations: "list[Violation]") -> None:
    """有结构错误就抛 RecordInvalid；unresolved 不拦截。"""

    blocking = errors(violations)
    if blocking:
        raise RecordInvalid(blocking)

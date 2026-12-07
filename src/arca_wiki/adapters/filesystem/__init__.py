"""本地目录后端：逻辑 Space ↔ 文件系统的双向映射。

模块分工（一个概念只住一个文件，避免「物理知识散落」）：

| 模块 | 职责 |
|---|---|
| `paths` | 四段式路径防护：逻辑校验 → 逐组件重解析点审计 → 句柄身份复核 → 同卷发布 |
| `layout` | 契约 §2–§8 的布局：`.wiki/`、`__page__.json`、双 Profile 正文、`__files__/manifest.json`、引用形式 |
| `backend` | 契约 §10 操作映射 + §11 合法性检查 + §12.1 手工编辑处置（`inspect`/`load_space`/`save_space`） |
| `consistency` | 契约 §12.3 一致性等级：`atomic` 不支持，`observed` 有条件，`mixed` 默认 |
| `errors` | 诊断/报告/拒绝的统一形状（复用 core 的 `Violation` 与 forge 词表的 `CommandRejected`） |

铁律：**物理路径不是 ID**。`page_paths`/`file_paths` 只是「当前绑定」，任何时候都可以
由目录树重新派生；`paths` 里的 `_inside` 是**安全边界**，不是身份机制。

"""

from __future__ import annotations

from .backend import (
    ADAPTER_KIND,
    AdapterCapability,
    Baseline,
    inbound_references,
    init_space,
    inspect,
    load_space,
    load_space_model,
    requirements_met,
    save_space,
    space_meta_of,
)
from .consistency import (
    LEVEL_ATOMIC,
    LEVEL_MIXED,
    LEVEL_OBSERVED,
    ConsistencyTracker,
    ReadWindow,
    WriteWindow,
)
from .errors import AdapterRejected, LoadResult, Notice, SaveResult, StructureError
from ...fsops import PathGuardError

__all__ = [
    "ADAPTER_KIND",
    "AdapterCapability",
    "AdapterRejected",
    "Baseline",
    "ConsistencyTracker",
    "LEVEL_ATOMIC",
    "LEVEL_MIXED",
    "LEVEL_OBSERVED",
    "LoadResult",
    "Notice",
    "PathGuardError",
    "ReadWindow",
    "SaveResult",
    "StructureError",
    "WriteWindow",
    "inbound_references",
    "init_space",
    "inspect",
    "load_space",
    "load_space_model",
    "requirements_met",
    "save_space",
    "space_meta_of",
]

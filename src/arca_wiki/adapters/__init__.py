"""物理适配器层（P1.3 起）：只依赖 `arca_wiki.core` + stdlib。

边界（与 core 的架构闸门互补，见 `tests/test_adapter_architecture.py`）：

- adapters **可以**触碰宿主（os/pathlib/json/子进程都行）——这层的职责就是 I/O。
- adapters **不得** import `store`（链基座）、`interop`（飞书旁挂）、`arca_forge`（协议回执封在 cli 层）。
- adapters 只把物理事实翻译成 core 记录；不复制 core 的语义判断（不变量仍由 core 判）。

当前成员：`filesystem`（本地目录后端）、`sqlite`（P1.9 SQLite 后端）。
"""

from __future__ import annotations

__all__ = ["filesystem", "sqlite"]

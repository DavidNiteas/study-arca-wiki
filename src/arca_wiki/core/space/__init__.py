"""space · 聚合与不变量（P1.2）。

- `model`：`SpaceModel` 聚合（pages/files/relations/aliases）+ 派生视图（children 等）。
- `invariants`：`validate_space(model) -> list[Violation]`（结构错误 / 未解析引用分级）。
- `commands`：契约 §10 Backend 操作的命令对象 + `apply_command` 纯函数（不可变更新）。
"""

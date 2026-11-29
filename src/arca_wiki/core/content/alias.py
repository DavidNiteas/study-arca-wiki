"""AliasRecord：别名解析目标是 PageId 或 FileId（契约 Page与File §5）。

契约要点：

- Alias 解析目标是 PageId 或 FileId，**不是物理路径**（路径/标题/slug 都可能变）。
- 同一 scope 内 alias 必须唯一；冲突返回错误——唯一性需要看到整个 scope，
  所以由 `space/invariants` 执行，本层只校验单条。
- move 默认不创建别名；copy 不自动创建原对象别名（语义落在 commands 层：
  `MovePage`/`CreatePage` 都不自动写 alias）。

`scope` 是框架层开放字符串（通常是 space_id，或某 PageId 表示页内局部别名）；
本层只要求非空。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..errors import InvalidReference, Violation
from .relation import KIND_FILE, KIND_PAGE, parse_reference

#: Alias 允许指向的对象类型（契约 §5：只有 Page/File）
ALIAS_TARGET_KINDS: tuple[str, ...] = (KIND_PAGE, KIND_FILE)


@dataclass(frozen=True)
class AliasRecord:
    """一条别名。`target` 是 `page:<id>` 或 `file:<id>`。"""

    scope: str
    alias: str
    target: str

    def to_dict(self) -> dict[str, Any]:
        return {"scope": self.scope, "alias": self.alias, "target": self.target}


def _violation(code: str, message: str, object_id: str) -> Violation:
    return Violation(code=code, message=message, object_id=object_id)


def validate_alias(record: AliasRecord) -> list[Violation]:
    """单条 Alias 记录校验；返回全部诊断（不抛异常）。"""

    found: list[Violation] = []
    object_id = f"{getattr(record, 'scope', '')}:{getattr(record, 'alias', '')}"

    if not isinstance(record.scope, str) or not record.scope:
        found.append(_violation("invalid_alias_scope", "scope 不能为空（唯一性按 scope 判）", object_id))

    if not isinstance(record.alias, str) or not record.alias:
        found.append(_violation("empty_alias", "alias 不能为空", object_id))
    elif record.alias != record.alias.strip():
        found.append(
            _violation("empty_alias", f"alias 首尾不得有空白（解析按字面匹配）：{record.alias!r}", object_id)
        )

    try:
        ref = parse_reference(record.target)
    except InvalidReference as exc:
        found.append(_violation("invalid_alias_target", str(exc), object_id))
    else:
        if ref.kind not in ALIAS_TARGET_KINDS:
            found.append(
                _violation(
                    "invalid_alias_target",
                    f"alias 只能指向 page:/file:，实际 {ref.kind}（{record.target!r}）",
                    object_id,
                )
            )

    return found

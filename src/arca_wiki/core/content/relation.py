"""RelationRecord：类型化端点与开放关系类型（契约 Page与File §4）。

契约要点：

- `source`/`target` 使用 `page:<id>`、`file:<id>`、`block:<page_id>:<block_id>`，
  或外部地址（`https://...`）。本模块把它们解析为 `TargetRef`。
- `type` 是**开放字符串**：框架层不枚举业务关系。唯一被契约点名的是
  `navigation_entry`（独立导航入口），以常量暴露但不设为封闭枚举。
- **不得仅按 (source, target) 去重**：同一对端点可以同时有归属、正文引用和独立
  导航入口；区分并存条目靠 `relation_id`。所以本模块只校验单条记录，去重语义
  一律按 `relation_id`，`space/invariants` 也不会因端点相同报冲突。
- Relation 不形成第二归属树；删除 Relation 不删除目标对象（在 commands 层保证）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..errors import InvalidId, InvalidReference, Violation
from ..identity.ids import validate_id, validate_page_id

#: 独立导航入口的关系类型（契约 §4 点名）
NAVIGATION_ENTRY = "navigation_entry"

#: 契约点名的归属类关系类型（供业务层引用；框架层不校验取值）
CONTAINMENT = "containment"

#: 外部地址前缀
EXTERNAL_PREFIXES: tuple[str, ...] = ("http://", "https://", "mailto:")

KIND_PAGE = "page"
KIND_FILE = "file"
KIND_BLOCK = "block"
KIND_EXTERNAL = "external"

REFERENCE_KINDS: tuple[str, ...] = (KIND_PAGE, KIND_FILE, KIND_BLOCK, KIND_EXTERNAL)


@dataclass(frozen=True)
class TargetRef:
    """类型化引用。`value` 保留原始字符串（可原样写回）。"""

    kind: str
    value: str
    id: str | None = None
    page_id: str | None = None
    block_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"kind": self.kind, "value": self.value}
        if self.id is not None:
            data["id"] = self.id
        if self.page_id is not None:
            data["page_id"] = self.page_id
        if self.block_id is not None:
            data["block_id"] = self.block_id
        return data


def parse_reference(value: str) -> TargetRef:
    """解析类型化引用；非法形状抛 `InvalidReference`。"""

    if not isinstance(value, str) or not value:
        raise InvalidReference(f"引用必须是非空字符串：{value!r}")

    for prefix in EXTERNAL_PREFIXES:
        if value.startswith(prefix):
            if len(value) == len(prefix):
                raise InvalidReference(f"外部地址缺少主体：{value!r}")
            return TargetRef(kind=KIND_EXTERNAL, value=value)

    if value.startswith("block:"):
        body = value[len("block:") :]
        parts = body.split(":")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise InvalidReference(
                f"块引用必须是 block:<page_id>:<block_id>：{value!r}"
            )
        try:
            validate_page_id(parts[0])
        except InvalidId as exc:
            raise InvalidReference(str(exc)) from exc
        return TargetRef(kind=KIND_BLOCK, value=value, page_id=parts[0], block_id=parts[1])

    for kind, prefix in ((KIND_PAGE, "page:"), (KIND_FILE, "file:")):
        if value.startswith(prefix):
            suffix = value[len(prefix) :]
            try:
                validate_id(suffix, kind)
            except InvalidId as exc:
                raise InvalidReference(str(exc)) from exc
            return TargetRef(kind=kind, value=value, id=suffix)

    raise InvalidReference(
        f"引用必须是 page:/file:/block: 或外部地址（{'/'.join(EXTERNAL_PREFIXES)}）：{value!r}"
    )


def is_reference_shape(value: object) -> bool:
    try:
        parse_reference(value)  # type: ignore[arg-type]
    except InvalidReference:
        return False
    return True


@dataclass(frozen=True)
class RelationRecord:
    """一条 Relation。`anchor` 可空（契约示例为 null）。"""

    relation_id: str
    source: str
    target: str
    type: str
    anchor: str | None = None

    def source_ref(self) -> TargetRef:
        return parse_reference(self.source)

    def target_ref(self) -> TargetRef:
        return parse_reference(self.target)

    def to_dict(self) -> dict[str, Any]:
        return {
            "relation_id": self.relation_id,
            "source": self.source,
            "target": self.target,
            "type": self.type,
            "anchor": self.anchor,
        }


def relation_key(record: RelationRecord) -> str:
    """去重键：**只按 relation_id**，绝不按 (source, target)。"""

    return record.relation_id


def _violation(code: str, message: str, object_id: str) -> Violation:
    return Violation(code=code, message=message, object_id=object_id)


def validate_relation(record: RelationRecord) -> list[Violation]:
    """单条 Relation 记录校验；返回全部诊断（不抛异常）。"""

    found: list[Violation] = []
    object_id = getattr(record, "relation_id", "") or ""

    try:
        validate_id(record.relation_id, "relation")
    except InvalidId as exc:
        found.append(_violation("invalid_relation_id", str(exc), object_id))

    for field in ("source", "target"):
        raw = getattr(record, field)
        try:
            parse_reference(raw)
        except InvalidReference as exc:
            found.append(_violation("invalid_reference", f"{field}: {exc}", object_id))

    if not isinstance(record.type, str) or not record.type:
        found.append(
            _violation("empty_relation_type", "type 是开放字符串但不得为空（业务语义由上层定义）", object_id)
        )

    if record.anchor is not None:
        if not isinstance(record.anchor, str) or not record.anchor:
            found.append(_violation("invalid_anchor", f"anchor 必须是非空字符串或 None：{record.anchor!r}", object_id))
        elif not record.anchor.replace("-", "").replace("_", "").isalnum():
            found.append(
                _violation("invalid_anchor", f"anchor 是块锚点标识，不得含分隔符：{record.anchor!r}", object_id)
            )

    return found

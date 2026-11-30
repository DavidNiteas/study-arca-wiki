"""pin 主表（`wiki-pins/v1`）—— 语义层 + 存储接口。

pin 是「不许被 GC 回收」的显式声明，四类 GC 根里的两类由它提供（01 §2.4）：

- `target.kind == "snapshot"` → 该快照的 recovery_payload 对象全部受保护（根 ②）；
- `target.kind == "object"`   → 该对象摘要直接受保护（根 ③）。

物理形态（FS 后端）：`.wiki/pins.json`，**原子替换写**（同卷暂存 → `os.replace`）；
重复 `add` 同一目标 → `PinConflict`（pin 表是集合语义，重复声明是调用方 bug）。

**进 git**：pins.json 属文本域（与 ledger.jsonl 一起）；对象字节不进 git。
本模块只依赖 stdlib + `cas` 的摘要校验，不认识文件系统。
"""

from __future__ import annotations

import abc
import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from .cas import DIGEST_HEX_LENGTH, is_digest
from .ledger import is_snap_id

PINS_SCHEMA = "wiki-pins/v1"

TARGET_SNAPSHOT = "snapshot"
TARGET_OBJECT = "object"
TARGET_KINDS = (TARGET_SNAPSHOT, TARGET_OBJECT)

E_PIN_CONFLICT = "pin_conflict"
E_PIN_NOT_FOUND = "pin_not_found"
E_PINS_INVALID = "pins_invalid"


class PinError(Exception):
    """pin 层错误基类。"""

    code = "pin_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.message = message
        super().__init__(f"{self.code}: {message}")


class PinConflict(PinError):
    """同一目标重复 add。"""

    code = E_PIN_CONFLICT


class PinNotFound(PinError):
    """remove 一个不存在的 pin。"""

    code = E_PIN_NOT_FOUND


class PinsInvalid(PinError, ValueError):
    """pins.json 内容不合法（schema/字段/目标形态）。"""

    code = E_PINS_INVALID


def utc_now() -> str:
    """pin 登记时间：UTC ISO-8601（与 federation pin 的 `verified_at` 同口径）。"""

    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class PinTarget:
    """pin 的目标：快照（`snap_id`）或对象（`sha256`）。"""

    kind: str
    id: str

    def __post_init__(self) -> None:
        if self.kind not in TARGET_KINDS:
            raise PinsInvalid(f"未知 pin 目标类型：{self.kind!r}")
        if not isinstance(self.id, str) or not self.id:
            raise PinsInvalid("pin 目标 id 不能为空")
        if self.kind == TARGET_OBJECT and not is_digest(self.id):
            raise PinsInvalid(
                f"object pin 的 id 必须是 {DIGEST_HEX_LENGTH} 位小写 hex：{self.id!r}"
            )
        if self.kind == TARGET_SNAPSHOT and not is_snap_id(self.id):
            # P1.4-D-8：快照目标与账本写侧同款形态（`SNAP_ID_RE`），不放过账本永远认不出的 id
            raise PinsInvalid(
                f"snapshot pin 的 id 必须是 ≤64 字符、字母数字起头（账本 snap_id 同款）：{self.id!r}"
            )
        if len(self.id) > 128:
            raise PinsInvalid("pin 目标 id 过长")

    @property
    def key(self) -> tuple[str, str]:
        return (self.kind, self.id)

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "id": self.id}

    def describe(self) -> str:
        return f"{self.kind}:{self.id}"


@dataclass(frozen=True)
class PinEntry:
    """一条 pin：目标 + 理由 + 登记时间。"""

    target: PinTarget
    reason: str = ""
    added_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"target": self.target.to_dict(), "reason": self.reason, "added_at": self.added_at}


@dataclass(frozen=True)
class Pins:
    """pin 主表的不可变视图（每次变更返回新表）。"""

    entries: tuple[PinEntry, ...] = ()

    # -- 构造 --------------------------------------------------------------

    @classmethod
    def empty(cls) -> "Pins":
        return cls(())

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "Pins":
        if not isinstance(payload, Mapping):
            raise PinsInvalid("pins 文件必须是 JSON 对象")
        schema = payload.get("schema")
        if schema != PINS_SCHEMA:
            raise PinsInvalid(f"schema 必须是 {PINS_SCHEMA!r}，实际 {schema!r}")
        extra = set(payload) - {"schema", "entries"}
        if extra:
            raise PinsInvalid(f"pins 文件多出字段：{sorted(extra)}")
        raw_entries = payload.get("entries", [])
        if not isinstance(raw_entries, list):
            raise PinsInvalid("entries 必须是数组")
        entries: list[PinEntry] = []
        seen: set[tuple[str, str]] = set()
        for index, raw in enumerate(raw_entries):
            if not isinstance(raw, Mapping) or set(raw) - {"target", "reason", "added_at"}:
                raise PinsInvalid(f"entries[{index}] 字段不合法")
            target = raw.get("target")
            if not isinstance(target, Mapping) or set(target) != {"kind", "id"}:
                raise PinsInvalid(f"entries[{index}].target 必须是 {{kind, id}}")
            entry = PinEntry(
                target=PinTarget(kind=str(target["kind"]), id=str(target["id"])),
                reason=str(raw.get("reason", "")),
                added_at=str(raw.get("added_at", "")),
            )
            if entry.target.key in seen:
                raise PinsInvalid(f"entries[{index}] 目标重复：{entry.target.describe()}")
            seen.add(entry.target.key)
            entries.append(entry)
        return cls(tuple(entries))

    # -- 查询 --------------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {"schema": PINS_SCHEMA, "entries": [entry.to_dict() for entry in self.entries]}

    def encode(self) -> bytes:
        """规范字节（键排序 + 2 空格缩进 + `\\n` 结尾；git diff 友好）。"""

        text = json.dumps(self.to_dict(), sort_keys=True, indent=2, ensure_ascii=False)
        return text.encode("utf-8") + b"\n"

    def find(self, kind: str, target_id: str) -> PinEntry | None:
        for entry in self.entries:
            if entry.target.kind == kind and entry.target.id == target_id:
                return entry
        return None

    def has(self, kind: str, target_id: str) -> bool:
        return self.find(kind, target_id) is not None

    def of_kind(self, kind: str) -> tuple[PinEntry, ...]:
        return tuple(entry for entry in self.entries if entry.target.kind == kind)

    def snapshot_ids(self) -> frozenset[str]:
        return frozenset(entry.target.id for entry in self.of_kind(TARGET_SNAPSHOT))

    def object_digests(self) -> frozenset[str]:
        return frozenset(entry.target.id for entry in self.of_kind(TARGET_OBJECT))

    def digest(self) -> str:
        """整表指纹（报告/plan 里用；改一条即变）。"""

        return hashlib.sha256(self.encode()).hexdigest()

    def __len__(self) -> int:
        return len(self.entries)

    def __iter__(self) -> Iterable[PinEntry]:
        return iter(self.entries)

    # -- 变更（不可变） ----------------------------------------------------

    def add(self, target: PinTarget, *, reason: str = "", added_at: str | None = None) -> "Pins":
        if self.has(target.kind, target.id):
            raise PinConflict(f"目标已被 pin：{target.describe()}")
        entry = PinEntry(target=target, reason=reason, added_at=added_at or utc_now())
        return replace(self, entries=self.entries + (entry,))

    def remove(self, kind: str, target_id: str) -> "Pins":
        if not self.has(kind, target_id):
            raise PinNotFound(f"未 pin 的目标：{kind}:{target_id}")
        remaining = tuple(
            entry
            for entry in self.entries
            if not (entry.target.kind == kind and entry.target.id == target_id)
        )
        return replace(self, entries=remaining)


# ---------------------------------------------------------------------------
# 存储接口
# ---------------------------------------------------------------------------


class PinStore(abc.ABC):
    """pin 表存储接口（FS = `.wiki/pins.json`；SQLite = 表，P1.9）。"""

    schema = PINS_SCHEMA

    @abc.abstractmethod
    def load(self) -> Pins:
        """读主表（不存在 = 空表）。"""

    @abc.abstractmethod
    def save(self, pins: Pins, *, if_match_sha256: str | None = None) -> None:
        """整表原子替换写。

        `if_match_sha256`（R2 条件写）：替换前的旧表指纹必须与期望一致。
        FS 后端按 `pins.json` 原始字节的 sha256 判定；SQLite 后端按 `Pins.digest()`
        （规范字节摘要）判定——两侧口径都是「调用方读到的旧表」，不混用。
        """

    def add(
        self,
        target: PinTarget,
        *,
        reason: str = "",
        added_at: str | None = None,
    ) -> Pins:
        pins = self.load().add(target, reason=reason, added_at=added_at)
        self.save(pins)
        return pins

    def remove(self, kind: str, target_id: str) -> Pins:
        pins = self.load().remove(kind, target_id)
        self.save(pins)
        return pins

    def list(self, kind: str | None = None) -> tuple[PinEntry, ...]:
        pins = self.load()
        return pins.entries if kind is None else pins.of_kind(kind)


__all__ = [
    "E_PINS_INVALID",
    "E_PIN_CONFLICT",
    "E_PIN_NOT_FOUND",
    "PINS_SCHEMA",
    "TARGET_KINDS",
    "TARGET_OBJECT",
    "TARGET_SNAPSHOT",
    "PinConflict",
    "PinEntry",
    "PinError",
    "PinNotFound",
    "PinStore",
    "PinTarget",
    "Pins",
    "PinsInvalid",
    "utc_now",
]

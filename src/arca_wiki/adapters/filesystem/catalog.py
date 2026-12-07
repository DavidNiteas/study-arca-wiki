"""校验目录缓存：`.wiki/catalog.json` 的读取、比对、写回。

**它是什么**：每个受管文件一行 `{path, size, mtime_ns, sha256, verified_at}`。
读侧做全量校验时先 `stat` 目标：`(size, mtime_ns)` 与目录一致 → 直接信任目录里的
`sha256`（跳过读字节 + 哈希）；任一项不同 → 读文件、重算哈希、更新目录。

**口径诚实（铁律 6）**：stat 缓存**不是**无损证明——mtime 理论上可以伪造。所以：

- 命中项在回执里标 `file_verify=mode:catalog`，并给出 `hash_at` 窗口
  （最旧/最新的真实哈希时间，见 `Catalog.summary`），而不是假装「刚刚验证过」；
- 一致性等级用现有词表（`mixed`）表达，本缓存不升级任何等级；
- `--deep` / `SA_DEEP_VERIFY=1` 强制全量重哈希（逃生门），那次结果标 `mode:full`。

**失效与自愈**：目录损坏 / schema 不对 / 非法条目 → 整份当不存在（`status=unusable`），
退回全量校验并在本轮结束重建，**不报错阻断**。首次运行（无目录）同样全量建。

**写入纪律**：`.wiki/catalog.json` 是派生缓存，不是 Space 语义内容；写回是尽力而为
（失败只影响下一次速度，不影响正确性），且**内容不变就不写**（保持「读不改盘」的可观察
性质：暖目录上的只读扫描不会触碰任何字节）。

"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from ... import fsops

CATALOG_NAME = "catalog.json"
CATALOG_SCHEMA = "wiki-catalog/v1"
#: 目录文件的 Space 相对路径（逻辑 POSIX 形态）
CATALOG_REL = f".wiki/{CATALOG_NAME}"

#: 单条目字段（写盘形态；`verified_at` = 该 sha256 实际算出的时刻，UTC ISO-8601）
_ENTRY_KEYS = ("path", "size", "mtime_ns", "sha256", "verified_at")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class CatalogEntry:
    path: str
    size: int
    mtime_ns: int
    sha256: str
    verified_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "sha256": self.sha256,
            "verified_at": self.verified_at,
        }


def _entry_facts(entry: CatalogEntry) -> tuple[Any, ...]:
    """语义事实（排除 `verified_at` 时间戳）。"""

    return (entry.path, entry.size, entry.mtime_ns, entry.sha256)


@dataclass
class Catalog:
    """一份目录缓存。`status` 如实描述来源：absent / ok / unusable（损坏后退化）。"""

    entries: dict[str, CatalogEntry] = field(default_factory=dict)
    status: str = "absent"
    reason: str = ""
    dirty: bool = False

    # -- 查询 / 记录 -------------------------------------------------------
    def lookup(self, relative: str, info: os.stat_result) -> str | None:
        """`(size, mtime_ns)` 与目录一致 → 返回可信的 sha256；否则 `None`。"""

        entry = self.entries.get(relative)
        if entry is None:
            return None
        if entry.size != int(info.st_size) or entry.mtime_ns != int(
            getattr(info, "st_mtime_ns", 0)
        ):
            return None
        return entry.sha256 or None

    def record(
        self,
        relative: str,
        info: os.stat_result,
        sha256: str,
        *,
        verified_at: str | None = None,
    ) -> bool:
        """记一条观察事实；返回是否改变了目录内容（用于决定是否写回）。

        语义比较**排除 `verified_at`**：它是「这个 sha 是什么时候算出来的」，
        不是内容事实。no-op save 跨 UTC 秒边界时，只有时间戳变化不得把目录判脏
        （否则只读扫描会偶发重写、造成 flake）。
        """

        entry = CatalogEntry(
            path=relative,
            size=int(info.st_size),
            mtime_ns=int(getattr(info, "st_mtime_ns", 0)),
            sha256=sha256,
            verified_at=verified_at or _now(),
        )
        current = self.entries.get(relative)
        if current is not None and _entry_facts(current) == _entry_facts(entry):
            return False
        self.entries[relative] = entry
        self.dirty = True
        return True

    def forget(self, relative: str) -> None:
        if relative in self.entries:
            del self.entries[relative]
            self.dirty = True

    # -- 报告 --------------------------------------------------------------
    def hash_at(self, touched: set[str] | None = None) -> dict[str, str | None]:
        """真实算出哈希的时间窗口（命中项 `verified_at` 的最旧/最新）。

        命中意味着「sha256 是那时算的，之后只核对了 stat」——这就是 `hash-at T` 的口径。
        `touched` 非空时只统计本轮真正用到的条目（避免把未读取的旧条目算进窗口）。
        """

        stamps = sorted(
            {
                entry.verified_at
                for path, entry in self.entries.items()
                if entry.verified_at and (touched is None or path in touched)
            }
        )
        return {
            "oldest": stamps[0] if stamps else None,
            "newest": stamps[-1] if stamps else None,
        }

    def summary(
        self,
        *,
        mode: str,
        hits: int,
        hashed: int,
        touched: set[str] | None = None,
    ) -> dict[str, Any]:
        """回执摘要（`LoadResult.file_verify` / `SaveResult.file_verify` 共用）。"""

        return {
            "mode": mode,
            "hits": hits,
            "hashed": hashed,
            "catalog": self.status,
            "hash_at": self.hash_at(touched),
            "note": (
                "stat 命中项信任目录记录的 sha256（不是无损证明：mtime 可伪造）；"
                "用 --deep 或 SA_DEEP_VERIFY=1 强制全量重哈希"
                if mode in ("catalog", "incremental")
                else ""
            ),
        }

    # -- 序列化 ------------------------------------------------------------
    def to_bytes(self) -> bytes:
        payload = {
            "schema": CATALOG_SCHEMA,
            "note": (
                "派生校验缓存（stat → sha256）。不是 Space 语义内容；损坏可安全删除，"
                "下一次全量校验会重建。hash-at 见各条目 verified_at。"
            ),
            "entries": [
                entry.to_dict() for entry in sorted(self.entries.values(), key=lambda item: item.path)
            ],
        }
        return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def load_catalog(root: str) -> Catalog:
    """读目录缓存。**任何**异常都退化为空目录（`status=unusable`），绝不阻断读取。"""

    try:
        raw = fsops.read_guarded(root, CATALOG_REL).data
    except fsops.PathGuardError as exc:
        if exc.code == fsops.E_PATH_MISSING:
            return Catalog(status="absent")
        return Catalog(status="unusable", reason=exc.code)

    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, Mapping) or data.get("schema") != CATALOG_SCHEMA:
            raise ValueError("schema")
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, list):
            raise ValueError("entries")
        entries: dict[str, CatalogEntry] = {}
        for item in raw_entries:
            if not isinstance(item, Mapping):
                raise ValueError("entry")
            path = item.get("path")
            sha = item.get("sha256")
            if not isinstance(path, str) or not path:
                raise ValueError("path")
            if not isinstance(sha, str) or len(sha) != 64:
                raise ValueError("sha256")
            entries[path] = CatalogEntry(
                path=path,
                size=int(item.get("size") or 0),
                mtime_ns=int(item.get("mtime_ns") or 0),
                sha256=sha,
                verified_at=str(item.get("verified_at") or ""),
            )
    except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        # 损坏 = 没有缓存：退回全量校验并在本轮重建（不报错阻断）
        return Catalog(status="unusable", reason="invalid_catalog")

    return Catalog(entries=entries, status="ok")


def write_catalog(root: str, catalog: Catalog) -> str:
    """把目录写回 `.wiki/catalog.json`（尽力而为，内容相同则不写）。

    返回 `written` / `unchanged` / `failed` / `skipped`（没有变化且没有新条目）。
    写失败**不影响**本次 load/save 的结果——缓存是加速器，不是正确性前提。
    """

    if not catalog.entries:
        return "skipped"
    payload = catalog.to_bytes()
    try:
        existing = fsops.read_guarded(root, CATALOG_REL).data
    except fsops.PathGuardError:
        existing = None
    if existing == payload:
        return "unchanged"
    try:
        fsops.write_guarded(root, CATALOG_REL, payload)
    except (fsops.PathGuardError, OSError):
        return "failed"
    return "written"

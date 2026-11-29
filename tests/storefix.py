"""P1.4 store 测试夹具：**对接口面造状态**，不手改内部结构。

设计原则（与 P1.3 的 `fsfix.py` 同精神）：

- 破坏性用例（损坏对象、半行、截断）用**显式命名的注入入口**，不靠 monkeypatch 私有字段；
- 「崩溃」= 在某个可注入点抛异常，然后**新建一个 store 对象**（模拟进程重启），
  断言状态可判定（是旧版还是新版，而不是半吊子）；
- 内存实现（`MemoryCas` / `MemoryLedger` / `MemoryTrash`）只用于**语义**用例；
  物理用例一律走 `FilesystemStore`。
"""

from __future__ import annotations

import hashlib
import pathlib
from typing import Iterable

from arca_wiki import store as S

DAY = "2026-01-01"


# ---------------------------------------------------------------------------
# store 构造与快照
# ---------------------------------------------------------------------------


def make_store(tmp_path) -> S.FilesystemStore:
    return S.FilesystemStore.open(pathlib.Path(tmp_path)).create()


def payload_for(store: S.CasStore, data: bytes) -> S.RecoveryPayload:
    """单对象载荷：`snapshot_document` = data 的摘要，`objects` 为空（便于一对一核对）。"""

    return S.RecoveryPayload(snapshot_document=store.put(data), objects=())


def add_snapshot(
    store,
    snap_id: str,
    *,
    body: bytes | None = None,
    label: str = "",
    trigger: str = "manual",
    parent: str | None = None,
) -> tuple[S.SnapshotRecord, frozenset[str]]:
    """追加一条快照，返回 (记录, 该快照引用的摘要集)。"""

    data = body if body is not None else f"body:{snap_id}".encode("utf-8")
    payload = payload_for(store.cas, data)
    record = store.ledger.append_snapshot(
        snap_id=snap_id,
        label=label or snap_id,
        trigger=trigger,
        semantic_hash=payload.snapshot_document,
        recovery_payload=payload,
        parent=parent,
    )
    return record, payload.digests()


def digests_of(record: S.SnapshotRecord) -> frozenset[str]:
    return record.recovery_payload.digests()


def pin_object(store, digest: str, *, reason: str = "keep") -> S.Pins:
    return store.pins.add(S.PinTarget(S.TARGET_OBJECT, digest), reason=reason, added_at=DAY)


def pin_snapshot(store, snap_id: str, *, reason: str = "keep") -> S.Pins:
    return store.pins.add(S.PinTarget(S.TARGET_SNAPSHOT, snap_id), reason=reason, added_at=DAY)


# ---------------------------------------------------------------------------
# 四类根的标准场景（GC 用例共用；一张图覆盖四类根 + 两个孤儿）
# ---------------------------------------------------------------------------


class RootScenario:
    """四类根各自**独立**保护一个对象的标准场景。

    ```text
    s1{A}  s2{B}  s3{C}  s4{D}  s5{}  s6{E}
    pin snapshot s2   → B 只由 ② pin_snapshot 保护
    pin object   X    → X 只由 ③ pin_object 保护
    fold [1..2] → s3  → A 被折叠（孤儿候选）
    fold [3..4] → s5  → s3 变成"老终态"；C 只由 ④ compress_terminal 保护
                        D 被折叠（孤儿候选）
    活跃链 = s5, s6    → E 只由 ① ledger_active 保护
    ```

    `s5` 的 body 为空串载荷之外的内容（用 `b"terminal"`），但它的摘要也被 ④ 保护——
    因此按「摘要集合」断言时只看 A/B/C/D/E/X 六个显式对象。
    """

    def __init__(self, store: S.FilesystemStore) -> None:
        self.store = store
        self.s1, self.d1 = add_snapshot(store, "s1", body=b"payload-A")
        self.s2, self.d2 = add_snapshot(store, "s2", body=b"payload-B")
        self.s3, self.d3 = add_snapshot(store, "s3", body=b"payload-C")
        self.s4, self.d4 = add_snapshot(store, "s4", body=b"payload-D")
        self.s5, self.d5 = add_snapshot(store, "s5", body=b"payload-terminal")
        self.s6, self.d6 = add_snapshot(store, "s6", body=b"payload-E")
        pin_snapshot(store, "s2")
        self.x = store.cas.put(b"pinned-object")
        pin_object(store, self.x)
        store.ledger.append_compress(from_seq=self.s1.seq, to_seq=self.s2.seq, folded_into="s3")
        store.ledger.append_compress(from_seq=self.s3.seq, to_seq=self.s4.seq, folded_into="s5")

    @property
    def A(self) -> str:
        return next(iter(self.d1))

    @property
    def B(self) -> str:
        return next(iter(self.d2))

    @property
    def C(self) -> str:
        return next(iter(self.d3))

    @property
    def D(self) -> str:
        return next(iter(self.d4))

    @property
    def E(self) -> str:
        return next(iter(self.d6))

    @property
    def X(self) -> str:
        return self.x


# ---------------------------------------------------------------------------
# 流
# ---------------------------------------------------------------------------


class ChunkReader:
    """记录「每次要了多少字节」的只读流：证明 `put_stream` 没有整块吞。"""

    def __init__(self, data: bytes, *, chunk_size: int = 64 * 1024) -> None:
        self._data = memoryview(data)
        self._pos = 0
        self._chunk = chunk_size
        self.read_calls = 0
        self.max_request = 0
        self.served = 0

    def read(self, size: int = -1) -> bytes:
        self.read_calls += 1
        self.max_request = max(self.max_request, size if size and size > 0 else len(self._data))
        take = self._chunk if size is None or size < 0 else min(size, self._chunk)
        chunk = self._data[self._pos : self._pos + take].tobytes()
        self._pos += len(chunk)
        self.served += len(chunk)
        return chunk


class ExplodingStream:
    """读到第 `fail_after` 字节就炸的流（模拟中途掉线/磁盘满）。"""

    def __init__(self, data: bytes, *, fail_after: int) -> None:
        self._data = data
        self._fail_after = fail_after
        self._served = 0

    def read(self, size: int = -1) -> bytes:
        if self._served >= self._fail_after:
            raise OSError("simulated read failure")
        take = min(size if size and size > 0 else self._fail_after, self._fail_after - self._served)
        chunk = self._data[self._served : self._served + take]
        self._served += len(chunk)
        return chunk


class TextStream:
    def read(self, size: int = -1) -> str:  # pragma: no cover - 类型错误用例
        return "not bytes"


# ---------------------------------------------------------------------------
# trash（语义用例）
# ---------------------------------------------------------------------------


class MemoryTrash(S.GcTrash):
    """内存 trash（语义用例）：`remove` 钩子让「对象真的从池子消失」这个物理事实可复现。

    FS 的 trash（`.wiki/trash/<date>/`）在 `test_store_fs.py` / `test_store_crash.py` 覆盖。
    """

    def __init__(self, *, day: str = DAY, remove=None, fail_on: str | None = None) -> None:
        self.day = day
        self.entries_by_day: dict[str, list[str]] = {}
        self.fail_on = fail_on
        self._remove = remove

    def sink(self, orphan: S.Orphan) -> str:
        if self.fail_on == orphan.digest:
            raise OSError(f"simulated trash failure: {orphan.digest}")
        if self._remove is not None:
            self._remove(orphan.digest)
        ids = self.entries_by_day.setdefault(self.day, [])
        ids.append(orphan.digest)
        return f"{self.day}/{orphan.digest}"

    def entries(self, day: str | None = None) -> tuple[str, ...]:
        days = (day,) if day else tuple(sorted(self.entries_by_day))
        found: list[str] = []
        for current in days:
            found.extend(f"{current}/{digest}" for digest in self.entries_by_day.get(current, ()))
        return tuple(found)

    def dates(self) -> tuple[str, ...]:
        return tuple(sorted(self.entries_by_day))

    def purge(self, day: str | None = None) -> tuple[str, ...]:
        removed = self.entries(day)
        if day:
            self.entries_by_day.pop(day, None)
        else:
            self.entries_by_day.clear()
        return removed


def remove_object(store, digest: str) -> None:
    """物理删掉池里的一个对象（模拟 trash 已把它搬走）；测试专用。"""

    import os

    path = os.path.join(store.layout.objects_dir, *store.layout.object_relative(digest).split("/"))
    os.unlink(path)


def scanner(store: S.FilesystemStore, trash=None) -> S.GcScanner:
    return S.GcScanner(
        cas=store.cas,
        ledger=store.ledger,
        pins=store.pins,
        trash=trash if trash is not None else store.trash,
    )


# ---------------------------------------------------------------------------
# 杂项
# ---------------------------------------------------------------------------


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_bytes(path) -> bytes:
    return pathlib.Path(path).read_bytes()


def readable_text(path) -> str:
    return pathlib.Path(path).read_text(encoding="utf-8")


def walk_files(root) -> list[str]:
    """目录下全部文件的相对 posix 路径（卫生检查：不该有 .wiki 之外的写入）。"""

    base = pathlib.Path(root)
    return sorted(
        entry.relative_to(base).as_posix() for entry in base.rglob("*") if entry.is_file()
    )


def digest_with_prefix(prefix: str, *, limit: int = 300_000) -> tuple[bytes, str]:
    """找一个 sha256 以 `prefix` 开头的字节串（分片路径用例需要指定前缀）。"""

    for index in range(limit):
        data = f"seed-{index}".encode("utf-8")
        digest = sha256(data)
        if digest.startswith(prefix):
            return data, digest
    raise AssertionError(f"找不到以 {prefix} 开头的摘要")


def make_junction(link, target) -> bool:
    """建 Windows junction（失败返回 False，由用例 skip）。"""

    import subprocess

    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and pathlib.Path(link).exists()

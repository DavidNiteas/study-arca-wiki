"""CAS（内容寻址对象池）接口 —— **后端无关**（01 §2.5 决策 2）。

链基座三件套的第二件：对象按 `sha256` 存储，读 = 给出摘要取字节，写 = 相同内容天然幂等。
各后端原生实现：FS = `.wiki/objects/` 两级分片（`store/fs_impl.py`），SQLite = `blobs` 表
（P1.9），MongoDB = GridFS。**接口只承诺 sha256 寻址与幂等**，不承诺任何目录结构。

契约（探针逐条测，见 `tests/test_cas.py`）：

| 方法 | 语义 |
|---|---|
| `put(data)` | 返回 64 位小写 hex 摘要；同内容已存在 → **no-op**（幂等），绝不改写既有对象 |
| `put_stream(stream)` | 边读边写边算摘要（大文件不整块进内存）；返回摘要 |
| `get(digest, verify=True)` | 缺失 → `ObjectMissing`（`object_missing`）；`verify=True` 时重算摘要，不符 → `ObjectCorrupt` |
| `exists(digest)` / `size(digest)` | 便宜的存在性/大小判断（不读内容） |
| `verify(digest)` | 显式重算比对，不符 → `ObjectCorrupt`（`object_corrupt`），返回摘要 |
| `inventory()` | 对象清单 + 非规整残留（GC `scan` 用；残留只报告，不自动删） |

**显式版本法**：本模块没有任何定时器、阈值、后台任务——`put` 只在被调用时发生。

`MemoryCas` 是**接口参考实现**（不是测试随手写的替身）：P1.9 的 SQLite 后端要与它跑同一组
契约用例。它同时是「store 模块不认识文件系统」的证明——`cas.py` 只 import stdlib。
"""

from __future__ import annotations

import abc
import hashlib
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import BinaryIO, Iterable, Mapping

#: 唯一支持的摘要算法（改算法 = 改链语义，须先改 01 §2.5）
CAS_ALGORITHM = "sha256"

#: 摘要的十六进制长度
DIGEST_HEX_LENGTH = 64

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")

# ---------------------------------------------------------------------------
# 错误码（P1.6 映射为 forge 词表；细节码沿用 P1.3 的 `E_*`/回执码双层做法）
# ---------------------------------------------------------------------------

E_INVALID_DIGEST = "invalid_digest"
E_OBJECT_MISSING = "object_missing"
E_OBJECT_CORRUPT = "object_corrupt"
E_OBJECT_WRITE = "object_write_failed"
E_OBJECT_UNREADABLE = "object_unreadable"


class CasError(Exception):
    """CAS 层错误基类。`code` 是细粒度错误码，`digest` 是相关摘要（若有）。"""

    code = "cas_error"

    def __init__(self, message: str, *, code: str | None = None, digest: str = "") -> None:
        if code is not None:
            self.code = code
        self.message = message
        self.digest = digest
        super().__init__(f"{self.code}: {message}")


class InvalidDigest(CasError, ValueError):
    """摘要形状非法（非 64 位小写 hex）。"""

    code = E_INVALID_DIGEST


class ObjectMissing(CasError, KeyError):
    """对象不存在——**缺失是事实，不是损坏**（`object_missing`）。"""

    code = E_OBJECT_MISSING


class ObjectCorrupt(CasError):
    """对象字节重算后与寻址摘要不符（`object_corrupt`）。"""

    code = E_OBJECT_CORRUPT


class ObjectWriteFailed(CasError):
    """写入失败（含路径防护拒绝的映射）。"""

    code = E_OBJECT_WRITE


# ---------------------------------------------------------------------------
# 摘要原语
# ---------------------------------------------------------------------------


def is_digest(value: object) -> bool:
    """是否是合法摘要（64 位小写 hex）。"""

    return isinstance(value, str) and _DIGEST_RE.match(value) is not None


def require_digest(value: object) -> str:
    """校验并返回摘要；非法即抛 `InvalidDigest`。"""

    if not is_digest(value):
        raise InvalidDigest(f"摘要必须是 {DIGEST_HEX_LENGTH} 位小写 hex：{value!r}", digest=str(value))
    return str(value)


def digest_of(data: bytes) -> str:
    """字节 → sha256 摘要（hex）。"""

    return hashlib.sha256(data).hexdigest()


def digest_stream(stream: BinaryIO, *, chunk_size: int = 1 << 20) -> tuple[str, int]:
    """只算摘要与长度、不落盘的流式读取（调用方需要预判大小时用）。"""

    if chunk_size <= 0:
        raise ValueError("chunk_size 必须为正")
    hasher = hashlib.sha256()
    total = 0
    while True:
        chunk = stream.read(chunk_size)
        if not chunk:
            break
        if not isinstance(chunk, (bytes, bytearray)):  # 文本流不接受
            raise CasError("流必须返回 bytes", code=E_OBJECT_WRITE)
        hasher.update(chunk)
        total += len(chunk)
    return hasher.hexdigest(), total


# ---------------------------------------------------------------------------
# 清单
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CasInventory:
    """对象池清单。`objects` = 摘要 → 字节数；`residue` = 非规整残留（相对路径）。"""

    objects: Mapping[str, int] = field(default_factory=dict)
    residue: tuple[str, ...] = ()

    @property
    def total_bytes(self) -> int:
        return sum(self.objects.values())

    def __len__(self) -> int:
        return len(self.objects)

    def __iter__(self) -> Iterable[str]:
        return iter(self.objects)


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------


class CasStore(abc.ABC):
    """内容寻址对象池接口。实现方只承诺本文件顶部表格里的语义。"""

    @abc.abstractmethod
    def put(self, data: bytes, *, verify_existing: bool = False) -> str:
        """写入字节，返回摘要；同内容已存在即 **no-op**（幂等）。

        `verify_existing=True`：已存在时先重算比对，**损坏则覆盖修复**（显式自愈入口）。
        默认 False 是有意的——`put` 是热路径，逐个重算摘要等于把 CAS 变成全量校验器。
        """

    @abc.abstractmethod
    def put_stream(self, stream: BinaryIO, *, chunk_size: int = 1 << 20) -> str:
        """流式写入（边读边算摘要）。"""

    @abc.abstractmethod
    def get(self, digest: str, *, verify: bool = True) -> bytes:
        """按摘要取字节；缺失 → `ObjectMissing`。"""

    @abc.abstractmethod
    def copy_out(
        self,
        digest: str,
        target: str,
        *,
        chunk_size: int = 1 << 20,
        verify: bool = True,
    ) -> int:
        """把对象字节**分块**写到目标路径（大文件不整块进内存）；返回字节数。

        契约（P1.4-D-13）：

        - 目标取用户给定路径，FS 后端必须让目标经 `fsops` 防护；
        - 写入走同目录暂存 + 发布，失败不留半个文件；
        - `verify=True` 时边写边重算摘要，不符 → `ObjectCorrupt`（不发布）。
        """

    @abc.abstractmethod
    def exists(self, digest: str) -> bool:
        """对象是否存在（不读内容）。"""

    @abc.abstractmethod
    def size(self, digest: str) -> int:
        """对象字节数；缺失 → `ObjectMissing`。"""

    @abc.abstractmethod
    def verify(self, digest: str) -> str:
        """重算摘要比对；不符 → `ObjectCorrupt`。返回摘要。"""

    @abc.abstractmethod
    def inventory(self) -> CasInventory:
        """对象清单（GC 扫描用）。"""

    def __contains__(self, digest: object) -> bool:
        return is_digest(digest) and self.exists(str(digest))


# ---------------------------------------------------------------------------
# 接口参考实现（契约测试 / 未来后端对齐基准）
# ---------------------------------------------------------------------------


class MemoryCas(CasStore):
    """内存 CAS：与 FS/SQLite 后端跑同一组契约用例。

    刻意**不提供**任何「直接改字典」的公开入口——测试要造损坏对象时用
    `MemoryCas.inject(digest, data)`（名字本身就是「这是注入，不是正常路径」）。
    """

    def __init__(self, initial: Mapping[str, bytes] | None = None) -> None:
        self._objects: dict[str, bytes] = {}
        for digest, data in (initial or {}).items():
            self._objects[require_digest(digest)] = bytes(data)
        self.write_count = 0

    # -- 契约面 ------------------------------------------------------------

    def put(self, data: bytes, *, verify_existing: bool = False) -> str:
        if not isinstance(data, (bytes, bytearray)):
            raise CasError("put 只接受 bytes", code=E_OBJECT_WRITE)
        payload = bytes(data)
        digest = digest_of(payload)
        if digest in self._objects:
            if verify_existing and digest_of(self._objects[digest]) != digest:
                self._objects[digest] = payload  # 显式自愈
            return digest
        self._objects[digest] = payload
        self.write_count += 1
        return digest

    def put_stream(self, stream: BinaryIO, *, chunk_size: int = 1 << 20) -> str:
        if chunk_size <= 0:
            raise CasError("chunk_size 必须为正", code=E_OBJECT_WRITE)
        hasher = hashlib.sha256()
        chunks: list[bytes] = []
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise CasError("流必须返回 bytes", code=E_OBJECT_WRITE)
            chunk = bytes(chunk)
            hasher.update(chunk)
            chunks.append(chunk)
        digest = hasher.hexdigest()
        if digest not in self._objects:
            self._objects[digest] = b"".join(chunks)
            self.write_count += 1
        return digest

    def get(self, digest: str, *, verify: bool = True) -> bytes:
        digest = require_digest(digest)
        try:
            data = self._objects[digest]
        except KeyError:
            raise ObjectMissing(f"对象不存在：{digest}", digest=digest) from None
        if verify and digest_of(data) != digest:
            raise ObjectCorrupt(f"对象字节与摘要不符：{digest}", digest=digest)
        return data

    def copy_out(
        self,
        digest: str,
        target: str,
        *,
        chunk_size: int = 1 << 20,
        verify: bool = True,
    ) -> int:
        """参考实现：分块落盘（内存 CAS 没有目录域，因此没有路径防护；防护是 FS 后端的事）。"""

        if chunk_size <= 0:
            raise CasError("chunk_size 必须为正", code=E_OBJECT_WRITE)
        data = self.get(digest, verify=verify)
        directory = os.path.dirname(os.path.abspath(target)) or "."
        staging = os.path.join(directory, f".stage-copy-{secrets.token_hex(6)}")
        written = 0
        try:
            with open(staging, "xb") as handle:
                for offset in range(0, len(data), chunk_size):
                    chunk = data[offset : offset + chunk_size]
                    handle.write(chunk)
                    written += len(chunk)
            os.replace(staging, target)
        except BaseException:
            try:
                os.unlink(staging)
            except OSError:  # pragma: no cover - 暂存可能尚未创建
                pass
            raise
        return written

    def exists(self, digest: str) -> bool:
        return require_digest(digest) in self._objects

    def size(self, digest: str) -> int:
        digest = require_digest(digest)
        try:
            return len(self._objects[digest])
        except KeyError:
            raise ObjectMissing(f"对象不存在：{digest}", digest=digest) from None

    def verify(self, digest: str) -> str:
        digest = require_digest(digest)
        try:
            data = self._objects[digest]
        except KeyError:
            raise ObjectMissing(f"对象不存在：{digest}", digest=digest) from None
        if digest_of(data) != digest:
            raise ObjectCorrupt(f"对象字节与摘要不符：{digest}", digest=digest)
        return digest

    def inventory(self) -> CasInventory:
        return CasInventory(
            objects={digest: len(data) for digest, data in self._objects.items()},
            residue=(),
        )

    # -- 测试注入（不属于契约面） ------------------------------------------

    def inject(self, digest: str, data: bytes) -> None:
        """把一个**不合摘要**的字节塞进池子，用于损坏检测用例。"""

        self._objects[require_digest(digest)] = bytes(data)

    def drop(self, digest: str) -> None:
        """删除对象（模拟外部删除 / trash 之后的状态）。"""

        self._objects.pop(require_digest(digest), None)


__all__ = [
    "CAS_ALGORITHM",
    "DIGEST_HEX_LENGTH",
    "CasError",
    "CasInventory",
    "CasStore",
    "E_INVALID_DIGEST",
    "E_OBJECT_CORRUPT",
    "E_OBJECT_MISSING",
    "E_OBJECT_UNREADABLE",
    "E_OBJECT_WRITE",
    "InvalidDigest",
    "MemoryCas",
    "ObjectCorrupt",
    "ObjectMissing",
    "ObjectWriteFailed",
    "digest_of",
    "digest_stream",
    "is_digest",
    "require_digest",
]

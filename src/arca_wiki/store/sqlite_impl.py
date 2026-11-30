"""store 的 SQLite 实现（P1.9）：CAS 对象池 + 追加式账本 + pins。

为什么在 `store/` 而不是 `adapters/sqlite/`：这三个类是 store 接口
（`CasStore` / `Ledger` / `PinStore`）的实现，而铁律是 **adapters 与 store 互不 import**。
表形状放在共享内核 `arca_wiki.sqlite_schema`，两侧都只依赖它（与 `fsops` 同理）。

三条相对 FS 实现的差异（都已在 `docs/sqlite-backend.md` 登记）：

1. **CAS 是整块 BLOB**：`put_stream` 仍边读边算摘要，但落库是单个 BLOB（受
   `MAX_BLOB_BYTES` 限制）；`copy_out` 从库内字节分块写出，不做「读侧流式」
   的伪承诺（库内没有文件可流式读）。
2. **账本以 `line_bytes` 为准**：`snapshots` 表同时有便于查询的展开列，但 `read()`
   一律把 `line_bytes` 拼回 JSONL 交给同一个 `read_ledger`，避免两套读口径。
3. **半行容错不适用**：每次追加是 `BEGIN IMMEDIATE` 事务，行要么完整提交要么不存在；
   读侧仍保留 `read_ledger` 的诊断能力（防外部工具改表）。
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from typing import Any, BinaryIO

from .. import sqlite_schema
from .cas import (
    CasError,
    CasInventory,
    CasStore,
    E_OBJECT_WRITE,
    ObjectMissing,
    ObjectWriteFailed,
    digest_of,
    require_digest,
)
from .ledger import (
    E_REVISION_CONFLICT,
    SCOPE_FULL,
    CompressRecord,
    Ledger,
    LedgerRejected,
    PinEventRecord,
    RecoveryPayload,
    SnapshotRecord,
    build_compress_record,
    build_pin_event_record,
    build_snapshot_record,
    chain_view,
    encode_record,
    read_ledger,
)
from .pins import PinEntry, PinStore, PinTarget, Pins, PinsInvalid


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dump_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# CAS
# ---------------------------------------------------------------------------


class SqliteCas(CasStore):
    """`cas_blobs(sha256 PK, bytes BLOB, size)`：内容寻址，同内容幂等。"""

    def __init__(
        self,
        db_path: str,
        *,
        max_bytes: int = sqlite_schema.MAX_BLOB_BYTES,
    ) -> None:
        self.db_path = os.fspath(db_path)
        self.max_bytes = int(max_bytes)

    # -- 内部 --------------------------------------------------------------

    def _connect(self, *, create: bool) -> sqlite3.Connection:
        return sqlite_schema.connect(self.db_path, create=create)

    def _existing(self) -> sqlite3.Connection:
        if not os.path.isfile(self.db_path):
            raise ObjectMissing(f"CAS 库不存在：{self.db_path}")
        conn = self._connect(create=False)
        if not sqlite_schema.schema_present(conn):
            conn.close()
            raise ObjectMissing(f"CAS 库没有表结构：{self.db_path}")
        return conn

    def _check_size(self, size: int, digest: str) -> None:
        if size > self.max_bytes:
            raise ObjectWriteFailed(
                f"对象 {size}B 超过 BLOB 上限 {self.max_bytes}B（拒绝，不截断）",
                code=E_OBJECT_WRITE,
                digest=digest,
            )

    # -- 契约面 ------------------------------------------------------------

    def put(self, data: bytes, *, verify_existing: bool = False) -> str:
        if not isinstance(data, (bytes, bytearray)):
            raise CasError("put 只接受 bytes", code=E_OBJECT_WRITE)
        payload = bytes(data)
        digest = digest_of(payload)
        self._check_size(len(payload), digest)
        conn = self._connect(create=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT bytes FROM cas_blobs WHERE sha256 = ?", (digest,)
            ).fetchone()
            if row is not None:
                if verify_existing:
                    current = bytes(row["bytes"])
                    if len(current) != len(payload) or digest_of(current) != digest:
                        conn.execute(
                            "UPDATE cas_blobs SET bytes = ?, size = ? WHERE sha256 = ?",
                            (payload, len(payload), digest),
                        )
                conn.execute("COMMIT")
                return digest
            conn.execute(
                "INSERT INTO cas_blobs (sha256, bytes, size) VALUES (?, ?, ?)",
                (digest, payload, len(payload)),
            )
            conn.execute("COMMIT")
            return digest
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover - 连接可能已失效
                pass
            raise
        finally:
            conn.close()

    def put_stream(self, stream: BinaryIO, *, chunk_size: int = 1 << 20) -> str:
        if chunk_size <= 0:
            raise CasError("chunk_size 必须为正", code=E_OBJECT_WRITE)
        hasher = hashlib.sha256()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = stream.read(chunk_size)
            if not chunk:
                break
            if not isinstance(chunk, (bytes, bytearray)):
                raise CasError("流必须返回 bytes", code=E_OBJECT_WRITE)
            data = bytes(chunk)
            total += len(data)
            if total > self.max_bytes:
                raise ObjectWriteFailed(
                    f"流式对象超过 BLOB 上限 {self.max_bytes}B（拒绝，不截断）",
                    code=E_OBJECT_WRITE,
                )
            hasher.update(data)
            chunks.append(data)
        return self.put(b"".join(chunks))

    def get(self, digest: str, *, verify: bool = True) -> bytes:
        digest = require_digest(digest)
        conn = self._existing()
        try:
            row = conn.execute(
                "SELECT bytes FROM cas_blobs WHERE sha256 = ?", (digest,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ObjectMissing(f"对象不存在：{digest}", digest=digest)
        payload = bytes(row["bytes"])
        if verify and digest_of(payload) != digest:
            raise CasError(f"对象字节与摘要不符：{digest}", code="object_corrupt", digest=digest)
        return payload

    def copy_out(
        self,
        digest: str,
        target: str,
        *,
        chunk_size: int = 1 << 20,
        verify: bool = True,
    ) -> int:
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
        digest = require_digest(digest)
        if not os.path.isfile(self.db_path):
            return False
        conn = sqlite_schema.connect(self.db_path)
        try:
            if not sqlite_schema.schema_present(conn):
                return False
            row = conn.execute(
                "SELECT 1 FROM cas_blobs WHERE sha256 = ?", (digest,)
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def size(self, digest: str) -> int:
        digest = require_digest(digest)
        conn = self._existing()
        try:
            row = conn.execute(
                "SELECT size FROM cas_blobs WHERE sha256 = ?", (digest,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise ObjectMissing(f"对象不存在：{digest}", digest=digest)
        return int(row["size"])

    def verify(self, digest: str) -> str:
        digest = require_digest(digest)
        payload = self.get(digest, verify=False)
        if digest_of(payload) != digest:
            raise CasError(
                f"对象字节与摘要不符：{digest}", code="object_corrupt", digest=digest
            )
        return digest

    def inventory(self) -> CasInventory:
        if not os.path.isfile(self.db_path):
            return CasInventory({}, ())
        conn = sqlite_schema.connect(self.db_path)
        try:
            if not sqlite_schema.schema_present(conn):
                return CasInventory({}, ())
            objects = {
                str(row["sha256"]): int(row["size"])
                for row in conn.execute("SELECT sha256, size FROM cas_blobs ORDER BY sha256")
            }
        finally:
            conn.close()
        return CasInventory(objects=objects, residue=())

    def verify_all(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        ok: list[str] = []
        bad: list[str] = []
        for digest in sorted(self.inventory().objects):
            try:
                self.verify(digest)
            except CasError:
                bad.append(digest)
            else:
                ok.append(digest)
        return tuple(ok), tuple(bad)

    # -- 测试注入（不属于契约面） ------------------------------------------

    def inject(self, digest: str, data: bytes) -> None:
        """把**不合摘要**的字节塞进池子（损坏检测用例）。"""

        digest = require_digest(digest)
        conn = self._connect(create=True)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT OR REPLACE INTO cas_blobs (sha256, bytes, size) VALUES (?, ?, ?)",
                (digest, bytes(data), len(data)),
            )
            conn.execute("COMMIT")
        finally:
            conn.close()

    def drop(self, digest: str) -> None:
        digest = require_digest(digest)
        if not os.path.isfile(self.db_path):
            return
        conn = sqlite_schema.connect(self.db_path)
        try:
            conn.execute("DELETE FROM cas_blobs WHERE sha256 = ?", (digest,))
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------


class SqliteLedger(Ledger):
    """`snapshots` 表：只追加、不重写；`line_bytes` 是权威记录。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = os.fspath(db_path)

    def _connect(self) -> sqlite3.Connection:
        return sqlite_schema.connect(self.db_path, create=True)

    def _lines(self, conn: sqlite3.Connection) -> bytes:
        return b"".join(
            bytes(row["line_bytes"])
            for row in conn.execute("SELECT line_bytes FROM snapshots ORDER BY seq")
        )

    def read(self):
        conn = self._connect()
        try:
            return read_ledger(self._lines(conn))
        finally:
            conn.close()

    @property
    def data(self) -> bytes:
        conn = self._connect()
        try:
            return self._lines(conn)
        finally:
            conn.close()

    def _append(self, builder, *, if_match_sha256: str | None = None) -> Any:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            lines = self._lines(conn)
            if if_match_sha256 is not None:
                actual = hashlib.sha256(lines).hexdigest()
                if actual != if_match_sha256:
                    raise LedgerRejected(
                        f"账本条件写失败：期望 sha256 {if_match_sha256[:12]}…，实际 {actual[:12]}…",
                        code=E_REVISION_CONFLICT,
                    )
            read = read_ledger(lines)
            record = builder(read, chain_view(read))
            self._insert(conn, record)
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover
                pass
            raise
        finally:
            conn.close()
        return record

    @staticmethod
    def _insert(conn: sqlite3.Connection, record: Any) -> None:
        snap_id = label = trigger = parent = semantic = recovery = None
        if isinstance(record, SnapshotRecord):
            snap_id = record.snap_id
            label = record.label
            trigger = record.trigger
            parent = record.parent
            semantic = record.semantic_hash
            recovery = _dump_json(record.recovery_payload.to_dict())
        conn.execute(
            "INSERT INTO snapshots (seq, snap_id, kind, label, trigger_json, parent, "
            "semantic_hash, recovery_payload_json, created_at, line_bytes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.seq,
                snap_id,
                record.kind,
                label,
                trigger,
                parent,
                semantic,
                recovery,
                _utc_now(),
                encode_record(record),
            ),
        )

    def append_snapshot(
        self,
        *,
        snap_id: str,
        label: str,
        trigger: str,
        semantic_hash: str,
        recovery_payload: RecoveryPayload,
        parent: str | None = None,
        scope: str = SCOPE_FULL,
        if_match_sha256: str | None = None,
    ) -> SnapshotRecord:
        return self._append(
            lambda read, view: build_snapshot_record(
                read,
                view,
                snap_id=snap_id,
                label=label,
                trigger=trigger,
                semantic_hash=semantic_hash,
                recovery_payload=recovery_payload,
                parent=parent,
                scope=scope,
            ),
            if_match_sha256=if_match_sha256,
        )

    def append_compress(
        self, *, from_seq: int, to_seq: int, folded_into: str
    ) -> CompressRecord:
        return self._append(
            lambda read, view: build_compress_record(
                read,
                view,
                from_seq=from_seq,
                to_seq=to_seq,
                folded_into=folded_into,
            )
        )

    def append_pin_event(
        self,
        *,
        action: str,
        target_kind: str,
        target_id: str,
        reason: str = "",
        if_match_sha256: str | None = None,
    ) -> PinEventRecord:
        return self._append(
            lambda read, view: build_pin_event_record(
                read,
                action=action,
                target_kind=target_kind,
                target_id=target_id,
                reason=reason,
            ),
            if_match_sha256=if_match_sha256,
        )


# ---------------------------------------------------------------------------
# pins
# ---------------------------------------------------------------------------


class SqlitePins(PinStore):
    """`pins` 表：整表替换写（事务内 DELETE + INSERT），集合语义。"""

    def __init__(self, db_path: str, *, space_id: str | None = None) -> None:
        self.db_path = os.fspath(db_path)
        self.space_id = space_id

    def _connect(self) -> sqlite3.Connection:
        return sqlite_schema.connect(self.db_path, create=True)

    def _scope(self, conn: sqlite3.Connection) -> str:
        if self.space_id is not None:
            return self.space_id
        row = conn.execute("SELECT space_id FROM spaces LIMIT 1").fetchone()
        return str(row["space_id"]) if row is not None else ""

    def load(self) -> Pins:
        conn = self._connect()
        try:
            return self._load(conn)
        finally:
            conn.close()

    def _load(self, conn: sqlite3.Connection) -> Pins:
        scope = self._scope(conn)
        rows = conn.execute(
            "SELECT target_kind, target_id, reason, added_at FROM pins "
            "WHERE space_id = ? ORDER BY rowid",
            (scope,),
        ).fetchall()
        entries = tuple(
            PinEntry(
                target=PinTarget(kind=str(row["target_kind"]), id=str(row["target_id"])),
                reason=str(row["reason"] or ""),
                added_at=str(row["added_at"] or ""),
            )
            for row in rows
        )
        return Pins(entries)

    def save(self, pins: Pins, *, if_match_sha256: str | None = None) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            scope = self._scope(conn)
            if if_match_sha256 is not None:
                current = self._load(conn).digest()
                if current != if_match_sha256:
                    raise PinsInvalid(
                        f"pins 条件写失败：期望指纹 {if_match_sha256[:12]}…，实际 {current[:12]}…",
                        code="revision_conflict",
                    )
            conn.execute("DELETE FROM pins WHERE space_id = ?", (scope,))
            for entry in pins.entries:
                conn.execute(
                    "INSERT INTO pins (space_id, target_kind, target_id, reason, added_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        scope,
                        entry.target.kind,
                        entry.target.id,
                        entry.reason,
                        entry.added_at,
                    ),
                )
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:  # pragma: no cover
                pass
            raise
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 门面（与 FilesystemStore 同形的最小组合）
# ---------------------------------------------------------------------------


class SqliteStore:
    """`cas` / `ledger` / `pins` 的组合门面；不拥有派生索引（P14-14 不落 SQLite 索引）。"""

    def __init__(self, db_path: str, *, space_id: str | None = None) -> None:
        self.path = os.fspath(db_path)
        self.cas = SqliteCas(self.path)
        self.ledger = SqliteLedger(self.path)
        self.pins = SqlitePins(self.path, space_id=space_id)

    @classmethod
    def open(cls, db_path: str) -> "SqliteStore":
        return cls(db_path)

    @classmethod
    def create(cls, db_path: str) -> "SqliteStore":
        conn = sqlite_schema.connect(db_path, create=True)
        conn.close()
        return cls(db_path)

    def head(self) -> SnapshotRecord | None:
        return self.ledger.head()

    def __repr__(self) -> str:  # pragma: no cover - 调试输出
        return f"SqliteStore({self.path!r})"


__all__ = [
    "SqliteCas",
    "SqliteLedger",
    "SqlitePins",
    "SqliteStore",
]

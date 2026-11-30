"""store 的文件系统实现（P1.4）。

落位（全部在 Space 根的 `.wiki/` 下）：

```text
.wiki/
├── objects/ab/cd/<64hex>      # CAS 对象池（两级分片；**不进 git**）
│   └── .staging/              # 流式写入暂存（同卷 ⇒ os.replace 可原子发布）
├── ledger.jsonl               # 追加式快照账本（**进 git**，文本域）
├── pins.json                  # pin 主表（**进 git**，文本域）
└── trash/<YYYY-MM-DD>/<64hex> # GC 回收暂存（30 天由调用方管理；**不进 git**）
```

三条纪律：

1. **一切写入走 `arca_wiki.fsops`**（P1.4 把 P1.3 的 `paths.py` 提升为共享内核）：
   对象/账本/pins/trash 的路径都要过 `resolve_inside` 的四段式防护，写路径一律
   「拒绝重解析点 + 拒绝硬链接 + 同卷暂存 + `os.replace` 发布」。
2. **不做目录 `fsync`**：Windows 打不开目录句柄（实测 `PermissionError`）。崩溃语义见
   `docs/store-crash-semantics.md`——承诺的是「文件内容 fsync + `os.replace` 原子可见 +
   依赖 NTFS 元数据日志」，不承诺掉电后目录项一定落盘。
3. **单写者**：库不声明并发写安全（01 §4 判断 1 的边界收窄）；账本靠 `O_APPEND`，
   对象发布靠「同内容幂等 + `os.replace`」——两个写者写同一摘要时后写者覆盖的是同字节。

`FilesystemStore` 是门面：`cas` / `ledger` / `pins` / `trash` / `gc` 各司其职，
`rebuild_index()` 证明「派生状态可以从三件套重建」（本批不做 SQLite 索引，只留性质）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, BinaryIO, Callable, Mapping

from .. import fsops
from . import gc as gc_module
from .cas import (
    CasError,
    CasInventory,
    CasStore,
    E_OBJECT_MISSING,
    E_OBJECT_UNREADABLE,
    E_OBJECT_WRITE,
    ObjectMissing,
    digest_of,
    require_digest,
)
from .ledger import (
    E_INVALID_RECORD,
    E_REVISION_CONFLICT,
    E_UNCOMMITTED_LINE,
    E_WRITE_FAILED,
    SCOPE_FULL,
    CompressRecord,
    Ledger,
    LedgerCorrupt,
    LedgerRead,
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
from .pins import (
    Pins,
    PinsInvalid,
    PinStore,
    PinTarget,
)

#: `.wiki` 目录名（与 P1.3 的 layout 同名，两边各自持有常量；物理文件名归适配器与 store 各一份）
WIKI_DIR = ".wiki"
OBJECTS_DIR = "objects"
STAGING_DIR = ".staging"
LEDGER_NAME = "ledger.jsonl"
PINS_NAME = "pins.json"
TRASH_DIR = "trash"

_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_SHARD_RE = re.compile(r"^[0-9a-f]{2}$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def utc_day() -> str:
    """今天的 UTC 日期（trash 目录名口径；与 federation pin 的 UTC 口径一致）。"""

    return datetime.now(timezone.utc).date().isoformat()

#: 账本/pins 相对 Space 根的路径（防护的 `value` 参数）
LEDGER_RELATIVE = f"{WIKI_DIR}/{LEDGER_NAME}"
PINS_RELATIVE = f"{WIKI_DIR}/{PINS_NAME}"


# ---------------------------------------------------------------------------
# 布局
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StoreLayout:
    """一个 Space 的 store 布局（所有路径都由 `root` 派生，不落第二份真相）。"""

    root: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", fsops.strip_long_prefix(str(self.root)))

    @classmethod
    def for_space(cls, root: Any) -> "StoreLayout":
        return cls(os.path.abspath(fsops.strip_long_prefix(str(root))))

    # -- 路径 --------------------------------------------------------------

    @property
    def wiki_dir(self) -> str:
        return os.path.join(self.root, WIKI_DIR)

    @property
    def objects_dir(self) -> str:
        return os.path.join(self.wiki_dir, OBJECTS_DIR)

    @property
    def staging_dir(self) -> str:
        return os.path.join(self.objects_dir, STAGING_DIR)

    @property
    def ledger_path(self) -> str:
        return os.path.join(self.wiki_dir, LEDGER_NAME)

    @property
    def pins_path(self) -> str:
        return os.path.join(self.wiki_dir, PINS_NAME)

    @property
    def trash_dir(self) -> str:
        return os.path.join(self.wiki_dir, TRASH_DIR)

    @staticmethod
    def object_relative(digest: str) -> str:
        """对象摘要 → 两级分片相对路径（`ab/cd/<64hex>`）。"""

        return f"{digest[0:2]}/{digest[2:4]}/{digest}"

    @staticmethod
    def trash_relative(day: str, digest: str) -> str:
        return fsops.join_relative(TRASH_DIR, day, digest)

    # -- 建目录 ------------------------------------------------------------

    def ensure(self) -> "StoreLayout":
        """建 `.wiki/` 与 `objects/`（幂等）。pins/ledger 文件按需创建。"""

        fsops.ensure_dir(self.wiki_dir)
        fsops.ensure_dir(self.objects_dir)
        return self


def _guard_code(exc: fsops.PathGuardError, default: str) -> str:
    return exc.code or default


# ---------------------------------------------------------------------------
# CAS：FS 实现
# ---------------------------------------------------------------------------


class FilesystemCas(CasStore):
    """`objects/` 两级分片对象池。路径全部由摘要派生（无用户输入），仍走防护。"""

    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout

    # -- 内部 --------------------------------------------------------------

    def _stat(self, digest: str) -> os.stat_result | None:
        rel = self.layout.object_relative(digest)
        if not os.path.isdir(fsops.to_api_path(self.layout.objects_dir)):
            return None
        try:
            guarded = fsops.resolve_inside(
                self.layout.objects_dir, rel, expect="any", may_be_missing=True
            )
        except fsops.PathGuardError as exc:
            if exc.code == fsops.E_PATH_MISSING:
                return None
            # 保留防护细节码（P13-10 双层码）：越界/重解析点不能退化成「读不到」
            raise CasError(exc.message, code=_guard_code(exc, E_OBJECT_UNREADABLE), digest=digest) from exc
        return guarded.stat

    def _target_for_write(self, digest: str) -> str:
        rel = self.layout.object_relative(digest)
        try:
            guarded = fsops.resolve_inside(
                self.layout.objects_dir, rel, writing=True, may_be_missing=True, expect="any"
            )
            fsops.ensure_dir(os.path.dirname(guarded.path))
            guarded = fsops.resolve_inside(
                self.layout.objects_dir, rel, writing=True, may_be_missing=True, expect="any"
            )
        except fsops.PathGuardError as exc:
            raise CasError(
                exc.message, code=_guard_code(exc, E_OBJECT_WRITE), digest=digest
            ) from exc
        return guarded.path

    # -- 契约面 ------------------------------------------------------------

    def put(self, data: bytes, *, verify_existing: bool = False) -> str:
        if not isinstance(data, (bytes, bytearray)):
            raise CasError("put 只接受 bytes", code=E_OBJECT_WRITE)
        payload = bytes(data)
        digest = digest_of(payload)
        self.layout.ensure()
        if self.exists(digest):
            if not verify_existing:
                return digest  # 幂等：同内容已存在即 no-op，绝不改写
            try:
                self.verify(digest)
                return digest
            except CasError:
                pass  # 损坏 → 落到下面的覆盖写入（显式自愈）
        target = self._target_for_write(digest)
        staging = fsops.stage_bytes(target, payload)
        try:
            fsops.publish_staged(staging, target)
        except BaseException as exc:
            fsops.remove_file(staging)  # 崩溃/拒绝都不留暂存残渣
            if isinstance(exc, fsops.PathGuardError):
                raise CasError(
                    exc.message, code=_guard_code(exc, E_OBJECT_WRITE), digest=digest
                ) from exc
            raise
        if self.size(digest) != len(payload):  # 发布后长度自检（不重算摘要，verify 显式做）
            raise CasError(f"发布后长度不符：{digest}", code=E_OBJECT_WRITE, digest=digest)
        return digest

    def put_stream(self, stream: BinaryIO, *, chunk_size: int = 1 << 20) -> str:
        if chunk_size <= 0:
            raise CasError("chunk_size 必须为正", code=E_OBJECT_WRITE)
        self.layout.ensure()
        staging, handle = fsops.open_staging(self.layout.staging_dir)
        hasher = hashlib.sha256()
        size = 0
        try:
            while True:
                chunk = stream.read(chunk_size)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    raise CasError("流必须返回 bytes", code=E_OBJECT_WRITE)
                chunk = bytes(chunk)
                handle.write(chunk)
                hasher.update(chunk)
                size += len(chunk)
            fsops.finish_staging(handle)
        except BaseException:
            if not handle.closed:
                handle.close()
            fsops.remove_file(staging)
            raise
        digest = hasher.hexdigest()
        if self.exists(digest):
            fsops.remove_file(staging)
            return digest
        target = self._target_for_write(digest)
        try:
            fsops.publish_staged(staging, target)
        except BaseException:
            fsops.remove_file(staging)
            raise
        if self.size(digest) != size:
            raise CasError(f"发布后长度不符：{digest}", code=E_OBJECT_WRITE, digest=digest)
        return digest

    def get(self, digest: str, *, verify: bool = True) -> bytes:
        digest = require_digest(digest)
        rel = self.layout.object_relative(digest)
        if not os.path.isdir(fsops.to_api_path(self.layout.objects_dir)):
            raise ObjectMissing(f"对象池不存在：.wiki/{OBJECTS_DIR}", digest=digest)
        try:
            payload = fsops.read_guarded(self.layout.objects_dir, rel).data
        except fsops.PathGuardError as exc:
            if exc.code == fsops.E_PATH_MISSING:
                raise ObjectMissing(f"对象不存在：{digest}", digest=digest) from exc
            raise CasError(exc.message, code=E_OBJECT_UNREADABLE, digest=digest) from exc
        if verify and digest_of(payload) != digest:
            raise CasError(
                f"对象字节与摘要不符：{digest}", code="object_corrupt", digest=digest
            )
        return payload

    def copy_out(
        self,
        digest: str,
        target: str,
        *,
        chunk_size: int = 1 << 20,
        verify: bool = True,
    ) -> int:
        """**读侧流式**：源对象分块读出、同目录暂存、`os.replace` 发布（P1.4-D-13）。

        目标路径经 `fsops` 防护：末段不得是重解析点/硬链接穿透，中间组件逐段审计；
        且**拒绝写进 `.wiki/objects/` 与 `.wiki/trash/`**——往字节域里塞副本等于制造
        非寻址字节，会让 CAS 清单与账本对不上。
        """

        digest = require_digest(digest)
        if chunk_size <= 0:
            raise CasError("chunk_size 必须为正", code=E_OBJECT_WRITE)
        rel = self.layout.object_relative(digest)
        if not os.path.isdir(fsops.to_api_path(self.layout.objects_dir)):
            raise ObjectMissing(f"对象池不存在：.wiki/{OBJECTS_DIR}", digest=digest)
        try:
            source = fsops.resolve_inside(self.layout.objects_dir, rel)
        except fsops.PathGuardError as exc:
            if exc.code == fsops.E_PATH_MISSING:
                raise ObjectMissing(f"对象不存在：{digest}", digest=digest) from exc
            raise CasError(exc.message, code=E_OBJECT_UNREADABLE, digest=digest) from exc

        destination = self._copy_target(target)
        directory = os.path.dirname(destination)
        staging, handle = fsops.open_staging(directory)
        hasher = hashlib.sha256()
        written = 0
        try:
            with open(fsops.to_api_path(source.path), "rb") as stream:
                while True:
                    chunk = stream.read(chunk_size)
                    if not chunk:
                        break
                    handle.write(chunk)
                    hasher.update(chunk)
                    written += len(chunk)
            fsops.finish_staging(handle)
        except BaseException:
            if not handle.closed:
                handle.close()
            fsops.remove_file(staging)
            raise
        if verify and hasher.hexdigest() != digest:
            fsops.remove_file(staging)
            raise CasError(f"对象字节与摘要不符：{digest}", code="object_corrupt", digest=digest)
        try:
            fsops.publish_staged(staging, destination)
        except BaseException:
            fsops.remove_file(staging)
            raise
        return written

    def _copy_target(self, target: str) -> str:
        """目标路径防护：拒绝字节域内部、拒绝重解析点/硬链接、父目录必须已存在。

        受管域比较走 `os.path.normcase`（P2-D）：Windows 路径不区分大小写，
        用原始字符串前缀比较会让 `.wiki\\OBJECTS\\x` 绕过检查写进对象池。
        """

        raw = os.path.abspath(fsops.strip_long_prefix(str(target)))
        raw_key = os.path.normcase(raw)
        for managed in (self.layout.objects_dir, self.layout.trash_dir):
            managed_key = os.path.normcase(os.path.abspath(managed))
            if raw_key == managed_key or raw_key.startswith(managed_key + os.sep):
                raise CasError(
                    f"目标落在受管字节域内（{{.wiki/objects, .wiki/trash}}），拒绝写入：{raw}",
                    code=E_OBJECT_WRITE,
                )
        parent = os.path.dirname(raw)
        if not os.path.isdir(fsops.to_api_path(parent)):
            raise CasError(f"目标父目录不存在：{parent}", code=E_OBJECT_WRITE)
        try:
            guarded = fsops.resolve_inside(
                parent, os.path.basename(raw), writing=True, may_be_missing=True, expect="any"
            )
        except fsops.PathGuardError as exc:
            raise CasError(exc.message, code=_guard_code(exc, E_OBJECT_WRITE)) from exc
        return guarded.path

    def exists(self, digest: str) -> bool:
        stat = self._stat(require_digest(digest))
        return stat is not None

    def size(self, digest: str) -> int:
        digest = require_digest(digest)
        stat = self._stat(digest)
        if stat is None:
            raise ObjectMissing(f"对象不存在：{digest}", digest=digest)
        return stat.st_size

    def verify(self, digest: str) -> str:
        digest = require_digest(digest)
        payload = self.get(digest, verify=False)
        if digest_of(payload) != digest:
            raise CasError(
                f"对象字节与摘要不符：{digest}", code="object_corrupt", digest=digest
            )
        return digest

    def inventory(self) -> CasInventory:
        objects: dict[str, int] = {}
        residue: list[str] = []
        if not os.path.isdir(fsops.to_api_path(self.layout.objects_dir)):
            return CasInventory({}, ())
        # D-5：`.wiki/.stage-*`（pins/ledger 的原子替换暂存）也算残留——扫描成本同阶，
        # 报出来比让它在目录里隐形更诚实。仍然**只报告不自动删**。
        if os.path.isdir(fsops.to_api_path(self.layout.wiki_dir)):
            for entry in fsops.iter_children(self.layout.wiki_dir):
                if entry.name.startswith(".stage"):
                    residue.append(entry.name)
        for shard in fsops.iter_children(self.layout.objects_dir):
            if not shard.is_dir(follow_symlinks=False):
                residue.append(shard.name)
                continue
            if shard.name == STAGING_DIR:
                # 流式写入的暂存残留（崩溃可能留下）：**报告但不自动删**——GC 只回收对象。
                for entry in fsops.iter_children(shard.path):
                    residue.append(f"{STAGING_DIR}/{entry.name}")
                continue
            if not _SHARD_RE.match(shard.name):
                residue.append(shard.name)
                continue
            for bucket in fsops.iter_children(shard.path):
                if not bucket.is_dir(follow_symlinks=False):
                    residue.append(f"{shard.name}/{bucket.name}")
                    continue
                if not _SHARD_RE.match(bucket.name):
                    residue.append(f"{shard.name}/{bucket.name}")
                    continue
                for entry in fsops.iter_children(bucket.path):
                    relative = f"{shard.name}/{bucket.name}/{entry.name}"
                    if (
                        entry.is_file(follow_symlinks=False)
                        and _DIGEST_RE.match(entry.name)
                        and entry.name.startswith(shard.name + bucket.name)
                    ):
                        objects[entry.name] = entry.stat(follow_symlinks=False).st_size
                    else:
                        residue.append(relative)
        return CasInventory(objects=objects, residue=tuple(sorted(residue)))

    def verify_all(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """全池重算（`verify --evidence` 用）：返回 (ok 摘要, 坏摘要)。"""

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


# ---------------------------------------------------------------------------
# 账本：JSONL 实现
# ---------------------------------------------------------------------------


class FilesystemLedger(Ledger):
    """`.wiki/ledger.jsonl`：追加 + 尾部修复（**从不重写有效历史**）。"""

    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout

    # -- 读 ----------------------------------------------------------------

    def _raw(self) -> bytes:
        if not os.path.exists(fsops.to_api_path(self.layout.ledger_path)):
            return b""
        try:
            return fsops.read_guarded(self.layout.root, LEDGER_RELATIVE).data
        except fsops.PathGuardError as exc:
            if exc.code == fsops.E_PATH_MISSING:
                return b""
            raise LedgerCorrupt(exc.message, code=E_INVALID_RECORD) from exc

    def read(self) -> LedgerRead:
        return read_ledger(self._raw())

    @property
    def data(self) -> bytes:
        """账本原始字节（诊断/测试断言「只追加、不改写」用）。"""

        return self._raw()

    # -- 写 ----------------------------------------------------------------

    def _repair_tail(self, read: LedgerRead) -> int:
        """处理未闭合尾段；返回截掉的字节数（0 = 无需修复）。

        D-3：尾段若是**完整 JSON 记录**（只是缺换行），可能在别处已生效——
        截掉等于删数据，所以拒绝追加、一个字节都不动，交人工确认。
        只有「不可解析的残字节」才按半行截掉。
        """

        if not read.trailing_partial_bytes:
            return 0
        uncommitted = read.issues_of(E_UNCOMMITTED_LINE)
        if uncommitted:
            raise LedgerRejected(
                f"账本尾部有完整记录但缺少换行（第 {uncommitted[0].line_number} 行，"
                f"{read.trailing_partial_bytes} 字节）：请人工确认该行是否应生效，"
                "确认后手工补换行或删除该行，再重试",
                code=E_UNCOMMITTED_LINE,
            )
        fsops.truncate_file(self.layout.ledger_path, read.effective_bytes)
        return read.trailing_partial_bytes

    def _append(
        self,
        record: object,
        read: LedgerRead,
        *,
        if_match_sha256: str | None = None,
    ) -> None:
        """追加一行并回读确认「生效」（崩溃安全的写侧一半）。

        `if_match_sha256`（R2 条件写）：追加前先核对账本**当前字节**的摘要；不符即拒绝
        （`revision_conflict`），一个字节都不写。残余窗口：核对与追加之间仍有极小间隔
        （单写者前提下不构成问题；多写者并发不属本层承诺）。
        """

        self.layout.ensure()
        if if_match_sha256 is not None:
            actual = hashlib.sha256(self._raw()).hexdigest()
            if actual != if_match_sha256:
                raise LedgerRejected(
                    f"账本条件写失败：期望 sha256 {if_match_sha256[:12]}…，实际 {actual[:12]}…",
                    code=E_REVISION_CONFLICT,
                )
        self._repair_tail(read)
        line = encode_record(record)  # type: ignore[arg-type]
        try:
            fsops.append_bytes(self.layout.ledger_path, line)
        except fsops.PathGuardError as exc:
            raise LedgerCorrupt(exc.message, code=E_WRITE_FAILED) from exc
        after = self.read()
        if not after.records or after.records[-1].seq != getattr(record, "seq"):
            raise LedgerCorrupt(
                f"追加后未读回记录 seq={getattr(record, 'seq')}（账本可能被外部改动）",
                code=E_WRITE_FAILED,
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
        read = self.read()
        record = build_snapshot_record(
            read,
            chain_view(read),
            snap_id=snap_id,
            label=label,
            trigger=trigger,
            semantic_hash=semantic_hash,
            recovery_payload=recovery_payload,
            parent=parent,
            scope=scope,
        )
        self._append(record, read, if_match_sha256=if_match_sha256)
        return record

    def append_compress(self, *, from_seq: int, to_seq: int, folded_into: str) -> CompressRecord:
        read = self.read()
        record = build_compress_record(
            read,
            chain_view(read),
            from_seq=from_seq,
            to_seq=to_seq,
            folded_into=folded_into,
        )
        self._append(record, read)
        return record

    def append_pin_event(
        self,
        *,
        action: str,
        target_kind: str,
        target_id: str,
        reason: str = "",
        if_match_sha256: str | None = None,
    ) -> PinEventRecord:
        read = self.read()
        record = build_pin_event_record(
            read,
            action=action,
            target_kind=target_kind,
            target_id=target_id,
            reason=reason,
        )
        self._append(record, read, if_match_sha256=if_match_sha256)
        return record


# ---------------------------------------------------------------------------
# pins：JSON 实现
# ---------------------------------------------------------------------------


class FilesystemPins(PinStore):
    """`.wiki/pins.json`：整表原子替换写（同卷暂存 → `os.replace`）。"""

    def __init__(self, layout: StoreLayout, ledger: Ledger | None = None) -> None:
        self.layout = layout
        self.ledger = ledger

    def load(self) -> Pins:
        if not os.path.exists(fsops.to_api_path(self.layout.pins_path)):
            return Pins.empty()
        try:
            payload = fsops.read_guarded(self.layout.root, PINS_RELATIVE).data
        except fsops.PathGuardError as exc:
            if exc.code == fsops.E_PATH_MISSING:
                return Pins.empty()
            raise PinsInvalid(exc.message) from exc
        try:
            document = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PinsInvalid(f"pins.json 不是合法 UTF-8 JSON：{exc}") from exc
        return Pins.from_dict(document)

    def save(self, pins: Pins, *, if_match_sha256: str | None = None) -> None:
        """整表替换写；`if_match_sha256`（R2）要求替换前旧表字节摘要一致。"""

        self.layout.ensure()
        try:
            fsops.write_guarded(
                self.layout.root,
                PINS_RELATIVE,
                pins.encode(),
                if_match_sha256=if_match_sha256,
            )
        except fsops.PathGuardError as exc:
            raise PinsInvalid(f"pins 写入失败：{exc.message}", code=exc.code) from exc

    def add(
        self,
        target: PinTarget,
        *,
        reason: str = "",
        added_at: str | None = None,
    ) -> Pins:
        """先写主表（权威），再补账本轨迹（审计冗余）。

        顺序有意如此：pins.json 是权威，账本是「变更轨迹」。若轨迹追加失败（崩溃/磁盘满），
        主表仍然有效，只是账本少一条痕迹——这比「轨迹记了但 pin 没生效」好得多。
        """

        pins = self.load().add(target, reason=reason, added_at=added_at)
        self.save(pins)
        if self.ledger is not None:
            self.ledger.append_pin_event(
                action="add",
                target_kind=target.kind,
                target_id=target.id,
                reason=reason,
            )
        return pins

    def remove(self, kind: str, target_id: str) -> Pins:
        pins = self.load().remove(kind, target_id)
        self.save(pins)
        if self.ledger is not None:
            self.ledger.append_pin_event(
                action="remove", target_kind=kind, target_id=target_id, reason=""
            )
        return pins


# ---------------------------------------------------------------------------
# trash：日期分目录
# ---------------------------------------------------------------------------


class FilesystemTrash(gc_module.GcTrash):
    """`.wiki/trash/<YYYY-MM-DD>/<sha256>`；只进不出（`purge` 才物理删）。"""

    def __init__(self, layout: StoreLayout, *, clock: Callable[[], str] | None = None) -> None:
        self.layout = layout
        self._clock = clock or utc_day

    def today(self) -> str:
        day = self._clock()
        self._check_day(day)
        return day

    @staticmethod
    def _check_day(day: str) -> str:
        if not _DAY_RE.match(day):
            raise gc_module.TrashInvalid(f"日期必须是 YYYY-MM-DD：{day!r}")
        try:
            date.fromisoformat(day)
        except ValueError as exc:
            raise gc_module.TrashInvalid(f"日期非法：{day!r}") from exc
        return day

    # -- 契约面 ------------------------------------------------------------

    def sink(self, orphan: gc_module.Orphan) -> str:
        digest = require_digest(orphan.digest)
        self.layout.ensure()
        rel = self.layout.object_relative(digest)
        if not os.path.exists(fsops.to_api_path(self.layout.objects_dir)):
            raise gc_module.GcError(f"对象池不存在，无法回收：{digest}", code=E_OBJECT_MISSING)
        try:
            source = fsops.resolve_inside(self.layout.objects_dir, rel, writing=True)
        except fsops.PathGuardError as exc:
            if exc.code == fsops.E_PATH_MISSING:
                raise gc_module.GcError(f"孤儿对象已不存在：{digest}", code=E_OBJECT_MISSING) from exc
            raise gc_module.GcError(exc.message, code=E_OBJECT_UNREADABLE) from exc
        day = self.today()
        try:
            target = fsops.resolve_inside(
                self.layout.wiki_dir,
                self.layout.trash_relative(day, digest),
                writing=True,
                may_be_missing=True,
                expect="any",
            )
            fsops.ensure_dir(os.path.dirname(target.path))
            target = fsops.resolve_inside(
                self.layout.wiki_dir,
                self.layout.trash_relative(day, digest),
                writing=True,
                may_be_missing=True,
                expect="any",
            )
            fsops.publish_staged(source.path, target.path)
        except fsops.PathGuardError as exc:
            raise gc_module.GcError(exc.message, code=_guard_code(exc, E_OBJECT_WRITE)) from exc
        return f"{day}/{digest}"

    def dates(self) -> tuple[str, ...]:
        if not os.path.isdir(fsops.to_api_path(self.layout.trash_dir)):
            return ()
        days: list[str] = []
        for entry in fsops.iter_children(self.layout.trash_dir):
            if entry.is_dir(follow_symlinks=False) and _DAY_RE.match(entry.name):
                days.append(entry.name)
        return tuple(sorted(days))

    def entries(self, day: str | None = None) -> tuple[str, ...]:
        days = (self._check_day(day),) if day else self.dates()
        found: list[str] = []
        for current in days:
            directory = os.path.join(self.layout.trash_dir, current)
            if not os.path.isdir(fsops.to_api_path(directory)):
                continue
            for entry in fsops.iter_children(directory):
                found.append(f"{current}/{entry.name}")
        return tuple(sorted(found))

    def purge(self, day: str | None = None) -> tuple[str, ...]:
        removed = self.entries(day)
        if day:
            fsops.remove_tree(os.path.join(self.layout.trash_dir, self._check_day(day)))
        else:
            fsops.remove_tree(self.layout.trash_dir)
        return removed


# ---------------------------------------------------------------------------
# 派生索引（可重建性质的载体；SQLite 索引本批不做）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DerivedIndex:
    """从「账本 + pins + CAS 清单」重建出来的派生状态。

    P1.4 不落任何派生索引文件（02 允许降级）；本类的存在是为了把「索引可重建」
    这条**性质**变成可断言的东西：同样的三件套事实必须算出同一个 `digest()`。
    """

    ledger_records: int = 0
    head_seq: int | None = None
    head_snap: str | None = None
    active: tuple[str, ...] = ()
    folded: tuple[str, ...] = ()
    compressions: int = 0
    pin_targets: tuple[str, ...] = ()
    objects: Mapping[str, int] = field(default_factory=dict)
    chain: tuple[dict[str, Any], ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def object_count(self) -> int:
        return len(self.objects)

    @property
    def total_bytes(self) -> int:
        return sum(self.objects.values())

    def canonical(self) -> dict[str, Any]:
        return {
            "schema": "wiki-store-index/v1",
            "ledger": {"records": self.ledger_records, "head_seq": self.head_seq},
            "head": self.head_snap,
            "active": list(self.active),
            "folded": list(self.folded),
            "compressions": self.compressions,
            "pins": list(self.pin_targets),
            "objects": dict(sorted(self.objects.items())),
            "chain": list(self.chain),
            "problems": list(self.problems),
        }

    def digest(self) -> str:
        return hashlib.sha256(
            gc_module.canonical_json(self.canonical()).encode("utf-8")
        ).hexdigest()


# ---------------------------------------------------------------------------
# 门面
# ---------------------------------------------------------------------------


class FilesystemStore:
    """一个 Space 的 store 门面（把四件套接在一起；不做任何自动动作）。"""

    def __init__(self, layout: StoreLayout) -> None:
        self.layout = layout
        self.cas: FilesystemCas = FilesystemCas(layout)
        self.ledger: FilesystemLedger = FilesystemLedger(layout)
        self.pins: FilesystemPins = FilesystemPins(layout, ledger=self.ledger)
        self.trash: FilesystemTrash = FilesystemTrash(layout)
        self.gc: gc_module.GcScanner = gc_module.GcScanner(
            cas=self.cas, ledger=self.ledger, pins=self.pins, trash=self.trash
        )

    @classmethod
    def open(cls, root: Any) -> "FilesystemStore":
        return cls(StoreLayout.for_space(root))

    def create(self) -> "FilesystemStore":
        """建 `.wiki/` 与对象池目录（不写 ledger/pins——缺失即空表）。"""

        self.layout.ensure()
        return self

    # -- 便捷读取 ----------------------------------------------------------

    @property
    def view(self):
        return self.ledger.view()

    def head(self) -> SnapshotRecord | None:
        return self.ledger.head()

    def read(self) -> LedgerRead:
        return self.ledger.read()

    # -- 派生索引 ----------------------------------------------------------

    def rebuild_index(self) -> DerivedIndex:
        """只从账本 + pins + CAS 清单重建派生状态（幂等，纯函数性质）。"""

        read = self.ledger.read()
        view = chain_view(read)
        pins = self.pins.load()
        inventory = self.cas.inventory()
        chain = tuple(
            {
                "snap_id": record.snap_id,
                "seq": record.seq,
                "parent": record.parent,
                "label": record.label,
                "trigger": record.trigger,
                "semantic_hash": record.semantic_hash,
                "recovery_payload": record.recovery_payload.to_dict(),
            }
            for record in view.walk()
        )
        return DerivedIndex(
            ledger_records=len(read.records),
            head_seq=read.head_seq,
            head_snap=view.head.snap_id if view.head else None,
            active=view.active,
            folded=tuple(sorted(view.folded)),
            compressions=len(view.folds),
            pin_targets=tuple(
                sorted(f"{entry.target.kind}:{entry.target.id}" for entry in pins)
            ),
            objects=dict(inventory.objects),
            chain=chain,
            problems=tuple(
                f"{issue.code}@{issue.line_number}" for issue in view.issues
            ),
        )

    def __repr__(self) -> str:  # pragma: no cover - 调试输出
        return f"FilesystemStore(root={self.layout.root!r})"


__all__ = [
    "LEDGER_NAME",
    "LEDGER_RELATIVE",
    "OBJECTS_DIR",
    "PINS_NAME",
    "PINS_RELATIVE",
    "STAGING_DIR",
    "TRASH_DIR",
    "WIKI_DIR",
    "DerivedIndex",
    "FilesystemCas",
    "FilesystemLedger",
    "FilesystemPins",
    "FilesystemStore",
    "FilesystemTrash",
    "StoreLayout",
]

"""store —— 链基座（01 §2.4/§2.5）：CAS 对象池 + 追加式快照账本 + pins + GC。

| 模块 | 职责 | 后端 |
|---|---|---|
| `cas` | `CasStore` 接口（put/get/verify/inventory）+ `MemoryCas` 参考实现 | 后端无关 |
| `ledger` | 账本语义：三种 kind、JSONL 编解码、读侧容错、`compress` 的 walk 解释 | 后端无关（`MemoryLedger`） |
| `pins` | pin 主表模型（`wiki-pins/v1`）+ `PinStore` 接口 | 后端无关 |
| `gc` | 四类根的显式枚举 + scan/apply（plan-hash 绑定）/trash 接口 | 后端无关 |
| `fs_impl` | FS 实现：`.wiki/objects` 分片 / `ledger.jsonl` / `pins.json` / `trash/<date>` | 文件系统 |

**依赖方向（架构闸门守，见 `tests/test_store_architecture.py`）**：

```text
core（纯语义，零 I/O）← fsops（宿主原语 + 四段式防护）← adapters / store
store 不 import adapters / interop / snapshot / cli / arca_forge
```

`fsops` 是 P1.4 把 P1.3 的 `adapters/filesystem/paths.py` 提升上来的**共享内核**：
store 与 adapters 都要同一套防护，而两者互不 import 是铁律（登记 P14-1）。

**显式版本法**：本包没有任何定时器、阈值、后台任务、自动 GC。`put` / `append_*` /
`scan` / `apply` / `purge` 都只在被显式调用时发生；触发决策归上游业务（01 §2.4）。

**GC 四类根**（`gc.GC_ROOT_KINDS`，`gc_roots()` 显式枚举，改动须同步 01 §2.4 + 测试）：

```text
① ledger_active      活跃账本引用（head + walk 可达快照的 recovery_payload 对象）
② pin_snapshot       被 pin 的快照的 recovery_payload 对象
③ pin_object         被 pin 的直接对象
④ compress_terminal  压缩终态（所有 folded_into 快照，含被后续压缩折叠的老终态）
```
"""

from __future__ import annotations

from .cas import (
    CAS_ALGORITHM,
    DIGEST_HEX_LENGTH,
    CasError,
    CasInventory,
    CasStore,
    InvalidDigest,
    MemoryCas,
    ObjectCorrupt,
    ObjectMissing,
    ObjectWriteFailed,
    digest_of,
    digest_stream,
    is_digest,
    require_digest,
)
from .fs_impl import (
    DerivedIndex,
    FilesystemCas,
    FilesystemLedger,
    FilesystemPins,
    FilesystemStore,
    FilesystemTrash,
    StoreLayout,
)
from .gc import (
    GC_ROOT_KINDS,
    ROOT_COMPRESS_TERMINAL,
    ROOT_LEDGER_ACTIVE,
    ROOT_PIN_OBJECT,
    ROOT_PIN_SNAPSHOT,
    TRASH_RETENTION_DAYS,
    GcApplyIncomplete,
    GcApplyResult,
    GcError,
    GcPlan,
    GcScanner,
    GcTrash,
    Orphan,
    PlanProblems,
    PlanStale,
    RootClaim,
    RootSet,
    TrashInvalid,
    build_plan,
    canonical_json,
    expired_dates,
    gc_roots,
)
from .ledger import (
    E_ACTIVE_ORDER_ANOMALY,
    E_CHAIN_BROKEN,
    E_COMPRESS_AUDIT,
    E_COMPRESS_NO_EFFECT,
    E_COMPRESS_RANGE,
    E_DUPLICATE_SNAPSHOT,
    E_HALF_LINE,
    E_INVALID_JSON,
    E_INVALID_RECORD,
    E_REVISION_CONFLICT,
    E_SEQ_DUPLICATE,
    E_SEQ_GAP,
    E_UNCOMMITTED_LINE,
    KIND_COMPRESS,
    KIND_PIN,
    KIND_SNAPSHOT,
    KINDS,
    LEDGER_SCHEMA,
    SCOPE_FULL,
    ChainView,
    CompressRecord,
    Ledger,
    LedgerCorrupt,
    LedgerError,
    LedgerIssue,
    LedgerRead,
    LedgerRejected,
    MemoryLedger,
    PinEventRecord,
    RecoveryPayload,
    SnapshotRecord,
    audit_hashes_for,
    build_compress_record,
    build_pin_event_record,
    build_snapshot_record,
    chain_view,
    encode_record,
    is_scope,
    line_digest,
    parse_record,
    read_ledger,
)
from .pins import (
    PINS_SCHEMA,
    TARGET_OBJECT,
    TARGET_SNAPSHOT,
    PinConflict,
    PinEntry,
    PinError,
    PinNotFound,
    PinStore,
    PinTarget,
    Pins,
    PinsInvalid,
)
from .sqlite_impl import SqliteCas, SqliteLedger, SqlitePins, SqliteStore

__all__ = [
    # cas
    "CAS_ALGORITHM",
    "DIGEST_HEX_LENGTH",
    "CasError",
    "CasInventory",
    "CasStore",
    "InvalidDigest",
    "MemoryCas",
    "ObjectCorrupt",
    "ObjectMissing",
    "ObjectWriteFailed",
    "digest_of",
    "digest_stream",
    "is_digest",
    "require_digest",
    # fs_impl
    "DerivedIndex",
    "FilesystemCas",
    "FilesystemLedger",
    "FilesystemPins",
    "FilesystemStore",
    "FilesystemTrash",
    "StoreLayout",
    # gc
    "GC_ROOT_KINDS",
    "ROOT_COMPRESS_TERMINAL",
    "ROOT_LEDGER_ACTIVE",
    "ROOT_PIN_OBJECT",
    "ROOT_PIN_SNAPSHOT",
    "TRASH_RETENTION_DAYS",
    "GcApplyIncomplete",
    "GcApplyResult",
    "GcError",
    "GcPlan",
    "GcScanner",
    "GcTrash",
    "Orphan",
    "PlanProblems",
    "PlanStale",
    "RootClaim",
    "RootSet",
    "TrashInvalid",
    "build_plan",
    "canonical_json",
    "expired_dates",
    "gc_roots",
    # ledger
    "KINDS",
    "KIND_COMPRESS",
    "KIND_PIN",
    "KIND_SNAPSHOT",
    "LEDGER_SCHEMA",
    "E_ACTIVE_ORDER_ANOMALY",
    "E_CHAIN_BROKEN",
    "E_COMPRESS_AUDIT",
    "E_COMPRESS_NO_EFFECT",
    "E_COMPRESS_RANGE",
    "E_DUPLICATE_SNAPSHOT",
    "E_HALF_LINE",
    "E_INVALID_JSON",
    "E_INVALID_RECORD",
    "E_REVISION_CONFLICT",
    "E_SEQ_DUPLICATE",
    "E_SEQ_GAP",
    "E_UNCOMMITTED_LINE",
    "SCOPE_FULL",
    "ChainView",
    "CompressRecord",
    "Ledger",
    "LedgerCorrupt",
    "LedgerError",
    "LedgerIssue",
    "LedgerRead",
    "LedgerRejected",
    "MemoryLedger",
    "PinEventRecord",
    "RecoveryPayload",
    "SnapshotRecord",
    "audit_hashes_for",
    "build_compress_record",
    "build_pin_event_record",
    "build_snapshot_record",
    "chain_view",
    "encode_record",
    "is_scope",
    "line_digest",
    "parse_record",
    "read_ledger",
    # pins
    "PINS_SCHEMA",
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
    # sqlite_impl
    "SqliteCas",
    "SqliteLedger",
    "SqlitePins",
    "SqliteStore",
]

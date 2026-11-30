"""追加式快照账本（链基座三件套的第一件）—— 语义层，后端无关。

**scope（P1.10 新增）**：一条快照行可带 `scope` 字段，取值 `full`（缺省 = 全 Space）
或 `subtree:<page_id>`（只冻结某 Page 子树）。scope 不参与语义哈希，它是「这份快照
覆盖了哪棵子树」的登记；链的父指针按 **scope 各自成链**判定（全 Space 链与每个子树
链互不干扰），`head` 仍指全 Space 链的末条活跃快照（scope=full），子树链用
`head_of(scope)` / `walk_of(scope)` 取。老账本没有 scope 字段 → 读作 `full`，
序列化时 `full` 也省略该字段（字节级向后兼容：既有账本一行都不变）。


01 §2.4/§2.5 的三条铁律在这里落成代码：

1. **账本永不重写**：所有版本动作都是追加一行（`snapshot` / `compress` / `pin` 事件）。
   压缩不是删除历史，而是追加一条 `compress` 记录；walk 时把该记录**解释**成逻辑视图。
2. **head = 末条活跃快照（按 seq）**（偏离 D-15）：不是文件末字节，也不是字面末行——
   未以换行结尾的尾段不算记录；非对齐压缩下末行可能是 compress 行或已被折叠的快照行。
   半行/未提交换行由读侧判定并报告（`ledger_half_line` / `ledger_uncommitted_line`），
   写侧在下次追加前**只截掉从未生效的残字节**（完整 JSON 缺换行要人确认，拒绝追加）。
   崩溃语义见 `docs/store-crash-semantics.md`。
3. **JSONL 文本**：每行一个 JSON 对象，`keys` 排序 + 紧凑分隔 + UTF-8 + `\n`
   （P13 系列教训：`newline="\n"`，绝不落 CRLF）。行字节本身是审计对象——
   `compress.audit_hashes` 存的就是被折叠各行的 sha256。

三种 kind：

```text
snapshot  {seq, kind, snap_id, label, trigger, semantic_hash,
           recovery_payload:{snapshot_document, objects:[...]}, parent}
compress  {seq, kind, folds:{from_seq, to_seq}, folded_into, audit_hashes:[...]}
pin       {seq, kind, action:"add"|"remove", target:{kind, id}, reason}
```

`pin` 行**不是**权威表（权威是 `pins.json`），账本只留变更轨迹；`ledger.append_pin_event`
由 pins 写入面按需调用（可选，见 `store/fs_impl.py`）。

`recovery_payload` 的**形状由 store 钉死**（`snapshot_document` 摘要 + 对象摘要清单）：
快照文档的语义投影归 P1.5（`snapshot` 模块），store 只存不解释——但它必须知道
「这一行引用了池子里的哪些对象」，否则 GC 无从算根。
"""

from __future__ import annotations

import abc
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping

from ..core.errors import SEVERITY_ERROR, SEVERITY_WARNING, Violation
from .cas import DIGEST_HEX_LENGTH, is_digest

#: 账本逻辑 schema（JSONL 无文件头，此名用于报告/plan/回执）
LEDGER_SCHEMA = "wiki-ledger/v1"

KIND_SNAPSHOT = "snapshot"
KIND_COMPRESS = "compress"
KIND_PIN = "pin"
KINDS = (KIND_SNAPSHOT, KIND_COMPRESS, KIND_PIN)

PIN_ADD = "add"
PIN_REMOVE = "remove"
PIN_ACTIONS = (PIN_ADD, PIN_REMOVE)

# ---------------------------------------------------------------------------
# 诊断码（读侧容错要能说清「哪一行坏了、坏在哪」）
# ---------------------------------------------------------------------------

E_HALF_LINE = "ledger_half_line"
E_UNCOMMITTED_LINE = "ledger_uncommitted_line"
E_ENCODING = "ledger_encoding"
E_INVALID_JSON = "ledger_invalid_json"
E_BLANK_LINE = "ledger_blank_line"
E_INVALID_RECORD = "ledger_invalid_record"
E_SEQ_DUPLICATE = "ledger_seq_duplicate"
E_SEQ_GAP = "ledger_seq_gap"
E_DUPLICATE_SNAPSHOT = "ledger_duplicate_snapshot"
E_CHAIN_BROKEN = "ledger_chain_broken"
E_ACTIVE_ORDER_ANOMALY = "ledger_active_order_anomaly"
E_COMPRESS_RANGE = "ledger_compress_range_invalid"
E_COMPRESS_NO_EFFECT = "ledger_compress_no_effect"
E_COMPRESS_AUDIT = "ledger_compress_audit_mismatch"
E_WRITE_FAILED = "ledger_write_failed"

#: 诊断分级（D-11）：error = 链条完整性/审计凭证被破坏；其余为 warning。
#: **未登记的 code 一律按 error**（fail-closed：新诊断在细分前先当阻断）。
_ERROR_ISSUES = frozenset(
    {
        E_CHAIN_BROKEN,
        E_DUPLICATE_SNAPSHOT,
        E_COMPRESS_RANGE,
        E_COMPRESS_AUDIT,
    }
)

#: 可容忍现象（warning）：局部跳过或需人工确认，但不等于链条损坏。
#: `E_ACTIVE_ORDER_ANOMALY` 自 P1.6 起归 warning（经理裁定：非对齐压缩是**合法历史形态**，
#: 顺序异常只是「活跃序列需要按 seq 重排」的诊断描述，不是链条损坏）。
_WARNING_ISSUES = frozenset(
    {
        E_HALF_LINE,
        E_UNCOMMITTED_LINE,
        E_ENCODING,
        E_INVALID_JSON,
        E_BLANK_LINE,
        E_INVALID_RECORD,
        E_SEQ_DUPLICATE,
        E_SEQ_GAP,
        E_COMPRESS_NO_EFFECT,
        E_ACTIVE_ORDER_ANOMALY,
    }
)

#: 写侧拒绝码（`LedgerRejected.code`）
E_PARENT_MISMATCH = "ledger_parent_mismatch"
E_UNKNOWN_SNAPSHOT = "ledger_unknown_snapshot"
#: 条件写失败（R2）：调用方给的 `if_match_sha256` 与当前账本字节不符
E_REVISION_CONFLICT = "revision_conflict"

#: 快照 scope 取值（P1.10 R1）：`full` 或 `subtree:<page_id>`
SCOPE_FULL = "full"
SCOPE_SUBTREE_PREFIX = "subtree:"
SCOPE_RE = re.compile(r"^(?:full|subtree:[A-Za-z0-9][A-Za-z0-9_.:-]{0,63})$")

#: 快照 ID 形态（账本写侧校验；pins 的 snapshot 目标同款复用，P1.4-D-8）
SNAP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

#: 兼容旧私有名（内部使用，对外请用 `SNAP_ID_RE`）
_SNAP_ID_RE = SNAP_ID_RE


def is_snap_id(value: object) -> bool:
    """是否是合法快照 ID 形态（64 字符上限，字母数字起头）。"""

    return isinstance(value, str) and SNAP_ID_RE.match(value) is not None

#: `trigger` 是业务词（`manual` / `auto-business` / 迁移器自定义…），store 只做长度与字符校验
MAX_TEXT_CHARS = 200


class LedgerError(Exception):
    """账本层错误基类。"""

    code = "ledger_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        if code is not None:
            self.code = code
        self.message = message
        super().__init__(f"{self.code}: {message}")


class LedgerRejected(LedgerError):
    """写侧前置校验拒绝（父指针不符 / 压缩区间非法 / 折叠目标未知）。"""


class LedgerCorrupt(LedgerError):
    """读侧认为账本不可用于继续追加（仅在写侧修复失败时抛）。"""


@dataclass(frozen=True)
class LedgerIssue:
    """一条账本诊断。`line_number` 是 1 基行号（半行取「将是第几行」）。

    `to_violation()` 的 severity 分两档（D-11，P1.6 退出码映射的前置）：

    - **warning**：局部可跳过/可容忍的现象——半行、空行、编码错、坏 JSON、坏记录、
      seq 重复/跳号、压缩无效果、**未提交换行的完整行**（需要人工确认，但不等于损坏）、
      **活跃序列顺序异常**（非对齐压缩是合法历史形态，P1.6 裁定降 warning）；
    - **error**：链条完整性被破坏——`chain_broken`、重复快照、压缩区间非法、审计哈希不符。

    未登记的 code 一律按 error（fail-closed：新诊断在细分前先当阻断）。
    """

    code: str
    line_number: int
    detail: str = ""

    @property
    def severity(self) -> str:
        return SEVERITY_WARNING if self.code in _WARNING_ISSUES else SEVERITY_ERROR

    def to_violation(self) -> Violation:
        return Violation(
            code=self.code,
            message=f"第 {self.line_number} 行：{self.detail}" if self.detail else f"第 {self.line_number} 行",
            severity=self.severity,
        )


# ---------------------------------------------------------------------------
# 记录类型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RecoveryPayload:
    """快照行的恢复载荷：文档摘要 + 该快照引用的对象摘要清单。

    - `snapshot_document`：快照文档（`arca-wiki/snapshot/v1`）在 CAS 里的摘要；
    - `objects`：文档内 blob_manifest 涉及的对象摘要（保序，去重由写入方负责）。

    GC 的 ①「活跃账本引用」= 活跃快照的 `snapshot_document` ∪ `objects`。
    """

    snapshot_document: str
    objects: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not is_digest(self.snapshot_document):
            raise ValueError(f"snapshot_document 不是摘要：{self.snapshot_document!r}")
        for digest in self.objects:
            if not is_digest(digest):
                raise ValueError(f"objects 里有非摘要值：{digest!r}")

    def digests(self) -> frozenset[str]:
        return frozenset((self.snapshot_document, *self.objects))

    def to_dict(self) -> dict[str, Any]:
        return {"snapshot_document": self.snapshot_document, "objects": list(self.objects)}


@dataclass(frozen=True)
class SnapshotRecord:
    seq: int
    snap_id: str
    label: str
    trigger: str
    semantic_hash: str
    recovery_payload: RecoveryPayload
    parent: str | None = None
    scope: str = SCOPE_FULL

    def __post_init__(self) -> None:
        if not isinstance(self.scope, str) or not SCOPE_RE.match(self.scope):
            raise ValueError(f"scope 必须是 full 或 subtree:<page_id>：{self.scope!r}")

    @property
    def kind(self) -> str:
        return KIND_SNAPSHOT

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "seq": self.seq,
            "kind": KIND_SNAPSHOT,
            "snap_id": self.snap_id,
            "label": self.label,
            "trigger": self.trigger,
            "semantic_hash": self.semantic_hash,
            "recovery_payload": self.recovery_payload.to_dict(),
            "parent": self.parent,
        }
        # 字节级向后兼容：full 不写 scope（既有账本与既有测试的原始行不变）
        if self.scope != SCOPE_FULL:
            data["scope"] = self.scope
        return data


@dataclass(frozen=True)
class CompressRecord:
    """把账本区间 [from_seq, to_seq] 折叠为等价分片 `folded_into`。

    `audit_hashes` 是被折叠各**原始行字节**的 sha256（按 seq 升序）——压缩不删历史，
    但必须留下「我折叠的到底是什么」的凭证，否则压缩后无法对账。
    """

    seq: int
    from_seq: int
    to_seq: int
    folded_into: str
    audit_hashes: tuple[str, ...]

    @property
    def kind(self) -> str:
        return KIND_COMPRESS

    def covers(self, seq: int) -> bool:
        return self.from_seq <= seq <= self.to_seq

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": KIND_COMPRESS,
            "folds": {"from_seq": self.from_seq, "to_seq": self.to_seq},
            "folded_into": self.folded_into,
            "audit_hashes": list(self.audit_hashes),
        }


@dataclass(frozen=True)
class PinEventRecord:
    seq: int
    action: str
    target_kind: str
    target_id: str
    reason: str = ""

    @property
    def kind(self) -> str:
        return KIND_PIN

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "kind": KIND_PIN,
            "action": self.action,
            "target": {"kind": self.target_kind, "id": self.target_id},
            "reason": self.reason,
        }


Record = SnapshotRecord | CompressRecord | PinEventRecord


# ---------------------------------------------------------------------------
# 编码（行字节是审计对象，必须确定）
# ---------------------------------------------------------------------------


def record_to_dict(record: Record) -> dict[str, Any]:
    return record.to_dict()


def encode_record(record: Record) -> bytes:
    """记录 → 一行 JSONL 字节（UTF-8，键排序，紧凑分隔，`\n` 结尾）。"""

    text = json.dumps(
        record_to_dict(record),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return text.encode("utf-8") + b"\n"


def line_digest(line: bytes) -> str:
    """一行原始字节的 sha256（`compress.audit_hashes` 的元素口径）。"""

    return hashlib.sha256(line).hexdigest()


def _require_text(value: object, field_name: str, *, max_chars: int = MAX_TEXT_CHARS) -> str:
    if not isinstance(value, str):
        raise LedgerCorrupt(f"{field_name} 必须是字符串", code=E_INVALID_RECORD)
    if len(value) > max_chars:
        raise LedgerCorrupt(f"{field_name} 超过 {max_chars} 字符", code=E_INVALID_RECORD)
    return value


def _require_snap_id(value: object, field_name: str = "snap_id") -> str:
    if not isinstance(value, str) or not _SNAP_ID_RE.match(value):
        raise LedgerCorrupt(f"{field_name} 形态非法：{value!r}", code=E_INVALID_RECORD)
    return value


def _require_seq(value: object, field_name: str = "seq") -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise LedgerCorrupt(f"{field_name} 必须是 ≥1 的整数：{value!r}", code=E_INVALID_RECORD)
    return value


def _require_digest(value: object, field_name: str) -> str:
    if not is_digest(value):
        raise LedgerCorrupt(
            f"{field_name} 必须是 {DIGEST_HEX_LENGTH} 位小写 hex：{value!r}", code=E_INVALID_RECORD
        )
    return str(value)


def _require_scope(value: object) -> str:
    """scope 形态校验（`full` / `subtree:<page_id>`）。"""

    if not isinstance(value, str) or not SCOPE_RE.match(value):
        raise LedgerCorrupt(
            f"scope 必须是 full 或 subtree:<page_id>：{value!r}", code=E_INVALID_RECORD
        )
    return value


def is_scope(value: object) -> bool:
    """是否是合法 scope 字面值（供适配器/CLI 复用）。"""

    return isinstance(value, str) and SCOPE_RE.match(value) is not None


def parse_record(payload: Mapping[str, Any]) -> Record:
    """JSON 对象 → 记录。未知字段一律拒绝（严格读，防「悄悄改语义」）。"""

    if not isinstance(payload, Mapping):
        raise LedgerCorrupt("行内容不是 JSON 对象", code=E_INVALID_RECORD)
    kind = payload.get("kind")
    if kind not in KINDS:
        raise LedgerCorrupt(f"未知 kind：{kind!r}", code=E_INVALID_RECORD)
    if kind == KIND_SNAPSHOT:
        allowed = {
            "seq",
            "kind",
            "snap_id",
            "label",
            "trigger",
            "semantic_hash",
            "recovery_payload",
            "parent",
            "scope",
        }
    elif kind == KIND_COMPRESS:
        allowed = {"seq", "kind", "folds", "folded_into", "audit_hashes"}
    else:
        allowed = {"seq", "kind", "action", "target", "reason"}
    # `scope` 是 P1.10 的可选增补：老账本缺它 = full（不是坏记录）
    required = allowed - {"scope"} if kind == KIND_SNAPSHOT else allowed
    unexpected = set(payload) - allowed
    missing = required - set(payload)
    if unexpected or missing:
        raise LedgerCorrupt(
            f"字段集不符（缺 {sorted(missing)}，多 {sorted(unexpected)}）", code=E_INVALID_RECORD
        )

    seq = _require_seq(payload["seq"])
    if kind == KIND_SNAPSHOT:
        raw_payload = payload["recovery_payload"]
        if not isinstance(raw_payload, Mapping):
            raise LedgerCorrupt("recovery_payload 必须是对象", code=E_INVALID_RECORD)
        # D-4：键集必须**精确**（含 objects；缺字段=记录不完整，不许默认成空数组）
        if set(raw_payload) != {"snapshot_document", "objects"}:
            raise LedgerCorrupt(
                f"recovery_payload 字段集必须是 {{snapshot_document, objects}}，实际 "
                f"{sorted(raw_payload)}",
                code=E_INVALID_RECORD,
            )
        objects = raw_payload["objects"]
        if not isinstance(objects, list) or not all(is_digest(item) for item in objects):
            raise LedgerCorrupt("recovery_payload.objects 必须是摘要数组", code=E_INVALID_RECORD)
        parent = payload["parent"]
        if parent is not None:
            parent = _require_snap_id(parent, "parent")
        return SnapshotRecord(
            seq=seq,
            snap_id=_require_snap_id(payload["snap_id"]),
            label=_require_text(payload["label"], "label"),
            trigger=_require_text(payload["trigger"], "trigger"),
            semantic_hash=_require_digest(payload["semantic_hash"], "semantic_hash"),
            recovery_payload=RecoveryPayload(
                snapshot_document=_require_digest(
                    raw_payload["snapshot_document"], "snapshot_document"
                ),
                objects=tuple(objects),
            ),
            parent=parent,
            scope=_require_scope(payload.get("scope", SCOPE_FULL)),
        )
    if kind == KIND_COMPRESS:
        folds = payload["folds"]
        if not isinstance(folds, Mapping) or set(folds) != {"from_seq", "to_seq"}:
            raise LedgerCorrupt("folds 必须是 {from_seq, to_seq}", code=E_INVALID_RECORD)
        audit = payload["audit_hashes"]
        if not isinstance(audit, list) or not all(is_digest(item) for item in audit):
            raise LedgerCorrupt("audit_hashes 必须是摘要数组", code=E_INVALID_RECORD)
        return CompressRecord(
            seq=seq,
            from_seq=_require_seq(folds["from_seq"], "from_seq"),
            to_seq=_require_seq(folds["to_seq"], "to_seq"),
            folded_into=_require_snap_id(payload["folded_into"], "folded_into"),
            audit_hashes=tuple(audit),
        )
    action = payload["action"]
    if action not in PIN_ACTIONS:
        raise LedgerCorrupt(f"未知 pin action：{action!r}", code=E_INVALID_RECORD)
    target = payload["target"]
    if not isinstance(target, Mapping) or set(target) != {"kind", "id"}:
        raise LedgerCorrupt("target 必须是 {kind, id}", code=E_INVALID_RECORD)
    if target["kind"] not in ("snapshot", "object"):
        raise LedgerCorrupt(f"未知 pin target kind：{target['kind']!r}", code=E_INVALID_RECORD)
    return PinEventRecord(
        seq=seq,
        action=action,
        target_kind=str(target["kind"]),
        target_id=_require_text(target["id"], "target.id"),
        reason=_require_text(payload["reason"], "reason"),
    )


# ---------------------------------------------------------------------------
# 读（容错）与逻辑视图（compress 的解释）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LedgerRead:
    """一次读的结果：有效记录 + 对齐的原始行 + 诊断 + 半行信息。"""

    records: tuple[Record, ...] = ()
    lines: tuple[bytes, ...] = ()
    issues: tuple[LedgerIssue, ...] = ()
    trailing_partial_bytes: int = 0
    file_size: int = 0

    @property
    def effective_bytes(self) -> int:
        """有效前缀字节数（= 下次追加前该文件应有的长度）。"""

        return self.file_size - self.trailing_partial_bytes

    @property
    def head_seq(self) -> int | None:
        return self.records[-1].seq if self.records else None

    def record(self, seq: int) -> Record | None:
        for item in self.records:
            if item.seq == seq:
                return item
        return None

    def line_of(self, seq: int) -> bytes | None:
        for item, line in zip(self.records, self.lines):
            if item.seq == seq:
                return line
        return None

    def snapshots(self) -> tuple[SnapshotRecord, ...]:
        return tuple(item for item in self.records if isinstance(item, SnapshotRecord))

    def records_between(self, from_seq: int, to_seq: int) -> tuple[Record, ...]:
        """读区间（含端点；`seq` 不存在的空洞直接跳过，由诊断面报告）。

        区间读是 `compress` 的对账入口：`audit_hashes_for` 与 `chain_view` 都按区间取原行。
        """

        return tuple(
            record for record in self.records if from_seq <= record.seq <= to_seq
        )

    def issues_of(self, code: str) -> tuple[LedgerIssue, ...]:
        return tuple(item for item in self.issues if item.code == code)


def _tail_issue(tail: bytes, line_number: int, trailing: int) -> LedgerIssue:
    """末尾未闭合尾段的性质判定（D-3）。

    **完整记录缺换行 ≠ 半行**：前者可能是「写进去了但没提交换行」，贸然截掉就是删数据；
    后者是从未生效的残字节，可以安全截掉。判定标准 = 能否解析成 JSON 对象。
    """

    try:
        payload = json.loads(tail.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return LedgerIssue(
            E_HALF_LINE, line_number, f"末尾 {trailing} 字节未以换行结尾（半行不生效）"
        )
    if not isinstance(payload, Mapping):
        return LedgerIssue(
            E_HALF_LINE, line_number, f"末尾 {trailing} 字节未以换行结尾（半行不生效）"
        )
    return LedgerIssue(
        E_UNCOMMITTED_LINE,
        line_number,
        f"末尾 {trailing} 字节是完整 JSON 记录但未以换行结尾（需人工确认：可能已写入、只是未提交换行）",
    )


def read_ledger(data: bytes) -> LedgerRead:
    """解析整个账本文件字节（纯函数，可对任意字节跑）。

    容错规则（崩溃安全的读侧一半）：

    - **只有以 `\\n` 结尾且能解析的记录才生效**；末尾未闭合的尾段计入
      `trailing_partial_bytes`，不算记录（这是「半行不生效」的判定点）；
    - 坏行（编码错/JSON 错/字段不符/seq 跳号）跳过并记诊断，**不猜测、不修补**；
    - `seq` 重复 → 后出现的那条视为无效（先到者赢），并报告 `seq_duplicate`。
    """

    issues: list[LedgerIssue] = []
    records: list[Record] = []
    lines: list[bytes] = []
    expected_seq = 1
    total = len(data)
    offset = 0
    line_number = 0

    while offset < total:
        newline = data.find(b"\n", offset)
        line_number += 1
        if newline < 0:
            trailing = total - offset
            tail = data[offset:]
            issues.append(_tail_issue(tail, line_number, trailing))
            return LedgerRead(
                records=tuple(records),
                lines=tuple(lines),
                issues=tuple(issues),
                trailing_partial_bytes=trailing,
                file_size=total,
            )
        raw = data[offset : newline + 1]
        offset = newline + 1
        if raw in (b"\n", b"\r\n"):
            issues.append(LedgerIssue(E_BLANK_LINE, line_number, "空行（跳过）"))
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            issues.append(LedgerIssue(E_ENCODING, line_number, f"UTF-8 解码失败：{exc}"))
            continue
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            issues.append(LedgerIssue(E_INVALID_JSON, line_number, f"JSON 解析失败：{exc.msg}"))
            continue
        try:
            record = parse_record(payload)
        except LedgerCorrupt as exc:
            issues.append(LedgerIssue(E_INVALID_RECORD, line_number, exc.message))
            continue
        if record.seq != expected_seq:
            if record.seq < expected_seq:
                issues.append(
                    LedgerIssue(E_SEQ_DUPLICATE, line_number, f"seq {record.seq} 已出现（跳过）")
                )
                continue
            issues.append(
                LedgerIssue(
                    E_SEQ_GAP, line_number, f"seq 从 {expected_seq} 跳到 {record.seq}（保留记录）"
                )
            )
        expected_seq = record.seq + 1
        records.append(record)
        lines.append(raw)

    return LedgerRead(
        records=tuple(records),
        lines=tuple(lines),
        issues=tuple(issues),
        trailing_partial_bytes=0,
        file_size=total,
    )


@dataclass(frozen=True)
class ChainView:
    """`compress` 被解释后的逻辑视图（快照链）。"""

    records: tuple[Record, ...] = ()
    snapshots: Mapping[str, SnapshotRecord] = field(default_factory=dict)
    active: tuple[str, ...] = ()
    folds: tuple[CompressRecord, ...] = ()
    issues: tuple[LedgerIssue, ...] = ()

    # -- 查询 --------------------------------------------------------------

    @property
    def head(self) -> SnapshotRecord | None:
        """head = **全 Space 链（scope=full）的末条活跃快照**（按 seq；偏离 D-15）。

        非对齐压缩下，账本字面末行可能是 compress 记录、或已被折叠的快照行；
        只有「活跃链上 seq 最大的全 Space 快照」才是「当前状态」的正确锚点。
        P1.10 起账本可同时承载子树快照（scope=subtree:<page_id>），它们**不参与**
        全 Space head 的判定——子树链各自用 `head_of(scope)`。
        """

        return self.head_of(SCOPE_FULL)

    def head_of(self, scope: str) -> SnapshotRecord | None:
        """某条 scope 链的末条活跃快照（按 seq）。没有该 scope 的快照时返回 None。"""

        for snap_id in reversed(self.active):
            record = self.snapshots[snap_id]
            if record.scope == scope:
                return record
        return None

    def snapshots_of(self, scope: str) -> tuple[SnapshotRecord, ...]:
        """某条 scope 链上的全部快照（含已被折叠的），按 seq 升序。"""

        return tuple(
            self.snapshots[snap_id]
            for snap_id in sorted(self.snapshots, key=lambda item: self.snapshots[item].seq)
            if self.snapshots[snap_id].scope == scope
        )

    @property
    def head_seq(self) -> int | None:
        head = self.head
        return head.seq if head else None

    @property
    def folded(self) -> frozenset[str]:
        return frozenset(set(self.snapshots) - set(self.active))

    def walk(self) -> tuple[SnapshotRecord, ...]:
        """活跃链（全部 scope 的活跃快照，按 seq 升序）。

        P1.10 起同一账本可含子树快照，因此 `walk()` 不再等于「全 Space 链」；
        全 Space 链用 `walk_of(SCOPE_FULL)`。既有调用方（GC/索引）把活跃集合当
        「账本根」使用，多 scope 一视同仁地保护，语义不变。
        """

        return tuple(self.snapshots[snap_id] for snap_id in self.active)

    def walk_of(self, scope: str) -> tuple[SnapshotRecord, ...]:
        """某条 scope 链的活跃快照（按 seq 升序）。"""

        return tuple(
            self.snapshots[snap_id] for snap_id in self.active if self.snapshots[snap_id].scope == scope
        )

    def state_of(self, snap_id: str) -> str:
        if snap_id in self.active:
            return "active"
        if snap_id in self.snapshots:
            return "folded"
        return "unknown"

    def snapshot(self, snap_id: str) -> SnapshotRecord | None:
        return self.snapshots.get(snap_id)

    def compress_terminals(self) -> tuple[SnapshotRecord, ...]:
        """全部压缩的终态分片（`folded_into`），按账本顺序去重。

        GC 根 ④「压缩终态」= 这里返回的快照的 recovery_payload 对象
        （**含已被后续压缩折叠掉的老终态**——它是区间等价性的审计锚点）。
        """

        seen: dict[str, SnapshotRecord] = {}
        for fold in self.folds:
            record = self.snapshots.get(fold.folded_into)
            if record is not None and fold.folded_into not in seen:
                seen[fold.folded_into] = record
        return tuple(seen.values())

    def references(self) -> dict[str, tuple[int, ...]]:
        """摘要 → 引用它的账本 seq 列表（升序）。GC 用来解释「最后被谁引用」。

        注意：这里逐个展开 `snapshot_document` + `objects`，**不调用** `digests()`——
        `digests()` 的唯一消费者是 `gc.gc_roots`（D-6 闸门：除 gc.py 外禁用，防止在别处
        另起一套根集合）。
        """

        table: dict[str, list[int]] = {}
        for record in self.records:
            if not isinstance(record, SnapshotRecord):
                continue
            payload = record.recovery_payload
            for digest in (payload.snapshot_document, *payload.objects):
                table.setdefault(digest, []).append(record.seq)
        return {digest: tuple(seqs) for digest, seqs in table.items()}

    def log(self, *, limit: int | None = None) -> tuple[Record, ...]:
        if limit is None:
            return self.records
        return self.records[-limit:] if limit > 0 else ()


def chain_view(read: LedgerRead) -> ChainView:
    """把一次读解释成逻辑视图：应用全部 `compress` 记录，并校验它们。"""

    issues: list[LedgerIssue] = list(read.issues)
    snapshots: dict[str, SnapshotRecord] = {}
    active: list[str] = []
    folds: list[CompressRecord] = []
    lines = line_map(read)
    previous_by_scope: dict[str, SnapshotRecord] = {}

    for record in read.records:
        if isinstance(record, SnapshotRecord):
            if record.snap_id in snapshots:
                issues.append(
                    LedgerIssue(
                        E_DUPLICATE_SNAPSHOT,
                        record.seq,
                        f"snap_id {record.snap_id} 重复（跳过后者）",
                    )
                )
                continue
            # 父指针按 scope 各自成链：全 Space 链与每个子树链互不干扰（P1.10 R1）
            previous = previous_by_scope.get(record.scope)
            expected_parent = previous.snap_id if previous else None
            if record.parent != expected_parent:
                issues.append(
                    LedgerIssue(
                        E_CHAIN_BROKEN,
                        record.seq,
                        f"parent={record.parent!r}，但 scope={record.scope!r} 链上前一个快照是 "
                        f"{expected_parent!r}",
                    )
                )
            snapshots[record.snap_id] = record
            active.append(record.snap_id)
            previous_by_scope[record.scope] = record
            continue

        if isinstance(record, PinEventRecord):
            continue

        # compress
        folds.append(record)
        if record.from_seq > record.to_seq:
            issues.append(
                LedgerIssue(
                    E_COMPRESS_RANGE,
                    record.seq,
                    f"区间倒置：[{record.from_seq}..{record.to_seq}]",
                )
            )
            continue
        if record.folded_into not in snapshots:
            issues.append(
                LedgerIssue(
                    E_COMPRESS_RANGE,
                    record.seq,
                    f"folded_into={record.folded_into!r} 不是已知快照",
                )
            )
            continue
        in_range = [
            snap_id for snap_id in active if record.from_seq <= snapshots[snap_id].seq <= record.to_seq
        ]
        survivor = record.folded_into
        if survivor in in_range:
            issues.append(
                LedgerIssue(E_COMPRESS_RANGE, record.seq, "folded_into 落在被折叠区间内（自指）")
            )
            continue
        # 审计哈希：被折叠各行的原始字节必须对得上
        missing_lines = [
            seq for seq in range(record.from_seq, record.to_seq + 1) if seq not in lines
        ]
        if missing_lines:
            issues.append(
                LedgerIssue(
                    E_COMPRESS_AUDIT,
                    record.seq,
                    f"审计所需原行缺失：{missing_lines[:5]}",
                )
            )
            continue
        expected = tuple(
            line_digest(lines.get(seq, b"")) for seq in range(record.from_seq, record.to_seq + 1)
        )
        if record.audit_hashes != expected:
            issues.append(
                LedgerIssue(
                    E_COMPRESS_AUDIT,
                    record.seq,
                    f"审计哈希与账本原行不符（期望 {len(expected)} 项）",
                )
            )
            continue
        if not in_range:
            issues.append(
                LedgerIssue(
                    E_COMPRESS_NO_EFFECT,
                    record.seq,
                    f"区间 [{record.from_seq}..{record.to_seq}] 已无可折叠的活跃快照",
                )
            )
            continue
        first_index = active.index(in_range[0])
        remaining = [snap_id for snap_id in active if snap_id not in in_range]
        if survivor in remaining:
            remaining.remove(survivor)
        remaining.insert(min(first_index, len(remaining)), survivor)
        # D-1：非对齐压缩（把早期区间折叠进更晚的快照）会让插入位置与 seq 顺序冲突。
        # 活跃序列的**定义**始终是 seq 升序；冲突本身作为诊断报告（挂在压缩行上，
        # 每次读都会重现同一条描述，但不会污染后续追加的 parent 判定）。
        seqs = [snapshots[snap_id].seq for snap_id in remaining]
        if seqs != sorted(seqs):
            issues.append(
                LedgerIssue(
                    E_ACTIVE_ORDER_ANOMALY,
                    record.seq,
                    f"folded_into={survivor!r}（seq {snapshots[survivor].seq}）插入位置与活跃序列 "
                    f"seq 顺序冲突；已按 seq 重排（这是非对齐压缩的正常形态，head 取末条活跃快照）",
                )
            )
            remaining.sort(key=lambda snap_id: snapshots[snap_id].seq)
        active = remaining

    return ChainView(
        records=read.records,
        snapshots=snapshots,
        active=tuple(active),
        folds=tuple(folds),
        issues=tuple(issues),
    )


def audit_hashes_for(read: LedgerRead, from_seq: int, to_seq: int) -> tuple[str, ...]:
    """区间内各原始行的 sha256（`append_compress` 用；缺行直接拒绝）。"""

    lines = line_map(read)
    hashes: list[str] = []
    for seq in range(from_seq, to_seq + 1):
        line = lines.get(seq)
        if line is None:
            raise LedgerRejected(
                f"区间 [{from_seq}..{to_seq}] 里的 seq {seq} 不存在", code=E_COMPRESS_RANGE
            )
        hashes.append(line_digest(line))
    return tuple(hashes)


def line_map(read: LedgerRead) -> dict[int, bytes]:
    """seq → 原始行（一次性建表，避免区间校验退化成 O(n²)）。"""

    return {record.seq: line for record, line in zip(read.records, read.lines)}


# ---------------------------------------------------------------------------
# 写（接口 + 参考实现）
# ---------------------------------------------------------------------------


def validate_snapshot_write(
    *,
    snap_id: object,
    label: object,
    trigger: object,
    semantic_hash: object,
    recovery_payload: object,
    scope: object = SCOPE_FULL,
) -> None:
    """写侧前置校验（与读侧 `parse_record` 同口径）。

    为什么写侧也要校验：坏字段一旦落盘，读侧会把它当坏行跳过——**等于静默丢一次快照**。
    写侧拒绝（`LedgerRejected`）比「写进去之后读不回来」诚实得多。
    """

    try:
        _require_snap_id(snap_id)
        _require_text(label, "label")
        _require_text(trigger, "trigger")
        _require_digest(semantic_hash, "semantic_hash")
        _require_scope(scope)
    except LedgerCorrupt as exc:
        raise LedgerRejected(exc.message, code=E_INVALID_RECORD) from exc
    if not isinstance(recovery_payload, RecoveryPayload):
        raise LedgerRejected("recovery_payload 必须是 RecoveryPayload", code=E_INVALID_RECORD)


def validate_pin_event_write(
    *, action: object, target_kind: object, target_id: object, reason: object
) -> None:
    """pin 轨迹行的写侧校验（action/目标类型/文本长度）。"""

    if action not in PIN_ACTIONS:
        raise LedgerRejected(f"未知 pin action：{action!r}", code=E_INVALID_RECORD)
    if target_kind not in ("snapshot", "object"):
        raise LedgerRejected(f"未知 pin target kind：{target_kind!r}", code=E_INVALID_RECORD)
    try:
        _require_text(target_id, "target.id")
        _require_text(reason, "reason")
    except LedgerCorrupt as exc:
        raise LedgerRejected(exc.message, code=E_INVALID_RECORD) from exc


def build_snapshot_record(
    read: LedgerRead,
    view: ChainView,
    *,
    snap_id: str,
    label: str,
    trigger: str,
    semantic_hash: str,
    recovery_payload: RecoveryPayload,
    parent: str | None,
    scope: str = SCOPE_FULL,
) -> SnapshotRecord:
    """写侧「造一条快照行」的唯一实现（D-7：两个后端共用，杜绝口径漂移）。

    校验顺序即契约：字段形态 → snap_id 未占用 → parent 必须是**同 scope 链**的当前 head
    （或省略）。P1.10 起 scope 各自成链：全 Space 链的 head 与子树链的 head 互不干扰。
    """

    validate_snapshot_write(
        snap_id=snap_id,
        label=label,
        trigger=trigger,
        semantic_hash=semantic_hash,
        recovery_payload=recovery_payload,
        scope=scope,
    )
    if snap_id in view.snapshots:
        raise LedgerRejected(f"snap_id 重复：{snap_id}", code=E_DUPLICATE_SNAPSHOT)
    current = view.head_of(scope)
    wanted = current.snap_id if current else None
    if parent is not None and parent != wanted:
        raise LedgerRejected(
            f"parent={parent!r} 与 scope={scope!r} 链的当前 head={wanted!r} 不符",
            code=E_PARENT_MISMATCH,
        )
    return SnapshotRecord(
        seq=next_seq(read),
        snap_id=snap_id,
        label=label,
        trigger=trigger,
        semantic_hash=semantic_hash,
        recovery_payload=recovery_payload,
        parent=wanted,
        scope=scope,
    )


def build_compress_record(
    read: LedgerRead,
    view: ChainView,
    *,
    from_seq: int,
    to_seq: int,
    folded_into: str,
) -> CompressRecord:
    """造一条压缩登记：终态必须已知、区间必须是快照行、审计哈希取自原行字节。"""

    if folded_into not in view.snapshots:
        raise LedgerRejected(
            f"folded_into={folded_into!r} 不是已知快照", code=E_UNKNOWN_SNAPSHOT
        )
    for seq in range(from_seq, to_seq + 1):
        record = read.record(seq)
        if not isinstance(record, SnapshotRecord):
            raise LedgerRejected(f"区间里的 seq {seq} 不是快照行", code=E_COMPRESS_RANGE)
    return CompressRecord(
        seq=next_seq(read),
        from_seq=from_seq,
        to_seq=to_seq,
        folded_into=folded_into,
        audit_hashes=audit_hashes_for(read, from_seq, to_seq),
    )


def build_pin_event_record(
    read: LedgerRead,
    *,
    action: str,
    target_kind: str,
    target_id: str,
    reason: str = "",
) -> PinEventRecord:
    validate_pin_event_write(
        action=action, target_kind=target_kind, target_id=target_id, reason=reason
    )
    return PinEventRecord(
        seq=next_seq(read),
        action=action,
        target_kind=target_kind,
        target_id=target_id,
        reason=reason,
    )


def next_seq(read: LedgerRead) -> int:
    """下一条有效记录的 seq（= 末条有效记录 +1；空账本从 1 起）。"""

    return 1 if read.head_seq is None else read.head_seq + 1


class Ledger(abc.ABC):
    """追加式账本接口。

    写方法都在**写时**做前置校验（父指针/压缩区间），不把坏链留到读侧才发现；
    读侧的容错仍然保留（历史可能被外部工具动过）。
    """

    schema = LEDGER_SCHEMA

    @abc.abstractmethod
    def read(self) -> LedgerRead:
        """读全部有效记录（含诊断）。"""

    def view(self) -> ChainView:
        return chain_view(self.read())

    def head(self) -> SnapshotRecord | None:
        return self.view().head

    @abc.abstractmethod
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
        """追加一条快照行。`parent` 省略 = 自动接**同 scope 链**的当前 head。

        `if_match_sha256`（R2）：账本当前字节的 sha256 必须与期望一致，否则
        `LedgerRejected(code=revision_conflict)`——供 Session 归档等需要乐观锁的调用方使用。
        """

    @abc.abstractmethod
    def append_compress(
        self, *, from_seq: int, to_seq: int, folded_into: str
    ) -> CompressRecord:
        """追加一条压缩登记（区间按账本 seq 计）。"""

    @abc.abstractmethod
    def append_pin_event(
        self,
        *,
        action: str,
        target_kind: str,
        target_id: str,
        reason: str = "",
        if_match_sha256: str | None = None,
    ) -> PinEventRecord:
        """追加一条 pin 变更轨迹（权威表仍是 pins.json）。"""


class MemoryLedger(Ledger):
    """内存账本：接口契约用例与 GC/视图用例的基准实现。"""

    def __init__(self, initial: bytes = b"") -> None:
        self._data = bytes(initial)

    @property
    def data(self) -> bytes:
        """账本原始字节（诊断/测试断言「只追加、不改写」用）。"""

        return self._data

    def read(self) -> LedgerRead:
        return read_ledger(self._data)

    def _append(self, record: Record) -> Record:
        self._data += encode_record(record)
        return record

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
        self._check_condition(if_match_sha256)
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
        return self._append(record)  # type: ignore[return-value]

    def _check_condition(self, if_match_sha256: str | None) -> None:
        if if_match_sha256 is None:
            return
        actual = hashlib.sha256(self._data).hexdigest()
        if actual != if_match_sha256:
            raise LedgerRejected(
                f"账本条件写失败：期望 sha256 {if_match_sha256[:12]}…，实际 {actual[:12]}…",
                code=E_REVISION_CONFLICT,
            )

    def append_compress(
        self, *, from_seq: int, to_seq: int, folded_into: str
    ) -> CompressRecord:
        read = self.read()
        record = build_compress_record(
            read,
            chain_view(read),
            from_seq=from_seq,
            to_seq=to_seq,
            folded_into=folded_into,
        )
        return self._append(record)  # type: ignore[return-value]

    def append_pin_event(
        self,
        *,
        action: str,
        target_kind: str,
        target_id: str,
        reason: str = "",
        if_match_sha256: str | None = None,
    ) -> PinEventRecord:
        self._check_condition(if_match_sha256)
        record = build_pin_event_record(
            self.read(),
            action=action,
            target_kind=target_kind,
            target_id=target_id,
            reason=reason,
        )
        return self._append(record)  # type: ignore[return-value]


__all__ = [
    "E_ACTIVE_ORDER_ANOMALY",
    "E_BLANK_LINE",
    "E_CHAIN_BROKEN",
    "E_COMPRESS_AUDIT",
    "E_COMPRESS_NO_EFFECT",
    "E_COMPRESS_RANGE",
    "E_DUPLICATE_SNAPSHOT",
    "E_ENCODING",
    "E_HALF_LINE",
    "E_INVALID_JSON",
    "E_INVALID_RECORD",
    "E_PARENT_MISMATCH",
    "E_REVISION_CONFLICT",
    "E_SEQ_DUPLICATE",
    "E_SEQ_GAP",
    "E_UNCOMMITTED_LINE",
    "E_UNKNOWN_SNAPSHOT",
    "E_WRITE_FAILED",
    "KINDS",
    "KIND_COMPRESS",
    "KIND_PIN",
    "KIND_SNAPSHOT",
    "LEDGER_SCHEMA",
    "ChainView",
    "CompressRecord",
    "Ledger",
    "LedgerCorrupt",
    "LedgerError",
    "LedgerIssue",
    "LedgerRead",
    "LedgerRejected",
    "MemoryLedger",
    "PIN_ADD",
    "PIN_ACTIONS",
    "PIN_REMOVE",
    "SCOPE_FULL",
    "SCOPE_RE",
    "SCOPE_SUBTREE_PREFIX",
    "SNAP_ID_RE",
    "PinEventRecord",
    "Record",
    "RecoveryPayload",
    "SnapshotRecord",
    "audit_hashes_for",
    "build_compress_record",
    "build_pin_event_record",
    "build_snapshot_record",
    "chain_view",
    "encode_record",
    "is_snap_id",
    "is_scope",
    "line_digest",
    "next_seq",
    "parse_record",
    "read_ledger",
    "record_to_dict",
    "validate_pin_event_write",
    "validate_snapshot_write",
]

"""账本语义（P1.4）：追加 / 读取区间 / head / 半行容错 / compress 的 walk 解释。

语义用例跑 `MemoryLedger`（纯字节，不触目录）；物理落盘（`.wiki/ledger.jsonl`、
半行修复、CRLF 检查）在 `test_store_fs.py` / `test_store_crash.py`。
"""

from __future__ import annotations

import hashlib
import json

import pytest

from arca_wiki import store as S
from storefix import sha256


def doc(body: bytes = b"doc") -> str:
    return sha256(body)


def payload(body: bytes = b"doc", objects: tuple[str, ...] = ()) -> S.RecoveryPayload:
    return S.RecoveryPayload(snapshot_document=doc(body), objects=objects)


def append(ledger, snap_id: str, *, body: bytes = b"doc", parent: str | None = None, **kwargs):
    return ledger.append_snapshot(
        snap_id=snap_id,
        label=kwargs.pop("label", snap_id),
        trigger=kwargs.pop("trigger", "manual"),
        semantic_hash=doc(body),
        recovery_payload=payload(body),
        parent=parent,
    )


@pytest.fixture(params=["memory", "fs"])
def ledger(request, tmp_path):
    """D-7：账本语义**两个后端跑同一组用例**（此前只跑内存版，FS 实现的口径漂移无人抓）。

    后端差异只在物理面（追加/截尾/回读），语义面（记录/视图/诊断/审计哈希）必须一致。
    两实现共用 `ledger.py` 的 `build_*` 与 `chain_view`，所以「同一组用例」不是巧合而是结构保证。
    """

    if request.param == "memory":
        return S.MemoryLedger()
    layout = S.StoreLayout.for_space(tmp_path / "space").ensure()
    return S.FilesystemLedger(layout)


# ---------------------------------------------------------------------------
# 追加与链
# ---------------------------------------------------------------------------


def test_append_snapshot_assigns_seq_from_one(ledger):
    first = append(ledger, "s1")
    second = append(ledger, "s2")
    assert (first.seq, second.seq) == (1, 2)


def test_append_snapshot_auto_parent_chains(ledger):
    first = append(ledger, "s1")
    second = append(ledger, "s2")
    assert first.parent is None
    assert second.parent == "s1"


def test_append_snapshot_explicit_parent_accepted(ledger):
    append(ledger, "s1")
    record = append(ledger, "s2", parent="s1")
    assert record.parent == "s1"


def test_append_snapshot_parent_mismatch_rejected(ledger):
    append(ledger, "s1")
    with pytest.raises(S.LedgerRejected) as info:
        append(ledger, "s2", parent="s-other")
    assert info.value.code == "ledger_parent_mismatch"


def test_append_snapshot_duplicate_id_rejected(ledger):
    append(ledger, "s1")
    with pytest.raises(S.LedgerRejected) as info:
        append(ledger, "s1")
    assert info.value.code == "ledger_duplicate_snapshot"


@pytest.mark.parametrize("snap_id", ["", "has space", "../escape", "a/b", "-leading", "x" * 80])
def test_append_snapshot_invalid_id_rejected(ledger, snap_id):
    with pytest.raises(S.LedgerRejected):
        append(ledger, snap_id)


def test_head_is_last_snapshot(ledger):
    append(ledger, "s1")
    append(ledger, "s2")
    assert ledger.head().snap_id == "s2"
    assert ledger.read().head_seq == 2


def test_empty_ledger_head_is_none(ledger):
    assert ledger.head() is None
    assert ledger.read().records == ()
    assert ledger.read().issues == ()


def test_ledger_bytes_only_grow(ledger):
    append(ledger, "s1")
    before = ledger.data
    append(ledger, "s2")
    assert ledger.data.startswith(before)
    assert ledger.data[len(before) :].endswith(b"\n")


# ---------------------------------------------------------------------------
# 行编码（审计对象）
# ---------------------------------------------------------------------------


def test_encode_record_is_lf_terminated_and_has_no_cr(ledger):
    append(ledger, "s1")
    assert ledger.data.endswith(b"\n")
    assert b"\r" not in ledger.data


def test_encode_record_sorts_keys():
    record = S.SnapshotRecord(
        seq=1,
        snap_id="s1",
        label="l",
        trigger="t",
        semantic_hash=doc(),
        recovery_payload=payload(),
        parent=None,
    )
    text = S.encode_record(record).decode("utf-8").strip()
    assert text.startswith('{"kind":"snapshot","label":"l","parent":null,"recovery_payload"')
    assert json.loads(text)["seq"] == 1


def test_encode_record_is_deterministic():
    record = S.SnapshotRecord(
        seq=1,
        snap_id="s1",
        label="l",
        trigger="t",
        semantic_hash=doc(),
        recovery_payload=payload(objects=(doc(b"x"),)),
        parent=None,
    )
    assert S.encode_record(record) == S.encode_record(record)


def test_line_digest_matches_sha256_of_line(ledger):
    append(ledger, "s1")
    assert S.line_digest(ledger.data) == hashlib.sha256(ledger.data).hexdigest()


# ---------------------------------------------------------------------------
# 严格读（坏记录不进视图）
# ---------------------------------------------------------------------------


def test_parse_unknown_kind_rejected():
    with pytest.raises(S.LedgerCorrupt):
        S.parse_record({"seq": 1, "kind": "merge"})


def test_parse_unknown_field_rejected():
    with pytest.raises(S.LedgerCorrupt):
        S.parse_record({"seq": 1, "kind": "pin", "action": "add", "target": {"kind": "object", "id": doc()}, "reason": "", "extra": 1})


def test_parse_missing_field_rejected():
    with pytest.raises(S.LedgerCorrupt):
        S.parse_record({"seq": 1, "kind": "compress", "folds": {"from_seq": 1, "to_seq": 1}})


def test_parse_rejects_short_digest():
    with pytest.raises(S.LedgerCorrupt):
        S.parse_record(
            {
                "seq": 1,
                "kind": "snapshot",
                "snap_id": "s1",
                "label": "",
                "trigger": "t",
                "semantic_hash": "abc",
                "recovery_payload": {"snapshot_document": doc(), "objects": []},
                "parent": None,
            }
        )


def test_parse_rejects_recovery_payload_missing_objects():
    """D-4：`objects` 缺字段 = 记录不完整（不许默认成空数组，否则审计口径被悄悄放宽）。"""

    with pytest.raises(S.LedgerCorrupt) as info:
        S.parse_record(
            {
                "seq": 1,
                "kind": "snapshot",
                "snap_id": "s1",
                "label": "",
                "trigger": "t",
                "semantic_hash": doc(),
                "recovery_payload": {"snapshot_document": doc()},
                "parent": None,
            }
        )
    assert info.value.code == "ledger_invalid_record"


def test_recovery_payload_rejects_bad_object_digest():
    with pytest.raises(ValueError):
        S.RecoveryPayload(snapshot_document="not-a-digest")


def test_recovery_payload_digests_includes_document():
    item = payload(b"d", objects=(doc(b"o"),))
    assert item.digests() == {item.snapshot_document, doc(b"o")}


# ---------------------------------------------------------------------------
# 读侧容错（半行 / 坏行 / 跳号）
# ---------------------------------------------------------------------------


def test_read_half_line_is_not_a_record(ledger):
    append(ledger, "s1")
    partial = b'{"seq":2,"kind":"snap'
    read = S.read_ledger(ledger.data + partial)
    assert len(read.records) == 1
    assert read.trailing_partial_bytes == len(partial)
    assert read.effective_bytes == len(ledger.data)
    assert [issue.code for issue in read.issues] == ["ledger_half_line"]


def test_read_complete_line_without_newline_reports_uncommitted(ledger):
    """D-3：完整 JSON 记录缺换行 ≠ 半行——它可能已经写进去了，必须人工确认，不能当垃圾截掉。"""

    append(ledger, "s1")
    append(ledger, "s2")
    data = ledger.data.rstrip(b"\n")
    read = S.read_ledger(data)
    assert [record.snap_id for record in read.records] == ["s1"]
    assert read.trailing_partial_bytes > 0
    assert [issue.code for issue in read.issues] == ["ledger_uncommitted_line"]
    assert "人工确认" in read.issues[0].detail


def test_read_blank_line_reported(ledger):
    append(ledger, "s1")
    read = S.read_ledger(ledger.data + b"\n")
    assert len(read.records) == 1
    assert [issue.code for issue in read.issues] == ["ledger_blank_line"]


def test_read_invalid_json_reported_and_skipped(ledger):
    append(ledger, "s1")
    read = S.read_ledger(ledger.data + b"{not json}\n")
    assert len(read.records) == 1
    assert [issue.code for issue in read.issues] == ["ledger_invalid_json"]


def test_read_encoding_error_reported(ledger):
    append(ledger, "s1")
    read = S.read_ledger(ledger.data + b"\xff\xfe\n")
    assert [issue.code for issue in read.issues] == ["ledger_encoding"]


def test_read_seq_duplicate_keeps_first(ledger):
    append(ledger, "s1")
    duplicate = json.loads(ledger.data) | {"snap_id": "other"}
    read = S.read_ledger(ledger.data + (json.dumps(duplicate) + "\n").encode())
    assert [record.snap_id for record in read.records] == ["s1"]
    assert [issue.code for issue in read.issues] == ["ledger_seq_duplicate"]


def test_read_seq_gap_reported_but_record_kept(ledger):
    append(ledger, "s1")
    entry = json.loads(ledger.data)
    entry["seq"] = 5
    entry["snap_id"] = "s5"
    entry["parent"] = "s1"
    read = S.read_ledger(ledger.data + (json.dumps(entry) + "\n").encode())
    assert [record.seq for record in read.records] == [1, 5]
    assert "ledger_seq_gap" in [issue.code for issue in read.issues]


def test_read_crlf_line_tolerated(ledger):
    append(ledger, "s1")
    assert S.read_ledger(ledger.data.replace(b"\n", b"\r\n")).records[0].snap_id == "s1"


def test_issue_to_violation_carries_line_number(ledger):
    append(ledger, "s1")
    read = S.read_ledger(ledger.data + b"{bad\n")
    violation = read.issues[0].to_violation()
    assert violation.code == "ledger_invalid_json"
    assert "第 2 行" in violation.message


def test_issue_severity_mapping_splits_tolerable_from_breaking():
    """D-11 + P1.6：坏行/跳号/顺序异常 = warning；链条断裂/审计不符 = error；未登记 = error。"""

    warning_codes = (
        S.E_HALF_LINE,
        S.E_UNCOMMITTED_LINE,
        S.E_INVALID_JSON,
        S.E_INVALID_RECORD,
        S.E_SEQ_GAP,
        S.E_SEQ_DUPLICATE,
        S.E_COMPRESS_NO_EFFECT,
        # P1.6 裁定：非对齐压缩是合法历史形态，顺序异常只是「按 seq 重排」的诊断
        S.E_ACTIVE_ORDER_ANOMALY,
    )
    for code in warning_codes:
        issue = S.LedgerIssue(code, 1)
        assert issue.severity == "warning", code
        assert issue.to_violation().severity == "warning"

    error_codes = (
        S.E_CHAIN_BROKEN,
        S.E_DUPLICATE_SNAPSHOT,
        S.E_COMPRESS_RANGE,
        S.E_COMPRESS_AUDIT,
        "some_future_code",
    )
    for code in error_codes:
        issue = S.LedgerIssue(code, 1)
        assert issue.severity == "error", code
        assert issue.to_violation().severity == "error"


# ---------------------------------------------------------------------------
# 逻辑视图（compress 的解释）
# ---------------------------------------------------------------------------


def test_chain_view_head_and_active_order(ledger):
    for name in ("s1", "s2", "s3"):
        append(ledger, name)
    view = ledger.view()
    assert view.active == ("s1", "s2", "s3")
    assert view.head.snap_id == "s3"
    assert [record.snap_id for record in view.walk()] == ["s1", "s2", "s3"]


def test_chain_parent_mismatch_reported(ledger):
    append(ledger, "s1")
    entry = json.loads(ledger.data.splitlines()[0])
    entry["seq"] = 2
    entry["snap_id"] = "s2"
    entry["parent"] = "ghost"
    led = S.MemoryLedger(ledger.data + (json.dumps(entry) + "\n").encode())
    assert "ledger_chain_broken" in [issue.code for issue in led.view().issues]


def test_pin_events_do_not_join_chain(ledger):
    append(ledger, "s1")
    ledger.append_pin_event(action="add", target_kind="snapshot", target_id="s1")
    view = ledger.view()
    assert view.active == ("s1",)
    assert view.head.snap_id == "s1"
    assert [record.kind for record in ledger.read().records] == ["snapshot", "pin"]


def test_compress_folds_range_into_terminal(ledger):
    first = append(ledger, "s1")
    second = append(ledger, "s2")
    append(ledger, "s3")
    fold = ledger.append_compress(from_seq=first.seq, to_seq=second.seq, folded_into="s3")
    view = ledger.view()
    assert view.active == ("s3",)
    assert view.folded == {"s1", "s2"}
    assert view.state_of("s1") == "folded"
    assert view.state_of("s3") == "active"
    assert view.state_of("ghost") == "unknown"
    assert fold.audit_hashes == (
        S.line_digest(ledger.read().line_of(1) or b""),
        S.line_digest(ledger.read().line_of(2) or b""),
    )


def test_compress_audit_hashes_are_original_line_digests(ledger):
    append(ledger, "s1")
    append(ledger, "s2")
    append(ledger, "s3")
    lines = list(ledger.data.splitlines(keepends=True)[:2])
    fold = ledger.append_compress(from_seq=1, to_seq=2, folded_into="s3")
    assert fold.audit_hashes == (sha256(lines[0]), sha256(lines[1]))


def test_compress_tamper_reported_and_not_applied(ledger):
    append(ledger, "s1")
    append(ledger, "s2")
    append(ledger, "s3")
    ledger.append_compress(from_seq=1, to_seq=2, folded_into="s3")
    tampered = bytearray(ledger.data)
    index = tampered.find(b'"label":"s1"')
    tampered[index + 9 : index + 11] = b"XX"  # 只改标签文字：行仍合法，但字节哈希变了
    view = S.chain_view(S.read_ledger(bytes(tampered)))
    assert "ledger_compress_audit_mismatch" in [issue.code for issue in view.issues]
    assert view.active == ("s1", "s2", "s3")  # 压缩未被采信


def test_compress_unknown_terminal_rejected(ledger):
    append(ledger, "s1")
    with pytest.raises(S.LedgerRejected) as info:
        ledger.append_compress(from_seq=1, to_seq=1, folded_into="ghost")
    assert info.value.code == "ledger_unknown_snapshot"


def test_compress_range_must_be_snapshot_rows(ledger):
    append(ledger, "s1")
    ledger.append_pin_event(action="add", target_kind="object", target_id=sha256(b"x"))
    with pytest.raises(S.LedgerRejected) as info:
        ledger.append_compress(from_seq=1, to_seq=2, folded_into="s1")
    assert info.value.code == "ledger_compress_range_invalid"


def test_compress_self_reference_rejected_by_view(ledger):
    append(ledger, "s1")
    entry = {
        "seq": 2,
        "kind": "compress",
        "folds": {"from_seq": 1, "to_seq": 1},
        "folded_into": "s1",
        "audit_hashes": [S.line_digest(ledger.data)],
    }
    view = S.chain_view(S.read_ledger(ledger.data + (json.dumps(entry) + "\n").encode()))
    assert "ledger_compress_range_invalid" in [issue.code for issue in view.issues]
    assert view.active == ("s1",)


def test_compress_no_effect_reported(ledger):
    append(ledger, "s1")
    append(ledger, "s2")
    ledger.append_compress(from_seq=1, to_seq=1, folded_into="s2")
    # 再折叠同一区间：已无活跃快照可折
    fold = ledger.append_compress(from_seq=1, to_seq=1, folded_into="s2")
    view = ledger.view()
    assert fold.seq == 4
    assert "ledger_compress_no_effect" in [issue.code for issue in view.issues]
    assert view.active == ("s2",)


def test_compress_terminal_survives_later_compression(ledger):
    append(ledger, "s1")
    append(ledger, "s2")
    append(ledger, "s3")
    append(ledger, "s4")
    append(ledger, "s5")
    ledger.append_compress(from_seq=1, to_seq=2, folded_into="s3")
    ledger.append_compress(from_seq=3, to_seq=4, folded_into="s5")
    view = ledger.view()
    assert view.active == ("s5",)
    assert [record.snap_id for record in view.compress_terminals()] == ["s3", "s5"]
    assert view.state_of("s3") == "folded"


def test_compress_non_aligned_range_keeps_active_sorted_and_head_last(ledger):
    """D-1：把早期区间折叠进**更晚**的快照（非对齐）时，活跃序列必须仍按 seq 升序、head=末条活跃。"""

    for name in ("s1", "s2", "s3", "s4", "s5", "s6"):
        append(ledger, name)
    ledger.append_compress(from_seq=1, to_seq=2, folded_into="s6")
    view = ledger.view()
    assert view.active == ("s3", "s4", "s5", "s6")
    assert [record.seq for record in view.walk()] == sorted(record.seq for record in view.walk())
    assert view.head.snap_id == "s6"
    assert [issue.code for issue in view.issues] == ["ledger_active_order_anomaly"]
    # P1.6：非对齐压缩是合法历史形态 → 顺序异常只报 warning（不阻断、不改退出码）
    assert [issue.severity for issue in view.issues] == ["warning"]


def test_aligned_compress_has_no_order_anomaly(ledger):
    for name in ("s1", "s2", "s3", "s4", "s5", "s6"):
        append(ledger, name)
    ledger.append_compress(from_seq=1, to_seq=2, folded_into="s3")
    ledger.append_compress(from_seq=3, to_seq=4, folded_into="s5")
    view = ledger.view()
    assert view.active == ("s5", "s6")
    assert view.head.snap_id == "s6"
    assert "ledger_active_order_anomaly" not in [issue.code for issue in view.issues]


def test_active_order_anomaly_is_reported_once_and_does_not_poison_later_appends(ledger):
    """异常是一次性的顺序描述（挂在压缩行上），不会让后续追加永久报 chain_broken。"""

    for name in ("s1", "s2", "s3", "s4", "s5", "s6"):
        append(ledger, name)
    ledger.append_compress(from_seq=1, to_seq=2, folded_into="s6")
    appended = append(ledger, "s7")
    assert appended.parent == "s6"
    view = ledger.view()
    codes = [issue.code for issue in view.issues]
    assert codes == ["ledger_active_order_anomaly"]
    assert view.head.snap_id == "s7"
    assert view.active == ("s3", "s4", "s5", "s6", "s7")


def test_audit_hashes_for_missing_seq_rejected(ledger):
    append(ledger, "s1")
    with pytest.raises(S.LedgerRejected):
        S.audit_hashes_for(ledger.read(), 1, 2)


def test_references_map_digest_to_seqs(ledger):
    first = append(ledger, "s1")
    view = ledger.view()
    reference = first.recovery_payload.snapshot_document
    assert view.references()[reference] == (1,)


def test_log_returns_records_with_limit(ledger):
    for name in ("s1", "s2", "s3"):
        append(ledger, name)
    assert len(ledger.view().log()) == 3
    assert [record.snap_id for record in ledger.view().log(limit=2)] == ["s2", "s3"]


def test_records_between_reads_inclusive_range(ledger):
    for name in ("s1", "s2", "s3", "s4"):
        append(ledger, name)
    read = ledger.read()
    assert [record.snap_id for record in read.records_between(2, 3)] == ["s2", "s3"]
    assert [record.snap_id for record in read.records_between(3, 9)] == ["s3", "s4"]
    assert read.records_between(9, 9) == ()


def test_ledger_schema_constant():
    assert S.LEDGER_SCHEMA == "wiki-ledger/v1"
    assert S.KINDS == ("snapshot", "compress", "pin")

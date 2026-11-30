"""P1.10 R1 · 账本 scope：全 Space 链与子树链各自成链、字节级向后兼容。"""

from __future__ import annotations

import json

import pytest

from arca_wiki import store as S

DOC = "a" * 64
OBJ = "b" * 64


def payload(document: str = DOC, objects: tuple[str, ...] = ()) -> S.RecoveryPayload:
    return S.RecoveryPayload(document, objects)


def add(ledger: S.Ledger, snap_id: str, *, scope: str = "full", parent: str | None = None):
    return ledger.append_snapshot(
        snap_id=snap_id,
        label=snap_id,
        trigger="manual",
        semantic_hash=DOC,
        recovery_payload=payload(),
        parent=parent,
        scope=scope,
    )


def test_full_then_subtree_both_start_new_chain():
    ledger = S.MemoryLedger()
    full = add(ledger, "s_full")
    sub = add(ledger, "s_sub", scope="subtree:page_a")

    assert full.parent is None
    assert sub.parent is None  # 子树链的第一个快照不挂到全 Space 链上
    assert ledger.view().issues == ()


def test_subtree_chain_chains_within_scope():
    ledger = S.MemoryLedger()
    first = add(ledger, "s_sub1", scope="subtree:page_a")
    second = add(ledger, "s_sub2", scope="subtree:page_a")
    other = add(ledger, "s_sub3", scope="subtree:page_b")

    assert first.parent is None
    assert second.parent == "s_sub1"
    assert other.parent is None


def test_head_stays_full_scope_when_subtree_snapshot_is_last():
    ledger = S.MemoryLedger()
    add(ledger, "s_full")
    add(ledger, "s_sub", scope="subtree:page_a")

    view = ledger.view()
    assert view.head is not None and view.head.snap_id == "s_full"
    assert view.head_of("subtree:page_a").snap_id == "s_sub"
    assert [record.snap_id for record in view.walk_of("full")] == ["s_full"]
    assert [record.snap_id for record in view.walk_of("subtree:page_a")] == ["s_sub"]


def test_head_is_none_when_only_subtree_snapshots_exist():
    ledger = S.MemoryLedger()
    add(ledger, "s_sub", scope="subtree:page_a")
    view = ledger.view()
    assert view.head is None
    assert view.head_of("subtree:page_a").snap_id == "s_sub"


def test_parent_must_match_same_scope_head():
    ledger = S.MemoryLedger()
    add(ledger, "s_full")
    with pytest.raises(S.LedgerRejected) as exc:
        add(ledger, "s_sub", scope="subtree:page_a", parent="s_full")
    assert exc.value.code == "ledger_parent_mismatch"


def test_parse_legacy_line_without_scope_is_full():
    line = {
        "seq": 1,
        "kind": "snapshot",
        "snap_id": "s1",
        "label": "l",
        "trigger": "t",
        "semantic_hash": DOC,
        "recovery_payload": {"snapshot_document": DOC, "objects": []},
        "parent": None,
    }
    record = S.parse_record(line)
    assert isinstance(record, S.SnapshotRecord)
    assert record.scope == "full"


def test_full_record_serialization_stays_byte_compatible():
    record = S.SnapshotRecord(
        seq=1,
        snap_id="s1",
        label="l",
        trigger="t",
        semantic_hash=DOC,
        recovery_payload=payload(),
        parent=None,
    )
    data = S.encode_record(record)
    assert b'"scope"' not in data
    assert json.loads(data)["snap_id"] == "s1"


def test_subtree_record_serialization_carries_scope():
    record = S.SnapshotRecord(
        seq=1,
        snap_id="s1",
        label="l",
        trigger="t",
        semantic_hash=DOC,
        recovery_payload=payload(),
        parent=None,
        scope="subtree:page_a",
    )
    data = S.encode_record(record)
    assert json.loads(data)["scope"] == "subtree:page_a"


def test_invalid_scope_rejected_on_write():
    ledger = S.MemoryLedger()
    with pytest.raises(S.LedgerRejected) as exc:
        add(ledger, "s1", scope="page_a")
    assert exc.value.code == "ledger_invalid_record"


def test_invalid_scope_rejected_on_read():
    with pytest.raises(S.LedgerCorrupt):
        S.parse_record(
            {
                "seq": 1,
                "kind": "snapshot",
                "snap_id": "s1",
                "label": "l",
                "trigger": "t",
                "semantic_hash": DOC,
                "recovery_payload": {"snapshot_document": DOC, "objects": []},
                "parent": None,
                "scope": "subtree:",
            }
        )


def test_is_scope_helper():
    assert S.is_scope("full")
    assert S.is_scope("subtree:page-a_1")
    assert not S.is_scope("subtree:")
    assert not S.is_scope("")


def test_fs_ledger_roundtrips_subtree_scope(tmp_path):
    import storefix

    store = storefix.make_store(tmp_path)
    add(store.ledger, "s_sub", scope="subtree:page_a")
    view = S.FilesystemStore.open(tmp_path).ledger.view()
    assert view.head_of("subtree:page_a").scope == "subtree:page_a"
    assert view.issues == ()

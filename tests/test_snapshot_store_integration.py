"""snapshot × store 的接缝（P14-3 载荷契约 + 账本链回读 + GC 有根）。

本批**不做**完整业务流（那是 P1.6），只证明三件事：

1. `SnapshotDocument.payload()` 就是 P14-3 的载荷形状，`RecoveryPayload(**payload)` 直接成立；
2. 「内容按 sha256 入池 → 账本追加 → walk 回读 → CAS 取回 → 复算语义」这条链闭合，`diff` 恒等；
3. 账本行登记了文档与 blob ⇒ GC 的「活跃账本引用」根真的保护它们（不是空口承诺）。
"""

from __future__ import annotations

import snapfix
import storefix
import wikifx as fx

from arca_wiki import store as S
from arca_wiki.core.content import ast
from arca_wiki.snapshot import SnapshotDocument, diff, semantic_hash_of


def publish(store, doc: SnapshotDocument, *, label: str = "p1.5", parent: str | None = None):
    """把快照入池（文档 + 已声明 blob）+ 账本追加；返回账本记录。"""

    stored = store.cas.put(doc.document_bytes)
    assert stored == doc.document_digest, "CAS 摘要必须等于文档自摘要"
    return store.ledger.append_snapshot(
        snap_id=doc.snap_id,
        label=label,
        trigger=doc.document["trigger"],
        semantic_hash=doc.semantic_hash,
        recovery_payload=S.RecoveryPayload(**doc.payload()),
        parent=parent,
    )


def test_payload_matches_p14_3_shape_and_constructs_recovery_payload():
    doc = snapfix.snap(snapfix.space_with_files())
    payload = doc.payload()
    assert set(payload) == {"snapshot_document", "objects"}
    recovery = S.RecoveryPayload(**payload)
    assert recovery.snapshot_document == doc.document_digest
    assert tuple(recovery.objects) == doc.objects
    assert recovery.to_dict() == payload


def test_chain_roundtrip_through_ledger_and_cas(tmp_path):
    doc = snapfix.snap(snapfix.shelf_space())
    store = storefix.make_store(tmp_path)

    record = publish(store, doc, label="p1.5-chain")

    view = store.ledger.view()
    assert view.head is not None and view.head.snap_id == doc.snap_id
    assert [item.snap_id for item in view.walk()] == [doc.snap_id]
    assert view.head.semantic_hash == doc.semantic_hash

    # walk 回读 → 载荷 → CAS 取回 → 复算语义
    data = store.cas.get(view.head.recovery_payload.snapshot_document)
    recovered = SnapshotDocument.from_bytes(data)
    assert recovered.semantic_hash == doc.semantic_hash
    assert semantic_hash_of(recovered.semantics) == doc.semantic_hash
    assert diff(doc, recovered).equivalent is True
    assert record.seq == 1


def test_recovery_payload_is_enough_to_rebuild_semantics_without_the_original_model(tmp_path):
    from arca_wiki.snapshot import model_from_semantics, project_semantics, snapshot_semantics

    model = snapfix.shelf_space()
    doc = snapfix.snap(model)
    store = storefix.make_store(tmp_path)
    publish(store, doc)

    view = store.ledger.view()
    recovered = SnapshotDocument.from_bytes(store.cas.get(view.head.recovery_payload.snapshot_document))
    rebuilt = model_from_semantics(recovered.semantics)
    rebuilt_semantics = snapshot_semantics(rebuilt)
    assert project_semantics(rebuilt_semantics) == project_semantics(doc.semantics)


def test_two_snapshots_chain_and_both_documents_survive(tmp_path):
    store = storefix.make_store(tmp_path)
    first = snapfix.snap(snapfix.shelf_space())
    second = snapfix.snap(snapfix.rich_space([fx.rich_page("page_root", (ast.Paragraph((ast.Text(text="根"),)),), None, "000000", "R")]))

    publish(store, first, label="one")
    publish(store, second, label="two")

    view = store.ledger.view()
    assert [item.label for item in view.walk()] == ["one", "two"]
    assert view.head.snap_id == second.snap_id

    recovered_first = SnapshotDocument.from_bytes(
        store.cas.get(view.snapshot(first.snap_id).recovery_payload.snapshot_document)
    )
    recovered_second = SnapshotDocument.from_bytes(store.cas.get(view.head.recovery_payload.snapshot_document))
    result = diff(recovered_first, recovered_second)
    assert result.overall == "different"
    assert "page_removed" in [entry["kind"] for entry in result.structure_diff]


def test_ledger_row_protects_document_and_blobs_from_gc(tmp_path):
    store = storefix.make_store(tmp_path)
    blobs = {"one": b"blob-one", "two": b"blob-two"}
    for data in blobs.values():
        store.cas.put(data)

    model = snapfix.space_with_blobs(blobs)
    doc = snapfix.snap(model)
    assert len(doc.objects) == 2

    publish(store, doc)

    plan = store.gc.scan()
    assert plan.missing == ()
    assert plan.orphans == ()
    # 文档 + 2 个 blob 都在「活跃账本引用」根里
    assert plan.roots_by_kind["ledger_active"] >= 3


def test_unregistered_document_shows_up_as_orphan(tmp_path):
    """反向对照：没入账的文档必须成为孤儿候选（根集合不是「什么都保护」）。"""

    store = storefix.make_store(tmp_path)
    doc = snapfix.snap(snapfix.shelf_space())
    store.cas.put(doc.document_bytes)
    plan = store.gc.scan()
    assert [orphan.digest for orphan in plan.orphans] == [doc.document_digest]


def test_semantic_hash_is_stable_across_trigger_and_timestamp():
    model = snapfix.shelf_space()
    first = snapfix.snap(model, trigger="manual", created_at="2026-11-29T00:00:00+00:00")
    second = snapfix.snap(model, trigger="auto-business", created_at="2026-12-01T09:00:00+00:00")
    assert first.semantic_hash == second.semantic_hash
    assert first.document_digest != second.document_digest
    assert first.snap_id != second.snap_id

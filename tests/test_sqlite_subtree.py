"""P1.10 · SQLite 站的子树快照往返 + 子树语义投影与目录站一致。"""

from __future__ import annotations

import fsfix
import pytest
from arca_wiki import sqlite_schema
from arca_wiki import store as S
from arca_wiki.adapters.filesystem import backend as fs_backend
from arca_wiki.adapters.filesystem import layout
from arca_wiki.adapters.sqlite import backend as sqlite
from arca_wiki.snapshot import SnapshotDocument, diff, snapshot_document


def _to_sqlite(tmp_path):
    """把标准树（fsfix.make_space）落进 SQLite，返回 (db, fs_model)。"""

    root = tmp_path / "space"
    fsfix.make_space(root)
    model = fs_backend.load_space_model(str(root))
    result = fs_backend.load_space(str(root))
    blobs = {
        file_id: layout.read_bytes_required(str(root), relative, subject=file_id)
        for file_id, relative in result.file_paths.items()
    }
    db = str(tmp_path / "space.db")
    sqlite.save_space(model, db, blobs=blobs)
    return db, model


def test_sqlite_subtree_model_contains_only_subtree(tmp_path):
    db, _model = _to_sqlite(tmp_path)
    sub = sqlite.load_subtree_model(db, fsfix.ALPHA_ID)
    assert set(sub.pages) == {fsfix.ALPHA_ID, fsfix.BETA_ID}
    assert sub.root_page_id == fsfix.ALPHA_ID
    assert sub.pages[fsfix.ALPHA_ID].parent_id is None
    assert set(sub.files) == {fsfix.FILE_ID}  # 文件挂在 alpha 内


def test_sqlite_subtree_excludes_cross_boundary_relation(tmp_path):
    db, _model = _to_sqlite(tmp_path)
    sub = sqlite.load_subtree_model(db, fsfix.ALPHA_ID)
    assert sub.relations == ()  # rel_nav 是 root→alpha，跨边界
    assert [record.alias for record in sub.aliases] == ["old-alpha"]


def test_sqlite_subtree_missing_page_rejected(tmp_path):
    db, _model = _to_sqlite(tmp_path)
    with pytest.raises(Exception) as exc:
        sqlite.load_subtree_model(db, "page_missing")
    assert getattr(exc.value, "code", "") == "invalid_tree"


def test_sqlite_and_fs_subtree_semantics_produce_same_hash(tmp_path):
    db, fs_model = _to_sqlite(tmp_path)
    scope = "subtree:page_a"
    from_fs = snapshot_document(fs_model, scope=scope, consistency="atomic", created_at="2026-01-01T00:00:00+00:00")
    from_sqlite = snapshot_document(
        sqlite.load_subtree_model(db, fsfix.ALPHA_ID),
        scope=scope,
        consistency="atomic",
        created_at="2026-01-01T00:00:00+00:00",
    )
    assert from_fs.semantic_hash == from_sqlite.semantic_hash
    assert from_sqlite.semantics["root_page_id"] == fsfix.ALPHA_ID


def test_sqlite_subtree_snapshot_roundtrip_through_store(tmp_path):
    db, _model = _to_sqlite(tmp_path)
    sub = sqlite.load_subtree_model(db, fsfix.ALPHA_ID)
    doc = snapshot_document(sub, scope="subtree:page_a", consistency="atomic", created_at="2026-01-01T00:00:00+00:00")

    store = S.SqliteStore.create(str(tmp_path / "store.db"))
    store.cas.put(doc.document_bytes)
    record = store.ledger.append_snapshot(
        snap_id=doc.snap_id,
        label="archive-v1",
        trigger="manual",
        semantic_hash=doc.semantic_hash,
        recovery_payload=S.RecoveryPayload(**doc.payload()),
        scope=doc.scope,
    )
    assert record.scope == "subtree:page_a"
    assert record.parent is None

    view = store.ledger.view()
    recovered = SnapshotDocument.from_bytes(
        store.cas.get(view.snapshot(doc.snap_id).recovery_payload.snapshot_document)
    )
    assert recovered.scope == "subtree:page_a"
    assert diff(doc, recovered).equivalent is True
    assert view.head_of("subtree:page_a").snap_id == doc.snap_id


def test_sqlite_subtree_cte_terminates_on_cycle(tmp_path):
    """P3-1：`UNION` 去重让环上的递归 CTE 收敛（旧 `UNION ALL` 会无限递归）。"""

    db, _model = _to_sqlite(tmp_path)
    conn = sqlite_schema.connect(db)
    try:
        conn.execute(
            "UPDATE pages SET parent_id = ? WHERE page_id = ?",
            (fsfix.BETA_ID, fsfix.ALPHA_ID),  # alpha→beta→alpha 成环
        )
    finally:
        conn.close()
    sub = sqlite.load_subtree_model(db, fsfix.ALPHA_ID)
    assert set(sub.pages) == {fsfix.ALPHA_ID, fsfix.BETA_ID}
    assert sub.pages[fsfix.ALPHA_ID].parent_id is None


def test_sqlite_subtree_vs_full_is_unproven(tmp_path):
    db, _model = _to_sqlite(tmp_path)
    sub = sqlite.load_subtree_model(db, fsfix.ALPHA_ID)
    full = sqlite.load_space_model(db)
    result = diff(
        snapshot_document(sub, scope="subtree:page_a", consistency="atomic"),
        snapshot_document(full, consistency="atomic"),
    )
    assert result.overall == "unproven"
    assert "scope_mismatch" in [entry["code"] for entry in result.consistency_warnings]

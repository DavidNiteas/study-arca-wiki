"""SQLite 站的验收级用例（P1.9 补 P1-09）：判据 Space 的目录 → SQLite → 目录往返。

与 `scripts/acceptance_p.py` 的 P1 三站同口径：差分的三维（shelf / content_files /
metadata）必须 `equal`，且 `semantic_hash` 相等；decisions：
- 目录 → SQLite：`save_space` 全量落库；
- SQLite → 目录：`load_space` + `read_blob_map` 回填字节后由目录后端 `save_space`；
- 每站快照统一用 `snapshot_document` + `diff`，一致性等级 `observed` 只在声明无外部写者时成立。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil

from arca_wiki import store as S
from arca_wiki.adapters.filesystem import backend as FB
from arca_wiki.adapters.sqlite import backend as SB
from arca_wiki.snapshot import diff, snapshot_document
from test_sqlite_backend import A, B, F, G, SPACE, F_BYTES, make_model

CREATED_AT = "2026-11-30T00:00:00+00:00"
DIMENSIONS_EQUAL = {"shelf": "equal", "content_files": "equal", "metadata": "equal"}


def _doc(model, consistency="observed"):
    return snapshot_document(model, created_at=CREATED_AT, consistency=consistency)


def _save_dir(model, root, blobs):
    FB.save_space(model, str(root), blobs=dict(blobs))
    return FB.load_space(str(root), trusted_window=True)


def test_sqlite_station_three_dimensions_equal(tmp_path):
    db = tmp_path / "station.db"
    model = make_model()
    SB.save_space(model, str(db), blobs={F: F_BYTES, G: F_BYTES})
    loaded = SB.load_space(str(db), trusted_window=True)
    assert loaded.usable and loaded.consistency == "observed"

    result = diff(_doc(model), _doc(loaded.model, loaded.consistency))
    assert result.overall == "equal"
    assert result.equivalent is True
    assert dict(result.dimensions) == DIMENSIONS_EQUAL
    assert result.expected_degradations == ()
    assert result.unexpected_degradations == ()
    assert result.semantic_hash_a == result.semantic_hash_b


def test_directory_to_sqlite_to_directory_roundtrip(tmp_path):
    model = make_model()
    source_root = tmp_path / "source"
    _save_dir(model, source_root, {F: F_BYTES, G: F_BYTES})
    source = FB.load_space(str(source_root), trusted_window=True)
    assert source.usable

    db = tmp_path / "station.db"
    SB.save_space(source.model, str(db), blobs={F: F_BYTES, G: F_BYTES})
    station = SB.load_space(str(db), trusted_window=True)
    assert station.usable

    restore_root = tmp_path / "restore"
    FB.save_space(station.model, str(restore_root), blobs=SB.read_blob_map(str(db)))
    restore = FB.load_space(str(restore_root), trusted_window=True)
    assert restore.usable

    doc_s = _doc(source.model)
    doc_db = _doc(station.model, station.consistency)
    doc_r = _doc(restore.model)
    source_to_station = diff(doc_s, doc_db)
    station_to_restore = diff(doc_db, doc_r)
    source_to_restore = diff(doc_s, doc_r)
    for result in (source_to_station, station_to_restore, source_to_restore):
        assert result.equivalent is True, result.to_dict()
        assert dict(result.dimensions) == DIMENSIONS_EQUAL
        assert result.expected_degradations == ()
        assert result.unexpected_degradations == ()
    assert doc_s.semantic_hash == doc_db.semantic_hash == doc_r.semantic_hash

    # 目录站独立抽取：恢复树里两文件身份与同字节仍在
    facts = FB.load_space(str(restore_root), trusted_window=True).model
    assert facts.pages[A].file_ids == (F, G)
    assert facts.files[F].sha256 == facts.files[G].sha256 == hashlib.sha256(F_BYTES).hexdigest()


def test_alias_physical_home_is_normalized_but_semantic_equal(tmp_path):
    model = make_model()
    db = tmp_path / "station.db"
    SB.save_space(model, str(db), blobs={F: F_BYTES, G: F_BYTES})
    station = SB.load_space(str(db), trusted_window=True)
    assert station.model.pages[B].aliases == ()
    assert [(item.scope, item.alias, item.target) for item in station.model.aliases] == [
        (SPACE, "old-b", f"page:{B}")
    ]

    restore_root = tmp_path / "restore"
    FB.save_space(station.model, str(restore_root), blobs=SB.read_blob_map(str(db)))
    restore = FB.load_space(str(restore_root), trusted_window=True)
    # 还原目录把它落在 .wiki/aliases.json（物理住址归一），语义仍等价
    assert diff(_doc(model), _doc(restore.model)).equivalent is True


def test_sqlite_station_snapshot_uses_sqlite_cas_and_ledger(tmp_path):
    db = str(tmp_path / "station.db")
    model = make_model()
    SB.save_space(model, db, blobs={F: F_BYTES, G: F_BYTES})
    loaded = SB.load_space(db, trusted_window=True)
    document = _doc(loaded.model, loaded.consistency)

    store = S.SqliteStore.create(db)
    store.cas.put(document.document_bytes)
    for data in SB.read_blob_map(db).values():
        store.cas.put(data)
    record = store.ledger.append_snapshot(
        snap_id=document.snap_id,
        label="p1-sqlite",
        trigger=json.dumps({"kind": "acceptance", "label": "p1-sqlite"}),
        semantic_hash=document.semantic_hash,
        recovery_payload=S.RecoveryPayload(**document.payload()),
    )
    assert record.seq == 1
    assert store.head().snap_id == document.snap_id
    assert store.cas.get(document.document_digest) == document.document_bytes
    assert set(store.cas.inventory().objects) >= set(document.objects)


def test_sqlite_station_subtree_snapshot_roundtrip(tmp_path):
    """P1.10 R1：SQLite 站的子树快照（递归 CTE 过滤）往返 + scope 入账。"""

    from arca_wiki.snapshot import SnapshotDocument

    db = str(tmp_path / "station.db")
    model = make_model()
    SB.save_space(model, db, blobs={F: F_BYTES, G: F_BYTES})
    subtree = SB.load_subtree_model(db, A)
    assert set(subtree.pages) == {A, B}
    assert subtree.pages[A].parent_id is None
    document = snapshot_document(
        subtree, scope=f"subtree:{A}", created_at=CREATED_AT, consistency="observed"
    )

    store = S.SqliteStore.create(db)
    store.cas.put(document.document_bytes)
    for data in SB.read_blob_map(db).values():
        store.cas.put(data)  # P3-4：子树附件字节镜像进 CAS（闭合 blob_manifest）
    record = store.ledger.append_snapshot(
        snap_id=document.snap_id,
        label="subtree-v1",
        trigger=json.dumps({"kind": "acceptance", "label": "p1-subtree"}),
        semantic_hash=document.semantic_hash,
        recovery_payload=S.RecoveryPayload(**document.payload()),
        scope=document.scope,
    )
    assert record.scope == f"subtree:{A}"
    assert set(document.objects) <= set(store.cas.inventory().objects)
    recovered = SnapshotDocument.from_bytes(
        store.cas.get(record.recovery_payload.snapshot_document)
    )
    assert recovered.scope == f"subtree:{A}"
    assert diff(document, recovered).equivalent is True


def test_sqlite_station_is_single_file_portable(tmp_path):
    db = tmp_path / "station.db"
    model = make_model()
    SB.save_space(model, db, blobs={F: F_BYTES, G: F_BYTES})
    assert sorted(os.listdir(tmp_path)) == ["station.db"]

    copy = tmp_path / "copy.db"
    shutil.copy2(db, copy)
    original = SB.load_space(str(db), trusted_window=True)
    copied = SB.load_space(str(copy), trusted_window=True)
    assert copied.model.revision == original.model.revision
    assert _doc(copied.model).semantic_hash == _doc(original.model).semantic_hash
    assert SB.read_blob_map(str(copy)) == SB.read_blob_map(str(db))


def test_mixed_consistency_cannot_prove_equivalence(tmp_path):
    db = tmp_path / "station.db"
    model = make_model()
    SB.save_space(model, db, blobs={F: F_BYTES, G: F_BYTES})
    loaded = SB.load_space(str(db))  # 未声明无外部写者 → mixed
    assert loaded.consistency == "mixed"
    result = diff(_doc(model), _doc(loaded.model, loaded.consistency))
    assert result.equivalent is False
    assert result.overall == "unproven"
    assert any(item.get("kind") == "mixed" for item in result.consistency_warnings)


def test_sqlite_station_matches_directory_station_metadata(tmp_path):
    """独立抽取：SQLite 站的页/文件/关系/别名计数与目录站一致。"""

    model = make_model()
    source_root = tmp_path / "source"
    source = _save_dir(model, source_root, {F: F_BYTES, G: F_BYTES})
    db = tmp_path / "station.db"
    SB.save_space(source.model, str(db), blobs={F: F_BYTES, G: F_BYTES})
    station = SB.load_space(str(db), trusted_window=True)

    def shape(space_model):
        merged_aliases = {(record.scope, record.alias, record.target) for record in space_model.aliases}
        for page in space_model.pages.values():
            for name in page.aliases:
                merged_aliases.add((space_model.space_id, name, f"page:{page.page_id}"))
        return {
            "pages": len(space_model.pages),
            "edges": sorted(
                (record.parent_id, record.page_id)
                for record in space_model.pages.values()
                if record.parent_id is not None
            ),
            "files": sorted(
                (record.file_id, record.owner_page_id, record.filename, record.sha256)
                for record in space_model.files.values()
            ),
            "relations": sorted(
                (record.relation_id, record.source, record.target, record.type)
                for record in space_model.relations
            ),
            "aliases": sorted(merged_aliases),
        }

    assert shape(station.model) == shape(source.model)

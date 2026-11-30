"""P1.10 R1：子树快照（只冻结某个 Page 子树的语义投影）。

覆盖三件事：

1. `subtree_model` 的过滤口径（pages/files/relations/aliases + 边界规则）；
2. 子树快照文档的 scope / semantic_hash / 往返（`from_bytes`、`model_from_semantics`）；
3. 子树 vs 子树、子树 vs 全树的对账语义（不同 scope 一律 unproven + `scope_mismatch`）。
"""

from __future__ import annotations

import pytest
import snapfix
import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.snapshot import (
    SnapshotDocument,
    diff,
    model_from_semantics,
    normalize_scope,
    project_semantics,
    scope_page_id,
    snapshot_document,
    snapshot_semantics,
    subtree_model,
    subtree_scope,
)
from arca_wiki.snapshot.errors import SnapshotError


def boundary_space():
    """root → a → b；root → c；关系与别名分别落在子树内外。"""

    root = fx.page("page_root", None, "000000", "根", "根页")
    a = fx.page("page_a", "page_root", "000000", "A", "A")
    b = fx.page("page_b", "page_a", "000000", "B", "B", file_ids=("file_in",))
    c = fx.page("page_c", "page_root", "000010", "C", "C", file_ids=("file_out",))
    files = (
        fx.file_record("file_out", "page_c", "out.txt", "text/plain", 1, fx.SHA),
        fx.file_record("file_in", "page_b", "in.txt", "text/plain", 1, fx.SHA_ALT),
    )
    relations = (
        fx.relation("rel_in", "page:page_a", "page:page_b"),
        fx.relation("rel_cross", "page:page_root", "page:page_a"),
        fx.relation("rel_external", "page:page_b", "https://example.com/x"),
        fx.relation("rel_out", "page:page_c", "https://example.com/y", "references"),
    )
    aliases = (
        fx.alias("space_test", "inside", "page:page_b"),
        fx.alias("space_test", "outside", "page:page_c"),
        fx.alias("space_test", "to-file", "file:file_out"),
    )
    return fx.space(
        [root, a, b, c], files=files, relations=relations, aliases=aliases
    )


# ---------------------------------------------------------------------------
# subtree_model 的过滤口径
# ---------------------------------------------------------------------------


def test_subtree_pages_are_root_and_descendants_only():
    model = boundary_space()
    sub = subtree_model(model, "page_a")
    assert set(sub.pages) == {"page_a", "page_b"}
    assert sub.root_page_id == "page_a"
    assert sub.pages["page_a"].parent_id is None  # 子树根按根处理
    assert sub.pages["page_b"].parent_id == "page_a"


def test_subtree_files_are_owner_filtered():
    sub = subtree_model(boundary_space(), "page_a")
    assert set(sub.files) == {"file_in"}


def test_subtree_relations_exclude_cross_boundary_but_keep_external():
    sub = subtree_model(boundary_space(), "page_a")
    ids = {record.relation_id for record in sub.relations}
    assert ids == {"rel_in", "rel_external"}  # 跨边界（root→a）被排除；外部地址保留


def test_subtree_aliases_are_target_filtered():
    sub = subtree_model(boundary_space(), "page_a")
    pairs = {(record.alias, record.target) for record in sub.aliases}
    assert pairs == {("inside", "page:page_b")}


def test_subtree_of_leaf_is_single_page():
    sub = subtree_model(boundary_space(), "page_c")
    assert set(sub.pages) == {"page_c"}
    assert sub.files and sub.files["file_out"].owner_page_id == "page_c"


def test_subtree_missing_page_rejected():
    with pytest.raises(SnapshotError):
        subtree_model(boundary_space(), "page_missing")


# ---------------------------------------------------------------------------
# scope 形态
# ---------------------------------------------------------------------------


def test_subtree_scope_helpers_roundtrip():
    assert subtree_scope("page_a") == "subtree:page_a"
    assert scope_page_id("subtree:page_a") == "page_a"
    assert scope_page_id("full") is None
    assert normalize_scope(None) == "full"
    with pytest.raises(SnapshotError):
        normalize_scope("subtree:")
    with pytest.raises(SnapshotError):
        normalize_scope("page_a")


# ---------------------------------------------------------------------------
# 子树快照文档
# ---------------------------------------------------------------------------


def test_subtree_snapshot_hash_differs_from_full_and_scope_is_recorded():
    model = boundary_space()
    full = snapfix.snap(model)
    sub = snapfix.snap(model, scope="subtree:page_a")

    assert full.scope == "full"
    assert "scope" not in full.document  # 全 Space 快照字节不变
    assert sub.scope == "subtree:page_a"
    assert sub.document["scope"] == "subtree:page_a"
    assert sub.semantics["root_page_id"] == "page_a"
    assert sub.semantic_hash != full.semantic_hash


def test_subtree_hash_is_stable_across_time_and_trigger():
    model = boundary_space()
    first = snapfix.snap(model, scope="subtree:page_a", created_at="2026-01-01T00:00:00+00:00")
    second = snapfix.snap(model, scope="subtree:page_a", trigger="auto", created_at="2026-02-02T00:00:00+00:00")
    assert first.semantic_hash == second.semantic_hash
    assert first.document_digest != second.document_digest


def test_subtree_snapshot_only_declares_subtree_objects():
    model = boundary_space()
    sub = snapfix.snap(model, scope="subtree:page_a")
    assert sub.objects == (fx.SHA_ALT,)  # 只声明子树内文件的字节摘要
    entries = {entry["file_id"] for entry in sub.semantics["files"]}
    assert entries == {"file_in"}


def test_subtree_snapshot_roundtrips_from_bytes():
    doc = snapfix.snap(boundary_space(), scope="subtree:page_a")
    recovered = SnapshotDocument.from_bytes(doc.document_bytes)
    assert recovered.scope == doc.scope
    assert recovered.semantic_hash == doc.semantic_hash
    assert diff(doc, recovered).equivalent is True


def test_subtree_semantics_rebuild_keeps_projected_equality():
    doc = snapfix.snap(snapfix.shelf_space(), scope="subtree:page_a")
    rebuilt = model_from_semantics(doc.semantics)
    assert rebuilt.root_page_id == "page_a"
    assert set(rebuilt.pages) == {"page_a", "page_b"}
    assert project_semantics(snapshot_semantics(rebuilt)) == project_semantics(doc.semantics)


def test_from_mapping_rejects_scope_root_mismatch():
    doc = snapfix.snap(boundary_space(), scope="subtree:page_a")
    payload = doc.to_dict()
    payload["scope"] = "subtree:page_b"
    with pytest.raises(SnapshotError):
        SnapshotDocument.from_mapping(payload)


def test_from_mapping_rejects_unknown_extra_field():
    doc = snapfix.snap(boundary_space(), scope="subtree:page_a")
    payload = doc.to_dict()
    payload["extra"] = 1
    with pytest.raises(SnapshotError):
        SnapshotDocument.from_mapping(payload)


# ---------------------------------------------------------------------------
# 对账：子树 vs 子树 / 子树 vs 全树
# ---------------------------------------------------------------------------


def test_two_subtree_snapshots_of_same_scope_are_equal():
    model = boundary_space()
    first = snapfix.snap(model, scope="subtree:page_a")
    second = snapfix.snap(model, scope="subtree:page_a", created_at="2026-03-03T00:00:00+00:00")
    result = diff(first, second)
    assert result.equivalent is True
    assert set(result.dimensions.values()) == {"equal"}


def test_subtree_change_is_detected_within_same_scope():
    model = boundary_space()
    changed = fx.space(
        [
            fx.page("page_root", None, "000000", "根", "根页"),
            fx.page("page_a", "page_root", "000000", "A", "A 改"),
            fx.page("page_b", "page_a", "000000", "B", "B", file_ids=("file_in",)),
            fx.page("page_c", "page_root", "000010", "C", "C", file_ids=("file_out",)),
        ],
        files=model.files.values(),
        relations=model.relations,
        aliases=model.aliases,
    )
    result = diff(
        snapfix.snap(model, scope="subtree:page_a"),
        snapfix.snap(changed, scope="subtree:page_a"),
    )
    assert result.dimension("content_files") == "different"
    assert [entry["kind"] for entry in result.content_diff] == ["content_changed"]


def test_subtree_vs_full_is_unproven_with_scope_mismatch():
    model = boundary_space()
    result = diff(
        snapfix.snap(model, scope="subtree:page_a"),
        snapfix.snap(model),
    )
    assert result.equivalent is False
    assert result.overall == "unproven"
    assert set(result.dimensions.values()) == {"unproven"}
    assert result.structure_diff == ()
    assert result.content_diff == ()
    codes = [entry["code"] for entry in result.consistency_warnings]
    assert "scope_mismatch" in codes


def test_two_different_subtrees_are_unproven():
    model = boundary_space()
    result = diff(
        snapfix.snap(model, scope="subtree:page_a"),
        snapfix.snap(model, scope="subtree:page_c"),
    )
    assert result.overall == "unproven"
    assert [entry["code"] for entry in result.consistency_warnings].count("scope_mismatch") == 1


def test_scope_mismatch_report_is_still_json_serializable():
    import json

    from arca_wiki.snapshot import semantic_bytes

    model = boundary_space()
    report = diff(snapfix.snap(model, scope="subtree:page_a"), snapfix.snap(model)).to_dict()
    assert json.loads(json.dumps(report, ensure_ascii=False)) == report
    semantic_bytes(report)


# ---------------------------------------------------------------------------
# 语义哈希确实按子树算（不是全树）
# ---------------------------------------------------------------------------


def test_subtree_hash_ignores_changes_outside_subtree():
    model = boundary_space()
    changed_outside = fx.space(
        [
            fx.page("page_root", None, "000000", "根", "根页"),
            fx.page("page_a", "page_root", "000000", "A", "A"),
            fx.page("page_b", "page_a", "000000", "B", "B", file_ids=("file_in",)),
            fx.page("page_c", "page_root", "000010", "C", "C 改了", file_ids=("file_out",)),
        ],
        files=model.files.values(),
        relations=model.relations,
        aliases=model.aliases,
    )
    left = snapshot_document(model, scope="subtree:page_a", consistency=snapfix.ATOMIC)
    right = snapshot_document(changed_outside, scope="subtree:page_a", consistency=snapfix.ATOMIC)
    assert left.semantic_hash == right.semantic_hash


# ---------------------------------------------------------------------------
# 动作层 / CLI 面（子树快照只物化子树内附件）
# ---------------------------------------------------------------------------


def test_snapshot_into_store_subtree_materializes_only_subtree_blobs(tmp_path):
    import fsfix
    from arca_wiki import store as S
    from arca_wiki.actions import snapshot_into_store

    root = tmp_path / "space"
    fsfix.make_space(root)
    store = S.FilesystemStore.open(root).create()

    document, record, _read = snapshot_into_store(
        store, str(root), label="archive-v1", trigger="manual", subtree=fsfix.ALPHA_ID
    )

    assert record.scope == "subtree:page_a"
    assert record.parent is None
    assert document.semantics["root_page_id"] == fsfix.ALPHA_ID
    assert document.objects == (fsfix.REPORT_SHA,)  # 只有 alpha/files/report.md 入池
    assert store.cas.exists(fsfix.REPORT_SHA)
    # 文档本身也在池里，供链回读
    assert store.cas.exists(document.document_digest)


def test_cli_snapshot_create_subtree_and_diff_against_full(tmp_path):
    import fsfix
    from test_cli import _run

    root = tmp_path / "space"
    fsfix.make_space(root)

    code, sub = _run(
        "snapshot", "create", str(root), "--label", "archive-v1", "--subtree", fsfix.ALPHA_ID
    )
    assert code == 0
    assert sub["result"]["scope"] == "subtree:page_a"
    assert sub["result"]["pages"] == 2

    code, full = _run("snapshot", "create", str(root), "--label", "space-v1")
    assert code == 0 and full["result"]["scope"] == "full"

    code, listed = _run("snapshot", "list", str(root))
    assert code == 0
    scopes = [entry["scope"] for entry in listed["result"]["snapshots"]]
    assert scopes == ["subtree:page_a", "full"]
    assert listed["result"]["head"] == full["result"]["snap_id"]

    code, report = _run(
        "snapshot",
        "diff",
        str(root),
        "--a",
        sub["result"]["snap_id"],
        "--b",
        full["result"]["snap_id"],
    )
    assert code == 0
    assert report["result"]["overall"] == "unproven"
    codes = [entry["code"] for entry in report["result"]["consistency_warnings"]]
    assert "scope_mismatch" in codes

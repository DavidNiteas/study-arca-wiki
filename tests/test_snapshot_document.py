"""`arca-wiki/snapshot/v1` 快照文档 + `wiki-snapshot/v2` 语义投影（契约 Snapshot §1/§3）。"""

from __future__ import annotations

import copy
import json

import pytest
import snapfix
import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.core.content.page import PROFILE_PLAIN, PROFILE_RICH
from arca_wiki.snapshot import (
    SEMANTICS_SCHEMA,
    SNAPSHOT_SCHEMA,
    SnapshotError,
    diff,
    loads_checked,
    model_from_semantics,
    objects_of,
    project_semantics,
    semantic_bytes,
    semantic_hash,
    semantic_hash_of,
    sha256_hex,
    snapshot_document,
    snapshot_semantics,
)
from arca_wiki.snapshot.document import (
    ALIAS_ENTRY_KEYS,
    ENVELOPE_KEYS,
    EXTENSION_ENTRY_KEYS,
    FILE_ENTRY_KEYS,
    PAGE_ENTRY_KEYS,
    RELATION_ENTRY_KEYS,
    SEMANTICS_KEYS,
    order_ranks,
)


# ---------------------------------------------------------------------------
# 信封形状
# ---------------------------------------------------------------------------


def test_envelope_has_exact_contract_field_set_and_no_recovery_payload():
    doc = snapfix.snap(fx.simple_space())
    assert doc.schema == SNAPSHOT_SCHEMA
    assert set(doc.document) == set(ENVELOPE_KEYS)
    # P15-1：信封里**没有** recovery_payload（自指会被消除）；便利视图才有
    assert "recovery_payload" not in doc.document
    assert doc.as_view()["recovery_payload"] == doc.payload()


def test_recovery_payload_has_exact_p14_3_shape():
    doc = snapfix.snap(snapfix.space_with_files())
    payload = doc.payload()
    assert set(payload) == {"snapshot_document", "objects"}
    assert payload["snapshot_document"] == doc.document_digest
    assert all(isinstance(item, str) and len(item) == 64 for item in payload["objects"])


def test_document_digest_is_sha256_of_stored_bytes():
    doc = snapfix.snap(fx.simple_space())
    assert doc.document_bytes == semantic_bytes(doc.document)
    assert doc.document_digest == sha256_hex(doc.document_bytes)
    assert len(doc.document_digest) == 64


def test_document_bytes_are_canonical_and_roundtrip():
    doc = snapfix.snap(snapfix.shelf_space())
    parsed = loads_checked(doc.document_bytes)
    assert parsed == json.loads(json.dumps(doc.document, ensure_ascii=False))
    assert doc.document_bytes == semantic_bytes(parsed)


def test_snap_id_shape_is_ledger_compatible():
    import re

    doc = snapfix.snap(fx.simple_space())
    assert doc.snap_id == f"snap_{doc.document_digest[:16]}"
    assert re.match(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$", doc.snap_id)


def test_semantics_has_contract_field_set():
    doc = snapfix.snap(fx.simple_space())
    assert doc.semantics["schema"] == SEMANTICS_SCHEMA
    assert set(doc.semantics) == set(SEMANTICS_KEYS)
    assert doc.semantics["spec_version"] == "1"
    assert doc.semantics["space_id"] == doc.space_id


def test_entry_field_sets_are_exact():
    doc = snapfix.snap(snapfix.space_with_files())
    assert set(doc.semantics["pages"][0]) == set(PAGE_ENTRY_KEYS)
    assert set(doc.semantics["files"][0]) == set(FILE_ENTRY_KEYS)
    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root")],
        relations=(fx.relation(),),
        aliases=(snapfix.alias_record(),),
    )
    doc = snapfix.snap(model)
    assert set(doc.semantics["relations"][0]) == set(RELATION_ENTRY_KEYS)
    assert set(doc.semantics["aliases"][0]) == set(ALIAS_ENTRY_KEYS)


# ---------------------------------------------------------------------------
# 排序（契约 §1：页/file/relation/alias 的数组顺序是语义）
# ---------------------------------------------------------------------------


def test_pages_sorted_by_page_id_regardless_of_insertion_order():
    forward = fx.space(
        [
            fx.page("page_root"),
            fx.page("page_a", "page_root", "000000"),
            fx.page("page_z", "page_root", "000010"),
        ]
    )
    backward = fx.space(
        [
            fx.page("page_z", "page_root", "000010"),
            fx.page("page_a", "page_root", "000000"),
            fx.page("page_root"),
        ]
    )
    a, b = snapfix.snap(forward), snapfix.snap(backward)
    assert [entry["page_id"] for entry in a.semantics["pages"]] == ["page_a", "page_root", "page_z"]
    assert a.semantic_hash == b.semantic_hash


def test_files_sorted_by_file_id_and_relations_by_relation_id():
    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_b", "file_a"))],
        files=(
            fx.file_record("file_b", "page_a", "b.md", "text/markdown", 1, fx.SHA),
            fx.file_record("file_a", "page_a", "a.md", "text/markdown", 1, fx.SHA_ALT),
        ),
        relations=(
            fx.relation("rel_z", "page:page_a", "page:page_root", "references"),
            fx.relation("rel_a", "page:page_root", "page:page_a", "references"),
        ),
    )
    doc = snapfix.snap(model)
    assert [entry["file_id"] for entry in doc.semantics["files"]] == ["file_a", "file_b"]
    assert [entry["relation_id"] for entry in doc.semantics["relations"]] == ["rel_a", "rel_z"]
    # file_ids 的**排列**是页的语义，不被排序
    page = next(entry for entry in doc.semantics["pages"] if entry["page_id"] == "page_a")
    assert page["file_ids"] == ["file_b", "file_a"]


def test_aliases_sorted_by_scope_and_alias():
    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", aliases=("zeta",))],
        aliases=(snapfix.alias_record("beta"), snapfix.alias_record("alpha")),
    )
    doc = snapfix.snap(model)
    assert [(entry["scope"], entry["alias"]) for entry in doc.semantics["aliases"]] == [
        (fx.SPACE_ID, "alpha"),
        (fx.SPACE_ID, "beta"),
        (fx.SPACE_ID, "zeta"),
    ]
    # page.json 里的别名与 aliases.json 里的别名合成同一张表，且不重复计数
    assert [entry["target"] for entry in doc.semantics["aliases"]].count("page:page_a") == 3


def test_page_alias_and_alias_record_are_merged_into_one_table():
    """合表是**投影函数**的性质：同一 (scope,alias,target) 只出现一次。"""

    from arca_wiki.snapshot.document import alias_entries

    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", aliases=("old-a",))],
        aliases=(snapfix.alias_record("old-a"),),
    )
    assert alias_entries(model) == [{"scope": fx.SPACE_ID, "alias": "old-a", "target": "page:page_a"}]


def test_double_declared_alias_space_is_rejected_before_snapshot():
    """同一旧名被 page.json 与 aliases.json 各声明一次 = 结构冲突，快照前置拒收（D6/P2-3）。"""

    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", aliases=("old-a",))],
        aliases=(snapfix.alias_record("old-a"),),
    )
    with pytest.raises(SnapshotError) as info:
        snapshot_document(model, consistency="atomic", created_at=snapfix.CREATED_AT)
    assert info.value.code == "invalid_tree"
    assert "alias_conflict" in str(info.value)


# ---------------------------------------------------------------------------
# 什么进哈希、什么不进（契约 §3 明文清单）
# ---------------------------------------------------------------------------


def test_physical_fields_never_enter_projection():
    model = fx.space(
        [
            fx.page("page_root", revision="rev-deadbeef"),
            fx.page("page_a", "page_root", revision="rev-cafe", file_ids=("file_1",)),
        ],
        files=(
            fx.file_record(
                "file_1",
                "page_a",
                "a.md",
                "text/markdown",
                3,
                fx.SHA,
                locations=({"adapter": "fs", "path": "page_a/files/a.md"},),
                revision="rev-feed",
                source_page_id="page_root",
                source_revision="rev-1",
            ),
        ),
    )
    doc = snapfix.snap(model)
    text = doc.document_bytes.decode("utf-8")
    # 值层面：派生修订/物理路径不出现
    for forbidden in ("rev-deadbeef", "rev-cafe", "rev-feed", "page_a/files/a.md"):
        assert forbidden not in text, forbidden
    # 键层面：物理/派生字段整体不在投影里
    def keys(node):
        if isinstance(node, dict):
            for key, value in node.items():
                yield key
                yield from keys(value)
        elif isinstance(node, list):
            for item in node:
                yield from keys(item)

    forbidden_keys = {"revision", "locations", "locations_note", "source_page_id", "source_revision", "projected"}
    assert forbidden_keys.isdisjoint(set(keys(doc.semantics))), set(keys(doc.semantics)) & forbidden_keys


def test_created_at_parent_trigger_not_in_semantic_hash_but_in_document_digest():
    model = fx.simple_space()
    first = snapfix.snap(model, parent=None, trigger="manual")
    second = snapfix.snap(model, parent="snap_0123456789abcdef", trigger="auto-business", created_at="2027-01-01T00:00:00+00:00")
    assert first.semantic_hash == second.semantic_hash
    assert first.document_digest != second.document_digest
    assert second.document["parent"] == "snap_0123456789abcdef"
    assert second.document["trigger"] == "auto-business"


def test_consistency_and_coverage_not_in_semantic_hash():
    model = fx.simple_space()
    loose = snapfix.snap(model, consistency="mixed")
    strict = snapfix.snap(model, consistency="observed")
    assert loose.semantic_hash == strict.semantic_hash
    assert loose.semantics["consistency"]["kind"] == "mixed"
    assert strict.semantics["consistency"]["kind"] == "observed"


def test_literal_order_stays_in_document_but_hash_uses_sibling_rank():
    """契约 §7：排序键重编号但先后不变 ⇒ 语义哈希相同，字面 order 只作诊断。"""

    base = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000000"), fx.page("page_c", "page_root", "000010")]
    )
    renumbered = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "102400"), fx.page("page_c", "page_root", "204800")]
    )
    a, b = snapfix.snap(base), snapfix.snap(renumbered)
    assert [entry["order"] for entry in a.semantics["pages"] if entry["page_id"] != "page_root"] == ["000000", "000010"]
    assert [entry["order"] for entry in b.semantics["pages"] if entry["page_id"] != "page_root"] == ["102400", "204800"]
    assert a.semantic_hash == b.semantic_hash
    assert a.document_digest != b.document_digest  # 字面 order 仍在文档里（诊断）
    ranks = {entry["page_id"]: entry["order_rank"] for entry in project_semantics(a.semantics)["pages"]}
    assert ranks == {"page_a": 0, "page_c": 1, "page_root": 0}


def test_swapping_sibling_rank_changes_semantic_hash():
    base = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000000"), fx.page("page_c", "page_root", "000010")]
    )
    swapped = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000010"), fx.page("page_c", "page_root", "000000")]
    )
    assert snapfix.snap(base).semantic_hash != snapfix.snap(swapped).semantic_hash


# ---------------------------------------------------------------------------
# 正文投影：Plain 派生 AST 剔临时块号、Rich 保留承诺锚点
# ---------------------------------------------------------------------------


def test_plain_temp_block_ids_are_stripped():
    doc = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="# 标题\n\n正文")]))
    page = next(entry for entry in doc.semantics["pages"] if entry["page_id"] == "page_a")
    assert page["content_profile"] == PROFILE_PLAIN
    assert all("id" not in block for block in page["content"]["blocks"])
    assert b'"id"' not in doc.document_bytes


def test_rich_promised_block_anchors_are_kept():
    anchored = ast.Paragraph((ast.Text(text="x"),), block_id="b_a1")
    plain_block = ast.Paragraph((ast.Text(text="x"),))
    with_anchor = fx.space([fx.page("page_root"), fx.rich_page("page_a", (anchored,), "page_root")])
    without_anchor = fx.space([fx.page("page_root"), fx.rich_page("page_a", (plain_block,), "page_root")])
    assert snapfix.snap(with_anchor).semantic_hash != snapfix.snap(without_anchor).semantic_hash
    page = next(entry for entry in snapfix.snap(with_anchor).semantics["pages"] if entry["page_id"] == "page_a")
    assert page["content"]["blocks"][0]["id"] == "b_a1"


def test_plain_derived_degradations_are_recorded_with_object_id():
    text = "普通段落\n\n<script>alert(1)</script>\n"
    doc = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content=text)]))
    entries = [item for item in doc.semantics["degradations"] if item.get("object_id") == "page_a"]
    assert entries, doc.semantics["degradations"]
    assert any(item["kind"] == "raw_html" for item in entries)


def test_plain_and_rich_with_same_text_differ_in_profile_not_in_content_bytes():
    plain = fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="同一段正文")])
    without_ids = ast.Document(
        blocks=(ast.Paragraph(inlines=(ast.Text(text="同一段正文"),), block_id=None),)
    )
    rich = fx.space([fx.page("page_root"), fx.rich_page("page_a", without_ids.blocks, "page_root")])
    a, b = snapfix.snap(plain), snapfix.snap(rich)
    page_a = next(entry for entry in a.semantics["pages"] if entry["page_id"] == "page_a")
    page_b = next(entry for entry in b.semantics["pages"] if entry["page_id"] == "page_a")
    assert page_a["content"] == page_b["content"]
    assert page_a["content_profile"] != page_b["content_profile"]
    assert a.semantic_hash != b.semantic_hash  # 承诺的 Profile 能力变了


# ---------------------------------------------------------------------------
# 一致性 / 覆盖 / 对象清单
# ---------------------------------------------------------------------------


def test_default_consistency_is_honest_mixed():
    doc = snapshot_document(fx.simple_space(), created_at=snapfix.CREATED_AT)
    assert doc.semantics["consistency"] == {"kind": "mixed", "source_revisions": {}, "registry_revision": 0}


def test_default_coverage_requests_three_dimensions_and_declares_no_gap():
    doc = snapfix.snap(fx.simple_space())
    assert doc.semantics["coverage"] == {
        "requested": ["shelf", "content_files", "metadata"],
        "unobserved": [],
    }


def test_coverage_and_degradations_pass_through():
    coverage = {"requested": ["shelf"], "unobserved": [{"field": "metadata", "reason": "not_observed"}]}
    doc = snapfix.snap(
        fx.simple_space(),
        coverage=coverage,
        degradations=({"kind": "custom", "detail": "外部声明", "object_id": "page_a"},),
        unresolved=({"page_id": "page_a", "reference": "page:page_missing"},),
    )
    assert doc.semantics["coverage"]["unobserved"][0]["field"] == "metadata"
    assert any(item["kind"] == "custom" for item in doc.semantics["degradations"])
    assert doc.semantics["unresolved"] == [{"page_id": "page_a", "reference": "page:page_missing"}]


def test_objects_dedupe_and_follow_file_order():
    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_1", "file_2", "file_3"))],
        files=(
            fx.file_record("file_1", "page_a", "1.bin", "application/octet-stream", 1, fx.SHA),
            fx.file_record("file_2", "page_a", "2.bin", "application/octet-stream", 1, fx.SHA_ALT),
            fx.file_record("file_3", "page_a", "3.bin", "application/octet-stream", 1, fx.SHA),
        ),
    )
    doc = snapfix.snap(model)
    assert doc.objects == (fx.SHA, fx.SHA_ALT)
    assert doc.payload()["objects"] == [fx.SHA, fx.SHA_ALT]
    assert set(objects_of(doc.semantics)) == {fx.SHA, fx.SHA_ALT}


def test_identical_model_and_timestamp_produce_identical_bytes():
    first = snapfix.snap(snapfix.shelf_space())
    second = snapfix.snap(snapfix.shelf_space())
    assert first.document_bytes == second.document_bytes
    assert first.semantic_hash == second.semantic_hash


# ---------------------------------------------------------------------------
# 读回与校验
# ---------------------------------------------------------------------------


def test_from_bytes_verifies_and_reproduces_digest():
    doc = snapfix.snap(snapfix.shelf_space())
    restored = type(doc).from_bytes(doc.document_bytes)
    assert restored.document == doc.document
    assert restored.semantic_hash == doc.semantic_hash
    assert restored.document_digest == doc.document_digest
    assert restored.objects == doc.objects


def test_semantic_hash_mismatch_is_rejected_on_read():
    doc = snapfix.snap(snapfix.shelf_space())
    tampered = copy.deepcopy(doc.document)
    tampered["semantics"]["pages"][0]["title"] = "被改过的标题"
    with pytest.raises(SnapshotError) as info:
        type(doc).from_mapping(tampered)
    assert info.value.code == "snapshot_semantic_hash_mismatch"


def test_schema_and_field_set_are_enforced_on_read():
    doc = snapfix.snap(fx.simple_space())
    wrong_schema = copy.deepcopy(doc.document)
    wrong_schema["schema"] = "arca-wiki/snapshot/v0"
    with pytest.raises(SnapshotError) as info:
        type(doc).from_mapping(wrong_schema)
    assert info.value.code == "snapshot_schema_unsupported"

    extra_field = copy.deepcopy(doc.document)
    extra_field["note"] = "多出来的字段"
    with pytest.raises(SnapshotError) as info:
        type(doc).from_mapping(extra_field)
    assert info.value.code == "snapshot_semantics_shape"

    missing = copy.deepcopy(doc.document)
    missing.pop("created_at")
    with pytest.raises(SnapshotError) as info:
        type(doc).from_mapping(missing)
    assert info.value.code == "snapshot_semantics_shape"


def test_envelope_and_semantics_space_id_must_agree():
    doc = snapfix.snap(fx.simple_space())
    tampered = copy.deepcopy(doc.document)
    tampered["space_id"] = "space_other"
    with pytest.raises(SnapshotError) as info:
        type(doc).from_mapping(tampered)
    assert info.value.code == "snapshot_semantics_shape"


def test_project_semantics_rejects_extra_page_fields():
    doc = snapfix.snap(fx.simple_space())
    semantics = copy.deepcopy(doc.semantics)
    semantics["pages"][0]["mtime"] = "2026-11-29"
    with pytest.raises(SnapshotError):
        project_semantics(semantics)


def test_snapshot_document_requires_space_model():
    with pytest.raises(SnapshotError):
        snapshot_document({"space_id": "space_test"})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 语义还原
# ---------------------------------------------------------------------------


def test_model_from_semantics_roundtrips_rich_space():
    model = snapfix.shelf_space()
    doc = snapfix.snap(model)
    rebuilt = model_from_semantics(doc.semantics)
    rebuilt_doc = snapfix.snap(rebuilt)
    assert project_semantics(rebuilt_doc.semantics) == project_semantics(doc.semantics)
    assert rebuilt_doc.semantic_hash == doc.semantic_hash


def test_model_from_semantics_promotes_plain_pages_to_rich():
    """快照只保存 Plain 的派生 AST（BlockAST §5），还原以 rich 承载同一 AST。"""

    model = fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="正文")])
    doc = snapfix.snap(model)
    rebuilt = model_from_semantics(doc.semantics)
    assert rebuilt.pages["page_a"].content_profile == PROFILE_RICH
    assert isinstance(rebuilt.pages["page_a"].content, ast.Document)
    rebuilt_doc = snapfix.snap(rebuilt)
    original = next(entry for entry in doc.semantics["pages"] if entry["page_id"] == "page_a")
    promoted = next(entry for entry in rebuilt_doc.semantics["pages"] if entry["page_id"] == "page_a")
    assert original["content"] == promoted["content"]  # 内容不丢
    assert original["content_profile"] != promoted["content_profile"]  # 能力升级可见


def test_model_from_semantics_keeps_files_aliases_and_relations():
    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_1",))],
        files=(fx.file_record("file_1", "page_a"),),
        relations=(fx.relation(),),
        aliases=(snapfix.alias_record(),),
    )
    doc = snapfix.snap(model)
    rebuilt = model_from_semantics(doc.semantics)
    assert set(rebuilt.files) == {"file_1"}
    assert rebuilt.files["file_1"].locations == ()
    assert "CAS" in (rebuilt.files["file_1"].locations_note or "")
    assert len(rebuilt.relations) == 1
    assert len(rebuilt.aliases) == 1
    assert rebuilt.revision == "rev-snapshot"  # 还原哨兵，不是语义内容


def test_semantic_hash_of_matches_stored_hash():
    doc = snapfix.snap(snapfix.shelf_space())
    assert semantic_hash_of(doc.semantics) == doc.semantic_hash
    assert semantic_hash(project_semantics(doc.semantics)) == doc.semantic_hash
    assert snapshot_semantics(fx.simple_space())["schema"] == SEMANTICS_SCHEMA


# ---------------------------------------------------------------------------
# P2-1 · Native Extension 单列 extension_hash（不进 Portable Core / tree_hash）
# ---------------------------------------------------------------------------


def test_extension_is_single_listed_and_absent_from_content():
    doc = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page()]))
    page = next(entry for entry in doc.semantics["pages"] if entry["page_id"] == "page_a")
    assert [block["type"] for block in page["content"]["blocks"]] == ["paragraph"]
    assert len(doc.semantics["extensions"]) == 1
    entry = doc.semantics["extensions"][0]
    assert set(entry) == set(EXTENSION_ENTRY_KEYS)
    assert entry["page_id"] == "page_a"
    assert entry["path"] == "/blocks/1"  # 块序位置被保留
    assert entry["extension_type"] == "feishu:unknown-block"
    assert entry["extension_hash"] and len(entry["extension_hash"]) == 64


def test_extension_payload_nested_object_is_single_listed_and_roundtrips():
    payload = {"deep": {"list": [1, {"k": "v"}], "flag": True}, "n": 2.5}
    root = fx.rich_page("page_root", (ast.Paragraph((ast.Text(text="根"),)),), None, "000000", "R")
    model = fx.space([root, snapfix.extension_page(payload=payload)])
    doc = snapfix.snap(model)

    entry = doc.semantics["extensions"][0]
    # payload 以 JCS 文本承载（语义投影禁浮点，宿主数据保真放进文本）
    assert isinstance(entry["payload"], str)
    assert "2.5" in entry["payload"]
    page = next(item for item in doc.semantics["pages"] if item["page_id"] == "page_a")
    assert "payload" not in page["content"]

    rebuilt = model_from_semantics(doc.semantics)
    blocks = rebuilt.pages["page_a"].content.blocks  # type: ignore[union-attr]
    assert [block.kind for block in blocks] == ["paragraph", "native_extension"]
    assert blocks[1].payload == payload  # type: ignore[union-attr]
    assert snapfix.snap(rebuilt).semantic_hash == doc.semantic_hash


def test_extension_presence_changes_extension_hash_but_not_semantic_hash():
    with_ext = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(with_extension=True)]))
    without_ext = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(with_extension=False)]))
    assert with_ext.semantic_hash == without_ext.semantic_hash  # 扩展不进 tree_hash
    assert len(with_ext.semantics["extensions"]) == 1
    assert without_ext.semantics["extensions"] == []


def test_extension_hash_covers_type_version_and_payload():
    base = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(payload={"v": 1})]))
    same = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(payload={"v": 1})]))
    other_payload = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(payload={"v": 2})]))
    other_type = snapfix.snap(
        fx.space([fx.page("page_root"), snapfix.extension_page(extension_type="feishu:other", payload={"v": 1})])
    )

    def digest(doc):
        return doc.semantics["extensions"][0]["extension_hash"]

    assert digest(base) == digest(same)
    assert digest(base) != digest(other_payload)
    assert digest(base) != digest(other_type)


# ---------------------------------------------------------------------------
# P2-3 · 快照前置 validate_space（结构错误拒收 / 未解析引用照实登记）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "model", "expected_code"),
    [
        (
            "root_missing",
            fx.space([fx.page("page_a", "page_root")], root_page_id="page_ghost"),
            "root_missing",
        ),
        (
            "parent_dangling",
            fx.space([fx.page("page_root"), fx.page("page_a", "page_missing")]),
            "parent_missing",
        ),
        (
            "file_ids_dangling",
            fx.space(
                [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_ghost",))],
                root_page_id="page_root",
            ),
            "dangling_file_id",
        ),
    ],
)
def test_invalid_space_is_rejected_before_snapshot(label, model, expected_code):
    with pytest.raises(SnapshotError) as info:
        snapshot_document(model, consistency="atomic", created_at=snapfix.CREATED_AT)
    assert info.value.code == "invalid_tree"
    assert expected_code in str(info.value), (label, str(info.value))


def test_unresolved_only_space_exports_and_records_unresolved():
    """悬空**引用**（不是结构）允许导出，但必须进 `unresolved`（diff 侧一律 unproven）。"""

    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root")],
        relations=(fx.relation("rel_dangling", "page:page_a", "page:page_ghost", "references"),),
    )
    doc = snapshot_document(model, consistency="atomic", created_at=snapfix.CREATED_AT)
    unresolved = doc.semantics["unresolved"]
    assert unresolved, "悬空引用必须出现在 unresolved 里"
    assert any(item.get("object_id") == "rel_dangling" for item in unresolved)
    assert any(item.get("code") == "unresolved_reference" for item in unresolved)


# ---------------------------------------------------------------------------
# P2-6 · projected 语义排除（P15-14）
# ---------------------------------------------------------------------------


def test_projected_flag_flip_does_not_change_semantic_hash():
    plain = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_1",))],
        files=(fx.file_record("file_1", "page_a"),),
    )
    base_file = fx.file_record("file_1", "page_a")
    projected = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_1",))],
        files=(type(base_file)(**{**base_file.__dict__, "projected": True}),),
    )
    left, right = snapfix.snap(plain), snapfix.snap(projected)
    assert left.semantic_hash == right.semantic_hash
    assert left.document_bytes == right.document_bytes


# ---------------------------------------------------------------------------
# P3-1 · 外来 order 形态 fail-closed（order_ranks 是唯一排序实现）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_order", [9, 10, None, "9", "00000a"])
def test_order_ranks_rejects_non_six_digit_order(bad_order):
    doc = snapfix.snap(fx.simple_space())
    semantics = copy.deepcopy(doc.semantics)
    for entry in semantics["pages"]:
        if entry["page_id"] == "page_a":
            entry["order"] = bad_order
    with pytest.raises(SnapshotError) as info:
        project_semantics(semantics)
    assert info.value.code == "snapshot_semantics_shape"
    assert "六位非负整数字符串" in str(info.value)


def test_order_ranks_orders_by_numeric_sequence_not_string():
    entries = [
        {"page_id": "page_a", "parent_id": "page_root", "order": "000009"},
        {"page_id": "page_b", "parent_id": "page_root", "order": "000010"},
    ]
    assert order_ranks(entries) == {"page_a": 0, "page_b": 1}


def test_extension_inside_nested_block_keeps_path_and_restores_in_place():
    nested = fx.rich_page(
        "page_a",
        (
            ast.Quote(
                children=(
                    ast.Paragraph((ast.Text(text="引用内"),)),
                    ast.NativeExtension(
                        extension_type="feishu:nested",
                        native_version="1",
                        payload={"k": 1},
                        block_id="b_nested",
                    ),
                ),
                block_id="b_quote",
            ),
        ),
        "page_root",
    )
    doc = snapfix.snap(fx.space([fx.page("page_root"), nested]))
    assert [entry["path"] for entry in doc.semantics["extensions"]] == ["/blocks/0/children/1"]

    rebuilt = model_from_semantics(doc.semantics)
    quote = rebuilt.pages["page_a"].content.blocks[0]  # type: ignore[union-attr]
    assert [block.kind for block in quote.children] == ["paragraph", "native_extension"]
    assert quote.children[1].payload == {"k": 1}  # type: ignore[union-attr]


def test_non_json_extension_payload_is_rejected():
    bad = fx.rich_page(
        "page_a",
        (
            ast.NativeExtension(
                extension_type="feishu:bad",
                native_version="1",
                payload={"blob": b"bytes"},  # bytes 不可 JSON 化
                block_id="b_bad",
            ),
        ),
        "page_root",
    )
    with pytest.raises(SnapshotError) as info:
        snapshot_document(fx.space([fx.page("page_root"), bad]), consistency="atomic", created_at=snapfix.CREATED_AT)
    assert info.value.code == "snapshot_extension_payload"


# ---------------------------------------------------------------------------
# R1（二次返修）· 扩展块锚点跨快照往返（契约 §3「受承诺的 Rich 锚点不可剔除」）
# ---------------------------------------------------------------------------


def _anchored_extension_space():
    page = fx.rich_page(
        "page_a",
        (
            ast.Paragraph((ast.Text(text="正文"),), block_id="b1"),
            ast.NativeExtension(
                extension_type="feishu:unknown-block",
                native_version="1",
                payload={"v": 1},
                block_id="b_ext",
            ),
        ),
        "page_root",
    )
    return fx.space(
        [fx.page("page_root"), page, fx.page("page_c", "page_root", "000010", "C")],
        relations=(
            fx.relation("rel_anchor", "page:page_c", "block:page_a:b_ext", "references"),
        ),
    )


def test_extension_block_anchor_survives_snapshot_roundtrip():
    first = snapfix.snap(_anchored_extension_space())
    entry = first.semantics["extensions"][0]
    assert entry["block_id"] == "b_ext"
    assert entry["path"] == "/blocks/1"

    rebuilt = model_from_semantics(first.semantics)
    ids = [block.block_id for block in rebuilt.pages["page_a"].content.blocks]  # type: ignore[union-attr]
    assert ids == ["b1", "b_ext"]  # 回归前是 ['b1', None]

    second = snapfix.snap(rebuilt)
    assert second.semantics["extensions"][0]["block_id"] == "b_ext"
    assert second.semantics["unresolved"] == []
    assert diff(first, second).equivalent is True


def test_block_anchor_relation_resolves_after_roundtrip():
    """指向 `block:page_a:b_ext` 的 Relation 往返后仍可解析（不再出 unresolved_block_anchor）。"""

    from arca_wiki.snapshot import diff as diff_fn

    first = snapfix.snap(_anchored_extension_space())
    assert first.semantics["unresolved"] == []  # 导出时锚点可解析

    rebuilt = model_from_semantics(first.semantics)
    second = snapfix.snap(rebuilt)
    assert second.semantics["unresolved"] == []
    assert [r["relation_id"] for r in second.semantics["relations"]] == ["rel_anchor"]

    result = diff_fn(first, second)
    assert result.overall == "equal"
    assert result.equivalent is True
    assert result.unexpected_degradations == ()


# ---------------------------------------------------------------------------
# R2（二次返修）· 外来文档 extensions fail-closed
# ---------------------------------------------------------------------------


def test_extension_path_out_of_range_is_rejected():
    doc = snapfix.snap(_anchored_extension_space())
    broken = copy.deepcopy(doc.semantics)
    broken["extensions"][0]["path"] = "/blocks/99"
    with pytest.raises(SnapshotError) as info:
        model_from_semantics(broken)
    assert info.value.code == "snapshot_semantics_shape"
    assert "越界" in str(info.value)


@pytest.mark.parametrize(
    "bad_path",
    ["/blocks/0/children/99", "/blocks/0/inlines/0", "/blocks/9/x", "blocks/0"],
)
def test_extension_path_must_point_into_an_existing_block_list(bad_path):
    doc = snapfix.snap(_anchored_extension_space())
    broken = copy.deepcopy(doc.semantics)
    broken["extensions"][0]["path"] = bad_path
    with pytest.raises(SnapshotError):
        model_from_semantics(broken)


def test_nan_payload_text_is_rejected():
    doc = snapfix.snap(_anchored_extension_space())
    broken = copy.deepcopy(doc.semantics)
    broken["extensions"][0]["payload"] = '{"v":NaN}'
    with pytest.raises(SnapshotError) as info:
        model_from_semantics(broken)
    assert info.value.code == "snapshot_extension_payload"


def test_infinity_payload_text_is_rejected():
    doc = snapfix.snap(_anchored_extension_space())
    broken = copy.deepcopy(doc.semantics)
    broken["extensions"][0]["payload"] = '{"v":Infinity}'
    with pytest.raises(SnapshotError):
        model_from_semantics(broken)


def test_extension_for_unknown_page_is_rejected():
    doc = snapfix.snap(_anchored_extension_space())
    broken = copy.deepcopy(doc.semantics)
    broken["extensions"][0]["page_id"] = "page_ghost"
    with pytest.raises(SnapshotError) as info:
        model_from_semantics(broken)
    assert "不存在的页" in str(info.value)


# ---------------------------------------------------------------------------
# P3-g · `unresolved` 两种形状用 `kind` 区分（P15-20）
# ---------------------------------------------------------------------------


def test_unresolved_entries_carry_kind_for_both_shapes():
    model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", content="[断链](page:page_ghost)")],
        relations=(fx.relation("rel_dangling", "page:page_a", "page:page_ghost", "references"),),
    )
    doc = snapshot_document(model, consistency="atomic", created_at=snapfix.CREATED_AT)
    entries = doc.semantics["unresolved"]
    assert {entry.get("kind") for entry in entries} == {"structural", "derived_reference"}

    structural = [entry for entry in entries if entry["kind"] == "structural"]
    assert any(entry.get("object_id") == "rel_dangling" for entry in structural)

    derived = [entry for entry in entries if entry["kind"] == "derived_reference"]
    assert any(
        entry.get("page_id") == "page_a" and entry.get("reference") == "page:page_ghost"
        for entry in derived
    )


def test_derived_reference_resolver_only_flags_core_references():
    """Plain 派生解析只判**核心引用**：外部地址与相对链接不参与 unresolved（P15-20）。"""

    from arca_wiki.snapshot.document import UNRESOLVED_DERIVED_REFERENCE

    ok = fx.space(
        [
            fx.page("page_root"),
            fx.page("page_a", "page_root", content="[内链](page:page_root) [外链](https://example.com)"),
        ]
    )
    assert snapfix.snap(ok).semantics["unresolved"] == []

    broken = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", content="[断链](page:page_ghost)")]
    )
    entries = snapfix.snap(broken).semantics["unresolved"]
    assert [entry["kind"] for entry in entries] == [UNRESOLVED_DERIVED_REFERENCE]
    assert entries[0]["reference"] == "page:page_ghost"


def test_plain_link_to_rich_extension_anchor_is_not_unresolved():
    """P1.6 批首修（P1.5 复审建议）：rich 页按**权威内容**判锚点，扩展块不再被误报。

    旧实现的 `_reference_resolver` 走 `content_projection`，而 Native Extension 块被剥进
    `extensions`，于是「Plain 正文链接到 rich 扩展块锚点」产生假 unresolved。
    """

    ext = fx.rich_page(
        "page_ext",
        (
            ast.NativeExtension(
                extension_type="feishu:unknown-block",
                native_version="1",
                payload={"v": 1},
                block_id="b_ext",
            ),
        ),
        "page_root",
        "000010",
        "Ext",
    )
    plain = fx.page(
        "page_a",
        "page_root",
        "000020",
        "A",
        "见 [扩展锚](block:page_ext:b_ext)",
    )
    doc = snapfix.snap(fx.space([fx.page("page_root"), ext, plain]))

    assert doc.semantics["unresolved"] == [], "rich 扩展块锚点是权威内容的一部分，必须可解析"

    # 反向对照：指向 rich 页不存在的块仍要报
    ghost = fx.page("page_b", "page_root", "000030", "B", "见 [断锚](block:page_ext:b_ghost)")
    broken = snapfix.snap(fx.space([fx.page("page_root"), ext, plain, ghost]))
    assert [entry["reference"] for entry in broken.semantics["unresolved"]] == ["block:page_ext:b_ghost"]

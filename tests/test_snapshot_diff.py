"""`wiki-diff/v1` 三维对账（契约 Snapshot §4/§6/§7）。"""

from __future__ import annotations

import json

import pytest
import snapfix
import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.snapshot import DIFF_SCHEMA, diff, semantic_bytes
from arca_wiki.snapshot.errors import SnapshotError


def kinds(entries) -> list[str]:
    return [entry["kind"] for entry in entries]


def _contract_json_block(heading: str):
    """读取归档契约里某个小节的第一段 ```json 块（契约即权威，测试直接解析它）。"""

    import json
    from pathlib import Path

    contract = (
        Path(__file__).resolve().parents[2]
        / "_dev"
        / "archive"
        / "wiki-foundation"
        / "source"
        / "_dev"
        / "wiki-foundation"
        / "契约-Snapshot.md"
    )
    if not contract.is_file():
        pytest.skip("归档契约不在本机（独立仓运行）")
    text = contract.read_text(encoding="utf-8")
    if heading not in text:
        pytest.skip(f"契约里没有小节 {heading!r}")
    section = text.split(heading, 1)[1]
    block = section.split("```json", 1)[1].split("```", 1)[0]
    return json.loads(block)


# ---------------------------------------------------------------------------
# 等价 / 形状
# ---------------------------------------------------------------------------


def test_identical_snapshots_are_equal_in_all_three_dimensions():
    doc = snapfix.snap(snapfix.shelf_space())
    result = diff(doc, doc)
    assert result.equivalent is True
    assert result.overall == "equal"
    assert dict(result.dimensions) == {"shelf": "equal", "content_files": "equal", "metadata": "equal"}
    for name in ("structure_diff", "metadata_diff", "content_diff", "file_diff", "relation_diff", "unexpected_degradations", "consistency_warnings"):
        assert getattr(result, name) == ()
    assert result.semantic_hash_a == result.semantic_hash_b == doc.semantic_hash


def test_report_shape_is_wiki_diff_v1_and_json_serializable():
    report = diff(snapfix.snap(fx.simple_space()), snapfix.snap(fx.simple_space())).to_dict()
    assert report["schema"] == DIFF_SCHEMA
    assert set(report) == {
        "schema",
        "equivalent",
        "overall",
        "dimensions",
        "structure_diff",
        "metadata_diff",
        "content_diff",
        "file_diff",
        "relation_diff",
        "unexpected_degradations",
        "expected_degradations",
        "consistency_warnings",
    }
    assert set(report["dimensions"]) == {"shelf", "content_files", "metadata"}
    assert json.loads(json.dumps(report, ensure_ascii=False)) == report
    semantic_bytes(report)  # 报告本身也必须是「无浮点」的投影形状


def test_every_entry_is_tagged_with_its_dimension():
    before = snapfix.shelf_space()
    after_doc = snapfix.snap(before)
    changed = snapfix.snap(
        fx.space(
            [
                fx.rich_page("page_root", (ast.Paragraph((ast.Text(text="根页"),)),), None, "000000", "R2"),
                fx.rich_page("page_a", (ast.Paragraph((ast.Text(text="A 的正文"),)),), "page_root", "000000", "A"),
            ]
        )
    )
    result = diff(after_doc, changed)
    assert all(entry["dimension"] == "shelf" for entry in result.structure_diff)
    assert all(entry["dimension"] == "shelf" for entry in result.relation_diff)
    assert all(entry["dimension"] == "content_files" for entry in result.content_diff)
    assert all(entry["dimension"] == "content_files" for entry in result.file_diff)
    assert all(entry["dimension"] == "metadata" for entry in result.metadata_diff)


def test_accepts_envelope_mapping_and_bare_semantics():
    doc = snapfix.snap(snapfix.shelf_space())
    by_object = diff(doc, doc)
    by_envelope = diff(doc.to_dict(), doc.to_dict())
    by_semantics = diff(doc.semantics, doc.semantics)
    assert by_object.overall == by_envelope.overall == by_semantics.overall == "equal"


def test_rejects_unknown_schema():
    with pytest.raises(SnapshotError):
        diff({"schema": "wiki-snapshot/v1"}, {"schema": "wiki-snapshot/v1"})
    with pytest.raises(SnapshotError):
        diff("not a snapshot", "nor this")  # type: ignore[arg-type]


def test_result_is_symmetric_in_dimensions():
    a = snapfix.snap(fx.simple_space())
    b = snapfix.snap(
        fx.space(
            [
                fx.page("page_root", None, "000000", "根", "根页"),
                fx.page("page_a", "page_root", "000000", "A 改名", "正文不同"),
            ]
        )
    )
    left, right = diff(a, b), diff(b, a)
    assert dict(left.dimensions) == dict(right.dimensions)
    assert left.overall == right.overall


# ---------------------------------------------------------------------------
# 书架维
# ---------------------------------------------------------------------------


def test_page_added_and_removed_are_shelf_differences():
    base = snapfix.space_with_files()
    extra = fx.space(
        [*base.pages.values(), fx.page("page_new", "page_root", "000010", "新页")],
        files=base.files.values(),
        root_page_id="page_root",
    )
    result = diff(snapfix.snap(base), snapfix.snap(extra))
    assert kinds(result.structure_diff) == ["page_added"]
    assert result.differed("shelf") and not result.differed("content_files") and not result.differed("metadata")


def test_page_removed_is_shelf_difference():
    base = snapfix.space_with_files()
    fewer = fx.space([fx.page("page_root")], root_page_id="page_root")
    result = diff(snapfix.snap(base), snapfix.snap(fewer))
    assert "page_removed" in kinds(result.structure_diff)
    assert result.differed("shelf")


def test_parent_change_is_shelf_difference_without_relation_noise():
    """归属边来自 parent_id，不是 Relation——对账不得把两者混成一条事实。"""

    base = snapfix.shelf_space()
    moved = fx.space(
        [
            *[record for record in base.pages.values() if record.page_id != "page_b"],
            fx.rich_page("page_b", (ast.Paragraph((ast.Text(text="结论：支持"),), block_id="b_b1"),), "page_c", "000000", "B"),
        ]
    )
    result = diff(snapfix.snap(base), snapfix.snap(moved))
    assert kinds(result.structure_diff) == ["parent_changed"]
    assert result.relation_diff == ()
    assert result.differed("shelf") and not result.differed("content_files")


def test_sibling_rank_change_is_shelf_difference_with_diagnostic_orders():
    base = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000000"), fx.page("page_c", "page_root", "000010")]
    )
    swapped = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000010"), fx.page("page_c", "page_root", "000000")]
    )
    entries = diff(snapfix.snap(base), snapfix.snap(swapped)).structure_diff
    assert {entry["kind"] for entry in entries} == {"sibling_order_changed"}
    entry = entries[0]
    assert (entry["before_rank"], entry["after_rank"]) == (0, 1)
    assert entry["before_order"] == "000000" and entry["after_order"] == "000010"


def test_renumbered_orders_with_same_sequence_are_shelf_equal():
    base = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000000"), fx.page("page_c", "page_root", "000010")]
    )
    renumbered = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "102400"), fx.page("page_c", "page_root", "204800")]
    )
    assert diff(snapfix.snap(base), snapfix.snap(renumbered)).overall == "equal"


def test_space_and_root_changes_are_shelf_differences():
    a = snapfix.snap(fx.simple_space())
    b = snapfix.snap(
        fx.space([fx.page("page_root", None, "000000", "根"), fx.page("page_a", "page_root", "000000", "A")], space_id="space_other")
    )
    assert kinds(diff(a, b).structure_diff) == ["space_changed"]

    # 根不同用一个合法空间改投影来表达（单根不变量不允许两棵树各有一个「真根」再对比）
    rebased = dict(a.semantics)
    rebased["root_page_id"] = "page_a"
    assert "root_changed" in kinds(diff(a, rebased).structure_diff)


def test_file_owner_change_hits_shelf_and_file_order():
    base = snapfix.space_with_files()
    moved = fx.space(
        [
            fx.page("page_root"),
            fx.page("page_a", "page_root", "000000", "A", "A", file_ids=("file_1",)),
            fx.page("page_b", "page_root", "000010", "B", "B", file_ids=("file_2",)),
        ],
        files=(
            fx.file_record("file_1", "page_a", "图.png", "image/png", 12, fx.SHA),
            fx.file_record("file_2", "page_b", "文.md", "text/markdown", 3, fx.SHA_ALT),
        ),
        root_page_id="page_root",
    )
    result = diff(snapfix.snap(base), snapfix.snap(moved))
    assert "file_owner_changed" in kinds(result.structure_diff)
    assert result.differed("shelf")


def test_relation_changes_are_shelf_differences():
    base = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root")],
        relations=(fx.relation("rel_1", "page:page_a", "page:page_root", "references"),),
    )
    retyped = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root")],
        relations=(fx.relation("rel_1", "page:page_a", "page:page_root", "navigation_entry"),),
    )
    result = diff(snapfix.snap(base), snapfix.snap(retyped))
    assert kinds(result.relation_diff) == ["relation_changed"]
    assert result.relation_diff[0]["field"] == "type"
    assert result.differed("shelf") and not result.differed("content_files")


# ---------------------------------------------------------------------------
# 内容与文件维
# ---------------------------------------------------------------------------


def test_body_change_is_content_difference_only():
    before = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="结论：支持")]))
    after = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="结论：反对")]))
    result = diff(before, after)
    assert kinds(result.content_diff) == ["content_changed"]
    assert result.dimensions["shelf"] == "equal" and result.dimensions["metadata"] == "equal"
    assert result.overall == "different" and result.equivalent is False


def test_file_added_and_removed_are_content_differences():
    base = snapfix.space_with_files()
    fewer = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", "000000", "A", "A", file_ids=("file_1",))],
        files=(fx.file_record("file_1", "page_a", "图.png", "image/png", 12, fx.SHA),),
        root_page_id="page_root",
    )
    result = diff(snapfix.snap(base), snapfix.snap(fewer))
    assert "file_removed" in kinds(result.file_diff)
    assert "page_file_ids_changed" in kinds(result.file_diff)
    assert result.differed("content_files")


def test_file_byte_change_is_content_difference():
    """契约 §6：File 哈希变化 = 失败。"""

    base = snapfix.space_with_files()
    changed = fx.space(
        [
            fx.page("page_root", None, "000000", "根"),
            fx.page("page_a", "page_root", "000000", "A", "A", file_ids=("file_1", "file_2")),
        ],
        files=(
            fx.file_record("file_1", "page_a", "图.png", "image/png", 12, fx.SHA),
            fx.file_record("file_2", "page_a", "文.md", "text/markdown", 3, "b" * 64),
        ),
        root_page_id="page_root",
    )
    result = diff(snapfix.snap(base), snapfix.snap(changed))
    assert kinds(result.file_diff) == ["file_bytes_changed"]
    assert result.differed("content_files") and not result.differed("metadata")


def test_file_metadata_change_is_content_difference():
    base = snapfix.space_with_files()
    renamed = fx.space(
        [
            fx.page("page_root"),
            fx.page("page_a", "page_root", "000000", "A", "A", file_ids=("file_1", "file_2")),
        ],
        files=(
            fx.file_record("file_1", "page_a", "图-改名.png", "image/png", 12, fx.SHA),
            fx.file_record("file_2", "page_a", "文.md", "text/markdown", 3, fx.SHA_ALT),
        ),
        root_page_id="page_root",
    )
    result = diff(snapfix.snap(base), snapfix.snap(renamed))
    assert kinds(result.file_diff) == ["file_meta_changed"]
    assert result.file_diff[0]["field"] == "filename"


def test_file_ids_order_change_is_content_difference():
    base = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_1", "file_2"))],
        files=(
            fx.file_record("file_1", "page_a", "1.bin", "application/octet-stream", 1, fx.SHA),
            fx.file_record("file_2", "page_a", "2.bin", "application/octet-stream", 1, fx.SHA_ALT),
        ),
    )
    reordered = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", file_ids=("file_2", "file_1"))],
        files=(
            fx.file_record("file_1", "page_a", "1.bin", "application/octet-stream", 1, fx.SHA),
            fx.file_record("file_2", "page_a", "2.bin", "application/octet-stream", 1, fx.SHA_ALT),
        ),
    )
    result = diff(snapfix.snap(base), snapfix.snap(reordered))
    assert result.differed("content_files")
    assert "page_file_ids_changed" in kinds(result.file_diff)


# ---------------------------------------------------------------------------
# 元信息维
# ---------------------------------------------------------------------------


def test_title_change_is_metadata_difference_only():
    before = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", "000000", "旧标题", "正文")]))
    after = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", "000000", "新标题", "正文")]))
    result = diff(before, after)
    assert kinds(result.metadata_diff) == ["title_changed"]
    assert result.dimensions["shelf"] == "equal" and result.dimensions["content_files"] == "equal"
    assert result.overall == "different"


def test_content_profile_change_plain_to_rich_is_expected_upgrade():
    """P2-4：plain→rich 是快照还原的**预期能力升级**，不算元信息差异、不阻断等价。"""

    plain = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="同一段正文")]))
    rich = snapfix.snap(
        fx.space(
            [
                fx.page("page_root"),
                fx.rich_page("page_a", (ast.Paragraph((ast.Text(text="同一段正文"),)),), "page_root"),
            ]
        )
    )
    result = diff(plain, rich)
    assert result.metadata_diff == ()
    assert result.dimensions["metadata"] == "equal"
    assert result.equivalent is True
    assert [entry["kind"] for entry in result.expected_degradations] == ["content_profile_upgrade"]


def test_content_profile_change_rich_to_plain_is_still_a_difference():
    """反方向（rich→plain）是能力**降级**，不是预期升级：必须报元信息差异。"""

    plain = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="同一段正文")]))
    rich = snapfix.snap(
        fx.space(
            [
                fx.page("page_root"),
                fx.rich_page("page_a", (ast.Paragraph((ast.Text(text="同一段正文"),)),), "page_root"),
            ]
        )
    )
    result = diff(rich, plain)
    assert kinds(result.metadata_diff) == ["content_profile_changed"]
    assert result.dimensions["metadata"] == "different"
    assert result.equivalent is False


def test_alias_removal_is_metadata_difference():
    base = fx.space([fx.page("page_root"), fx.page("page_a", "page_root")], root_page_id="page_root")
    with_alias = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root")],
        aliases=(snapfix.alias_record("old-a"),),
        root_page_id="page_root",
    )
    result = diff(snapfix.snap(with_alias), snapfix.snap(base))
    assert kinds(result.metadata_diff) == ["alias_removed"]
    assert result.metadata_diff[0]["alias"] == "old-a"
    assert result.dimensions["shelf"] == "equal"
    assert result.overall == "different"


def test_alias_target_change_is_metadata_difference():
    base = fx.space(
        [
            fx.page("page_root", None, "000000", "根"),
            fx.page("page_a", "page_root", "000000", "A"),
            fx.page("page_b", "page_root", "000010", "B"),
        ],
        aliases=(snapfix.alias_record("old", "page:page_a"),),
    )
    retargeted = fx.space(
        [
            fx.page("page_root", None, "000000", "根"),
            fx.page("page_a", "page_root", "000000", "A"),
            fx.page("page_b", "page_root", "000010", "B"),
        ],
        aliases=(snapfix.alias_record("old", "page:page_b"),),
    )
    result = diff(snapfix.snap(base), snapfix.snap(retargeted))
    assert kinds(result.metadata_diff) == ["alias_target_changed"]
    assert result.differed("metadata")


# ---------------------------------------------------------------------------
# 未证明 / 不得结论
# ---------------------------------------------------------------------------


def test_mixed_consistency_cannot_be_reported_equal():
    a = snapfix.snap(fx.simple_space(), consistency="mixed")
    b = snapfix.snap(fx.simple_space(), consistency="observed")
    result = diff(a, b)
    assert result.equivalent is False
    assert result.overall == "unproven"
    assert set(result.dimensions.values()) == {"equal"}  # 没有实测差异
    assert "consistency_not_lossless" in [entry["code"] for entry in result.consistency_warnings]
    assert result.consistency == {"a": "mixed", "b": "observed"}


def test_both_mixed_is_also_unproven():
    a = snapfix.snap(fx.simple_space(), consistency="mixed")
    result = diff(a, a)
    assert result.equivalent is False and result.overall == "unproven"


def test_missing_consistency_is_unproven():
    a = snapfix.snap(fx.simple_space())
    missing = a.to_dict()
    del missing["semantics"]["consistency"]
    result = diff(a, missing)
    assert result.overall == "unproven"
    assert "consistency_missing" in [entry["code"] for entry in result.consistency_warnings]


def test_unobserved_dimension_is_unproven():
    coverage = {"requested": ["shelf", "content_files", "metadata"], "unobserved": [{"field": "metadata", "reason": "not_observed"}]}
    a = snapfix.snap(fx.simple_space())
    b = snapfix.snap(fx.simple_space(), coverage=coverage)
    result = diff(a, b)
    assert result.dimensions["shelf"] == "equal"
    assert result.dimensions["content_files"] == "equal"
    assert result.dimensions["metadata"] == "unproven"
    assert result.overall == "unproven" and result.equivalent is False


def test_wildcard_unobserved_marks_all_dimensions_unproven():
    coverage = {"requested": ["shelf"], "unobserved": [{"field": "*", "reason": "no_host_access"}]}
    a = snapfix.snap(fx.simple_space())
    b = snapfix.snap(fx.simple_space(), coverage=coverage)
    result = diff(a, b)
    assert set(result.dimensions.values()) == {"unproven"}
    assert result.overall == "unproven"


def test_missing_coverage_marks_every_dimension_unproven():
    """契约 §1：旧样本未声明 coverage 时，未独立证实的维度一律 unproven。"""

    a = snapfix.snap(fx.simple_space())
    legacy = a.to_dict()
    del legacy["semantics"]["coverage"]
    result = diff(a, legacy)
    assert set(result.dimensions.values()) == {"unproven"}
    assert result.overall == "unproven"


def test_unresolved_reference_blocks_equivalence():
    a = snapfix.snap(fx.simple_space())
    b = snapfix.snap(
        fx.simple_space(),
        unresolved=({"page_id": "page_a", "reference": "page:page_missing"},),
    )
    result = diff(a, b)
    assert result.overall == "unproven"
    assert "unresolved_reference" in [entry["code"] for entry in result.consistency_warnings]


def test_different_wins_over_unproven():
    a = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="结论：支持")]), consistency="mixed")
    b = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="结论：反对")]))
    result = diff(a, b)
    assert result.overall == "different"
    assert result.equivalent is False


# ---------------------------------------------------------------------------
# 降级 / Native Extension（契约 §4 末段）
# ---------------------------------------------------------------------------


def _extension_page(extension_type: str = "feishu:unknown-block") -> object:
    return fx.rich_page(
        "page_a",
        (
            ast.Paragraph((ast.Text(text="正文"),)),
            ast.NativeExtension(
                extension_type=extension_type,
                native_version="1",
                payload={"raw": extension_type},
                fallback=(ast.Paragraph((ast.Text(text="回退展示"),)),),
                block_id="b_ext",
            ),
        ),
        "page_root",
    )


def test_undeclared_native_extension_difference_is_unexpected():
    a = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-a")]))
    b = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-b")]))
    result = diff(a, b)
    assert kinds(result.content_diff) == []  # Portable Core 相同
    assert [entry["code"] for entry in result.unexpected_degradations] == ["native_extension_undeclared"]
    assert result.equivalent is False
    assert result.overall == "unproven"


def test_declared_extension_change_keeps_diff_equal_and_semantic_hash_identical():
    """P2-1 的核心：扩展单列后，**已声明**的扩展差异既不改语义哈希、也不阻断等价。"""

    declaration = (
        {"kind": "native_extension", "detail": "page_a 的飞书扩展在本宿主不可表达", "object_id": "page_a"},
    )
    a = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-a")]), degradations=declaration)
    b = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-b")]), degradations=declaration)
    result = diff(a, b)
    assert result.equivalent is True
    assert result.overall == "equal"
    assert result.unexpected_degradations == ()
    assert a.semantic_hash == b.semantic_hash  # 扩展不进 tree_hash（矛盾消除的直接验证）
    assert [entry["kind"] for entry in result.expected_degradations] == ["native_extension_declared"]
    assert [entry["kind"] for entry in result.extensions_diff] == ["extensions_changed"]


def test_extension_presence_or_absence_is_an_extension_difference():
    declaration = ({"kind": "native_extension", "detail": "扩展缺席已声明", "object_id": "page_a"},)
    with_ext = snapfix.snap(
        fx.space([fx.page("page_root"), snapfix.extension_page(with_extension=True)]), degradations=declaration
    )
    without_ext = snapfix.snap(
        fx.space([fx.page("page_root"), snapfix.extension_page(with_extension=False)]), degradations=declaration
    )
    result = diff(with_ext, without_ext)
    assert [entry["kind"] for entry in result.extensions_diff] == ["extensions_changed"]
    assert result.extensions_diff[0]["before"] != result.extensions_diff[0]["after"]
    assert result.equivalent is True  # 已声明 + 树哈希相同
    assert with_ext.semantic_hash == without_ext.semantic_hash


def test_extension_payload_change_is_reported_in_extensions_diff_not_content():
    a = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(payload={"v": 1})]))
    b = snapfix.snap(fx.space([fx.page("page_root"), snapfix.extension_page(payload={"v": 2})]))
    result = diff(a, b)
    assert result.content_diff == ()
    assert [entry["kind"] for entry in result.extensions_diff] == ["extensions_changed"]
    assert result.extensions_diff[0]["page_id"] == "page_a"


def test_one_sided_degradation_is_unexpected():
    a = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="<b>raw</b>")]))
    b = snapfix.snap(fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="<b>raw</b>")]))
    assert diff(a, b).equivalent is True

    declared = snapfix.snap(
        fx.space([fx.page("page_root"), fx.page("page_a", "page_root", content="<b>raw</b>")]),
        degradations=({"kind": "raw_html", "detail": "额外声明", "object_id": "page_a"},),
    )
    result = diff(a, declared)
    codes = {entry["code"] for entry in result.unexpected_degradations}
    assert "degradation_only_in_b" in codes
    assert result.equivalent is False


def test_native_extension_does_not_leak_into_portable_core_digest():
    """扩展 payload 变而 Portable Core 不变 ⇒ content_diff 为空（边界不被混掉）。"""

    a = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-a")]))
    b = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-b")]))
    assert diff(a, b).content_diff == ()


# ---------------------------------------------------------------------------
# P2-2 · 声明判定：精确 object_id / 结构化 pages，不做 detail 子串
# ---------------------------------------------------------------------------


def test_page_a1_declaration_does_not_cover_page_a():
    """初审场景：`object_id="page_a1"` + detail 含 `page_a1` 不得把 `page_a` 洗成已声明。"""

    declaration = ({"kind": "native_extension", "detail": "page_a1 的扩展不可表达", "object_id": "page_a1"},)
    a = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-a")]), degradations=declaration)
    b = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-b")]), degradations=declaration)
    result = diff(a, b)
    assert [entry["code"] for entry in result.unexpected_degradations] == ["native_extension_undeclared"]
    assert result.equivalent is False
    assert result.expected_degradations == ()


def test_structured_pages_declaration_covers_the_listed_pages():
    declaration = ({"kind": "native_extension", "detail": "批量声明", "pages": ["page_a"]},)
    a = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-a")]), degradations=declaration)
    b = snapfix.snap(fx.space([fx.page("page_root"), _extension_page("feishu:block-b")]), degradations=declaration)
    result = diff(a, b)
    assert result.unexpected_degradations == ()
    assert [entry["kind"] for entry in result.expected_degradations] == ["native_extension_declared"]


# ---------------------------------------------------------------------------
# P3-2 · spec_version 不一致 → 未证明
# ---------------------------------------------------------------------------


def test_spec_version_mismatch_is_unproven():
    doc = snapfix.snap(fx.simple_space())
    other = dict(doc.semantics)
    other["spec_version"] = "2"
    result = diff(doc, other)
    assert result.overall == "unproven"
    assert result.equivalent is False
    assert [entry["code"] for entry in result.consistency_warnings] == ["spec_version_mismatch"]


# ---------------------------------------------------------------------------
# P2-5 · 报告字段集 == 修订后契约 §4（精确断言）
# ---------------------------------------------------------------------------


def test_report_field_set_matches_revised_contract_section_4():
    """`wiki-diff/v1` 的字段集必须逐字等于契约 §4 修订后的 JSON 结构（P15-13 / P15-19b）。"""

    declared = _contract_json_block("## 4. 对账结果")

    report = diff(snapfix.snap(fx.simple_space()), snapfix.snap(fx.simple_space())).to_dict()
    assert set(report) == set(declared), (sorted(report), sorted(declared))
    assert set(report["dimensions"]) == set(declared["dimensions"])


def test_snapshot_structure_matches_revised_contract_section_1():
    """`wiki-snapshot/v2` 的字段集必须逐字等于契约 §1 修订后的 JSON 结构（P15-19）。"""

    declared = _contract_json_block("## 1. Snapshot 结构")

    doc = snapfix.snap(fx.simple_space())
    assert set(doc.semantics) == set(declared), (sorted(doc.semantics), sorted(declared))


def test_expected_degradations_is_serialized_and_explains_upgrade():
    """P3-c：plain→rich 往返 `equivalent=true` 但哈希不同时，报告必须给出解释载体。"""

    from arca_wiki.snapshot import model_from_semantics

    plain_model = fx.space(
        [fx.page("page_root"), fx.page("page_a", "page_root", content="同一段正文")]
    )
    first = snapfix.snap(plain_model)
    second = snapfix.snap(model_from_semantics(first.semantics))
    report = diff(first, second).to_dict()

    assert report["equivalent"] is True
    assert first.semantic_hash != second.semantic_hash  # profile 是承诺能力，哈希如实不同
    assert [entry["kind"] for entry in report["expected_degradations"]] == [
        "content_profile_upgrade",
        "content_profile_upgrade",
    ]
    assert all(entry["dimension"] == "metadata" for entry in report["expected_degradations"])
    # 预期损失不进 unexpected，也不改任何维度结论
    assert report["unexpected_degradations"] == []
    assert set(report["dimensions"].values()) == {"equal"}

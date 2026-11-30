"""契约不变量反例集：单根 / 无环 / 可达 / order 唯一 / 归属一致 / 引用分级。

每个契约条款至少一条反例（红线：不变量必须能红）。
"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.core.errors import SEVERITY_UNRESOLVED
from arca_wiki.core.space import model as space_model
from arca_wiki.core.space.invariants import (
    is_valid_space,
    structural_errors,
    unresolved_references,
    validate_space,
)


def test_valid_space_has_no_violations():
    assert validate_space(fx.simple_space()) == []
    assert is_valid_space(fx.simple_space())


def test_judgment_fixture_is_structurally_valid():
    assert structural_errors(validate_space(fx.judgment_start())) == []


def test_single_root_violation_reports_multiple_roots():
    model = fx.space(
        [fx.page("page_root", None, "000000"), fx.page("page_other", None, "000100")],
        "page_root",
    )
    assert "root_multiple" in fx.codes(validate_space(model))


def test_missing_root_is_reported():
    model = fx.space([fx.page("page_a", "page_root", "000000")], "page_root")
    codes = fx.codes(validate_space(model))
    assert "root_missing" in codes


def test_root_mismatch_is_reported():
    model = fx.space([fx.page("page_root", None, "000000")], "page_other")
    codes = fx.codes(validate_space(model))
    assert "root_missing" in codes and "root_mismatch" in codes


def test_cycle_is_reported():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_b", "000000"),
            fx.page("page_b", "page_a", "000000"),
        ],
        "page_root",
    )
    codes = fx.codes(validate_space(model))
    assert "page_cycle" in codes
    assert "page_unreachable" in codes


def test_unreachable_page_is_reported():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_orphan", "page_root", "000100"),
            fx.page("page_island", "page_island_parent", "000200"),
            fx.page("page_island_parent", "page_island", "000300"),
        ],
        "page_root",
    )
    assert "page_unreachable" in fx.codes(validate_space(model))


def test_parent_must_resolve():
    model = fx.space([fx.page("page_root", None, "000000"), fx.page("page_a", "page_ghost", "000100")], "page_root")
    assert "parent_missing" in fx.codes(validate_space(model))


def test_duplicate_sibling_order_is_reported():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100"),
            fx.page("page_b", "page_root", "000100"),
        ],
        "page_root",
    )
    assert "duplicate_sibling_order" in fx.codes(validate_space(model))


def test_same_order_in_different_parent_groups_is_fine():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100"),
            fx.page("page_b", "page_a", "000100"),
        ],
        "page_root",
    )
    assert validate_space(model) == []


def test_dangling_file_id_is_reported():
    model = fx.space(
        [fx.page("page_root", None, "000000", file_ids=("file_missing",))],
        "page_root",
    )
    assert "dangling_file_id" in fx.codes(validate_space(model))


def test_dangling_file_owner_is_reported():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        files=[fx.file_record(owner_page_id="page_ghost")],
    )
    assert "dangling_file_owner" in fx.codes(validate_space(model))


def test_file_ownership_mismatch_is_reported():
    """§4：不得借改 file_ids 排列暗中移交文件。"""

    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100", file_ids=("file_1",)),
            fx.page("page_b", "page_root", "000200"),
        ],
        "page_root",
        files=[fx.file_record(file_id="file_1", owner_page_id="page_b")],
    )
    codes = fx.codes(validate_space(model))
    assert "file_ownership_mismatch" in codes
    assert "file_not_listed_by_owner" in codes


def test_owner_must_list_its_file():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        files=[fx.file_record(file_id="file_1", owner_page_id="page_root")],
    )
    assert "file_not_listed_by_owner" in fx.codes(validate_space(model))


def test_file_consistently_owned_and_listed_is_valid():
    model = fx.space(
        [fx.page("page_root", None, "000000", file_ids=("file_1",))],
        "page_root",
        files=[fx.file_record(file_id="file_1", owner_page_id="page_root")],
    )
    assert validate_space(model) == []


def test_duplicate_relation_id_is_reported():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        relations=[
            fx.relation("rel_1", "page:page_root", "page:page_root", "references"),
            fx.relation("rel_1", "page:page_root", "page:page_root", "navigation_entry"),
        ],
    )
    assert "duplicate_relation_id" in fx.codes(validate_space(model))


def test_same_endpoints_with_distinct_ids_are_allowed():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        relations=[
            fx.relation("rel_1", "page:page_root", "https://example.com", "navigation_entry"),
            fx.relation("rel_2", "page:page_root", "https://example.com", "navigation_entry"),
        ],
    )
    codes = fx.codes(validate_space(model))
    assert "duplicate_relation_id" not in codes
    assert codes == set()


def test_dangling_relation_endpoint_is_unresolved_not_structural_error():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        relations=[fx.relation("rel_1", "page:page_root", "page:page_ghost", "references")],
    )
    violations = validate_space(model)
    assert "unresolved_reference" in fx.codes(violations)
    assert structural_errors(violations) == []
    assert is_valid_space(model)
    assert [item.code for item in unresolved_references(violations)] == ["unresolved_reference"]


def test_dangling_file_relation_endpoint_is_unresolved():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        relations=[fx.relation("rel_1", "page:page_root", "file:file_ghost", "references")],
    )
    assert "unresolved_reference" in fx.codes(validate_space(model))


def test_block_anchor_on_rich_page_is_checked():
    page = fx.rich_page("page_root", [ast.Paragraph(block_id="b1")])
    model = fx.space(
        [page],
        "page_root",
        relations=[
            fx.relation("rel_1", "page:page_root", "block:page_root:b1", "references"),
            fx.relation("rel_2", "page:page_root", "block:page_root:b999", "references"),
        ],
    )
    violations = validate_space(model)
    anchors = [item for item in violations if item.code == "unresolved_block_anchor"]
    assert len(anchors) == 1
    assert "b999" in anchors[0].message


def test_block_anchor_on_plain_page_is_not_promised():
    """契约 §1：Plain 解析的块 id 不承诺跨编辑引用，因此不校验。"""

    model = fx.space(
        [fx.page("page_root", None, "000000", "正文")],
        "page_root",
        relations=[fx.relation("rel_1", "page:page_root", "block:page_root:b1", "references")],
    )
    assert validate_space(model) == []


def test_alias_same_scope_conflict():
    model = fx.space(
        [fx.page("page_root", None, "000000"), fx.page("page_a", "page_root", "000100")],
        "page_root",
        aliases=[
            fx.alias(fx.SPACE_ID, "旧名", "page:page_root"),
            fx.alias(fx.SPACE_ID, "旧名", "page:page_a"),
        ],
    )
    assert "alias_conflict" in fx.codes(validate_space(model))


def test_alias_same_name_in_different_scopes_is_fine():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        aliases=[
            fx.alias("scope_a", "旧名", "page:page_root"),
            fx.alias("scope_b", "旧名", "page:page_root"),
        ],
    )
    assert validate_space(model) == []


def test_page_declared_alias_conflicts_with_alias_record():
    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_root", "000100", aliases=("旧名",)),
        ],
        "page_root",
        aliases=[fx.alias(fx.SPACE_ID, "旧名", "page:page_root")],
    )
    assert "alias_conflict" in fx.codes(validate_space(model))


def test_root_alias_conflict_is_flagged():
    model = fx.space(
        [
            fx.page("page_root", None, "000000", aliases=("旧名",)),
            fx.page("page_a", "page_root", "000100", aliases=("旧名",)),
        ],
        "page_root",
    )
    assert "root_alias_conflict" in fx.codes(validate_space(model))


def test_dangling_alias_target_is_unresolved():
    model = fx.space(
        [fx.page("page_root", None, "000000")],
        "page_root",
        aliases=[fx.alias(fx.SPACE_ID, "旧名", "page:page_ghost")],
    )
    violations = validate_space(model)
    assert "unresolved_alias_target" in fx.codes(violations)
    assert unresolved_references(violations)[0].severity == SEVERITY_UNRESOLVED


def test_invalid_space_id_is_reported():
    model = fx.space([fx.page("page_root", None, "000000")], "page_root", space_id="wiki_test")
    assert "invalid_space_id" in fx.codes(validate_space(model))


def test_record_level_violations_are_included():
    model = fx.space([fx.page("page_root", None, "bad")], "page_root")
    assert "invalid_order" in fx.codes(validate_space(model))


def test_derived_views_are_read_only():
    """children 是派生视图，不得作为第二份可写权威。"""

    model = fx.judgment_start()
    assert [record.page_id for record in space_model.children(model, "page_root")] == ["page_a", "page_c"]
    assert [record.page_id for record in space_model.children(model, "page_a")] == ["page_b"]
    assert space_model.path_to_root(model, "page_b") == ("page_b", "page_a", "page_root")
    assert {record.page_id for record in space_model.descendants(model, "page_root")} == {
        "page_a",
        "page_b",
        "page_c",
    }
    assert space_model.reachable_page_ids(model) == frozenset(
        {"page_root", "page_a", "page_b", "page_c"}
    )
    assert [record.page_id for record in space_model.ancestors(model, "page_b")] == ["page_a", "page_root"]


def test_descendants_terminates_on_cycle():
    """坏结构（环）不得让 descendants 无限遍历；也不把起点自身当子孙。"""

    model = fx.space(
        [
            fx.page("page_root", None, "000000"),
            fx.page("page_a", "page_b", "000000"),
            fx.page("page_b", "page_a", "000000"),
        ],
        "page_root",
    )
    assert [record.page_id for record in space_model.descendants(model, "page_a")] == ["page_b"]


def test_model_is_frozen():
    model = fx.simple_space()
    try:
        model.pages["page_x"] = fx.page("page_x")  # type: ignore[index]
    except TypeError:
        pass
    else:  # pragma: no cover
        raise AssertionError("pages 视图必须只读")

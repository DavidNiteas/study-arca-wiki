"""契约 Page与File §4：Relation / 类型化端点 / 不按端点去重。"""

from __future__ import annotations

import pytest

from arca_wiki.core.content.relation import (
    KIND_BLOCK,
    KIND_EXTERNAL,
    KIND_FILE,
    KIND_PAGE,
    NAVIGATION_ENTRY,
    RelationRecord,
    parse_reference,
    relation_key,
    validate_relation,
)
from arca_wiki.core.errors import InvalidReference

import wikifx as fx


def test_page_to_page_relation_is_valid():
    assert validate_relation(fx.relation()) == []


def test_navigation_entry_type_is_open_string():
    record = fx.relation(relation_type=NAVIGATION_ENTRY)
    assert validate_relation(record) == []
    assert record.type == "navigation_entry"


def test_parse_page_and_file_reference():
    page_ref = parse_reference("page:page_a")
    assert (page_ref.kind, page_ref.id) == (KIND_PAGE, "page_a")
    file_ref = parse_reference("file:file_1")
    assert (file_ref.kind, file_ref.id) == (KIND_FILE, "file_1")


def test_parse_block_reference_carries_owner_page():
    ref = parse_reference("block:page_a:b12")
    assert ref.kind == KIND_BLOCK
    assert (ref.page_id, ref.block_id) == ("page_a", "b12")


def test_parse_external_reference():
    ref = parse_reference("https://example.com/x")
    assert ref.kind == KIND_EXTERNAL
    assert ref.value == "https://example.com/x"


@pytest.mark.parametrize(
    "bad",
    [
        "page:",
        "page_a",
        "block:page_a",
        "block:page_a:b1:extra",
        "file:page_a",  # 命名空间不匹配
        "https://",
        "../relative/path.md",
    ],
)
def test_bad_references_are_rejected(bad):
    with pytest.raises(InvalidReference):
        parse_reference(bad)


def test_block_reference_requires_page_namespace():
    with pytest.raises(InvalidReference):
        parse_reference("block:file_1:b2")


def test_empty_type_is_rejected():
    codes = fx.codes(validate_relation(fx.relation(relation_type="")))
    assert "empty_relation_type" in codes


def test_relation_id_must_be_relation_namespace():
    codes = fx.codes(validate_relation(fx.relation(relation_id="page_1")))
    assert "invalid_relation_id" in codes


def test_bad_endpoint_shape_is_reported():
    codes = fx.codes(validate_relation(fx.relation(target="nonsense")))
    assert "invalid_reference" in codes


def test_anchor_must_be_plain_block_id():
    assert validate_relation(fx.relation(anchor="b12")) == []
    assert validate_relation(fx.relation(anchor=None)) == []
    assert "invalid_anchor" in fx.codes(validate_relation(fx.relation(anchor="b:12")))
    assert "invalid_anchor" in fx.codes(validate_relation(fx.relation(anchor="")))


def test_same_endpoints_are_not_deduped_by_pair():
    """同一对端点可以有多条关系：去重键只能是 relation_id。"""

    first = fx.relation(relation_id="rel_1", target="page:page_b", relation_type=NAVIGATION_ENTRY)
    second = fx.relation(relation_id="rel_2", target="page:page_b", relation_type=NAVIGATION_ENTRY)
    assert validate_relation(first) == []
    assert validate_relation(second) == []
    assert relation_key(first) != relation_key(second)
    assert (first.source, first.target) == (second.source, second.target)


def test_block_relation_to_document_anchor():
    record = RelationRecord(
        relation_id="rel_3", source="page:page_c", target="block:page_c:b_c1", type="evidence"
    )
    assert validate_relation(record) == []


def test_external_relation_is_valid():
    record = fx.relation(target="https://example.com/paper")
    assert validate_relation(record) == []

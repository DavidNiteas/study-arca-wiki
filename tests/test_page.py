"""契约 Page与File §2：PageRecord 单条记录校验。"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.core.content import ast
from arca_wiki.core.content.page import (
    PAGE_SCHEMA,
    PROFILE_PLAIN,
    PROFILE_RICH,
    PageRecord,
    content_text,
    validate_page,
)


def test_valid_plain_page_has_no_violations():
    assert validate_page(fx.page("page_a", "page_root", "000000", "标题", "正文")) == []


def test_valid_rich_page_has_no_violations():
    record = fx.rich_page("page_a", [ast.Paragraph((ast.Text(text="正文"),), block_id="b1")])
    assert validate_page(record) == []


def test_root_page_may_have_no_parent():
    assert validate_page(fx.page("page_root", None, "000000", "根")) == []


def test_page_id_must_be_page_namespace():
    codes = fx.codes(validate_page(fx.page("file_1", None, "000000")))
    assert "invalid_page_id" in codes


def test_bad_order_is_reported():
    codes = fx.codes(validate_page(fx.page("page_a", None, "1")))
    assert "invalid_order" in codes


def test_unknown_content_profile_is_rejected():
    codes = fx.codes(validate_page(fx.page("page_a", None, profile="rich-block/v2")))
    assert "invalid_content_profile" in codes


def test_plain_profile_requires_string_content():
    codes = fx.codes(validate_page(fx.page("page_a", None, profile=PROFILE_PLAIN, content=ast.Document())))
    assert "content_profile_mismatch" in codes


def test_rich_profile_requires_document_content():
    codes = fx.codes(validate_page(fx.page("page_a", None, profile=PROFILE_RICH, content="正文")))
    assert "content_profile_mismatch" in codes


def test_rich_content_violations_are_propagated():
    record = fx.rich_page("page_a", [ast.Heading(level=9, block_id="b1")])
    assert "invalid_heading_level" in fx.codes(validate_page(record))


def test_file_ids_must_not_repeat():
    codes = fx.codes(
        validate_page(fx.page("page_a", None, file_ids=("file_1", "file_1")))
    )
    assert "duplicate_file_id" in codes


def test_file_ids_must_be_file_namespace():
    codes = fx.codes(validate_page(fx.page("page_a", None, file_ids=("page_x",))))
    assert "invalid_file_id" in codes


def test_aliases_must_be_strings():
    record = PageRecord("page_a", None, "000000", "", PROFILE_PLAIN, "", (), (1,), "rev-1")  # type: ignore[arg-type]
    assert "invalid_alias" in fx.codes(validate_page(record))


def test_revision_is_required():
    codes = fx.codes(validate_page(fx.page("page_a", None, revision="")))
    assert "empty_revision" in codes


def test_parent_cannot_be_self():
    codes = fx.codes(validate_page(fx.page("page_a", "page_a")))
    assert "invalid_parent_id" in codes


def test_to_dict_matches_contract_field_set():
    record = fx.page("page_a", "page_root", "000010", "标题", "正文", aliases=("旧名",))
    data = record.to_dict()
    assert data["schema"] == PAGE_SCHEMA == "wiki-page/v1"
    assert set(data) == {
        "schema",
        "page_id",
        "parent_id",
        "order",
        "title",
        "content_profile",
        "content",
        "file_ids",
        "aliases",
        "revision",
    }
    assert data["content"] == "正文"
    assert data["parent_id"] == "page_root"


def test_to_dict_serializes_rich_content_as_document():
    record = fx.rich_page("page_a", [ast.Divider(block_id="b1")])
    data = record.to_dict()
    assert data["content"]["schema"] == "wiki-content/v1"
    assert data["content"]["blocks"][0]["type"] == "divider"


def test_content_text_only_for_plain_profile():
    assert content_text(fx.page("page_a", None, content="正文")) == "正文"
    assert content_text(fx.rich_page("page_a", [ast.Divider()])) is None

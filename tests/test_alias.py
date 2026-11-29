"""契约 Page与File §5：AliasRecord 单条记录校验（同 scope 唯一在 space 层）。"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.core.content.alias import ALIAS_TARGET_KINDS, AliasRecord, validate_alias


def test_alias_to_page_is_valid():
    assert validate_alias(fx.alias(name="旧名", target="page:page_a")) == []


def test_alias_to_file_is_valid():
    assert validate_alias(fx.alias(name="旧报告", target="file:file_1")) == []


def test_alias_target_kinds_are_page_and_file_only():
    assert ALIAS_TARGET_KINDS == ("page", "file")


def test_alias_to_block_is_rejected():
    codes = fx.codes(validate_alias(fx.alias(target="block:page_a:b1")))
    assert "invalid_alias_target" in codes


def test_alias_to_external_url_is_rejected():
    codes = fx.codes(validate_alias(fx.alias(target="https://example.com")))
    assert "invalid_alias_target" in codes


def test_empty_alias_is_rejected():
    assert "empty_alias" in fx.codes(validate_alias(fx.alias(name="")))
    assert "empty_alias" in fx.codes(validate_alias(fx.alias(name=" spaced ")))


def test_empty_scope_is_rejected():
    assert "invalid_alias_scope" in fx.codes(validate_alias(fx.alias(scope="")))


def test_alias_is_not_a_path():
    """解析目标是逻辑 ID，不是物理路径。"""

    codes = fx.codes(validate_alias(AliasRecord(scope=fx.SPACE_ID, alias="x", target="../docs/report.md")))
    assert "invalid_alias_target" in codes

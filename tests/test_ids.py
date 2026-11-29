"""契约 Page与File §1：标识（命名空间 / 不透明 / 不可变 / 不互转）。"""

from __future__ import annotations

import pytest

from arca_wiki.core.errors import InvalidId
from arca_wiki.core.identity import ids


def test_generated_page_id_has_namespace_and_canonical_shape():
    value = ids.new_page_id()
    assert value.startswith("page_")
    assert len(value) == len("page_") + ids.ID_SUFFIX_LENGTH == 31
    assert ids.is_canonical_id(value, "page")
    assert ids.validate_id(value, "page") == value


def test_each_namespace_mints_its_own_prefix():
    assert ids.new_space_id().startswith("space_")
    assert ids.new_page_id().startswith("page_")
    assert ids.new_file_id().startswith("file_")
    assert ids.new_relation_id().startswith("rel_")


def test_ids_are_time_ordered_across_milliseconds():
    first = ids.new_page_id(timestamp_ms=1_700_000_000_000, entropy=b"\x00" * 10)
    second = ids.new_page_id(timestamp_ms=1_700_000_001_000, entropy=b"\x00" * 10)
    assert first < second


def test_ids_are_monotonic_within_same_millisecond():
    stamped = [ids.new_page_id(timestamp_ms=1_700_000_000_000) for _ in range(64)]
    assert stamped == sorted(stamped)
    assert len(set(stamped)) == len(stamped)


def test_explicit_entropy_is_deterministic():
    entropy = bytes(range(10))
    first = ids.mint_id("page", timestamp_ms=1_700_000_000_000, entropy=entropy)
    second = ids.mint_id("page", timestamp_ms=1_700_000_000_000, entropy=entropy)
    assert first == second
    assert first.endswith(
        ids._encode(int.from_bytes(entropy, "big"), ids.RANDOM_CHARS)  # noqa: SLF001 - 形状断言
    )


def test_cross_namespace_conversion_is_forbidden():
    file_id = ids.new_file_id()
    with pytest.raises(InvalidId):
        ids.validate_id(file_id, "page")
    with pytest.raises(InvalidId):
        ids.validate_page_id(file_id)
    # 也不存在把 FileId 当 PageId 用的转换入口
    assert not hasattr(ids, "as_page_id")


def test_unknown_prefix_is_rejected():
    with pytest.raises(InvalidId):
        ids.split_id("node_123")
    with pytest.raises(InvalidId):
        ids.validate_id("page_", "page")  # 空后缀


def test_handwritten_opaque_ids_are_accepted():
    """契约称 ID 不透明：外部导入的 page_root / page_a 形状合法。"""

    assert ids.validate_id("page_root", "page") == "page_root"
    assert ids.validate_id("file_001", "file") == "file_001"
    assert not ids.is_canonical_id("page_root", "page")


def test_illegal_characters_in_suffix_are_rejected():
    for bad in ("page_a:b", "page_a b", "page_a/b", "page_a.1"):
        with pytest.raises(InvalidId):
            ids.validate_id(bad, "page")


def test_canonical_check_requires_uppercase_crockford():
    assert ids.is_canonical_id(ids.new_page_id(), "page")
    assert not ids.is_canonical_id("page_" + "i" * 26, "page")  # I 不在字母表内
    assert not ids.is_canonical_id("page_" + "A" * 25, "page")  # 长度不足


def test_split_id_and_timestamp_roundtrip():
    stamp = 1_700_000_123_456
    value = ids.mint_id("file", timestamp_ms=stamp, entropy=b"\x01" * 10)
    namespace, suffix = ids.split_id(value)
    assert namespace == "file"
    assert suffix == value[len("file_") :]
    assert ids.timestamp_of(value, "file") == stamp


def test_mint_rejects_out_of_range_timestamp():
    with pytest.raises(InvalidId):
        ids.mint_id("page", timestamp_ms=-1)
    with pytest.raises(InvalidId):
        ids.mint_id("page", timestamp_ms=ids.MAX_TIMESTAMP_MS + 1)
    with pytest.raises(InvalidId):
        ids.mint_id("page", timestamp_ms=0, entropy=b"\x00" * 3)


def test_id_is_immutable_string():
    value = ids.new_page_id()
    assert isinstance(value, str)
    other = value.upper()
    assert other != value  # str 操作产生新值，不改原 ID
    assert value.startswith("page_")

"""契约 Page与File §3：FileRecord 单条记录校验。"""

from __future__ import annotations

import wikifx as fx

from arca_wiki.core.content.file import (
    DEFAULT_MEDIA_TYPE,
    FILE_SCHEMA,
    FileRecord,
    validate_file,
)


def test_valid_file_has_no_violations():
    assert validate_file(fx.file_record()) == []


def test_sha256_must_be_naked_lowercase_hex64():
    for bad in ("A" * 64, "0" * 63, "0" * 65, "sha256:" + "0" * 64, "0" * 63 + "z"):
        codes = fx.codes(validate_file(fx.file_record(sha256=bad)))
        assert "invalid_sha256" in codes, bad


def test_sha256_rejects_trailing_newline():
    """P3-1：`$` 会放行「64 hex + 尾随换行」，必须用 `\\Z`/fullmatch 判非法。"""

    assert "invalid_sha256" in fx.codes(validate_file(fx.file_record(sha256="0" * 64 + "\n")))


def test_size_must_be_non_negative_int():
    assert "invalid_size" in fx.codes(validate_file(fx.file_record(size=-1)))
    assert "invalid_size" in fx.codes(validate_file(fx.file_record(size=True)))  # type: ignore[arg-type]
    assert "invalid_size" in fx.codes(validate_file(fx.file_record(size="3")))  # type: ignore[arg-type]


def test_filename_must_be_display_name():
    assert "empty_filename" in fx.codes(validate_file(fx.file_record(filename="")))
    assert "invalid_filename" in fx.codes(validate_file(fx.file_record(filename="dir/a.md")))
    assert "invalid_filename" in fx.codes(validate_file(fx.file_record(filename="..")))


def test_media_type_must_be_mime_shaped():
    assert "invalid_media_type" in fx.codes(validate_file(fx.file_record(media_type="")))
    assert "invalid_media_type" in fx.codes(validate_file(fx.file_record(media_type="markdown")))
    assert validate_file(fx.file_record(media_type=DEFAULT_MEDIA_TYPE)) == []


def test_owner_page_id_must_be_page_namespace():
    assert "invalid_owner_page_id" in fx.codes(validate_file(fx.file_record(owner_page_id="file_1")))


def test_empty_locations_require_reason():
    codes = fx.codes(validate_file(fx.file_record(locations=(), locations_note=None)))
    assert "unexplained_locations" in codes


def test_locations_allow_mapping_with_note_or_entries():
    assert validate_file(fx.file_record(locations=({"backend": "cas", "ref": fx.SHA},), locations_note=None)) == []
    assert validate_file(fx.file_record(locations=(("not-a-mapping",),), locations_note="x")) != []


def test_revision_is_required():
    assert "empty_revision" in fx.codes(validate_file(fx.file_record(revision="")))


def test_source_page_id_is_optional_but_typed():
    assert validate_file(fx.file_record(source_page_id="page_c", source_revision="rev-1")) == []
    assert "invalid_source_page_id" in fx.codes(validate_file(fx.file_record(source_page_id="file_x")))


def test_to_dict_contains_contract_fields():
    data = fx.file_record().to_dict()
    assert data["schema"] == FILE_SCHEMA == "wiki-file/v1"
    for key in (
        "file_id",
        "owner_page_id",
        "filename",
        "media_type",
        "size",
        "sha256",
        "locations",
        "revision",
    ):
        assert key in data


def test_unknown_media_type_defaults_to_octet_stream_constant():
    assert DEFAULT_MEDIA_TYPE == "application/octet-stream"


def test_filename_is_not_an_id():
    """改名保留 FileId 与 sha256：记录层没有以 filename 推导身份的入口。"""

    first = fx.file_record(filename="report.md")
    renamed = fx.file_record(filename="report-2.md")
    assert first.file_id == renamed.file_id
    assert first.sha256 == renamed.sha256
    assert not hasattr(FileRecord, "from_filename")


def test_projected_flag_defaults_false_and_is_omitted():
    """C4/D14：投影产物用 projected=True 与用户附件区分；普通文件不写该字段。"""

    uploaded = fx.file_record()
    assert uploaded.projected is False
    assert "projected" not in uploaded.to_dict()


def test_projected_flag_serializes_when_true():
    projected = FileRecord(
        file_id="file_1",
        owner_page_id="page_a",
        filename="a.md",
        media_type="text/markdown",
        size=1,
        sha256=fx.SHA,
        revision="rev-1",
        locations_note="投影字节由 Backend 落盘",
        projected=True,
    )
    assert validate_file(projected) == []
    assert projected.to_dict()["projected"] is True


def test_projected_flag_must_be_bool():
    projected = FileRecord(
        file_id="file_1",
        owner_page_id="page_a",
        filename="a.md",
        media_type="text/markdown",
        size=1,
        sha256=fx.SHA,
        revision="rev-1",
        locations_note="x",
        projected="yes",  # type: ignore[arg-type]
    )
    assert "invalid_projected_flag" in fx.codes(validate_file(projected))

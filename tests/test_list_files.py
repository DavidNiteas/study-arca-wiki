"""P1.10 R4 · 按类型检索（FS 后端 manifest.media_type + JSON 顶层 schema；SQLite WHERE）。"""

from __future__ import annotations

import hashlib

import pytest
from arca_wiki.adapters.filesystem import backend
from arca_wiki.adapters.filesystem.errors import AdapterRejected
from arca_wiki.adapters.sqlite import backend as sqlite_backend
from arca_wiki.core.content.file import FileRecord
from arca_wiki.core.content.page import PageRecord
from arca_wiki.core.space.model import build_space

CARD = b'{"schema": "arca.session/1", "id": "ses-1"}'
NOTE = b"# note\n"
OTHER = b'{"schema": "arca.book/1", "id": "bk-1"}'


def _file(file_id: str, name: str, media: str, data: bytes) -> FileRecord:
    return FileRecord(
        file_id=file_id,
        owner_page_id="page_root",
        filename=name,
        media_type=media,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        revision="rev-x",
        locations_note="test",
    )


def _space(*, include_broken: bool = False):
    file_ids = ["file_card", "file_note", "file_book"]
    files = [
        _file("file_card", "session.json", "application/json", CARD),
        _file("file_note", "note.md", "text/markdown", NOTE),
        _file("file_book", "book.json", "application/json", OTHER),
    ]
    if include_broken:
        file_ids.append("file_broken")
        files.append(_file("file_broken", "broken.json", "application/json", b"{not json"))
    page = PageRecord(
        page_id="page_root",
        parent_id=None,
        order="000000",
        title="根",
        content_profile="plain-markdown/v1",
        content="",
        file_ids=tuple(file_ids),
        revision="rev-1",
    )
    return build_space("space_types", "page_root", [page], files=files)


def _saved(tmp_path, *, include_broken: bool = False):
    root = tmp_path / "space"
    model = _space(include_broken=include_broken)
    blobs = {
        "file_card": CARD,
        "file_note": NOTE,
        "file_book": OTHER,
    }
    if include_broken:
        blobs["file_broken"] = b"{not json"
    backend.save_space(model, str(root), blobs=blobs)
    result = backend.load_space(str(root))
    assert result.errors == ()
    return str(root), result.model, result.file_paths


def test_fs_media_type_exact_filter(tmp_path):
    root, model, paths = _saved(tmp_path)
    found = backend.list_files(root, model, paths, media_type="text/markdown")
    assert [record.file_id for record in found] == ["file_note"]


def test_fs_media_type_wildcard_filter(tmp_path):
    root, model, paths = _saved(tmp_path)
    found = backend.list_files(root, model, paths, media_type="application/*")
    assert {record.file_id for record in found} == {"file_card", "file_book"}


def test_fs_schema_filter_finds_cards_by_json_schema(tmp_path):
    root, model, paths = _saved(tmp_path)
    found = backend.list_files(root, model, paths, schema="arca.session/1")
    assert [record.file_id for record in found] == ["file_card"]


def test_fs_schema_filter_no_match_returns_empty(tmp_path):
    root, model, paths = _saved(tmp_path)
    assert backend.list_files(root, model, paths, schema="arca.nothing/1") == ()


def test_fs_schema_filter_skips_non_json_files(tmp_path):
    root, model, paths = _saved(tmp_path)
    found = backend.list_files(root, model, paths, schema="arca.session/1", media_type="text/*")
    assert found == ()


def test_fs_schema_filter_rejects_invalid_json(tmp_path):
    root, model, paths = _saved(tmp_path, include_broken=True)
    with pytest.raises(AdapterRejected) as exc:
        backend.list_files(root, model, paths, media_type="application/json", schema="*")
    assert "JSON" in exc.value.message


def test_fs_owner_filter(tmp_path):
    root, model, paths = _saved(tmp_path)
    assert backend.list_files(root, model, paths, owner_page_id="page_root")
    assert backend.list_files(root, model, paths, owner_page_id="page_other") == ()


def test_cli_file_list_by_media_type_without_page(tmp_path):
    from test_cli import _run

    root, model, _paths = _saved(tmp_path)
    code, receipt = _run("file", "list", root, "--media-type", "text/markdown")
    assert code == 0
    assert receipt["result"]["count"] == 1
    assert receipt["result"]["files"][0]["file_id"] == "file_note"
    assert "page_id" not in receipt["result"]


def test_cli_file_list_by_schema(tmp_path):
    from test_cli import _run

    root, model, _paths = _saved(tmp_path)
    code, receipt = _run("file", "list", root, "--schema", "arca.book/1")
    assert code == 0
    assert [entry["file_id"] for entry in receipt["result"]["files"]] == ["file_book"]


# ---------------------------------------------------------------------------
# SQLite 侧
# ---------------------------------------------------------------------------


def _saved_sqlite(tmp_path, *, include_broken: bool = False):
    db = str(tmp_path / "space.db")
    model = _space(include_broken=include_broken)
    blobs = {
        "file_card": CARD,
        "file_note": NOTE,
        "file_book": OTHER,
    }
    if include_broken:
        blobs["file_broken"] = b"{not json"
    sqlite_backend.save_space(model, db, blobs=blobs)
    return db


def test_sqlite_media_type_filter(tmp_path):
    db = _saved_sqlite(tmp_path)
    found = sqlite_backend.list_files(db, media_type="text/markdown")
    assert [record.file_id for record in found] == ["file_note"]


def test_sqlite_media_type_wildcard(tmp_path):
    db = _saved_sqlite(tmp_path)
    found = sqlite_backend.list_files(db, media_type="application/*")
    assert {record.file_id for record in found} == {"file_card", "file_book"}


def test_sqlite_schema_filter(tmp_path):
    db = _saved_sqlite(tmp_path)
    found = sqlite_backend.list_files(db, schema_filter="arca.session/1")
    assert [record.file_id for record in found] == ["file_card"]


def test_sqlite_schema_filter_no_match(tmp_path):
    db = _saved_sqlite(tmp_path)
    assert sqlite_backend.list_files(db, schema_filter="arca.nothing/1") == ()


def test_sqlite_schema_filter_rejects_invalid_json(tmp_path):
    db = _saved_sqlite(tmp_path, include_broken=True)
    with pytest.raises(AdapterRejected) as exc:
        sqlite_backend.list_files(db, media_type="application/json", schema_filter="*")
    assert "JSON" in exc.value.message


def test_sqlite_owner_filter(tmp_path):
    db = _saved_sqlite(tmp_path)
    assert sqlite_backend.list_files(db, owner_page_id="page_root")
    assert sqlite_backend.list_files(db, owner_page_id="page_other") == ()

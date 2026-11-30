"""P1.10 R3 · Page 级 `generated` 标记（物理 page.json / PageRecord / 快照口径）。"""

from __future__ import annotations

import json

import fsfix
import pytest
from arca_wiki import store as S
from arca_wiki.adapters.filesystem import backend, layout
from arca_wiki.adapters.sqlite import backend as sqlite_backend
from arca_wiki.cli import app
from arca_wiki.core.content.page import PageRecord, validate_page
from arca_wiki.core.space.model import build_space
from arca_wiki.snapshot import snapshot_document
from arca_wiki import fsops


def _generated_space(generated: bool):
    page = PageRecord(
        page_id="page_root",
        parent_id=None,
        order="000000",
        title="生成页",
        content_profile="plain-markdown/v1",
        content="投影正文",
        revision="rev-1",
        generated=generated,
    )
    return build_space("space_gen", "page_root", [page])


def _codes(violations):
    return {item.code for item in violations}


def test_page_to_dict_omits_generated_when_false():
    record = _generated_space(False).pages["page_root"]
    assert "generated" not in record.to_dict()


def test_page_to_dict_carries_generated_when_true():
    record = _generated_space(True).pages["page_root"]
    assert record.to_dict()["generated"] is True


def test_generated_must_be_bool():
    record = _generated_space(True).pages["page_root"]
    broken = PageRecord(**{**record.__dict__, "generated": "yes"})
    assert "invalid_generated_flag" in _codes(validate_page(broken))


def test_save_space_writes_generated_flag_and_load_reads_it(tmp_path):
    root = tmp_path / "space"
    backend.save_space(_generated_space(True), str(root))
    meta = json.loads((root / "page.json").read_text(encoding="utf-8"))
    assert meta["generated"] is True

    result = backend.load_space(str(root))
    assert result.errors == ()
    assert result.model.pages["page_root"].generated is True
    assert "generated_pages" in {item.code for item in result.notices}


def test_plain_page_json_without_generated_defaults_false(tmp_path):
    root = tmp_path / "space"
    backend.save_space(_generated_space(False), str(root))
    assert "generated" not in json.loads((root / "page.json").read_text(encoding="utf-8"))
    result = backend.load_space(str(root))
    assert result.model.pages["page_root"].generated is False
    assert "generated_pages" not in {item.code for item in result.notices}


def test_hand_edit_of_generated_flag_changes_page_revision(tmp_path):
    root = tmp_path / "space"
    backend.save_space(_generated_space(False), str(root))
    before = backend.load_space(str(root)).model.pages["page_root"].revision

    meta = json.loads((root / "page.json").read_text(encoding="utf-8"))
    meta["generated"] = True
    (root / "page.json").write_bytes(layout.dump_json(meta))

    result = backend.load_space(str(root))
    after = result.model.pages["page_root"].revision
    assert after != before  # 标脏：手工翻转标记属可检测的元信息改动
    assert result.model.pages["page_root"].generated is True


def test_non_bool_generated_in_page_json_is_structure_error(tmp_path):
    root = tmp_path / "space"
    backend.save_space(_generated_space(False), str(root))
    meta = json.loads((root / "page.json").read_text(encoding="utf-8"))
    meta["generated"] = "yes"
    (root / "page.json").write_bytes(layout.dump_json(meta))
    result = backend.load_space(str(root))
    assert "invalid_page_meta" in fsfix.violation_codes(result)


def test_snapshot_semantics_ignores_generated_flag():
    plain = snapshot_document(_generated_space(False), consistency="atomic", created_at="2026-01-01T00:00:00+00:00")
    generated = snapshot_document(_generated_space(True), consistency="atomic", created_at="2026-01-01T00:00:00+00:00")
    assert plain.semantic_hash == generated.semantic_hash
    assert "generated" not in json.dumps(plain.semantics)
    assert "generated" not in json.dumps(generated.semantics)


def test_sqlite_roundtrip_preserves_generated(tmp_path):
    db = str(tmp_path / "space.db")
    sqlite_backend.save_space(_generated_space(True), db)
    model = sqlite_backend.load_space_model(db)
    assert model.pages["page_root"].generated is True
    again = sqlite_backend.save_space(model, db)
    assert again.published
    assert sqlite_backend.load_space_model(db).pages["page_root"].generated is True


def test_cli_page_get_reports_generated(tmp_path):
    from test_cli import _run

    root = tmp_path / "space"
    backend.save_space(_generated_space(True), str(root))
    code, receipt = _run("page", "get", str(root), "--page", "page_root")
    assert code == 0
    assert receipt["result"]["generated"] is True

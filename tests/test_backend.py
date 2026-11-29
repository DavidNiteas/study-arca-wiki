"""`adapters/filesystem/backend.py`：能力诚实性 + 全量物化往返 + 非法树的物理呈现。

三块：

1. `inspect` 的能力声明必须**诚实**（做不到的写 `False`，有条件的写 "conditional"）。
2. `load → save → load` 三明治恒等（语义与字节两个层面）。
3. 非法树（缺权威、坏 order、坏 schema、重复身份）在物理层的呈现：诊断码具体、
   严格入口拒绝、`model=None` 不许装成有效快照。
"""

from __future__ import annotations

import json
import os
import shutil

import pytest

import fsfix
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.adapters.filesystem import paths as P
from arca_wiki.adapters.filesystem.errors import AdapterRejected
from arca_wiki.core.space import model as sm


def _space(tmp_path):
    return fsfix.make_space(tmp_path)


def _codes(items) -> set[str]:
    return {item.code for item in items}


# ---------------------------------------------------------------------------
# 能力声明（契约 Adapter §1：接口存在不等于当前可用）
# ---------------------------------------------------------------------------


def test_inspect_declares_atomic_unsupported():
    cap = B.inspect(os.getcwd())
    assert cap.supports_atomic() is False
    assert cap.to_dict()["consistency"]["atomic"] is False
    assert "卷快照" in cap.to_dict()["consistency"]["atomic_precondition"]


def test_inspect_declares_observed_as_conditional():
    cap = B.inspect(os.getcwd())
    assert cap.declares_observed() is True
    assert cap.to_dict()["consistency"]["observed"] == "conditional"


def test_inspect_declares_mixed_available():
    cap = B.inspect(os.getcwd())
    assert cap.to_dict()["consistency"]["mixed"] is True


def test_inspect_declares_conditional_write_unsupported():
    cap = B.inspect(os.getcwd())
    assert cap.conditional_write == "unsupported"
    assert B.requirements_met(cap, need_conditional=True) is False


def test_inspect_block_anchor_capability_by_profile():
    cap = B.inspect(os.getcwd())
    assert cap.to_dict()["block_anchors"]["plain-markdown/v1"] is False
    assert cap.to_dict()["block_anchors"]["rich-block/v1"] is True


def test_inspect_usable_only_for_real_space(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert B.inspect(str(empty)).usable is False
    root = _space(tmp_path / "s")
    assert B.inspect(str(root)).usable is True


def test_inspect_writable_is_only_full_materialisation():
    cap = B.inspect(os.getcwd())
    assert cap.to_dict()["writable"] == ["save_space"]
    assert "write_content" in cap.to_dict()["logical_write_ops"]  # 声明方向，不代表本批已开放


def test_inspect_notes_state_the_limits():
    notes = " ".join(B.inspect(os.getcwd()).to_dict()["notes"])
    for keyword in ("atomic", "observed", "条件写", "云占位", "fsync"):
        assert keyword in notes


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------


def test_load_reports_physical_binding(tmp_path):
    result = B.load_space(str(_space(tmp_path)))
    assert result.page_paths == {
        fsfix.ROOT_ID: "",
        fsfix.ALPHA_ID: "alpha",
        fsfix.BETA_ID: "alpha/beta",
        fsfix.GAMMA_ID: "gamma",
    }
    assert result.file_paths == {fsfix.FILE_ID: "alpha/files/report.md"}


def test_load_does_not_write_anything(tmp_path):
    root = _space(tmp_path)
    before = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    B.load_space(str(root))
    after = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    assert before == after


def test_load_records_carry_computed_revisions(tmp_path):
    result = B.load_space(str(_space(tmp_path)))
    assert all(record.revision.startswith("rev-") for record in result.model.pages.values())
    assert result.model.revision.startswith("rev-")


def test_load_same_tree_twice_yields_same_revisions(tmp_path):
    root = _space(tmp_path)
    first = B.load_space(str(root))
    second = B.load_space(str(root))
    assert {key: value.revision for key, value in first.model.pages.items()} == {
        key: value.revision for key, value in second.model.pages.items()
    }


def test_load_model_strict_entry_returns_model(tmp_path):
    model = B.load_space_model(str(_space(tmp_path)))
    assert len(model.pages) == 4


def test_load_model_rejects_when_errors(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "alpha" / "content.json") if (root / "alpha" / "content.json").exists() else None
    os.unlink(root / "gamma" / "content.json")
    with pytest.raises(AdapterRejected) as excinfo:
        B.load_space_model(str(root))
    assert excinfo.value.code == "invalid_tree"


def test_load_inbound_references_for_page(tmp_path):
    model = B.load_space(str(_space(tmp_path))).model
    refs = B.inbound_references(model, "page", fsfix.BETA_ID)
    assert "page:page_c.content" in refs


def test_load_inbound_references_for_file(tmp_path):
    model = B.load_space(str(_space(tmp_path))).model
    assert "page:page_a.file_ids" in B.inbound_references(model, "file", fsfix.FILE_ID)


# ---------------------------------------------------------------------------
# 全量物化往返
# ---------------------------------------------------------------------------


def test_sandwich_semantics_identical(tmp_path):
    root = _space(tmp_path)
    first = B.load_space(str(root))
    B.save_space(first.model, str(root), page_paths=first.page_paths)
    second = B.load_space(str(root))
    assert second.model.to_dict() == first.model.to_dict()


def test_sandwich_bytes_identical(tmp_path):
    root = _space(tmp_path)
    first = B.load_space(str(root))
    B.save_space(first.model, str(root), page_paths=first.page_paths)
    snapshot = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    B.save_space(first.model, str(root), page_paths=first.page_paths)
    again = {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }
    assert snapshot == again


def test_save_produces_no_cr_or_stage_residue(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    save = B.save_space(result.model, str(root), page_paths=result.page_paths)
    for relative in save.published:
        assert b"\r" not in fsfix.read_bytes(root, relative), relative
    assert [name for name in os.listdir(root.parent) if ".staging-" in name] == []


def test_save_publishes_bytes_before_manifests_before_structure(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    save = B.save_space(result.model, str(root), page_paths=result.page_paths)
    order = list(save.published)
    assert order.index("alpha/files/report.md") < order.index("alpha/files/manifest.json")
    assert order.index("alpha/files/manifest.json") < order.index("alpha/page.json")
    assert order[-1] == ".wiki/space.json"


def test_save_into_empty_directory_initialises_space(tmp_path):
    root = tmp_path / "fresh"
    space = sm.build_space(
        "space_fresh",
        "page_root",
        [
            sm.PageRecord(
                page_id="page_root",
                parent_id=None,
                order="000000",
                title="新根",
                content_profile="plain-markdown/v1",
                content="",
                revision="rev-1",
            )
        ],
    )
    B.save_space(space, str(root))
    loaded = B.load_space(str(root))
    assert loaded.usable
    assert loaded.model.space_id == "space_fresh"


def test_save_refuses_other_space_id(tmp_path):
    root = _space(tmp_path)
    other = sm.build_space(
        "space_other",
        "page_root",
        [
            sm.PageRecord(
                page_id="page_root",
                parent_id=None,
                order="000000",
                title="x",
                content_profile="plain-markdown/v1",
                content="",
                revision="rev-1",
            )
        ],
    )
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(other, str(root))
    assert excinfo.value.code == "invalid_tree"


def test_save_refuses_conditional_write(tmp_path):
    root = _space(tmp_path)
    model = B.load_space(str(root)).model
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(model, str(root), expected_revision="rev-1")
    assert excinfo.value.code == "capability_unsupported"


def test_save_refuses_when_blob_bytes_unavailable(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    os.unlink(root / "alpha/files/report.md")
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(result.model, str(root), page_paths=result.page_paths)
    assert excinfo.value.code == "invalid_tree"
    assert "file_report" in str(excinfo.value)


def test_save_accepts_explicit_blobs(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    os.unlink(root / "alpha/files/report.md")
    B.save_space(result.model, str(root), page_paths=result.page_paths, blobs={fsfix.FILE_ID: b"new body"})
    assert fsfix.read_bytes(root, "alpha/files/report.md") == b"new body"


def test_save_refuses_structurally_invalid_model(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    pages = dict(result.model.pages)
    pages[fsfix.GAMMA_ID] = sm.PageRecord(
        page_id=fsfix.GAMMA_ID,
        parent_id=fsfix.ROOT_ID,
        order="000000",  # 与 page_a 撞
        title="Gamma",
        content_profile="plain-markdown/v1",
        content="",
        revision="rev-1",
    )
    broken = sm.replace_space(result.model, pages=pages)
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(broken, str(root), page_paths=result.page_paths)
    assert excinfo.value.code == "invalid_tree"
    assert "duplicate_sibling_order" in str(excinfo.value)


def test_save_reports_per_file_atomic_not_tree_atomic(tmp_path):
    """写入侧只声明「逐文件原子替换」；§12.3 的读取等级仍是三值，不被写入污染。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    save = B.save_space(result.model, str(root), page_paths=result.page_paths)
    from arca_wiki.adapters.filesystem import consistency as C

    assert save.consistency == C.WRITE_PER_FILE_ATOMIC
    assert save.consistency not in C.LEVELS


def test_save_verifies_post_images(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    save = B.save_space(result.model, str(root), page_paths=result.page_paths)
    failures = B._verify_postimages(str(root), {relative: fsfix.read_bytes(root, relative) for relative in save.published})
    assert failures == []


def test_postimage_mismatch_is_reported(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    failures = B._verify_postimages(str(root), {"alpha/index.md": b"not what is on disk\n"})
    assert len(failures) == 1
    assert "字节不符" in failures[0]


def test_postimage_missing_file_is_reported(tmp_path):
    root = _space(tmp_path)
    failures = B._verify_postimages(str(root), {"alpha/nope.md": b"x"})
    assert len(failures) == 1
    assert "E_PATH_MISSING" in failures[0]


def test_save_without_prune_reports_stale_and_keeps_file(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    pages = {key: value for key, value in result.model.pages.items() if key != fsfix.GAMMA_ID}
    trimmed = sm.replace_space(result.model, pages=pages)
    save = B.save_space(trimmed, str(root), page_paths=result.page_paths)
    assert "stale_managed_artifact" in _codes(save.notices)
    assert (root / "gamma" / "page.json").exists()  # 不删


def test_save_with_prune_removes_stale_artifacts(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    pages = {key: value for key, value in result.model.pages.items() if key != fsfix.GAMMA_ID}
    trimmed = sm.replace_space(result.model, pages=pages)
    save = B.save_space(trimmed, str(root), page_paths=result.page_paths, prune=True)
    assert "gamma/page.json" in save.removed
    assert not (root / "gamma" / "page.json").exists()


def test_save_writes_relations_and_aliases(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    assert result.model.relations[0].relation_id == "rel_nav"
    assert fsfix.read_json(root, ".wiki/relations.json")["relations"][0]["relation_id"] == "rel_nav"
    # 空 aliases.json 不生成
    assert not (root / ".wiki" / "aliases.json").exists()


def test_save_preserves_space_meta_default_profile(tmp_path):
    root = _space(tmp_path)
    payload = fsfix.space_meta(profile="rich-block/v1")
    fsfix.write_json(root, ".wiki/space.json", payload)
    result = B.load_space(str(root))
    B.save_space(result.model, str(root), page_paths=result.page_paths)
    assert fsfix.read_json(root, ".wiki/space.json")["default_content_profile"] == "rich-block/v1"


def test_init_space_creates_loadable_minimal_space(tmp_path):
    root = tmp_path / "init"
    B.init_space(str(root), space_id="space_init", root_page_id="page_root")
    loaded = B.load_space(str(root))
    assert loaded.usable
    assert loaded.model.pages["page_root"].content == ""
    assert loaded.page_paths == {"page_root": ""}


# ---------------------------------------------------------------------------
# 非法树的物理呈现
# ---------------------------------------------------------------------------


def test_missing_root_page_meta_is_reported(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "page.json")
    result = B.load_space(str(root))
    assert "root_page_missing" in _codes(result.violations)
    assert not result.usable


def test_bad_order_in_page_json_becomes_core_violation(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, "alpha/page.json", fsfix.page_meta(fsfix.ALPHA_ID, title="Alpha", order="12"))
    result = B.load_space(str(root))
    assert "invalid_order" in _codes(result.violations)


def test_unsupported_page_schema_is_reported(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root, "alpha/page.json", fsfix.page_meta(fsfix.ALPHA_ID, schema="wiki-page/v0")
    )
    result = B.load_space(str(root))
    assert "unsupported_schema" in _codes(result.violations)


def test_missing_content_authority_is_reported(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "alpha" / "index.md")
    result = B.load_space(str(root))
    assert "missing_content_authority" in _codes(result.violations)
    assert not result.usable


def test_parent_not_a_page_is_reported_not_guessed(tmp_path):
    root = _space(tmp_path)
    shutil.move(str(root / "alpha" / "beta"), str(root / "stray"))
    os.makedirs(root / "not-a-page", exist_ok=True)
    shutil.move(str(root / "stray"), str(root / "not-a-page" / "beta"))
    result = B.load_space(str(root))
    assert "page_parent_not_page" in _codes(result.violations)


def test_alias_conflict_reported(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root, "gamma/page.json", fsfix.page_meta(fsfix.GAMMA_ID, title="Gamma", aliases=["old-alpha"])
    )
    result = B.load_space(str(root))
    assert "alias_conflict" in _codes(result.violations)


def test_unresolved_reference_is_not_a_structural_error(tmp_path):
    root = _space(tmp_path)
    # rel_nav 指向 page_a；删掉 alpha 后该端点悬空（unresolved，不是 error）
    shutil.rmtree(root / "alpha")
    result = B.load_space(str(root))
    assert "unresolved_reference" in _codes(result.unresolved)
    assert "unresolved_reference" not in _codes(result.errors)


def test_space_meta_helper_round_trip(tmp_path):
    root = _space(tmp_path)
    assert B.space_meta_of(str(root)).space_id == fsfix.SPACE_ID

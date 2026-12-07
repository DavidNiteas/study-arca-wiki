"""`adapters/filesystem/backend.py`：能力诚实性 + 全量物化往返 + 非法树的物理呈现。

三块：

1. `inspect` 的能力声明必须**诚实**（做不到的写 `False`，有条件的写 "conditional"）。
2. `load → save → load` 三明治恒等（语义与字节两个层面）。
3. 非法树（缺权威、坏 order、坏 schema、重复身份）在物理层的呈现：诊断码具体、
   严格入口拒绝、`model=None` 不许装成有效快照。
"""

from __future__ import annotations

import hashlib
import os
import shutil

import pytest

import fsfix
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki import fsops as P
from arca_wiki.adapters.filesystem.errors import AdapterRejected
from arca_wiki.core.content import ast
from arca_wiki.core.space import commands as cmds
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
    assert result.file_paths == {fsfix.FILE_ID: "alpha/__files__/report.md"}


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
    os.unlink(root / "alpha" / "__content__.json") if (root / "alpha" / "__content__.json").exists() else None
    os.unlink(root / "gamma" / "__content__.json")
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


def test_sandwich_resave_is_idempotent(tmp_path):
    """**同模型重复 save** 才字节恒等（这是恒等的精确边界，别扩大解释）。

    `load → save` 的**首次** save 会做规范化，所以「原始手写树 == 第一次 save 后的树」
    **不成立**。首次 save 之后，同一模型再 save 任意次，树字节不变。

    规范化边界（不在这条断言范围内的差异）：

    - JSON 键序/缩进按 `layout.dump_json` 重排；
    - 正文 CRLF/CR → LF；
    - Rich 页的 `__index__.md` 投影**重新生成**（人工稿另行归档为 `__index__.manual.md`）；
    - `__page__.json` 里的契约外字段被丢弃（load 时已报 `page_meta_extra_field`）。
    """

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
    #：标准夹具树已是规范字节 → 强制全量发布，才谈得上发布顺序
    save = B.save_space(result.model, str(root), page_paths=result.page_paths, force=True)
    order = list(save.published)
    assert order.index("alpha/__files__/report.md") < order.index("alpha/__files__/manifest.json")
    assert order.index("alpha/__files__/manifest.json") < order.index("alpha/__page__.json")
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
    os.unlink(root / "alpha/__files__/report.md")
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(result.model, str(root), page_paths=result.page_paths)
    assert excinfo.value.code == "invalid_tree"
    assert "file_report" in str(excinfo.value)


def test_save_accepts_explicit_blobs(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    os.unlink(root / "alpha/__files__/report.md")
    payload = b"new body\n"
    digest = hashlib.sha256(payload).hexdigest()
    record = result.model.files[fsfix.FILE_ID]
    files = dict(result.model.files)
    files[fsfix.FILE_ID] = sm.FileRecord(
        file_id=record.file_id,
        owner_page_id=record.owner_page_id,
        filename=record.filename,
        media_type=record.media_type,
        size=len(payload),
        sha256=digest,
        locations=record.locations,
        revision=f"rev-{digest[:16]}",
    )
    B.save_space(
        sm.replace_space(result.model, files=files),
        str(root),
        page_paths=result.page_paths,
        blobs={fsfix.FILE_ID: payload},
    )
    assert fsfix.read_bytes(root, "alpha/__files__/report.md") == payload
    # 声明与字节一致 → reload 不得报哈希不符（D3 的校验不能把正常路径也误伤）
    reloaded = B.load_space(str(root))
    assert "file_hash_mismatch" not in _codes(reloaded.violations)
    assert reloaded.usable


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
    failures = B._verify_postimages(str(root), {"alpha/__index__.md": b"not what is on disk\n"})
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
    assert (root / "gamma" / "__page__.json").exists()  # 不删


def test_save_with_prune_removes_stale_artifacts(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    pages = {key: value for key, value in result.model.pages.items() if key != fsfix.GAMMA_ID}
    trimmed = sm.replace_space(result.model, pages=pages)
    save = B.save_space(trimmed, str(root), page_paths=result.page_paths, prune=True)
    assert "gamma/__page__.json" in save.removed
    assert not (root / "gamma" / "__page__.json").exists()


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
    os.unlink(root / "__page__.json")
    result = B.load_space(str(root))
    assert "root_page_missing" in _codes(result.violations)
    assert not result.usable


def test_bad_order_in_page_json_becomes_core_violation(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, "alpha/__page__.json", fsfix.page_meta(fsfix.ALPHA_ID, title="Alpha", order="12"))
    result = B.load_space(str(root))
    assert "invalid_order" in _codes(result.violations)


def test_unsupported_page_schema_is_reported(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root, "alpha/__page__.json", fsfix.page_meta(fsfix.ALPHA_ID, schema="wiki-page/v0")
    )
    result = B.load_space(str(root))
    assert "unsupported_schema" in _codes(result.violations)


def test_missing_content_authority_is_reported(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "alpha" / "__index__.md")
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
        root, "gamma/__page__.json", fsfix.page_meta(fsfix.GAMMA_ID, title="Gamma", aliases=["old-alpha"])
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


# ---------------------------------------------------------------------------
# D1：写路径防护 bypass —— 越界 locations 必须拒且不留残留
# ---------------------------------------------------------------------------


def _model_with_escaping_location(space, escape_relative: str):
    """构造一个 locations 指向 Space 之外的模型。"""

    result = B.load_space(str(space))
    files = dict(result.model.files)
    files[fsfix.FILE_ID] = sm.FileRecord(
        file_id=fsfix.FILE_ID,
        owner_page_id=fsfix.ALPHA_ID,
        filename="evil.md",
        media_type="text/markdown",
        size=4,
        sha256=fsfix.REPORT_SHA,
        locations=({"kind": "local-files", "path": escape_relative},),
        revision="rev-evil",
    )
    return sm.replace_space(result.model, files=files)


def test_d1_escaping_file_location_rejected_without_residue(tmp_path):
    """`locations.path` 里的 `..` 必须整条拒；Space 外不得留下任何字节。"""

    space = _space(tmp_path)
    # stage_dir = <tmp>/.space.staging-x，故 3 个 `..` 从 stage_dir/alpha/files 恰好落到 <tmp>
    escape = "../../../p13probe/ESCAPED/evil.md"
    probe = tmp_path / "p13probe" / "ESCAPED"

    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(
            _model_with_escaping_location(space, escape), str(space), blobs={fsfix.FILE_ID: b"evil"}
        )

    assert excinfo.value.code == "invalid_tree"
    assert not probe.exists(), f"越界写入留下了残留：{probe}"
    assert not [path for path in tmp_path.rglob("evil.md")], "Space 外出现 evil.md"
    assert not [
        path for path in tmp_path.rglob(".stage-*") if space not in path.parents
    ], "Space 外出现暂存残片"


def test_d1_nested_files_path_still_supported(tmp_path):
    """`__files__/` 内的多级正常路径是合法用法（不能被越界防护误杀）。"""

    space = _space(tmp_path)
    nested = "alpha/__files__/sub/report.md"
    payload = b"nested bytes\n"
    digest = hashlib.sha256(payload).hexdigest()

    result = B.load_space(str(space))
    files = dict(result.model.files)
    files[fsfix.FILE_ID] = sm.FileRecord(
        file_id=fsfix.FILE_ID,
        owner_page_id=fsfix.ALPHA_ID,
        filename="report.md",
        media_type="text/markdown",
        size=len(payload),
        sha256=digest,
        locations=({"kind": "local-files", "path": nested},),
        revision="rev-nested",
    )
    nested_model = sm.replace_space(result.model, files=files)

    # 旧位置的那份字节不再被 manifest 引用：先挪走（不靠 prune 删用户文件）
    os.unlink(space / "alpha" / "__files__" / "report.md")

    B.save_space(nested_model, str(space), page_paths=result.page_paths, blobs={fsfix.FILE_ID: payload})
    assert fsfix.read_bytes(space, nested) == payload
    reloaded = B.load_space(str(space))
    assert reloaded.usable
    assert reloaded.file_paths[fsfix.FILE_ID] == nested
    assert fsfix.read_json(space, "alpha/__files__/manifest.json")["files"][0]["path"] == "sub/report.md"


def test_d1_failed_save_leaves_no_staging_residue(tmp_path, monkeypatch):
    """发布中途失败时，已生成的暂存文件要清干净（不得留在 Space 里外）。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    real_publish = P.publish_staged

    def exploding(staging, target):
        if str(target).endswith("__page__.json"):
            raise P.PathGuardError(P.E_PATH_INVALID, "模拟发布失败", str(target))
        return real_publish(staging, target)

    monkeypatch.setattr(P, "publish_staged", exploding)
    with pytest.raises(AdapterRejected):
        #：标准夹具树已是规范字节 → 增量写会全部跳过；失败注入要全量发布
        B.save_space(result.model, str(root), page_paths=result.page_paths, force=True)

    leftovers = [path for path in tmp_path.rglob("*") if path.name.startswith(".stage-")]
    assert leftovers == [], f"失败后残留暂存：{leftovers}"
    assert [name for name in os.listdir(tmp_path) if ".staging-" in name] == []


def test_d1_stage_all_rejects_hostile_output_key(tmp_path):
    """单元级补强：`_stage_all` 自己就必须拒越界 key，不依赖上游 render 守规矩。"""

    space = _space(tmp_path)
    with pytest.raises(AdapterRejected) as excinfo:
        B._stage_all(str(space), str(tmp_path / ".stage-x"), {"alpha/../../evil.md": b"x"})
    assert excinfo.value.code == "invalid_tree"
    assert not (tmp_path / "evil.md").exists()
    assert not (tmp_path / ".stage-x" / "evil.md").exists()


# ---------------------------------------------------------------------------
# D2：move + prune 必须产出可用树
# ---------------------------------------------------------------------------


def test_d2_prune_removes_empty_page_dirs_after_move(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    after, _ = cmds.apply_command(
        result.model,
        cmds.MovePage(page_id=fsfix.BETA_ID, new_parent_id=fsfix.ROOT_ID),
        revisions=cmds.revision_sequence_for(result.model),
        id_source=cmds.SequenceIdSource(),
    )
    assigned = L.assign_page_paths(after, existing=result.page_paths)

    B.save_space(after, str(root), page_paths=assigned, prune=True)

    assert not (root / "alpha" / "beta").exists(), "旧位置的空页面目录必须被清掉"
    assert (root / assigned[fsfix.BETA_ID] / "__page__.json").is_file()


def test_d2_move_then_prune_reload_is_usable_and_unique(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    after, _ = cmds.apply_command(
        result.model,
        cmds.MovePage(page_id=fsfix.BETA_ID, new_parent_id=fsfix.ROOT_ID),
        revisions=cmds.revision_sequence_for(result.model),
        id_source=cmds.SequenceIdSource(),
    )
    assigned = L.assign_page_paths(after, existing=result.page_paths)
    B.save_space(after, str(root), page_paths=assigned, prune=True)

    reloaded = B.load_space(str(root))

    assert reloaded.usable, [item.message for item in reloaded.errors]
    assert "duplicate_page_id" not in _codes(reloaded.notices)
    assert "missing_page_meta" not in _codes(reloaded.violations)
    assert len(reloaded.model.pages) == 4
    assert reloaded.model.pages[fsfix.BETA_ID].parent_id == fsfix.ROOT_ID


def test_d2_prune_false_keeps_old_location_and_reports_duplicate_id(tmp_path):
    """prune=False 的既有语义要钉死：旧位置残留 → 同一 PageId 出现在两处 → 拒绝快照。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    after, _ = cmds.apply_command(
        result.model,
        cmds.MovePage(page_id=fsfix.BETA_ID, new_parent_id=fsfix.ROOT_ID),
        revisions=cmds.revision_sequence_for(result.model),
        id_source=cmds.SequenceIdSource(),
    )
    assigned = L.assign_page_paths(after, existing=result.page_paths)
    save = B.save_space(after, str(root), page_paths=assigned, prune=False)

    assert "stale_managed_artifact" in _codes(save.notices)
    assert (root / "alpha" / "beta" / "__page__.json").is_file()  # 不删

    reloaded = B.load_space(str(root))
    assert reloaded.model is None
    assert "duplicate_page_id" in _codes(reloaded.notices)


def test_d2_prune_never_deletes_directories_it_did_not_empty(tmp_path):
    """prune 只清自己删空目录的账：与本次搬迁无关的目录（含用户自建空目录）一律不动。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    (root / "alpha" / "drafts").mkdir()  # 用户自建空目录（不是页面目录）
    after, _ = cmds.apply_command(
        result.model,
        cmds.MovePage(page_id=fsfix.BETA_ID, new_parent_id=fsfix.ROOT_ID),
        revisions=cmds.revision_sequence_for(result.model),
        id_source=cmds.SequenceIdSource(),
    )
    assigned = L.assign_page_paths(after, existing=result.page_paths)
    B.save_space(after, str(root), page_paths=assigned, prune=True)

    assert (root / "alpha" / "drafts").is_dir(), "非本次会话删空的目录不得被删"
    assert not (root / "alpha" / "beta").exists()


# ---------------------------------------------------------------------------
# D3：blobs 必须按声明校验（sha256 / size）
# ---------------------------------------------------------------------------


def test_d3_unknown_blob_id_rejected(tmp_path):
    """blobs 里出现模型没有的 FileId：不写无主字节，直接拒。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(
            result.model, str(root), page_paths=result.page_paths, blobs={"file_ghost": b"x"}
        )
    assert excinfo.value.code == "invalid_tree"
    assert "file_ghost" in str(excinfo.value)


def test_d5_breadcrumb_documents_its_own_limits(tmp_path, monkeypatch):
    """面包屑必须自己说清「不是恢复日志」——别让下一个人把它当回滚依据。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    real_publish = P.publish_staged

    def exploding(staging, target):
        if str(target).endswith("gamma" + os.sep + "__page__.json"):
            raise P.PathGuardError(P.E_PATH_INVALID, "模拟发布失败", str(target))
        return real_publish(staging, target)

    monkeypatch.setattr(P, "publish_staged", exploding)
    with pytest.raises(AdapterRejected):
        B.save_space(result.model, str(root), page_paths=result.page_paths, force=True)

    payload = fsfix.read_json(root, ".wiki/.incomplete-publish.json")
    assert payload["schema"] == "wiki-publish-breadcrumb/v1"
    assert payload["failed_at"] == "gamma/__page__.json"
    assert payload["published"]
    assert "不是恢复日志" in payload["note"]


def _tree_bytes(root) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_d4_manual_archive_is_not_scanned_and_survives_prune(tmp_path):
    """`__index__.manual.md` 是纯人工存档：不报未登记条目、不被 prune 删、不被读回。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "gamma/__index__.md", "人工稿\n")
    result = B.load_space(str(root))
    B.save_space(result.model, str(root), page_paths=result.page_paths, prune=True)

    assert (root / "gamma" / "__index__.manual.md").is_file()
    reloaded = B.load_space(str(root))
    assert "page_dir_unexpected_entry" not in _codes(reloaded.notices)
    assert reloaded.usable
    # 人工存档不参与内容判定：正文仍是 __content__.json 的 AST
    assert isinstance(reloaded.model.pages[fsfix.GAMMA_ID].content, ast.Document)


def test_cache_and_temp_dirs_are_not_scanned_or_pruned(tmp_path):
    """`__cache__/`、`__temp__/` 在页面根：不增页、不报未登记、不被 prune 删。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "gamma/__cache__/cache.bin", "cache")
    fsfix.write_text(root, "gamma/__temp__/temp.bin", "temp")

    before = B.load_space(str(root))
    after = B.load_space(str(root))
    assert set(after.model.pages) == set(before.model.pages)
    codes = {item.code for item in list(after.notices) + list(after.violations)}
    assert "page_dir_unexpected_entry" not in codes
    assert "file_unregistered" not in codes
    assert after.usable

    B.save_space(after.model, str(root), page_paths=after.page_paths, prune=True)
    assert (root / "gamma" / "__cache__" / "cache.bin").is_file()
    assert (root / "gamma" / "__temp__" / "temp.bin").is_file()


def test_d3_blob_hash_mismatch_rejected_before_any_write(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    before = _tree_bytes(root)

    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(result.model, str(root), page_paths=result.page_paths, blobs={fsfix.FILE_ID: b"tampered"})

    assert excinfo.value.code == "invalid_tree"
    assert "sha256" in str(excinfo.value) or "哈希" in str(excinfo.value)
    assert _tree_bytes(root) == before, "校验失败不得产生任何写入"


def test_d3_blob_size_mismatch_rejected(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    # 哈希对但长度声明不符：用一份「同内容、错声明 size」的记录
    record = result.model.files[fsfix.FILE_ID]
    files = dict(result.model.files)
    files[fsfix.FILE_ID] = sm.FileRecord(
        file_id=record.file_id,
        owner_page_id=record.owner_page_id,
        filename=record.filename,
        media_type=record.media_type,
        size=record.size + 1,
        sha256=record.sha256,
        locations=record.locations,
        revision=record.revision,
    )
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(
            sm.replace_space(result.model, files=files),
            str(root),
            page_paths=result.page_paths,
            blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES},
        )
    assert excinfo.value.code == "invalid_tree"
    assert "size" in str(excinfo.value).lower() or "长度" in str(excinfo.value)


# ---------------------------------------------------------------------------
# D4：Rich 投影漂移 → 人工稿另存，不静默覆盖
# ---------------------------------------------------------------------------


def test_d4_projection_drift_archives_manual_draft(tmp_path):
    root = _space(tmp_path)
    draft = "人工稿：另一个版本\n"
    fsfix.write_text(root, "gamma/__index__.md", draft)
    result = B.load_space(str(root))
    assert "projection_drift" in _codes(result.notices)

    save = B.save_space(result.model, str(root), page_paths=result.page_paths)

    assert "projection_drift" in _codes(save.notices)
    assert fsfix.read_text(root, "gamma/__index__.manual.md") == draft  # 人工稿完整保留
    projection = ast.to_markdown(result.model.pages[fsfix.GAMMA_ID].content).text
    assert fsfix.read_text(root, "gamma/__index__.md").strip() == projection.strip()


def test_d4_no_manual_archive_when_projection_matches(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    assert (root / "gamma" / "__index__.md").is_file()

    B.save_space(result.model, str(root), page_paths=result.page_paths)

    assert not (root / "gamma" / "__index__.manual.md").exists()


# ---------------------------------------------------------------------------
# N1（核销轮）：load 与 save 必须用**同一份**投影漂移口径
# ---------------------------------------------------------------------------


def test_n1_crlf_only_projection_is_not_drift_on_save(tmp_path):
    """只差行尾（CRLF）不是人工稿：load 说不漂移，save 也必须说不漂移、不存档。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    projection = ast.to_markdown(result.model.pages[fsfix.GAMMA_ID].content).text
    fsfix.write_bytes(root, "gamma/__index__.md", (projection + "\r\n").encode("utf-8"))

    loaded = B.load_space(str(root))
    assert "projection_drift" not in _codes(loaded.notices)  # load 侧既有口径
    assert "line_ending_normalized" in _codes(loaded.notices)

    save = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    assert "projection_drift" not in _codes(save.notices), "save 不得用第二份比较口径"
    assert not (root / "gamma" / "__index__.manual.md").exists()


def test_n1_real_content_difference_still_reports_drift_and_archives(tmp_path):
    """真·语义差异两侧口径一致：load 报漂移，save 也报漂移并归档。"""

    root = _space(tmp_path)
    draft = "人工稿：完全不同的文字\n"
    fsfix.write_text(root, "gamma/__index__.md", draft)

    loaded = B.load_space(str(root))
    assert "projection_drift" in _codes(loaded.notices)

    save = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    assert "projection_drift" in _codes(save.notices)
    assert fsfix.read_text(root, "gamma/__index__.manual.md") == draft


# ---------------------------------------------------------------------------
# D5：部分发布失败 = indeterminate，附已发布前缀清单
# ---------------------------------------------------------------------------


def test_d5_publish_failure_reports_indeterminate_with_published_prefix(tmp_path, monkeypatch):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    real_publish = P.publish_staged
    failing = "gamma/__page__.json"

    def exploding(staging, target):
        if str(target).endswith("gamma" + os.sep + "__page__.json"):
            raise P.PathGuardError(P.E_PATH_INVALID, "模拟发布失败", str(target))
        return real_publish(staging, target)

    monkeypatch.setattr(P, "publish_staged", exploding)
    with pytest.raises(AdapterRejected) as excinfo:
        B.save_space(result.model, str(root), page_paths=result.page_paths, force=True)

    rejected = excinfo.value
    assert rejected.status == "indeterminate"
    assert rejected.code == "write_indeterminate"
    # 已发布前缀 = 发布顺序里排在失败点之前的那一段（逐条对齐，不是「差不多」）
    order = sorted(
        L.render_space(
            result.model, page_paths=result.page_paths, file_bytes={fsfix.FILE_ID: fsfix.REPORT_BYTES}
        )[0],
        key=B._publish_key,
    )
    assert list(rejected.published) == order[: order.index(failing)]
    assert failing not in rejected.published
    assert "重新 load" in " ".join(rejected.hints)


def test_d5_reload_after_partial_publish_reports_mixed_state(tmp_path, monkeypatch):
    root = _space(tmp_path)
    result = B.load_space(str(root))
    real_publish = P.publish_staged

    def exploding(staging, target):
        if str(target).endswith("gamma" + os.sep + "__page__.json"):
            raise P.PathGuardError(P.E_PATH_INVALID, "模拟发布失败", str(target))
        return real_publish(staging, target)

    monkeypatch.setattr(P, "publish_staged", exploding)
    with pytest.raises(AdapterRejected):
        B.save_space(result.model, str(root), page_paths=result.page_paths, force=True)
    monkeypatch.setattr(P, "publish_staged", real_publish)

    reloaded = B.load_space(str(root))
    assert "post_publish_mixed_state" in _codes(reloaded.notices)

    # 下一次成功写入清掉面包屑（混合态报告是一次性提示，不是常驻状态）
    B.save_space(result.model, str(root), page_paths=result.page_paths)
    assert "post_publish_mixed_state" not in _codes(B.load_space(str(root)).notices)


# ---------------------------------------------------------------------------
# D6：能力声明不得把「计划中」写成「已可用」
# ---------------------------------------------------------------------------

def test_d6_readable_split_is_implemented_and_planned_and_disjoint():
    cap = B.inspect(os.getcwd())
    implemented = set(cap.readable_implemented)
    planned = set(cap.readable_planned)
    declared = set(cap.readable)

    assert implemented and planned
    assert implemented.isdisjoint(planned), "已实现与计划必须互斥"
    assert planned <= declared
    assert declared <= implemented | planned, "契约 §1 的每个读取接口都必须有归属"
    #：按 ID 读取族随 CLI 命令面落地 → 如实升级为 implemented
    for name in ("export_snapshot", "get_page", "get_file", "read_content", "list_files"):
        assert name in implemented, name
    # 别名解析仍无入口（解析只走 ID）
    assert "resolve_alias" not in implemented
    assert "resolve_alias" in planned
    assert "load_space" in implemented


def test_d6_capability_dict_exposes_all_three_layers():
    payload = B.inspect(os.getcwd()).to_dict()
    implemented = set(payload["readable_implemented"])
    planned = set(payload["readable_planned"])
    declared = set(payload["readable"])

    assert planned == declared - implemented, "声明面里没实现的必须全部落在 planned"
    # 适配器自有的整树读取入口（契约 §1 没点名，但真实存在）
    assert implemented - declared == {"load_space", "space_meta_of"}


# ---------------------------------------------------------------------------
# D7：正文字节不可读（云占位）= 单列错误，不崩溃
# ---------------------------------------------------------------------------


def _placeholder_on(monkeypatch, suffix: str) -> None:
    real = P.read_guarded

    def guarded(root, value, **kwargs):
        if str(value).endswith(suffix):
            raise P.PathGuardError(P.E_OFFLINE_PLACEHOLDER, "模拟云占位", str(value))
        return real(root, value, **kwargs)

    monkeypatch.setattr(P, "read_guarded", guarded)


def test_d7_cloud_placeholder_body_reports_bytes_unavailable(tmp_path, monkeypatch):
    root = _space(tmp_path)
    _placeholder_on(monkeypatch, "alpha/__index__.md")

    result = B.load_space(str(root))

    assert result.model is not None, "单页字节不可读不得让整棵树崩掉"
    assert "bytes_unavailable" in _codes(result.violations)
    assert not result.usable
    # 其余部分照旧可用
    assert result.model.pages[fsfix.BETA_ID].content == fsfix.BETA_BODY
    assert result.model.files[fsfix.FILE_ID].sha256 == fsfix.REPORT_SHA


# ---------------------------------------------------------------------------
# 前置清偿 · N4：prune 保留目录 → error 级诊断（不是 notice）
# ---------------------------------------------------------------------------


def test_n4_prune_dir_with_untracked_entries_is_kept_as_error_diagnosis(tmp_path):
    """N4 裁定：用户文件优先（目录保留），但诊断升级为 error——说明「为什么树会不可用」。"""

    root = _space(tmp_path)
    result = B.load_space(str(root))
    fsfix.write_text(root, "gamma/notes.txt", "用户自己的草稿\n")
    pages = {key: value for key, value in result.model.pages.items() if key != fsfix.GAMMA_ID}
    trimmed = sm.replace_space(result.model, pages=pages)

    save = B.save_space(trimmed, str(root), page_paths=result.page_paths, prune=True)

    assert "prune_dir_kept" not in _codes(save.notices), "升级后不得再出现在 notices 里"
    kept = [item for item in save.violations if item.code == "prune_dir_kept"]
    assert kept and kept[0].severity == "error"
    assert "missing_page_meta" in kept[0].message, "诊断必须说清下游后果"
    assert "手工" in kept[0].message, "必须给出处置动作"
    assert (root / "gamma" / "notes.txt").exists(), "用户文件不得被删"

    # 诊断升级的理由：保留的目录让下一次 load 整棵树不可用
    reloaded = B.load_space(str(root))
    assert "missing_page_meta" in _codes(reloaded.violations)
    assert reloaded.usable is False


# ---------------------------------------------------------------------------
# 前置清偿 · N8：严格入口遇面包屑即拒（成功 save 清除后放行）
# ---------------------------------------------------------------------------


def _write_breadcrumb(root) -> None:
    fsfix.write_json(
        root,
        ".wiki/.incomplete-publish.json",
        {
            "schema": B.BREADCRUMB_SCHEMA,
            "failed_at": "gamma/__page__.json",
            "published": ["alpha/__index__.md"],
            "note": "模拟上次受管写入中途失败",
        },
    )


def test_n8_strict_entry_rejects_when_breadcrumb_present(tmp_path):
    root = _space(tmp_path)
    _write_breadcrumb(root)

    with pytest.raises(AdapterRejected) as excinfo:
        B.load_space_model(str(root))

    rejected = excinfo.value
    assert rejected.code == "invalid_tree"
    assert rejected.status == "indeterminate", "混合态是「写未知」，不是「没写」"
    assert "未闭合" in rejected.message
    assert any("删除" in hint and B.breadcrumb_rel() in hint for hint in rejected.hints)


def test_n8_strict_entry_passes_after_successful_save_clears_breadcrumb(tmp_path):
    root = _space(tmp_path)
    _write_breadcrumb(root)
    loaded = B.load_space(str(root))

    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    assert not (root / ".wiki" / ".incomplete-publish.json").exists()
    model = B.load_space_model(str(root))  # 不抛 = 放行
    assert model.space_id == fsfix.SPACE_ID


# ---------------------------------------------------------------------------
# 前置清偿 · D-10：Space 建立时 .gitignore 落盘，已有文件不覆盖
# ---------------------------------------------------------------------------


def test_d10_init_space_writes_gitignore(tmp_path):
    root = tmp_path / "init-gitignore"

    B.init_space(str(root), space_id="space_init", root_page_id="page_root")

    lines = {
        line.strip()
        for line in (root / ".gitignore").read_text(encoding="utf-8").splitlines()
    }
    assert "**/__files__/objects/" in lines
    # 存量护栏（M4 迁移完成后删除）：旧 Space 单池对象/trash 迁移期可能仍有真字节
    assert ".wiki/objects/" in lines
    assert ".wiki/trash/" in lines
    assert ".wiki/ledger.jsonl" not in lines
    assert ".wiki/pins.json" not in lines


def test_d10_save_space_merges_gitignore_only_when_needed(tmp_path):
    fresh = _space(tmp_path / "fresh")
    assert not (fresh / ".gitignore").exists()
    result = B.load_space(str(fresh))
    B.save_space(result.model, str(fresh), page_paths=result.page_paths)
    assert "**/__files__/objects/" in (fresh / ".gitignore").read_text(encoding="utf-8")

    existing = _space(tmp_path / "existing")
    (existing / ".gitignore").write_text("drafts/\n", encoding="utf-8", newline="\n")
    loaded = B.load_space(str(existing))
    B.save_space(loaded.model, str(existing), page_paths=loaded.page_paths)
    text = (existing / ".gitignore").read_text(encoding="utf-8")
    assert text.startswith("drafts/\n"), "既有用户规则保留且顺序不变"
    for rule in ("**/__files__/objects/", ".wiki/objects/", ".wiki/trash/"):
        assert rule in text.splitlines()


def test_d7_body_usable_again_when_placeholder_resolved(tmp_path, monkeypatch):
    root = _space(tmp_path)
    _placeholder_on(monkeypatch, "alpha/__index__.md")
    assert not B.load_space(str(root)).usable

    monkeypatch.undo()

    recovered = B.load_space(str(root))
    assert recovered.usable
    assert recovered.model.pages[fsfix.ALPHA_ID].content == fsfix.ALPHA_BODY


def test_d7_unreadable_manifest_reports_bytes_unavailable(tmp_path, monkeypatch):
    """与正文字节对称：manifest 不可读也走 `bytes_unavailable`，不吞成「没有文件」。"""

    root = _space(tmp_path)
    _placeholder_on(monkeypatch, "alpha/__files__/manifest.json")

    result = B.load_space(str(root))

    assert result.model is not None
    assert "bytes_unavailable" in _codes(result.violations)
    # 不把「读不到清单」当成「这页没有附属文件」
    assert result.notices != () or result.errors != ()

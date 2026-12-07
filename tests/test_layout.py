"""`adapters/filesystem/layout.py`：契约 §2–§8 的布局映射。

覆盖：Space/Page 元信息、双 Profile 权威、空正文表示、manifest、relations/aliases、
引用规范形式与本地相对链接解析、目录扫描（含大小写/归一化/未登记条目报告）、
slug 分配、渲染。
"""

from __future__ import annotations

import json
import os

import pytest

import fsfix
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki import fsops as P
from arca_wiki.adapters.filesystem.errors import StructureError
from arca_wiki.core.content import ast
from arca_wiki.core.space import model as sm


def _space(tmp_path, **kwargs):
    return fsfix.make_space(tmp_path, **kwargs)


def _structure_code(call) -> str:
    try:
        call()
    except StructureError as exc:
        return exc.detail_code
    return "OK"


# ---------------------------------------------------------------------------
# Space / Page 元信息
# ---------------------------------------------------------------------------


def test_space_meta_round_trip(tmp_path):
    root = _space(tmp_path)
    meta = L.read_space_meta(str(root))
    assert meta.space_id == fsfix.SPACE_ID
    assert meta.root_page_id == fsfix.ROOT_ID
    assert meta.default_content_profile == "plain-markdown/v1"
    assert meta.to_dict()["schema"] == "wiki-space/v2"


def test_space_meta_missing_is_structure_error(tmp_path):
    root = tmp_path / "empty"
    root.mkdir()
    assert _structure_code(lambda: L.read_space_meta(str(root))) == "missing_space_meta"


def test_space_meta_wrong_schema_is_structure_error(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, ".wiki/space.json", {"schema": "wiki-space/v1", "space_id": "s"})
    assert _structure_code(lambda: L.read_space_meta(str(root))) == "unsupported_schema"


def test_space_meta_unparseable_json_reports_invalid_json(tmp_path):
    root = _space(tmp_path)
    fsfix.write_bytes(root, ".wiki/space.json", b"{not json")
    assert _structure_code(lambda: L.read_space_meta(str(root))) == "invalid_json"


def test_page_meta_round_trip(tmp_path):
    root = _space(tmp_path)
    meta = L.read_page_meta(str(root), "alpha")
    assert meta.page_id == fsfix.ALPHA_ID
    assert meta.title == "Alpha"
    assert meta.order == "000000"
    assert meta.content_profile == "plain-markdown/v1"
    assert meta.aliases == ("old-alpha",)
    assert meta.extras == ()


def test_page_meta_has_no_parent_field(tmp_path):
    """parent_id 由物理父目录派生，__page__.json 不得再写（契约 §4）。"""

    root = _space(tmp_path)
    assert "parent_id" not in L.read_page_meta(str(root), "alpha").to_dict()


def test_page_meta_extra_field_is_reported_not_silent(tmp_path):
    root = _space(tmp_path)
    payload = fsfix.page_meta(fsfix.ALPHA_ID, title="Alpha")
    payload["color"] = "red"
    fsfix.write_json(root, "alpha/__page__.json", payload)
    assert L.read_page_meta(str(root), "alpha").extras == ("color",)


def test_page_meta_missing(tmp_path):
    root = _space(tmp_path)
    assert _structure_code(lambda: L.read_page_meta(str(root), "gamma/nope")) == "missing_page_meta"


# ---------------------------------------------------------------------------
# 双 Profile 正文权威
# ---------------------------------------------------------------------------


def test_plain_body_round_trip(tmp_path):
    root = _space(tmp_path)
    body = L.read_body(str(root), "alpha", "plain-markdown/v1", page_id=fsfix.ALPHA_ID)
    assert body.authority == "__index__.md"
    assert body.content == fsfix.ALPHA_BODY


def test_plain_crlf_is_normalized_with_notice(tmp_path):
    root = _space(tmp_path)
    fsfix.write_bytes(root, "alpha/__index__.md", b"line1\r\nline2\r\n")
    body = L.read_body(str(root), "alpha", "plain-markdown/v1")
    assert body.content == "line1\nline2\n"
    assert "line_ending_normalized" in {item.code for item in body.notices}


def test_plain_missing_authority_is_structure_error(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "alpha" / "__index__.md")
    assert _structure_code(lambda: L.read_body(str(root), "alpha", "plain-markdown/v1")) == (
        "missing_content_authority"
    )


def test_plain_with_second_authority_is_structure_error(tmp_path):
    """Plain 页多出 `__content__.json`：一个 Page 只能有一个正文权威。"""

    root = _space(tmp_path)
    fsfix.write_json(root, "alpha/__content__.json", fsfix.rich_document())
    assert _structure_code(lambda: L.read_body(str(root), "alpha", "plain-markdown/v1")) == (
        "multiple_content_authority"
    )


def test_empty_plain_body_is_legal_authority(tmp_path):
    root = _space(tmp_path)
    fsfix.write_bytes(root, "alpha/__index__.md", b"")
    body = L.read_body(str(root), "alpha", "plain-markdown/v1")
    assert body.content == ""
    assert body.authority == "__index__.md"


def test_rich_body_uses_content_json(tmp_path):
    root = _space(tmp_path)
    body = L.read_body(str(root), "gamma", "rich-block/v1", page_id=fsfix.GAMMA_ID)
    assert body.authority == "__content__.json"
    assert isinstance(body.content, ast.Document)
    assert ast.link_targets(body.content) == ("page:page_b",)


def test_rich_missing_authority_is_structure_error(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "gamma" / "__content__.json")
    assert _structure_code(lambda: L.read_body(str(root), "gamma", "rich-block/v1")) == (
        "missing_content_authority"
    )


def test_rich_projection_matching_has_no_drift_notice(tmp_path):
    root = _space(tmp_path)
    body = L.read_body(str(root), "gamma", "rich-block/v1")
    assert "projection_drift" not in {item.code for item in body.notices}


def test_rich_projection_drift_reported_but_ast_untouched(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "gamma/__index__.md", "人工稿：完全不同的文字\n")
    body = L.read_body(str(root), "gamma", "rich-block/v1")
    assert "projection_drift" in {item.code for item in body.notices}
    assert ast.link_targets(body.content) == ("page:page_b",)
    assert fsfix.read_text(root, "gamma/__index__.md") == "人工稿：完全不同的文字\n"  # 读取面不改字节


def test_rich_empty_blocks_is_legal_authority(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, "gamma/__content__.json", {"schema": "wiki-content/v1", "blocks": []})
    body = L.read_body(str(root), "gamma", "rich-block/v1")
    assert body.content == ast.Document(blocks=())


def test_rich_invalid_content_json_reports_code(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, "gamma/__content__.json", {"schema": "wiki-content/v1", "blocks": [{"type": "nope"}]})
    assert _structure_code(lambda: L.read_body(str(root), "gamma", "rich-block/v1")) == "invalid_content_json"


def test_unknown_profile_is_structure_error(tmp_path):
    root = _space(tmp_path)
    assert _structure_code(lambda: L.read_body(str(root), "alpha", "html/v1")) == "invalid_content_profile"


def test_invalid_utf8_reports_code(tmp_path):
    root = _space(tmp_path)
    fsfix.write_bytes(root, "alpha/__index__.md", b"\xff\xfe\x00bad")
    assert _structure_code(lambda: L.read_body(str(root), "alpha", "plain-markdown/v1")) == "invalid_utf8"


# ---------------------------------------------------------------------------
# 重新解析与链接解析（§8 / §12.1）
# ---------------------------------------------------------------------------


def test_plain_declared_out_of_subset_syntax_is_reported(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "alpha/__index__.md", "<div>raw html</div>\n\n$x^2$\n")
    body = L.read_body(str(root), "alpha", "plain-markdown/v1", page_id=fsfix.ALPHA_ID)
    degraded = [item for item in body.notices if item.code == "degraded_syntax"]
    assert len(degraded) >= 2
    assert body.content.startswith("<div>")  # 原文保留，未丢弃


def test_legacy_marker_comment_is_exempt_but_other_html_is_not(tmp_path):
    """ D（W18）：迁移器 legacy 标记精确豁免，普通 HTML 注释仍报告。"""

    root = _space(tmp_path)
    fsfix.write_text(
        root,
        "alpha/__index__.md",
        "<!-- legacy:ledger:g-0001 -->\n\n- `r-1` 标题 <!-- legacy:cycle:r-0001 -->\n\n<!-- keep me -->\n",
    )
    body = L.read_body(str(root), "alpha", "plain-markdown/v1", page_id=fsfix.ALPHA_ID)
    degraded = [item for item in body.notices if item.code == "degraded_syntax"]
    assert len(degraded) == 1
    assert "keep me" in degraded[0].message
    assert "legacy:ledger:g-0001" in body.content  # 标记原文保留


def test_plain_local_link_resolved_to_logical_id(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "alpha/__index__.md", "见 [B](beta/__index__.md)\n")
    body = L.read_body(str(root), "alpha", "plain-markdown/v1", page_id=fsfix.ALPHA_ID)
    assert ("beta/__index__.md", "wiki://page/page_b") in body.link_resolutions


def test_plain_broken_local_link_reported_and_kept(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "alpha/__index__.md", "见 [X](../nowhere/__index__.md)\n")
    body = L.read_body(str(root), "alpha", "plain-markdown/v1")
    assert "unresolved_local_link" in {item.code for item in body.notices}
    assert body.content == "见 [X](../nowhere/__index__.md)\n"


def test_canonical_reference_forms():
    assert L.canonical_page_reference("page_a") == "wiki://page/page_a"
    assert L.canonical_page_reference("page_a", "b1") == "wiki://page/page_a#b1"
    assert L.canonical_file_reference("file_x") == "wiki://file/file_x"
    assert L.canonical_block_reference("page_a", "b1") == "wiki://page/page_a#b1"


def test_parse_canonical_round_trip():
    assert L.parse_canonical("wiki://page/page_a") == ("page", "page_a", None)
    assert L.parse_canonical("wiki://page/page_a#b1") == ("page", "page_a", "b1")
    assert L.parse_canonical("wiki://file/file_x") == ("file", "file_x", None)
    assert L.parse_canonical("page:page_a") is None
    assert L.parse_canonical("wiki://block/x") is None


def test_core_and_canonical_reference_conversion():
    assert L.to_core_reference("wiki://page/page_a") == "page:page_a"
    assert L.to_core_reference("wiki://page/page_a#b1") == "block:page_a:b1"
    assert L.to_core_reference("wiki://file/file_x") == "file:file_x"
    assert L.from_core_reference("page:page_a") == "wiki://page/page_a"
    assert L.from_core_reference("block:page_a:b1") == "wiki://page/page_a#b1"
    assert L.from_core_reference("https://x.test/a") == "https://x.test/a"


def test_to_core_reference_rejects_file_anchor():
    with pytest.raises(ValueError):
        L.to_core_reference("wiki://file/file_x#anchor")


def test_resolve_link_external_kept_as_is():
    resolution = L.resolve_link("https://example.test/a", from_page="alpha")
    assert resolution.kind == "external"
    assert resolution.canonical == "https://example.test/a"


def test_resolve_link_logical_normalized():
    resolution = L.resolve_link("page:page_b", from_page="alpha")
    assert resolution.kind == "logical"
    assert resolution.canonical == "wiki://page/page_b"


def test_resolve_link_relative_page_dir(tmp_path):
    index = {"": "page_root", "alpha": "page_a", "alpha/beta": "page_b"}
    resolution = L.resolve_link("beta/", from_page="alpha", page_index=index, file_index={})
    assert resolution.kind == "page"
    assert resolution.canonical == "wiki://page/page_b"


def test_resolve_link_relative_with_dotdot(tmp_path):
    index = {"": "page_root", "alpha": "page_a", "alpha/beta": "page_b"}
    resolution = L.resolve_link("../alpha/beta/__index__.md", from_page="gamma", page_index=index, file_index={})
    assert resolution.canonical == "wiki://page/page_b"


def test_resolve_link_relative_file(tmp_path):
    files = {("alpha", "report.md"): "file_report"}
    resolution = L.resolve_link("__files__/report.md", from_page="alpha", page_index={}, file_index=files)
    assert resolution.kind == "file"
    assert resolution.canonical == "wiki://file/file_report"


def test_resolve_link_pure_anchor_uses_source_page():
    resolution = L.resolve_link("#b1", from_page="alpha", page_index={"alpha": "page_a"}, file_index={})
    assert resolution.canonical == "wiki://page/page_a#b1"


def test_resolve_link_escaping_relative_is_unresolved():
    resolution = L.resolve_link("../../outside.md", from_page="alpha", page_index={}, file_index={})
    assert resolution.kind == "unresolved"


def test_resolve_link_unknown_target_is_unresolved():
    resolution = L.resolve_link("nope.md", from_page="alpha", page_index={"alpha": "page_a"}, file_index={})
    assert resolution.kind == "unresolved"
    assert resolution.canonical is None


# ---------------------------------------------------------------------------
# manifest / relations / aliases
# ---------------------------------------------------------------------------


def test_manifest_round_trip(tmp_path):
    root = _space(tmp_path)
    entries, notices = L.read_manifest(str(root), "alpha")
    assert len(entries) == 1
    assert entries[0].file_id == fsfix.FILE_ID
    assert entries[0].path == "report.md"
    assert entries[0].sha256 == fsfix.REPORT_SHA
    assert notices == ()


def test_manifest_absent_means_no_files(tmp_path):
    root = _space(tmp_path, with_files=False)
    assert L.read_manifest(str(root), "alpha") == ((), ())


def test_manifest_path_escape_rejected(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        "alpha/__files__/manifest.json",
        fsfix.manifest([{"file_id": "f", "path": "../x.md", "sha256": fsfix.REPORT_SHA, "size": 1}]),
    )
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "file_path_escape"


def test_manifest_absolute_path_rejected(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        "alpha/__files__/manifest.json",
        fsfix.manifest([{"file_id": "f", "path": "C:/x.md", "sha256": fsfix.REPORT_SHA, "size": 1}]),
    )
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "file_path_escape"


def test_manifest_duplicate_file_id_rejected(tmp_path):
    root = _space(tmp_path)
    entry = {"file_id": "f", "path": "a.md", "sha256": fsfix.REPORT_SHA, "size": 1}
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry, dict(entry, path="b.md")]))
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "duplicate_file_id"


def test_manifest_schema_checked(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([], schema="wiki-files/v0"))
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "unsupported_schema"


def test_relations_round_trip(tmp_path):
    root = _space(tmp_path)
    relations, _ = L.read_relations(str(root))
    assert [item.relation_id for item in relations] == ["rel_nav"]
    assert relations[0].type == "navigation_entry"


def test_relations_absent(tmp_path):
    root = _space(tmp_path, with_relations=False)
    assert L.read_relations(str(root)) == ((), ())


def test_aliases_round_trip(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        ".wiki/aliases.json",
        {
            "schema": "wiki-aliases/v1",
            "aliases": [{"scope": fsfix.SPACE_ID, "alias": "old-report", "target": "file:file_report"}],
        },
    )
    aliases, _ = L.read_aliases(str(root))
    assert len(aliases) == 1
    assert aliases[0].alias == "old-report"


def test_aliases_absent(tmp_path):
    root = _space(tmp_path)
    assert L.read_aliases(str(root)) == ((), ())


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------


def test_scan_lists_page_dirs_and_skips_files_and_wiki(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "__weird__/x", "x")
    scan = L.scan_page_dirs(str(root))
    assert [item.relative for item in scan.page_dirs] == ["", "alpha", "alpha/beta", "gamma"]
    # 零特例：页面根下任意 `__xxx__` 目录都是固有结构，不当作 Page
    assert all(not item.relative.startswith("__") for item in scan.page_dirs)


def test_scan_skips_cache_and_temp_dirs(tmp_path):
    """`__cache__/`、`__temp__/` 是页面根附属区：不是 Page、不报未登记条目。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "__cache__/root-cache.txt", "c")
    fsfix.write_text(root, "__temp__/root-temp.txt", "t")
    fsfix.write_text(root, "alpha/__cache__/x.txt", "c")
    fsfix.write_text(root, "alpha/__temp__/y.txt", "t")

    scan = L.scan_page_dirs(str(root))
    relatives = [item.relative for item in scan.page_dirs]
    assert relatives == ["", "alpha", "alpha/beta", "gamma"]
    assert all("__cache__" not in item and "__temp__" not in item for item in relatives)
    assert "page_dir_unexpected_entry" not in {item.code for item in scan.notices}


def test_scan_derives_parent_from_physical_position(tmp_path):
    root = _space(tmp_path)
    scan = L.scan_page_dirs(str(root))
    parents = {item.relative: item.parent_relative for item in scan.page_dirs}
    assert parents[""] is None
    assert parents["alpha"] == ""
    assert parents["alpha/beta"] == "alpha"


def test_scan_reports_unexpected_entries(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "alpha/notes.txt", "x")
    scan = L.scan_page_dirs(str(root))
    assert "page_dir_unexpected_entry" in {item.code for item in scan.notices}


def test_scan_reports_non_conforming_slug(tmp_path):
    root = _space(tmp_path)
    fsfix.write_json(root, "Alpha2/__page__.json", fsfix.page_meta("page_upper", title="Upper"))
    fsfix.write_text(root, "Alpha2/__index__.md", "x")
    scan = L.scan_page_dirs(str(root))
    assert "slug_not_conforming" in {item.code for item in scan.notices}


def test_scan_reports_unicode_normalization_conflict(tmp_path):
    root = _space(tmp_path)
    for name, page_id in (("caf\u00e9", "page_nfc"), ("cafe\u0301", "page_nfd")):
        fsfix.write_json(root, f"{name}/__page__.json", fsfix.page_meta(page_id, title=page_id))
        fsfix.write_text(root, f"{name}/__index__.md", "x")
    scan = L.scan_page_dirs(str(root))
    assert "unicode_normalization_conflict" in {item.code for item in scan.notices}


# ---------------------------------------------------------------------------
# JSON 字节纪律
# ---------------------------------------------------------------------------


def test_dump_json_has_no_cr_and_one_trailing_newline():
    payload = L.dump_json({"a": [1, 2], "b": "中文"})
    assert b"\r" not in payload
    assert payload.endswith(b"\n") and not payload.endswith(b"\n\n")
    assert json.loads(payload.decode("utf-8")) == {"a": [1, 2], "b": "中文"}


def test_dump_json_is_byte_stable():
    assert L.dump_json({"a": 1}) == L.dump_json({"a": 1})


# ---------------------------------------------------------------------------
# slug / 文件名分配
# ---------------------------------------------------------------------------


def _model():
    root = sm.PageRecord(
        page_id="page_root", parent_id=None, order="000000", title="根", content_profile="plain-markdown/v1", content="", revision="rev-1"
    )
    alpha = sm.PageRecord(
        page_id="page_a", parent_id="page_root", order="000000", title="Alpha", content_profile="plain-markdown/v1", content="", revision="rev-2"
    )
    gamma = sm.PageRecord(
        page_id="page_c", parent_id="page_root", order="000010", title="Gamma", content_profile="plain-markdown/v1", content="", revision="rev-3"
    )
    return sm.build_space("space_test", "page_root", [root, alpha, gamma])


def test_assign_page_paths_is_deterministic():
    model = _model()
    first = L.assign_page_paths(model)
    assert first == L.assign_page_paths(model)
    assert first["page_root"] == ""
    assert first["page_a"] == "alpha"
    assert first["page_c"] == "gamma"


def test_assign_page_paths_preserves_existing_names():
    model = _model()
    assigned = L.assign_page_paths(model, existing={"page_a": "hand-named", "page_c": "gamma"})
    assert assigned["page_a"] == "hand-named"


def test_assign_page_paths_dedupes_sibling_collisions():
    root = sm.PageRecord(page_id="page_root", parent_id=None, order="000000", title="R", content_profile="plain-markdown/v1", content="", revision="rev-1")
    one = sm.PageRecord(page_id="page_1", parent_id="page_root", order="000000", title="Same", content_profile="plain-markdown/v1", content="", revision="rev-2")
    two = sm.PageRecord(page_id="page_2", parent_id="page_root", order="000010", title="Same", content_profile="plain-markdown/v1", content="", revision="rev-3")
    model = sm.build_space("s", "page_root", [root, one, two])
    assigned = L.assign_page_paths(model)
    assert assigned["page_1"] == "same"
    assert assigned["page_2"] == "same-2"


def test_assign_page_paths_rejects_unsafe_existing_path():
    model = _model()
    with pytest.raises(StructureError):
        L.assign_page_paths(model, existing={"page_a": "../escape"})


def test_safe_file_name_keeps_extension_and_dedupes():
    assert L.safe_file_name("report.md", []) == "report.md"
    assert L.safe_file_name("report.md", ["report.md"]) == "report-2.md"
    assert L.safe_file_name("nul", []) != "nul"


def test_safe_file_name_keeps_legal_non_ascii_names():
    """中文名是合法文件名：不因为「非 ASCII」就改写用户的名字。"""

    assert L.safe_file_name("中文 名.md", []) == "中文 名.md"


def test_safe_file_name_cleans_illegal_characters():
    cleaned = L.safe_file_name("a:b?.md", [])
    assert ":" not in cleaned and "?" not in cleaned
    assert cleaned.endswith(".md")


def test_render_space_lays_out_expected_paths():
    model = _model()
    outputs, notices = L.render_space(model)
    assert ".wiki/space.json" in outputs
    assert "__page__.json" in outputs
    assert "__index__.md" in outputs
    assert "alpha/__page__.json" in outputs
    assert "alpha/__index__.md" in outputs
    assert notices == ()


def test_render_space_omits_relations_and_aliases_when_empty():
    model = _model()
    outputs, _ = L.render_space(model)
    assert ".wiki/relations.json" not in outputs
    assert ".wiki/aliases.json" not in outputs


def test_render_space_uses_given_page_paths():
    model = _model()
    outputs, _ = L.render_space(model, page_paths={"page_a": "custom"})
    assert "custom/__page__.json" in outputs


def test_ensure_trailing_newline_helper():
    assert L._ensure_trailing_newline("") == ""
    assert L._ensure_trailing_newline("x") == "x\n"
    assert L._ensure_trailing_newline("x\n") == "x\n"

# ---------------------------------------------------------------------------
# Space .gitignore：Page 自持对象区（version-chain M1-B）
# ---------------------------------------------------------------------------


def _objects_rule_covers(relative: str) -> bool:
    """按 gitignore 规则 `**/__files__/objects/` 的语义判定：`**/` = 任意深度（含 0 层）。

    这里不依赖外部 git：`**/__files__/objects/` 在 gitignore 里表示「任意目录下名为
    __files__/objects 的目录」，等价于「路径中出现连续的 `__files__/objects` 段」。用该等价
    判据做行为断言（根 Page 的 `__files__/objects/` 命中 0 层、子 Page 命中更深层）。
    """

    parts = relative.replace("\\", "/").split("/")
    for index in range(len(parts) - 1):
        if parts[index] == L.FILES_DIR and parts[index + 1] == L.OBJECTS_DIR_NAME:
            return True
    return False


def test_space_gitignore_template_contains_byte_domain_and_legacy_guards():
    text = L.SPACE_GITIGNORE_BYTES.decode("utf-8")
    rules = {
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.startswith("#")
    }
    assert "**/__files__/objects/" in rules
    # 存量护栏（M4 迁移完成后删除）：旧 Space 单池对象/trash 迁移期可能仍有真字节
    assert ".wiki/objects/" in rules
    assert ".wiki/trash/" in rules

    # 根 Page：`<space>/__files__/objects/...`
    assert _objects_rule_covers("__files__/objects/ab/cd/" + "0" * 64)
    # 子 Page：`<page>/__files__/objects/...`
    assert _objects_rule_covers("alpha/__files__/objects/ab/cd/" + "0" * 64)
    # 深层子 Page + 对象区暂存残片
    assert _objects_rule_covers("alpha/beta/__files__/objects/.stage-xyz")
    # 非对象区不得被误忽略
    assert not _objects_rule_covers("__files__/report.md")
    assert not _objects_rule_covers("objects/")


def test_ensure_space_gitignore_creates_full_template(tmp_path):
    root = tmp_path / "space"
    root.mkdir()

    report = L.ensure_space_gitignore(str(root))

    assert report.status == L.GITIGNORE_CREATED
    assert "**/__files__/objects/" in report.added
    assert ".wiki/objects/" in report.added
    assert L.SPACE_GITIGNORE_BYTES.decode("utf-8") == (
        root / ".gitignore"
    ).read_text(encoding="utf-8")


def test_ensure_space_gitignore_backfills_old_template_and_preserves_user_lines(tmp_path):
    """早于 M1-B 的 Space：旧 `.gitignore` 缺 `**/__files__/objects/`，必须被补上且不动用户行。"""

    root = tmp_path / "space"
    root.mkdir()
    user = "# 我的规则\nbuild/\n.wiki/catalog.json\n"
    (root / ".gitignore").write_bytes(user.encode("utf-8"))

    report = L.ensure_space_gitignore(str(root))

    assert report.status == L.GITIGNORE_UPDATED
    assert report.added == (
        ".wiki/objects/",
        ".wiki/trash/",
        "**/__files__/objects/",
        "**/__cache__/",
        "**/__temp__/",
        ".wiki/.stage-*",
    )
    text = (root / ".gitignore").read_text(encoding="utf-8")
    assert text.startswith(user), "用户内容与顺序原样保留"
    rules = set(text.splitlines())
    for rule in report.added:
        assert rule in rules


def test_ensure_space_gitignore_is_idempotent(tmp_path):
    root = tmp_path / "space"
    root.mkdir()
    assert L.ensure_space_gitignore(str(root)).status == L.GITIGNORE_CREATED
    before = (root / ".gitignore").read_bytes()

    second = L.ensure_space_gitignore(str(root))

    assert second.status == L.GITIGNORE_KEPT
    assert second.added == ()
    assert (root / ".gitignore").read_bytes() == before, "第二次调用不得产生任何字节变化"


def test_ensure_space_gitignore_preserves_crlf_on_append(tmp_path):
    root = tmp_path / "space"
    root.mkdir()
    (root / ".gitignore").write_bytes(b"drafts/\r\n# user note\r\n")

    report = L.ensure_space_gitignore(str(root))

    assert report.status == L.GITIGNORE_UPDATED
    raw = (root / ".gitignore").read_bytes()
    assert raw.startswith(b"drafts/\r\n# user note\r\n")
    for index, byte in enumerate(raw):
        if byte == 0x0A:  # 每个 LF 都必须紧跟 CR，不能混入裸 LF
            assert index > 0 and raw[index - 1] == 0x0D, raw
    assert b"**/__files__/objects/\r\n" in raw
    assert b".wiki/objects/\r\n" in raw


def test_gitignore_rules_apply_under_real_git(tmp_path):
    """真 `git check-ignore`：旧 blob 路径与 Page 对象被忽略，文本域不被忽略。"""

    import shutil
    import subprocess

    git = shutil.which("git")
    if not git:
        pytest.skip("git 不可用")
    root = tmp_path / "space"
    root.mkdir()
    L.ensure_space_gitignore(str(root))
    subprocess.run([git, "init", "-q"], cwd=root, check=True, capture_output=True)

    def ignored(relative: str) -> bool:
        return (
            subprocess.run(
                [git, "check-ignore", "-q", relative],
                cwd=root,
                capture_output=True,
            ).returncode
            == 0
        )

    sha = "a" * 64
    assert ignored(f".wiki/objects/ab/cd/{sha}"), "存量护栏：旧对象池不得进 git"
    assert ignored(".wiki/trash/old.bin"), "存量护栏：旧 trash 不得进 git"
    assert ignored(f"alpha/__files__/objects/ab/cd/{sha}"), "Page 自持对象不得进 git"
    assert not ignored(".wiki/space.json"), "文本域必须进 git"
    assert not ignored("alpha/__files__/report.md"), "物化视图是文本域，必须进 git"


# ---------------------------------------------------------------------------
# manifest sha256 形态（P2-1：畸形摘要 fail-closed，v1/v2 同口径）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("schema", [L.FILES_SCHEMA_V1, L.FILES_SCHEMA_V2])
@pytest.mark.parametrize("bad", ["A" * 64, "not-a-hex", "0" * 63, "0" * 65, ""])
def test_manifest_rejects_malformed_sha256(tmp_path, schema, bad):
    root = _space(tmp_path)
    fsfix.write_json(
        root,
        "alpha/__files__/manifest.json",
        fsfix.manifest([{"file_id": "f", "path": "a.md", "sha256": bad, "size": 1}], schema=schema),
    )
    assert _structure_code(lambda: L.read_manifest(str(root), "alpha")) == "invalid_files_manifest"


def test_manifest_accepts_wellformed_sha256(tmp_path):
    root = _space(tmp_path)
    entries, _ = L.read_manifest(str(root), "alpha")
    assert entries[0].sha256 == fsfix.REPORT_SHA

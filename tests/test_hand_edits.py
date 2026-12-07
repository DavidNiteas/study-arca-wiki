"""契约 §12.1「手工编辑不是操作日志」——现场表逐例（**本批的核心价值测试**）。

六个现场，每个至少两条断言，判定的都是同一句话：**扫描只如实报告，不替用户做决定**。

| 现场 | 契约要求 | 本文件 |
|---|---|---|
| 1 页面目录改名/移位，PageId 不变 | 接纳为同页新位置；order 冲突报冲突；不按名字选赢家 | `test_scene1_*` |
| 2 整目录复制同 ID | 拒绝形成有效快照；列出重复位置 | `test_scene2_*` |
| 3 Plain 页 __index__.md 改写 | 重新解析；声明外语法报告不丢弃 | `test_scene3_*` |
| 4 Rich 页仅改 __index__.md | 原 AST 不变 + 报告；不自动覆盖人工稿 | `test_scene4_*` |
| 5 文件改名/替换但 manifest 未改 | 报告未登记/缺字节/哈希不符；不推断 FileId | `test_scene5_*` |
| 6 页面/文件消失 | 报告缺失 + 列出入向引用；不传播删除 | `test_scene6_*` |
"""

from __future__ import annotations

import os
import shutil

import fsfix
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.core.content import ast


def _space(tmp_path):
    root = fsfix.make_space(tmp_path)
    return root


def _load(root, baseline=None):
    return B.load_space(str(root), baseline=baseline)


def _codes(items) -> set[str]:
    return {item.code for item in items}


def _notice(result, code: str):
    return [item for item in result.notices if item.code == code]


# ---------------------------------------------------------------------------
# 现场 1：页面目录改名 / 移位（PageId 仍在）
# ---------------------------------------------------------------------------


def test_scene1_renamed_page_dir_accepted_as_same_page(tmp_path):
    root = _space(tmp_path)
    before = _load(root)
    os.rename(root / "alpha", root / "notes")

    after = _load(root, baseline=B.Baseline.of(before))

    assert after.usable
    assert "page_moved" in _codes(after.notices)
    # 同页新位置：身份、正文、父、顺序全部不变
    assert after.model.pages[fsfix.ALPHA_ID].page_id == before.model.pages[fsfix.ALPHA_ID].page_id
    assert after.model.pages[fsfix.ALPHA_ID].content == fsfix.ALPHA_BODY
    assert after.model.pages[fsfix.ALPHA_ID].parent_id == before.model.pages[fsfix.ALPHA_ID].parent_id
    assert after.page_paths[fsfix.ALPHA_ID] == "notes"
    # 子页跟着搬，父链仍指向同一 PageId
    assert after.page_paths[fsfix.BETA_ID] == "notes/beta"
    assert after.model.pages[fsfix.BETA_ID].parent_id == fsfix.ALPHA_ID


def test_scene1_moved_page_dir_changes_parent_but_not_identity(tmp_path):
    root = _space(tmp_path)
    before = _load(root)
    shutil.move(str(root / "alpha" / "beta"), str(root / "beta"))

    after = _load(root, baseline=B.Baseline.of(before))

    assert after.usable
    assert after.model.pages[fsfix.BETA_ID].parent_id == fsfix.ROOT_ID  # 新父由物理位置派生
    assert after.model.pages[fsfix.BETA_ID].order == "000010"  # order 不跟着重排
    assert after.model.pages[fsfix.BETA_ID].content == fsfix.BETA_BODY


def test_scene1_order_conflict_after_move_is_reported_not_resolved(tmp_path):
    """新父下 order 冲突 → 报冲突；不按名字选赢家、不静默重排。"""

    root = _space(tmp_path)
    payload = fsfix.page_meta(fsfix.BETA_ID, title="Beta", order="000020")  # 与 gamma 撞
    fsfix.write_json(root, "alpha/beta/__page__.json", payload)
    shutil.move(str(root / "alpha" / "beta"), str(root / "beta"))

    result = _load(root)

    assert "duplicate_sibling_order" in _codes(result.violations)
    assert not result.usable
    # 两个当事页都还在（没有谁被丢掉、没有谁被改 order）
    assert result.model.pages[fsfix.BETA_ID].order == "000020"
    assert result.model.pages[fsfix.GAMMA_ID].order == "000020"


def test_scene1_broken_relative_link_kept_and_reported(tmp_path):
    """移动后旧相对链接断裂：保留未解析项，不声称「移动无损」。"""

    root = _space(tmp_path)
    fsfix.write_text(root, "alpha/__index__.md", "见 [B](beta/__index__.md)\n")
    shutil.move(str(root / "alpha" / "beta"), str(root / "beta"))

    result = _load(root)

    assert "unresolved_local_link" in _codes(result.notices)
    assert result.model.pages[fsfix.ALPHA_ID].content == "见 [B](beta/__index__.md)\n"


def test_scene1_without_baseline_reports_only_current_state(tmp_path):
    """无基线时只报当前有效状态，不推断历史操作（契约 §12.1 首段）。"""

    root = _space(tmp_path)
    os.rename(root / "alpha", root / "notes")
    result = _load(root)
    assert "page_moved" not in _codes(result.notices)
    assert result.usable


# ---------------------------------------------------------------------------
# 现场 2：整目录复制，两处 __page__.json 带同一 ID
# ---------------------------------------------------------------------------


def test_scene2_duplicate_page_id_refuses_snapshot(tmp_path):
    root = _space(tmp_path)
    shutil.copytree(root / "alpha" / "beta", root / "beta-copy")

    result = _load(root)

    assert result.model is None  # 拒绝形成有效快照
    assert not result.usable
    assert "duplicate_page_id" in _codes(result.notices)
    assert "snapshot_refused" in _codes(result.notices)


def test_scene2_duplicate_locations_all_listed(tmp_path):
    root = _space(tmp_path)
    shutil.copytree(root / "alpha" / "beta", root / "beta-copy")

    result = _load(root)
    duplicate = _notice(result, "duplicate_page_id")[0]

    assert duplicate.subject == fsfix.BETA_ID
    assert "alpha/beta" in duplicate.message
    assert "beta-copy" in duplicate.message


def test_scene2_duplicate_has_no_winner_by_name(tmp_path):
    """不按名字选赢家：两个位置都在报告里，错误码是 `invalid_tree` 而非「挑一个」。"""

    root = _space(tmp_path)
    shutil.copytree(root / "alpha", root / "zzz-alpha")

    result = _load(root)
    assert result.model is None
    message = _notice(result, "duplicate_page_id")[0].message
    assert "alpha" in message and "zzz-alpha" in message
    with_error = B.load_space_model.__name__  # 仅用于说明：严格入口必拒绝
    try:
        B.load_space_model(str(root))
    except Exception as exc:  # noqa: BLE001 - 只断言码
        assert getattr(exc, "code", "") == "invalid_tree"
    else:  # pragma: no cover
        raise AssertionError(f"{with_error} 必须拒绝重复身份")


def test_scene2_after_removing_copy_load_is_usable_again(tmp_path):
    root = _space(tmp_path)
    shutil.copytree(root / "alpha" / "beta", root / "beta-copy")
    assert _load(root).model is None
    shutil.rmtree(root / "beta-copy")
    assert _load(root).usable


# ---------------------------------------------------------------------------
# 现场 3：Plain 页 __index__.md 改写
# ---------------------------------------------------------------------------


def test_scene3_plain_rewrite_is_reread(tmp_path):
    root = _space(tmp_path)
    before = _load(root)
    fsfix.write_text(root, "alpha/__index__.md", "改写后的正文\n")

    after = _load(root)

    assert after.model.pages[fsfix.ALPHA_ID].content == "改写后的正文\n"
    assert after.model.pages[fsfix.ALPHA_ID].revision != before.model.pages[fsfix.ALPHA_ID].revision


def test_scene3_out_of_subset_syntax_reported_not_dropped(tmp_path):
    root = _space(tmp_path)
    source = "前言\n\n<div>raw html</div>\n\n$x^2$\n"
    fsfix.write_text(root, "alpha/__index__.md", source)

    result = _load(root)
    degraded = _notice(result, "degraded_syntax")

    assert degraded  # 报告了
    assert result.model.pages[fsfix.ALPHA_ID].content == source  # 原文一字未丢
    assert any("raw_html" in item.message for item in degraded)


def test_scene3_plain_rewrite_does_not_touch_disk(tmp_path):
    """扫描默认只读：读完不能悄悄「规范化」用户的文件。"""

    root = _space(tmp_path)
    fsfix.write_bytes(root, "alpha/__index__.md", b"A\r\nB\r\n")
    _load(root)
    assert fsfix.read_bytes(root, "alpha/__index__.md") == b"A\r\nB\r\n"


# ---------------------------------------------------------------------------
# 现场 4：Rich 页仅改 __index__.md（投影偏离）
# ---------------------------------------------------------------------------


def test_scene4_projection_drift_reported_and_ast_unchanged(tmp_path):
    root = _space(tmp_path)
    before = _load(root)
    fsfix.write_text(root, "gamma/__index__.md", "人工稿：另一个版本\n")

    after = _load(root)

    assert "projection_drift" in _codes(after.notices)
    assert isinstance(after.model.pages[fsfix.GAMMA_ID].content, ast.Document)
    assert ast.link_targets(after.model.pages[fsfix.GAMMA_ID].content) == ("page:page_b",)
    assert after.model.pages[fsfix.GAMMA_ID].revision == before.model.pages[fsfix.GAMMA_ID].revision


def test_scene4_manual_draft_is_not_overwritten(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "gamma/__index__.md", "人工稿：另一个版本\n")
    _load(root)
    assert fsfix.read_text(root, "gamma/__index__.md") == "人工稿：另一个版本\n"


def test_scene4_drift_disappears_when_projection_matches(tmp_path):
    root = _space(tmp_path)
    fsfix.write_text(root, "gamma/__index__.md", "人工稿\n")
    assert "projection_drift" in _codes(_load(root).notices)
    expected = ast.to_markdown(ast.document_from_dict(fsfix.rich_document())).text
    fsfix.write_text(root, "gamma/__index__.md", expected + "\n")
    assert "projection_drift" not in _codes(_load(root).notices)


# ---------------------------------------------------------------------------
# 现场 5：文件改名 / 替换，但 manifest 未改
# ---------------------------------------------------------------------------


def test_scene5_renamed_file_reports_unregistered_and_missing(tmp_path):
    root = _space(tmp_path)
    os.rename(root / "alpha/__files__/report.md", root / "alpha/__files__/report2.md")

    result = _load(root)

    assert "file_missing" in _codes(result.violations)  # manifest 登记的字节没了
    assert "file_unregistered" in _codes(result.violations)  # 新名字没登记
    assert not result.usable
    # 不按同名/大小推断 FileId：没有把 report2.md 认成 file_report
    assert result.model.files[fsfix.FILE_ID].sha256 == fsfix.REPORT_SHA
    assert result.file_paths[fsfix.FILE_ID] == "alpha/__files__/report.md"


def test_scene5_replaced_bytes_same_size_reports_hash_mismatch(tmp_path):
    root = _space(tmp_path)
    fsfix.write_bytes(root, "alpha/__files__/report.md", b"X" * len(fsfix.REPORT_BYTES))

    result = _load(root)
    mismatch = [v for v in result.violations if v.code == "file_hash_mismatch"]

    assert mismatch
    assert "声明" in mismatch[0].message and "实际" in mismatch[0].message
    # FileRecord 的 sha256 是**实际字节**的哈希（真相在字节，不在清单）
    assert result.model.files[fsfix.FILE_ID].sha256 != fsfix.REPORT_SHA


def test_scene5_replaced_bytes_different_size_also_detected(tmp_path):
    root = _space(tmp_path)
    fsfix.write_bytes(root, "alpha/__files__/report.md", b"short")

    result = _load(root)
    assert "file_hash_mismatch" in _codes(result.violations)
    assert result.model.files[fsfix.FILE_ID].size == len(b"short")


def test_scene5_missing_bytes_reported_not_inferred(tmp_path):
    root = _space(tmp_path)
    os.unlink(root / "alpha/__files__/report.md")

    result = _load(root)
    assert "file_missing" in _codes(result.violations)
    assert result.model.files[fsfix.FILE_ID].sha256 == fsfix.REPORT_SHA  # 清单声明值保留


# ---------------------------------------------------------------------------
# 现场 6：页面 / 文件从扫描消失
# ---------------------------------------------------------------------------


def test_scene6_missing_page_reported_with_inbound_references(tmp_path):
    root = _space(tmp_path)
    baseline = B.Baseline.of(_load(root))
    shutil.rmtree(root / "alpha" / "beta")

    result = _load(root, baseline=baseline)
    missing = _notice(result, "page_missing")

    assert missing
    assert missing[0].subject == fsfix.BETA_ID
    assert "page:page_c.content" in missing[0].message  # 入向引用列出来了


def test_scene6_missing_page_does_not_propagate_deletion(tmp_path):
    root = _space(tmp_path)
    baseline = B.Baseline.of(_load(root))
    shutil.rmtree(root / "alpha" / "beta")

    result = _load(root, baseline=baseline)

    # 其它页原样还在；模型里没有「删除指令」这种东西
    assert result.model.pages[fsfix.ALPHA_ID].content == fsfix.ALPHA_BODY
    assert result.model.pages[fsfix.GAMMA_ID].parent_id == fsfix.ROOT_ID
    assert fsfix.read_text(root, "alpha/__index__.md") == fsfix.ALPHA_BODY


def test_scene6_missing_file_reported_with_inbound_references(tmp_path):
    root = _space(tmp_path)
    baseline = B.Baseline.of(_load(root))
    os.unlink(root / "alpha/__files__/report.md")

    result = _load(root, baseline=baseline)
    missing = [item for item in result.violations if item.code == "file_missing"]

    assert missing  # 当前扫描就报
    assert "page:page_a.file_ids" in missing[0].message  # 入向引用列出来了
    assert "不传播删除" in missing[0].message


def test_scene6_without_baseline_reports_no_missing_notice(tmp_path):
    root = _space(tmp_path)
    shutil.rmtree(root / "gamma")
    result = _load(root)
    assert "page_missing" not in _codes(result.notices)
    assert result.usable

"""1.0.1 · 页面正文基线（`.wiki/page-baseline.json`）：期望声明 vs 观测缓存。

守的语义边界（不是实现细节）：

- 基线**只由受管写背书**：load 永远不创建/刷新它（否则「读一次就把篡改吸收掉」）；
- 篡改 plain 页正文（含 mtime 不变的极端情形）→ load 出 `page_body_drift`；
  rich 页进摘要的是 AST（`__content__.json`），Markdown 投影仍由 `projection_drift` 管；
- 手改是允许的编辑方式：下一次受管写把当前态背书为新基线，回执给 `drifted_before`；
- 基线缺失/损坏不阻断读取，下一次受管写重建；CRLF 归一不算篡改。
"""

from __future__ import annotations

import json
import os

import fsfix
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.adapters.filesystem import page_baseline as PB


def _space(tmp_path):
    return fsfix.make_space(tmp_path / "space")


def _baseline_path(root):
    return root / ".wiki" / "page-baseline.json"


def _load(root, **kwargs):
    return B.load_space(str(root), catalog_write=True, **kwargs)


def test_init_space_endorses_empty_root_page(tmp_path):
    root = tmp_path / "fresh"
    B.init_space(str(root), space_id="s_fresh", root_page_id=fsfix.ROOT_ID)

    stored = PB.load_baseline(str(root))
    assert stored.status == PB.STATUS_OK
    assert set(stored.entries) == {fsfix.ROOT_ID}
    assert stored.entries[fsfix.ROOT_ID].body_sha256 == PB.body_digest("")

    loaded = _load(root)
    assert loaded.page_verify["status"] == "ok"
    assert loaded.page_verify["drifted"] == 0
    assert "page_body_drift" not in fsfix.notice_codes(loaded)


def test_load_never_creates_baseline(tmp_path):
    """读路径不得把观测升格成预期：缺基线时 load 只如实说 absent。"""

    root = _space(tmp_path)
    result = _load(root)
    assert not _baseline_path(root).exists()
    assert result.page_verify["status"] == "absent"
    assert result.page_verify["checked"] == 0
    assert "页面正文基线未建立" in result.page_verify["note"]

    # 再来一次，仍然是 absent（不因为「刚读过」而出现）
    again = _load(root, deep=True)
    assert again.page_verify["status"] == "absent"
    assert not _baseline_path(root).exists()


def test_save_endorses_then_load_is_clean(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    saved = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    assert saved.page_verify["status"] == "written"
    assert saved.page_verify["endorsed"] == len(loaded.model.pages)
    assert saved.page_verify["previous"] == "absent"
    assert _baseline_path(root).is_file()

    after = _load(root)
    assert after.page_verify["status"] == "ok"
    assert after.page_verify["checked"] == len(loaded.model.pages)
    assert after.page_verify["drifted"] == 0
    assert "page_body_drift" not in fsfix.notice_codes(after)


def test_tampered_plain_body_is_detected_with_mtime_restored(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    target = root / "alpha" / "__index__.md"
    stat = target.stat()
    target.write_bytes(b"X" * len(fsfix.ALPHA_BODY.encode("utf-8")))
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    for deep in (False, True):
        result = _load(root, deep=deep)
        assert result.page_verify["drifted"] == 1, f"deep={deep}"
        assert fsfix.ALPHA_ID in result.page_verify["drifted_pages"]
        assert "page_body_drift" in fsfix.notice_codes(result)
        # 不是结构错误：正文仍是权威，树依然可用
        assert result.usable


def test_crlf_resave_is_not_drift(tmp_path):
    """记事本另存成 CRLF 不是语义篡改（与契约 §9 的 mtime/行尾口径一致）。"""

    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    target = root / "alpha" / "__index__.md"
    target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n"))

    result = _load(root)
    # 行尾归一 notice 可以有，但「正文漂移」不能有
    assert result.page_verify["status"] == "ok"
    assert result.page_verify["drifted"] == 0
    assert "page_body_drift" not in fsfix.notice_codes(result)


def test_rich_page_digest_follows_ast_not_projection(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    # 只改 Markdown 投影：AST 未变 → 基线不报漂移（投影漂移有自己的 notice）
    (root / "gamma" / "__index__.md").write_bytes(b"hand edited projection\n")
    projection_only = _load(root)
    assert projection_only.page_verify["drifted"] == 0
    assert "projection_drift" in fsfix.notice_codes(projection_only)

    # 改 __content__.json 的语义 → 基线必须报
    payload = json.loads((root / "gamma" / "__content__.json").read_text(encoding="utf-8"))
    payload["blocks"][0]["inlines"][0]["text"] = "篡改后的文字"
    (root / "gamma" / "__content__.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    altered = _load(root)
    assert altered.page_verify["drifted"] == 1
    assert fsfix.GAMMA_ID in altered.page_verify["drifted_pages"]
    assert "page_body_drift" in fsfix.notice_codes(altered)


def test_managed_write_reendorses_hand_edit(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    (root / "alpha" / "__index__.md").write_bytes("手改的正文\n".encode("utf-8"))
    drifted = _load(root)
    assert drifted.page_verify["drifted"] == 1
    hand_edited = drifted.model.pages[fsfix.ALPHA_ID].content

    # 受管写 = 按当前磁盘态重新背书（手改被显式接受，回执给计数）
    saved = B.save_space(drifted.model, str(root), page_paths=drifted.page_paths)
    assert saved.page_verify["drifted_before"] == 1
    assert "page_body_reendorsed" in fsfix.notice_codes(saved)

    after = _load(root)
    assert after.page_verify["drifted"] == 0
    assert after.model.pages[fsfix.ALPHA_ID].content == hand_edited
    assert (root / "alpha" / "__index__.md").read_bytes() == hand_edited.encode("utf-8")


def test_noop_save_does_not_rewrite_baseline(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    before = _baseline_path(root).read_bytes()

    saved = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    assert saved.page_verify["status"] == "unchanged"
    assert _baseline_path(root).read_bytes() == before


def test_corrupt_baseline_degrades_and_rebuilds(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    _baseline_path(root).write_text("{ not json", encoding="utf-8")

    degraded = _load(root)
    assert degraded.usable  # 损坏的基线不阻断读取
    assert degraded.page_verify["status"] == "unusable"
    assert "page_body_drift" not in fsfix.notice_codes(degraded)

    rebuilt = B.save_space(degraded.model, str(root), page_paths=degraded.page_paths)
    assert rebuilt.page_verify["status"] == "written"
    assert _load(root).page_verify["status"] == "ok"


def test_new_page_is_unendorsed_until_next_write(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    # 手工新增一个页面目录（不是受管写）：基线没登记它
    new_dir = root / "manual-page"
    new_dir.mkdir()
    fsfix.write_json(new_dir, "__page__.json", fsfix.page_meta("page_manual"))
    fsfix.write_text(new_dir, "__index__.md", "手写页面\n")

    result = _load(root)
    assert result.page_verify["unendorsed"] == 1
    assert "page_body_unendorsed" in fsfix.notice_codes(result)


def test_removed_page_leaves_stale_baseline_entry(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    # 从物理树删除一页（不剪 prune）：模型少了它，基线条目变 stale
    for name in ("__page__.json", "__index__.md"):
        (root / "alpha" / "beta" / name).unlink()
    (root / "alpha" / "beta").rmdir()

    result = _load(root)
    assert result.page_verify["stale"] == 1
    assert "page_body_baseline_stale" in fsfix.notice_codes(result)


def test_prune_cleans_stale_baseline_entries(tmp_path):
    root = _space(tmp_path)
    loaded = _load(root)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    from arca_wiki.core.space import commands as cmds

    current = _load(root)
    removed, _receipt = cmds.apply_command(
        current.model, cmds.RemovePage(page_id=fsfix.BETA_ID)
    )
    paths = L.assign_page_paths(removed, existing=current.page_paths)
    saved = B.save_space(removed, str(root), page_paths=paths, prune=True)

    assert saved.page_verify["stale"] == 1  # 本次受管写吞掉的旧条目
    stored = PB.load_baseline(str(root))
    assert fsfix.BETA_ID not in stored.entries

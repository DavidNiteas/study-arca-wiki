""" 校验目录缓存 +  增量写：护栏（两者共享 catalog 设计，一批交付）。

这些测试守的是**语义边界**，不是性能数字（数字在施工日志里，随机器变）：

- catalog 是**派生缓存**：默认 load 不写盘；暖目录上的只读扫描一个字节都不改；
- 命中 = stat 证明「字节没动过」，不是「刚刚验证过」——回执必须能说清口径；
- 篡改（含 mtime 不变的极端情形）必须能被检出，`--deep` 是逃生门；
- 目录损坏 → 退化全量 + 重建，不阻断；
- 增量写只写真的变了的产物：no-op 不 touch、缺字节自愈、篡改仍拒绝、prune 语义不变。
"""

from __future__ import annotations

import json
import os
import time

import fsfix
import pytest
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import catalog as C
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.core.space import commands as cmds


def _space(tmp_path):
    return fsfix.make_space(tmp_path / "space")


def _manifest_count(root) -> int:
    total = 0
    for manifest in root.rglob("manifest.json"):
        total += len(json.loads(manifest.read_text(encoding="utf-8"))["files"])
    return total


def _tree_state(root) -> dict[str, tuple[int, int]]:
    """path → (size, mtime_ns)：比字节更强的「没被碰过」证据。"""

    return {
        path.relative_to(root).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    }


# ---------------------------------------------------------------------------
# · 目录缓存
# ---------------------------------------------------------------------------


def test_catalog_first_load_builds_then_stat_hits(tmp_path):
    root = _space(tmp_path)
    assert not (root / ".wiki" / "catalog.json").exists()

    first = B.load_space(str(root), catalog_write=True)
    assert (root / ".wiki" / "catalog.json").is_file()
    assert first.file_verify["mode"] == "full"
    assert first.file_verify["hashed"] == _manifest_count(root)
    assert first.file_verify["catalog"] == "absent"

    second = B.load_space(str(root), catalog_write=True)
    assert second.file_verify["mode"] == "catalog"
    assert second.file_verify["hits"] == _manifest_count(root)
    assert second.file_verify["hashed"] == 0
    assert second.file_verify["catalog"] == "ok"
    # 口径诚实：hash_at 是「sha 实际算出的时间」，不是本次命令时间
    assert second.file_verify["hash_at"]["oldest"]
    assert "mtime 可伪造" in second.file_verify["note"]
    # 两次 load 的业务结论一致（缓存不改语义）
    assert first.model.to_dict() == second.model.to_dict()


def test_catalog_default_load_stays_read_only(tmp_path):
    """默认 `catalog_write=False`：既有目录不被改写，缺失目录也不创建（契约 §12.1 只读）。"""

    root = _space(tmp_path)
    B.load_space(str(root), catalog_write=True)
    catalog = root / ".wiki" / "catalog.json"
    before = (catalog.read_bytes(), catalog.stat().st_mtime_ns)

    B.load_space(str(root))  # 默认：缓存可读、但不写
    assert (catalog.read_bytes(), catalog.stat().st_mtime_ns) == before

    os.unlink(catalog)
    B.load_space(str(root))
    assert not catalog.exists(), "默认 load 不得创建派生缓存"


def test_catalog_warm_read_does_not_rewrite_anything(tmp_path):
    """暖目录 + `catalog_write=True` 的只读扫描：整棵树（含目录文件）字节与 mtime 不变。"""

    root = _space(tmp_path)
    B.load_space(str(root), catalog_write=True)
    before = _tree_state(root)
    time.sleep(0.01)
    B.load_space(str(root), catalog_write=True)
    assert _tree_state(root) == before


def test_catalog_detects_tampered_blob(tmp_path):
    root = _space(tmp_path)
    B.load_space(str(root), catalog_write=True)

    fsfix.write_bytes(root, "alpha/__files__/report.md", b"tampered!\n")
    result = B.load_space(str(root), catalog_write=True)

    assert "file_hash_mismatch" in [item.code for item in result.violations]
    # stat 变了 → 必须重算（不是「命中后放过」）
    assert result.file_verify["mode"] == "full"
    assert result.file_verify["hashed"] == 1


def test_catalog_corruption_degrades_and_rebuilds(tmp_path):
    root = _space(tmp_path)
    B.load_space(str(root), catalog_write=True)
    (root / ".wiki" / "catalog.json").write_text("{ not json", encoding="utf-8")

    result = B.load_space(str(root), catalog_write=True)

    assert result.errors == ()  # 损坏的缓存不阻断读取
    assert result.file_verify["catalog"] == "unusable"
    assert result.file_verify["mode"] == "full"
    assert result.file_verify["catalog_write"] == "written"
    assert C.load_catalog(str(root)).status == "ok"


def test_deep_forces_full_rehash(tmp_path):
    root = _space(tmp_path)
    B.load_space(str(root), catalog_write=True)

    deep = B.load_space(str(root), deep=True, catalog_write=True)

    assert deep.file_verify["mode"] == "full"
    assert deep.file_verify["hits"] == 0
    assert deep.file_verify["hashed"] == _manifest_count(root)


def test_deep_catches_tamper_with_mtime_restored(tmp_path):
    """安全属性的边界声明：mtime 不变的篡改 stat 缓存看不见，`--deep` 必须看见。"""

    root = _space(tmp_path)
    B.load_space(str(root), catalog_write=True)
    target = root / "alpha" / "__files__" / "report.md"
    stat = target.stat()

    # 同长度篡改 + mtime 还原：stat 上看不出任何差别（size/mtime 一致）
    target.write_bytes(b"X" * len(fsfix.REPORT_BYTES))
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    shallow = B.load_space(str(root), catalog_write=True)
    assert shallow.file_verify["mode"] == "catalog"  # 如实：这次只核了 stat
    assert "file_hash_mismatch" not in [item.code for item in shallow.violations]

    deep = B.load_space(str(root), deep=True, catalog_write=True)
    assert "file_hash_mismatch" in [item.code for item in deep.violations], (
        "逃生门必须能证明篡改：--deep 全量重哈希"
    )


# ---------------------------------------------------------------------------
# · 增量写
# ---------------------------------------------------------------------------


def test_save_noop_publishes_and_touches_nothing(tmp_path):
    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    first = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    before = _tree_state(root)

    again = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    assert again.published == ()
    assert again.skipped  # 全部产物判定为「字节未变」
    assert _tree_state(root) == before, "no-op 不得重写/触碰任何文件"
    assert again.file_verify["mode"] == "incremental"
    assert again.file_verify["written"] == 0


def test_save_publishes_only_the_changed_page(tmp_path):
    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    before = _tree_state(root)

    changed, _receipt = cmds.apply_command(
        loaded.model,
        cmds.WriteContent(
            page_id=fsfix.ALPHA_ID,
            content_profile="plain-markdown/v1",
            content="改过的正文\n",
        ),
    )
    result = B.save_space(changed, str(root), page_paths=loaded.page_paths)

    assert result.published == ("alpha/__index__.md",)
    assert result.skipped
    after = _tree_state(root)
    touched = {path for path in after if after[path] != before.get(path)}
    # 派生记录会随本轮结论更新（这是它们的职责）；业务内容只动了那一页
    assert touched - {".wiki/catalog.json", ".wiki/page-baseline.json"} == {"alpha/__index__.md"}
    assert fsfix.read_text(root, "alpha/__index__.md") == "改过的正文\n"


def test_save_missing_file_is_rewritten(tmp_path):
    """缺字节不是「无变化」：自愈重写语义保留。"""

    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    os.unlink(root / "alpha" / "__files__" / "report.md")

    reloaded = B.load_space(str(root), catalog_write=True)
    assert "file_missing" in [item.code for item in reloaded.violations]

    result = B.save_space(
        reloaded.model,
        str(root),
        page_paths=reloaded.page_paths,
        blobs={fsfix.FILE_ID: fsfix.REPORT_BYTES},
    )
    assert "alpha/__files__/report.md" in result.published
    assert fsfix.read_bytes(root, "alpha/__files__/report.md") == fsfix.REPORT_BYTES


def test_save_still_refuses_tampered_blob(tmp_path):
    """增量写不得降低失败封闭性：手改字节 + save = 拒绝（不写半套）。"""

    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    fsfix.write_bytes(root, "alpha/__files__/report.md", b"tampered!\n")

    with pytest.raises(B.AdapterRejected) as excinfo:
        B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    assert excinfo.value.code == "invalid_tree"


def test_save_force_rewrites_everything(tmp_path):
    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    forced = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths, force=True)

    assert forced.skipped == ()
    assert forced.file_verify["force"] is True
    assert forced.file_verify["written"] == len(forced.published)
    assert ".wiki/space.json" in forced.published


def test_save_updates_catalog_after_write(tmp_path):
    """写回之后目录必须跟着新 stat 走：连续两次 save 不再重写，且 load 不再报错。"""

    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    changed, _ = cmds.apply_command(
        loaded.model,
        cmds.WriteContent(
            page_id=fsfix.ALPHA_ID,
            content_profile="plain-markdown/v1",
            content="新正文\n",
        ),
    )
    first = B.save_space(changed, str(root), page_paths=loaded.page_paths)
    second = B.save_space(changed, str(root), page_paths=loaded.page_paths)

    assert first.published == ("alpha/__index__.md",)
    assert second.published == ()
    entry = C.load_catalog(str(root)).entries["alpha/__index__.md"]
    assert entry.sha256 == __import__("hashlib").sha256("新正文\n".encode()).hexdigest()


def test_incremental_save_keeps_prune_semantics(tmp_path):
    """prune 依据「模型全量产物」而不是「本轮写了的产物」——跳过项不能被当成多余。"""

    root = _space(tmp_path)
    loaded = B.load_space(str(root), catalog_write=True)
    B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)

    moved, _ = cmds.apply_command(
        loaded.model,
        cmds.MovePage(page_id=fsfix.BETA_ID, new_parent_id=fsfix.ROOT_ID),
        revisions=cmds.revision_sequence_for(loaded.model),
        id_source=cmds.SequenceIdSource(),
    )
    assigned = L.assign_page_paths(moved, existing=loaded.page_paths)
    B.save_space(moved, str(root), page_paths=assigned, prune=True)

    assert not (root / "alpha" / "beta").exists()
    reloaded = B.load_space(str(root), catalog_write=True)
    assert reloaded.usable
    assert reloaded.page_paths[fsfix.BETA_ID] == "beta"

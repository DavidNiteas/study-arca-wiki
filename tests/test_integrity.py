"""完整性判定（`arca_wiki/integrity.py`）+ 读路径切 objects（version-chain M1-B）。

两块：

1. **纯判定**：`judge` 的逐条状态与整页汇总——complete / history-only / broken，
   `reference-only` 不判坏，折叠/引用分支预留。
2. **读路径**（走 backend 的真 I/O，不 mock 自己的实现）：
   - `storage=objects` 先读 Page 自持对象区；
   - 对象缺失但物化视图在 → 回退读它 + `legacy_blob_location` notice（不静默）；
   - 两者都缺 → `file_missing`；对象在位但坏了 → `file_hash_mismatch`；
   - `objects/` 与 `.stage-*` 不被当 Page/未登记文件扫描；
   - catalog 不因物理落点变化误报 `file_hash_mismatch`。
"""

from __future__ import annotations

import os

import pytest

import fsfix
from arca_wiki import integrity as I
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.adapters.filesystem import objects as O

REF = {"project": "upstream/proj", "page": "page_a", "sha256": "a" * 64, "commit": "c0ffee"}


def _entry(file_id="file_report", path="report.md", sha256=None, size=None, storage="text", ref=None):
    return L.ManifestEntry(
        file_id=file_id,
        path=path,
        media_type="text/markdown",
        sha256=sha256 or fsfix.REPORT_SHA,
        size=len(fsfix.REPORT_BYTES) if size is None else size,
        storage=storage,
        ref=ref,
    )


def _probe(present=True, matches=True, reason=""):
    def call(_entry):
        return I.ProbeOutcome(present=present, matches=matches, reason=reason)

    return call


def _boom(_entry):  # pragma: no cover - 只用来证明「探针不被调用」
    raise AssertionError("该条目不应触发字节探针")


def _violation_codes(result):
    return {item.code for item in result.violations}


def _notice_codes(result):
    return {item.code for item in result.notices}


# ---------------------------------------------------------------------------
# 纯判定
# ---------------------------------------------------------------------------


def test_judge_all_present_is_complete():
    page = I.judge([_entry()], _probe())
    assert page.state == I.COMPLETE
    assert page.counts() == {
        "ok": 1,
        "reference-only": 0,
        "history-only": 0,
        "not_fetched": 0,
        "broken": 0,
        "missing": 0,
    }
    assert page.entries[0].state == I.STATE_OK


def test_judge_any_broken_makes_page_broken():
    entries = [_entry("file_a", "a.md"), _entry("file_b", "b.md")]

    def probe(entry):
        if entry.file_id == "file_b":
            return I.ProbeOutcome(present=True, matches=False, reason="sha_mismatch")
        return I.ProbeOutcome(present=True, matches=True)

    page = I.judge(entries, probe)
    assert page.state == I.BROKEN
    incomplete = page.incomplete()
    assert [item.file_id for item in incomplete] == ["file_b"]
    assert incomplete[0].reason == "sha_mismatch"


def test_judge_missing_byte_counts_as_broken():
    page = I.judge([_entry()], _probe(present=False, matches=False, reason="missing"))
    assert page.state == I.BROKEN
    assert page.entries[0].state == I.STATE_MISSING


def test_judge_history_only_when_folded_byte_is_absent():
    folded_entry = _entry("file_folded", "folded.md", sha256="b" * 64)

    def probe(entry):
        if entry.file_id == "file_folded":
            return I.ProbeOutcome(present=False, matches=False, reason="missing")
        return I.ProbeOutcome(present=True, matches=True)

    page = I.judge(
        [_entry("file_ok", "ok.md"), folded_entry],
        probe,
        folds=I.FoldAnchor(fold_id="fold_0011223344556677", drop=("b" * 64,)),
    )
    states = {item.file_id: item.state for item in page.entries}
    assert states["file_ok"] == I.STATE_OK
    assert states["file_folded"] == I.STATE_HISTORY_ONLY
    folded = next(item for item in page.entries if item.file_id == "file_folded")
    assert folded.fold_id == "fold_0011223344556677"
    assert page.state == I.HISTORY_ONLY
    assert page.counts()["history-only"] == 1
    assert page.counts()["broken"] == 0


def test_judge_present_byte_stays_ok_even_if_folded():
    anchor = I.FoldAnchor(fold_id="fold_0011223344556677", drop=("c" * 64,))
    page = I.judge([_entry(sha256="c" * 64)], _probe(), folds=anchor)
    assert page.state == I.COMPLETE


def test_judge_fold_keep_missing_bytes_is_broken():
    """`keep` = 折叠时仍在位、应保留：缺失是数据丢失，不得降级成 history-only。"""

    anchor = I.FoldAnchor(fold_id="fold_0011223344556677", keep={"d" * 64: 3})
    page = I.judge(
        [_entry(sha256="d" * 64)],
        _probe(present=False, matches=False, reason="missing"),
        folds=anchor,
    )
    assert page.state == I.BROKEN
    assert page.entries[0].state == I.STATE_MISSING
    assert page.entries[0].fold_id == ""


def test_judge_untrusted_fold_does_not_downgrade():
    anchor = I.FoldAnchor(fold_id="fold_0011223344556677", drop=("e" * 64,), trusted=False)
    page = I.judge(
        [_entry(sha256="e" * 64)],
        _probe(present=False, matches=False, reason="missing"),
        folds=anchor,
    )
    assert page.state == I.BROKEN
    assert page.entries[0].state == I.STATE_MISSING


def test_judge_legacy_sha_set_still_accepted():
    page = I.judge(
        [_entry(sha256="f" * 64)],
        _probe(present=False, matches=False, reason="missing"),
        folds={"f" * 64},
    )
    assert page.state == I.HISTORY_ONLY


def test_judge_reference_only_is_not_broken_and_skips_probe():
    entry = _entry(storage="objects", ref=REF)
    page = I.judge([entry], _boom)
    assert page.state == I.COMPLETE
    assert page.entries[0].state == I.STATE_REFERENCE_ONLY
    assert page.reference_only()[0].file_id == "file_report"


def test_judge_reference_only_beside_ok_is_still_complete():
    entries = [_entry("file_a", "a.md"), _entry("file_b", "b.md", storage="objects", ref=REF)]
    page = I.judge(entries, _probe())
    assert page.state == I.COMPLETE
    assert page.counts()["reference-only"] == 1
    assert page.counts()["ok"] == 1


def test_judge_unverified_probe_none_is_missing():
    page = I.judge([_entry()], lambda _entry: None)
    assert page.entries[0].state == I.STATE_MISSING
    assert page.entries[0].reason == "unverified"


def test_judge_not_fetched_is_its_own_state_not_broken():
    """未拉取的 LFS 指针 → `not_fetched`（不是 missing/broken）。"""

    page = I.judge(
        [_entry(storage="objects", sha256="b" * 64)],
        _probe(present=False, matches=False, reason="not_fetched"),
    )
    assert page.entries[0].state == I.STATE_NOT_FETCHED
    assert page.state == I.NOT_FETCHED
    assert page.counts()["not_fetched"] == 1
    assert page.counts()["broken"] == 0
    assert page.incomplete() == ()
    assert [item.file_id for item in page.not_fetched()] == ["file_report"]


def test_judge_not_fetched_beside_broken_is_broken():
    """聚合顺序：任一 broken/missing → broken（指针无法掩盖真损坏）。"""

    entries = [
        _entry("file_pointer", "p.bin", sha256="b" * 64, storage="objects"),
        _entry("file_bad", "b.bin", sha256="c" * 64, storage="objects"),
    ]

    def probe(entry):
        if entry.file_id == "file_pointer":
            return I.ProbeOutcome(present=False, matches=False, reason="not_fetched")
        return I.ProbeOutcome(present=True, matches=False, reason="sha_mismatch")

    page = I.judge(entries, probe)
    assert page.state == I.BROKEN
    assert page.counts()["not_fetched"] == 1
    assert page.counts()["broken"] == 1


def test_judge_folded_pointer_prefers_history_only():
    """折叠锚点优先于 not_fetched：drop 锚点命中的指针仍降级为 history-only。"""

    sha = "b" * 64
    page = I.judge(
        [_entry(storage="objects", sha256=sha)],
        _probe(present=False, matches=False, reason="not_fetched"),
        folds=I.FoldAnchor(fold_id="fold_0011223344556677", drop=(sha,)),
    )
    assert page.entries[0].state == I.STATE_HISTORY_ONLY
    assert page.state == I.HISTORY_ONLY
    assert page.counts()["not_fetched"] == 0


# ---------------------------------------------------------------------------
# 读路径：objects 空间夹具（手写磁盘，不经被测写入面）
# ---------------------------------------------------------------------------


def _objects_space(tmp_path, *, with_object=True, with_view=True, storage="objects"):
    root = fsfix.make_space(tmp_path / "space")
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": storage,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    if with_object:
        fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), fsfix.REPORT_BYTES)
    if not with_view:
        os.unlink(root / "alpha" / "__files__" / "report.md")
    return root


# ---------------------------------------------------------------------------
# 读路径：objects 权威源
# ---------------------------------------------------------------------------


def test_load_reads_authoritative_object_store(tmp_path):
    root = _objects_space(tmp_path)

    result = B.load_space(str(root))

    assert result.usable
    assert "file_missing" not in _violation_codes(result)
    assert "file_hash_mismatch" not in _violation_codes(result)
    record = result.model.files[fsfix.FILE_ID]
    assert record.storage == "objects"
    assert record.sha256 == fsfix.REPORT_SHA
    assert record.size == len(fsfix.REPORT_BYTES)


def test_load_falls_back_to_materialised_view_with_notice(tmp_path):
    root = _objects_space(tmp_path, with_object=False)

    result = B.load_space(str(root))

    assert result.usable
    assert "file_missing" not in _violation_codes(result)
    assert "legacy_blob_location" in _notice_codes(result)
    legacy = [item for item in result.notices if item.code == "legacy_blob_location"][0]
    assert legacy.subject == fsfix.FILE_ID
    assert "alpha/__files__/report.md" in legacy.message


def test_load_reports_missing_when_object_and_view_both_absent(tmp_path):
    root = _objects_space(tmp_path, with_object=False, with_view=False)

    result = B.load_space(str(root))

    assert not result.usable
    assert "file_missing" in _violation_codes(result)


def test_load_reports_hash_mismatch_for_corrupt_object(tmp_path):
    root = _objects_space(tmp_path)
    object_path = root / O.object_rel("alpha", fsfix.REPORT_SHA).replace("/", os.sep)
    object_path.write_bytes(b"tampered bytes\n")

    result = B.load_space(str(root))

    assert "file_hash_mismatch" in _violation_codes(result)
    # 对象在位但坏了：不回退物化视图（那是另一份字节），直接如实报对不上
    assert "legacy_blob_location" not in _notice_codes(result)


# ---------------------------------------------------------------------------
# 读路径：LFS 指针（blob-transport B1）——未拉取不是损坏
# ---------------------------------------------------------------------------


def _lfs_pointer(sha: str = "a" * 64, size: int = 123) -> bytes:
    return (
        b"version https://git-lfs.github.com/spec/v1\n"
        b"oid sha256:" + sha.encode("ascii") + b"\n"
        b"size " + str(size).encode("ascii") + b"\n"
    )


def test_load_reports_not_fetched_for_lfs_pointer(tmp_path):
    root = _objects_space(tmp_path)
    object_path = root / O.object_rel("alpha", fsfix.REPORT_SHA).replace("/", os.sep)
    object_path.write_bytes(_lfs_pointer(fsfix.REPORT_SHA))

    result = B.load_space(str(root), integrity=True)

    assert result.usable
    assert "file_hash_mismatch" not in _violation_codes(result)
    assert "file_missing" not in _violation_codes(result)
    # 指针是对象的权威形态：不回退物化视图
    assert "legacy_blob_location" not in _notice_codes(result)
    report = result.integrity
    assert report["state"] == I.NOT_FETCHED
    assert report["counts"]["not_fetched"] == 1
    assert report["not_fetched"] == 1
    assert "git lfs pull" in report["hint"]
    alpha = next(p for p in report["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.NOT_FETCHED
    assert alpha["counts"]["not_fetched"] == 1
    assert alpha["not_fetched"][0]["file_id"] == fsfix.FILE_ID
    assert alpha["not_fetched"][0]["sha256"] == fsfix.REPORT_SHA
    assert alpha["incomplete"] == []


def test_path_guard_error_in_hardlink_probe_becomes_violation(tmp_path, monkeypatch):
    """P3-2：「先指针后硬链接」分支里的其它 PathGuardError 不得逸出 `load_space`。

    硬链接对象（nlink>1）会先走指针探测分支；探测抛 `E_PATH_CHANGED`（或云占位等）时，
    旧实现直接 `raise` 会把整次扫描炸掉。要求与正常分支同口径：降级成 violation，扫描继续。
    """

    root = _objects_space(tmp_path)
    object_path = root / O.object_rel("alpha", fsfix.REPORT_SHA).replace("/", os.sep)
    alias = tmp_path / "object-alias"
    try:
        os.link(object_path, alias)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")
    assert object_path.stat().st_nlink > 1

    from arca_wiki import fsops

    def boom(*_args, **_kwargs):
        raise fsops.PathGuardError(fsops.E_PATH_CHANGED, "身份在探测中变化", "alpha/obj")

    monkeypatch.setattr(B.objects_mod, "measure", boom)

    result = B.load_space(str(root))  # 不抛

    codes = _violation_codes(result)
    assert "file_bytes_unavailable" in codes
    assert "file_hardlink_target" not in codes


# ---------------------------------------------------------------------------
# 读路径：objects/ 不被当 Page / 未登记文件
# ---------------------------------------------------------------------------


def test_objects_directory_is_neither_page_nor_unregistered_file(tmp_path):
    root = _objects_space(tmp_path)
    # 制造暂存残片（会被 inventory 忽略，也不能被当未登记文件）
    fsfix.write_bytes(root, "alpha/__files__/objects/.stage-abcd1234", b"half-written")
    # 再给别的页也放一份对象区，确认扫描不看 __files__/
    fsfix.write_bytes(root, "alpha/beta/__files__/objects/ff/ee/" + "f" * 64, b"x")

    result = B.load_space(str(root))

    assert result.usable
    assert "file_unregistered" not in _violation_codes(result)
    assert "page_dir_unexpected_entry" not in _notice_codes(result)
    assert "slug_not_conforming" not in _notice_codes(result)
    # 4 个 Page 不变；objects/ 没有被当 Page
    assert sorted(result.model.pages) == sorted(
        [fsfix.ROOT_ID, fsfix.ALPHA_ID, fsfix.BETA_ID, fsfix.GAMMA_ID]
    )
    assert "objects" not in result.model.pages


# ---------------------------------------------------------------------------
# 读路径：catalog 不因物理落点变化误报
# ---------------------------------------------------------------------------


def test_catalog_does_not_false_mismatch_after_switch_to_objects(tmp_path):
    """catalog 先按 text 物化视图记过；切成 objects 后读对象，不得沿用旧键误报。"""

    root = fsfix.make_space(tmp_path / "space")
    first = B.load_space(str(root), catalog_write=True)
    assert "file_hash_mismatch" not in _violation_codes(first)
    assert (root / ".wiki" / "catalog.json").is_file()

    # 就地切成 objects：v2 manifest + 对象字节，物化视图保持不动
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), fsfix.REPORT_BYTES)

    second = B.load_space(str(root), catalog_write=True)

    assert second.usable
    assert "file_hash_mismatch" not in _violation_codes(second)
    assert second.model.files[fsfix.FILE_ID].storage == "objects"
    # 对象键进了目录（下次可 stat 命中）；旧的物化视图键不再决定 objects 条目
    from arca_wiki.adapters.filesystem import catalog as C

    entries = C.load_catalog(str(root)).entries
    assert O.object_rel("alpha", fsfix.REPORT_SHA) in entries


def test_second_load_hits_object_catalog(tmp_path):
    root = _objects_space(tmp_path)
    B.load_space(str(root), catalog_write=True)

    warm = B.load_space(str(root), catalog_write=True)

    assert warm.file_verify["mode"] == "catalog"
    assert warm.file_verify["hashed"] == 0
    assert "file_hash_mismatch" not in _violation_codes(warm)


# ---------------------------------------------------------------------------
# 引用条目：reference-only 不判坏
# ---------------------------------------------------------------------------


def test_load_reference_only_entry_is_not_broken(tmp_path):
    root = fsfix.make_space(tmp_path / "space")
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": fsfix.REPORT_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": "objects",
        "ref": REF,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    # 本地没有任何字节：引用数据不属于本 Page
    os.unlink(root / "alpha" / "__files__" / "report.md")

    result = B.load_space(str(root), integrity=True)

    assert result.usable
    assert "file_missing" not in _violation_codes(result)
    assert result.integrity["state"] == I.COMPLETE
    assert result.integrity["reference_only"] == 1
    alpha_page = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha_page["counts"]["reference-only"] == 1
    assert alpha_page["state"] == I.COMPLETE


# ---------------------------------------------------------------------------
# 完整性段落（传 integrity=True）
# ---------------------------------------------------------------------------


def test_integrity_report_complete_for_clean_space(tmp_path):
    root = _objects_space(tmp_path)

    result = B.load_space(str(root), integrity=True)

    report = result.integrity
    assert report is not None
    assert report["state"] == I.COMPLETE
    assert report["counts"]["pages"] == 4
    assert report["counts"]["broken"] == 0
    assert report["reference_only"] == 0
    alpha = next(p for p in report["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.COMPLETE
    assert alpha["counts"]["entries"] == 1
    assert alpha["counts"]["ok"] == 1


def test_integrity_report_broken_and_lists_incomplete_detail(tmp_path):
    root = _objects_space(tmp_path, with_object=False, with_view=False)

    result = B.load_space(str(root), integrity=True)

    report = result.integrity
    assert report["state"] == I.BROKEN
    assert report["counts"]["broken"] >= 1
    alpha = next(p for p in report["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.BROKEN
    assert [item["file_id"] for item in alpha["incomplete"]] == [fsfix.FILE_ID]
    assert alpha["incomplete"][0]["state"] in {I.STATE_BROKEN, I.STATE_MISSING}


def test_integrity_not_computed_by_default(tmp_path):
    root = _objects_space(tmp_path)
    result = B.load_space(str(root))
    assert result.integrity is None


# ---------------------------------------------------------------------------
# P2-1：畸形 sha256 不得让整个 Space 不可读（objects 与 text 对称）
# ---------------------------------------------------------------------------

BAD_SHA = "A" * 64  # 大写十六进制：形态非法（对象地址只接受小写裸 hex）


def _malformed_sha_space(tmp_path, storage: str):
    root = fsfix.make_space(tmp_path / f"space-{storage}")
    entry = {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": BAD_SHA,
        "size": len(fsfix.REPORT_BYTES),
        "storage": storage,
    }
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest([entry], schema=L.FILES_SCHEMA_V2))
    return root


def test_load_malformed_sha256_objects_reports_invalid_without_raising(tmp_path):
    """① v2 + objects + 大写 hex：载入不抛，如实报 `invalid_files_manifest` + broken 段。"""

    root = _malformed_sha_space(tmp_path, "objects")

    result = B.load_space(str(root), integrity=True)  # 不得抛 PathGuardError

    assert not result.usable
    assert "invalid_files_manifest" in _violation_codes(result)
    assert result.integrity is not None
    alpha = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.BROKEN
    assert alpha["reason"] == "invalid_files_manifest"


def test_load_malformed_sha256_text_matches_objects_behaviour(tmp_path):
    """② 同样畸形值在 storage=text 下与 objects 完全对称：都不抛、同一诊断。"""

    objects_result = B.load_space(str(_malformed_sha_space(tmp_path, "objects")), integrity=True)
    text_result = B.load_space(str(_malformed_sha_space(tmp_path, "text")), integrity=True)

    assert _violation_codes(objects_result) == _violation_codes(text_result)
    assert _violation_codes(text_result) == {"invalid_files_manifest"}
    assert (
        objects_result.integrity["state"] == text_result.integrity["state"] == I.BROKEN
    )


def test_load_wellformed_sha256_still_verifies(tmp_path):
    """③ 正常 64 位小写 hex 不受影响：objects 条目照常判 ok/complete。"""

    root = _objects_space(tmp_path)

    result = B.load_space(str(root), integrity=True)

    assert result.usable
    assert "file_hash_mismatch" not in _violation_codes(result)
    assert result.integrity["state"] == I.COMPLETE
    alpha = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["counts"]["ok"] == 1


def test_verify_object_entry_guards_malformed_sha_directly(tmp_path):
    """纵深防御（方案 2）：绕过 manifest 层直接构造畸形条目，也不得抛异常。"""

    root = fsfix.make_space(tmp_path / "space")
    entry = L.ManifestEntry(
        file_id="file_x",
        path="x.bin",
        media_type="application/octet-stream",
        sha256=BAD_SHA,
        size=1,
        storage="objects",
    )
    violations: list = []
    notices: list = []
    outcomes: dict = {}

    actual_sha, actual_size = B._verify_object_entry(
        str(root), "alpha", entry, violations, notices, outcomes=outcomes
    )

    assert {item.code for item in violations} == {"invalid_files_manifest"}
    assert outcomes["file_x"].present is False
    assert outcomes["file_x"].reason == "invalid_sha256"
    assert (actual_sha, actual_size) == (BAD_SHA, 1)



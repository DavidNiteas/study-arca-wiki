"""version-chain M1-D：`ref` 回存 / fold 锚点 / Page GC / integrity 降级。

行为级：全部走真实文件系统（`fsfix` 手写磁盘 + 库函数），不 mock 自己的实现。
"""

from __future__ import annotations

import hashlib
import os

import pytest

import fsfix
from arca_wiki import fsops
from arca_wiki import integrity as I
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import folds as F
from arca_wiki.adapters.filesystem import layout as L
from arca_wiki.adapters.filesystem import objects as O
from arca_wiki.adapters.filesystem import page_gc as G
from arca_wiki.adapters.filesystem.errors import StructureError
from arca_wiki.cli import main

REF = {"project": "up/proj", "page": "page_a", "sha256": "a" * 64, "commit": "c0ffee"}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _run(*args: str) -> tuple[int, dict]:
    import contextlib
    import io
    import json

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(list(args))
    return code, json.loads(buffer.getvalue().strip())


def _objects_space(tmp_path, entries):
    root = fsfix.make_space(tmp_path / "space")
    fsfix.write_json(root, "alpha/__files__/manifest.json", fsfix.manifest(entries, schema=L.FILES_SCHEMA_V2))
    return root


def _entry(*, sha256: str, size: int, storage: str = "objects", ref=None):
    return {
        "file_id": fsfix.FILE_ID,
        "path": "report.md",
        "media_type": "text/markdown",
        "sha256": sha256,
        "size": size,
        "storage": storage,
        **({"ref": ref} if ref is not None else {}),
    }


def _fold(*, drop=(), keep=None, fold_id="fold_0011223344556677", reason="gc") -> F.Fold:
    keep = dict(keep or {})
    return F.Fold(
        fold_id=fold_id,
        created_at="2026-01-01T00:00:00+00:00",
        reason=reason,
        keep=keep,
        drop=tuple(drop),
        objects_digest=F.objects_digest(keep, drop),
    )


# ---------------------------------------------------------------------------
# 1) ref 回存：load（无本地字节）→ save → manifest 仍含同 ref
# ---------------------------------------------------------------------------


def test_reference_entry_roundtrips_through_save(tmp_path):
    ref_entry = _entry(sha256=fsfix.REPORT_SHA, size=len(fsfix.REPORT_BYTES), ref=REF)
    root = _objects_space(tmp_path, [ref_entry])
    os.unlink(root / "alpha" / "__files__" / "report.md")  # 本 Page 没有本地字节

    loaded = B.load_space(str(root))
    assert loaded.usable
    assert "file_missing" not in {item.code for item in loaded.violations}
    record = loaded.model.files[fsfix.FILE_ID]
    assert record.ref == REF
    assert record.locations == ()
    assert record.locations_note

    saved = B.save_space(loaded.model, str(root), page_paths=loaded.page_paths)
    assert "alpha/__files__/manifest.json" in (set(saved.published) | set(saved.skipped))

    manifest = fsfix.read_json(root, "alpha/__files__/manifest.json")
    assert manifest["schema"] == L.FILES_SCHEMA_V2
    entry = manifest["files"][0]
    assert entry["ref"] == REF
    assert entry["storage"] == "objects"
    # 本 Page 不得因回存而写出对象/物化字节
    assert not (root / "alpha" / "__files__" / "report.md").exists()
    assert O.inventory(str(root), "alpha") == ()

    reloaded = B.load_space(str(root))
    assert reloaded.usable
    assert reloaded.model.files[fsfix.FILE_ID].ref == REF


def test_reference_copy_out_has_dedicated_error(tmp_path):
    ref_entry = _entry(sha256=fsfix.REPORT_SHA, size=len(fsfix.REPORT_BYTES), ref=REF)
    root = _objects_space(tmp_path, [ref_entry])
    os.unlink(root / "alpha" / "__files__" / "report.md")
    target = tmp_path / "out.bin"

    code, receipt = _run(
        "file", "copy-out", str(root), "--page", fsfix.ALPHA_ID,
        "--file", fsfix.FILE_ID, "--out", str(target),
    )

    assert receipt["error"]["code"] == "reference_only"
    assert "deepcopy" in receipt["error"]["message"]
    assert not target.exists()
    assert code != 0


# ---------------------------------------------------------------------------
# 2) folds.json：写/读往返、非法 shape、digest 篡改
# ---------------------------------------------------------------------------


def test_folds_roundtrip(tmp_path):
    root = _objects_space(tmp_path, [])
    keep = {"c" * 64: 7}
    fold = _fold(keep=keep, drop=("b" * 64,))

    F.write_folds(str(root), "alpha", [fold])
    loaded = F.read_folds(str(root), "alpha")

    assert len(loaded.entries) == 1
    item = loaded.entries[0]
    assert item.fold_id == fold.fold_id
    assert item.keep == keep
    assert item.drop == ("b" * 64,)
    assert item.trusted is True
    payload = fsfix.read_json(root, "alpha/__files__/folds.json")
    assert payload["schema"] == F.FOLDS_SCHEMA
    assert payload["folds"][0]["objects_digest"] == fold.objects_digest


@pytest.mark.parametrize(
    "payload,detail",
    [
        ({"schema": F.FOLDS_SCHEMA, "folds": [{"fold_id": "bad"}]}, "invalid_folds_manifest"),
        ({"schema": "wrong/v1", "folds": []}, "unsupported_schema"),
    ],
)
def test_folds_invalid_shape_rejected(tmp_path, payload, detail):
    root = _objects_space(tmp_path, [])
    fsfix.write_json(root, "alpha/__files__/folds.json", payload)

    with pytest.raises(StructureError) as excinfo:
        F.read_folds(str(root), "alpha")
    assert excinfo.value.detail_code == detail


def test_folds_digest_tamper_marks_untrusted(tmp_path):
    root = _objects_space(tmp_path, [])
    F.write_folds(str(root), "alpha", [_fold(drop=("b" * 64,))])
    payload = fsfix.read_json(root, "alpha/__files__/folds.json")
    payload["folds"][0]["objects_digest"] = "0" * 64
    fsfix.write_json(root, "alpha/__files__/folds.json", payload)

    loaded = F.read_folds(str(root), "alpha")
    assert loaded.entries[0].trusted is False
    assert loaded.trusted_drops() == {}


# ---------------------------------------------------------------------------
# 3) Page GC：scan / apply / purge
# ---------------------------------------------------------------------------


def _gc_space(tmp_path):
    root = _objects_space(
        tmp_path, [_entry(sha256=fsfix.REPORT_SHA, size=len(fsfix.REPORT_BYTES))]
    )
    fsfix.write_bytes(root, O.object_rel("alpha", fsfix.REPORT_SHA), fsfix.REPORT_BYTES)
    orphan = b"orphan-bytes\n"
    sha_orphan = _sha(orphan)
    fsfix.write_bytes(root, O.object_rel("alpha", sha_orphan), orphan)
    kept = b"kept-bytes\n"
    sha_kept = _sha(kept)
    fsfix.write_bytes(root, O.object_rel("alpha", sha_kept), kept)
    F.write_folds(str(root), "alpha", [_fold(keep={sha_kept: len(kept)})])
    return root, sha_orphan, sha_kept


def test_scan_only_reports_unreferenced_objects(tmp_path):
    root, sha_orphan, sha_kept = _gc_space(tmp_path)

    plan = G.scan(str(root), "alpha")

    assert [item.sha256 for item in plan.orphans] == [sha_orphan]
    assert fsfix.REPORT_SHA in plan.referenced
    assert sha_kept in plan.keep
    assert plan.plan_hash == G.plan_hash_for([sha_orphan])


def test_gc_two_phase_apply_then_purge(tmp_path):
    root, sha_orphan, sha_kept = _gc_space(tmp_path)
    plan = G.scan(str(root), "alpha")

    with pytest.raises(G.PageGcError) as excinfo:
        G.apply(str(root), "alpha", "0" * 64)
    assert excinfo.value.code == G.E_PLAN_MISMATCH

    applied = G.apply(str(root), "alpha", plan.plan_hash)
    assert applied.pending_purge is True
    assert applied.fold_committed is None
    assert applied.drop == (sha_orphan,)
    # 第一阶段不删字节
    assert O.exists(str(root), "alpha", sha_orphan) is True
    assert sha_orphan in F.read_folds(str(root), "alpha").trusted_drops()

    purged = G.purge(str(root), "alpha", plan.plan_hash)
    assert purged.removed == (sha_orphan,)
    assert purged.fold_committed is None
    assert purged.fold_ids == (applied.fold_id,)
    assert O.exists(str(root), "alpha", sha_orphan) is False
    # 被引用的对象与 keep 的对象不受影响
    assert O.exists(str(root), "alpha", fsfix.REPORT_SHA) is True
    assert O.exists(str(root), "alpha", sha_kept) is True

    # purge 后：旧 sha 在可信 fold 的 drop 里 → integrity 判 history-only（不是 broken）
    anchors = tuple(
        item.to_integrity_anchor() for item in F.read_folds(str(root), "alpha").entries
    )
    page = I.judge(
        [
            L.ManifestEntry(
                file_id=fsfix.FILE_ID,
                path="report.md",
                media_type="application/octet-stream",
                sha256=sha_orphan,
                size=len(b"orphan-bytes\n"),
                storage="objects",
            )
        ],
        lambda item: I.ProbeOutcome(present=False, matches=False, reason="missing"),
        folds=anchors,
    )
    assert page.state == I.HISTORY_ONLY
    assert page.entries[0].fold_id == applied.fold_id


def test_purge_without_fold_record_is_rejected(tmp_path):
    root, sha_orphan, _sha_kept = _gc_space(tmp_path)
    # 删掉 keep 的 fold，构造「没有任何 fold drop」的现场
    F.write_folds(str(root), "alpha", [])
    plan = G.scan(str(root), "alpha")

    with pytest.raises(G.PageGcError) as excinfo:
        G.purge(str(root), "alpha", plan.plan_hash)

    assert excinfo.value.code == G.E_FOLD_UNRECORDED
    assert O.exists(str(root), "alpha", sha_orphan) is True


def test_gc_for_page_a_does_not_touch_page_b(tmp_path):
    root, sha_orphan, sha_kept = _gc_space(tmp_path)
    # 同一份字节（同 sha）也存在于 beta 页的对象区
    fsfix.write_bytes(root, O.object_rel("alpha/beta", sha_orphan), b"orphan-bytes\n")

    plan = G.scan(str(root), "alpha")
    G.apply(str(root), "alpha", plan.plan_hash)
    G.purge(str(root), "alpha", plan.plan_hash)

    assert O.exists(str(root), "alpha", sha_orphan) is False
    assert O.exists(str(root), "alpha/beta", sha_orphan) is True


# ---------------------------------------------------------------------------
# 4) integrity：无 fold → broken；有可信 fold → history-only（带 fold_id）
# ---------------------------------------------------------------------------


def _missing_object_space(tmp_path, fold=None):
    missing_sha = "d" * 64
    root = _objects_space(tmp_path, [_entry(sha256=missing_sha, size=9)])
    os.unlink(root / "alpha" / "__files__" / "report.md")  # 对象与物化视图都不在
    if fold is not None:
        F.write_folds(str(root), "alpha", [fold])
    return root, missing_sha


def test_integrity_missing_without_fold_is_broken(tmp_path):
    root, _sha = _missing_object_space(tmp_path)

    result = B.load_space(str(root), integrity=True)

    assert not result.usable
    alpha = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.BROKEN


def test_integrity_missing_with_trusted_fold_is_history_only(tmp_path):
    root, missing_sha = _missing_object_space(tmp_path, _fold(drop=("d" * 64,)))

    result = B.load_space(str(root), integrity=True)

    assert result.usable, "history-only 不是损坏，verify 不应因缺失字节判 invalid"
    assert result.integrity["state"] == I.HISTORY_ONLY
    alpha = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.HISTORY_ONLY
    assert alpha["history_only"][0]["sha256"] == missing_sha
    assert alpha["history_only"][0]["fold_id"] == "fold_0011223344556677"


def test_integrity_untrusted_fold_does_not_downgrade(tmp_path):
    root, _sha = _missing_object_space(tmp_path, _fold(drop=("d" * 64,)))
    payload = fsfix.read_json(root, "alpha/__files__/folds.json")
    payload["folds"][0]["objects_digest"] = "0" * 64
    fsfix.write_json(root, "alpha/__files__/folds.json", payload)

    result = B.load_space(str(root), integrity=True)

    assert not result.usable
    alpha = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.BROKEN


def test_verify_receipt_lists_fold_id_for_history_only(tmp_path):
    root, _sha = _missing_object_space(tmp_path, _fold(drop=("d" * 64,)))

    code, receipt = _run("verify", str(root))

    assert code == 0
    integrity = receipt["result"]["integrity"]
    assert integrity["state"] == I.HISTORY_ONLY
    alpha = next(p for p in integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["history_only"][0]["fold_id"] == "fold_0011223344556677"

# ---------------------------------------------------------------------------
# 5) P2-1：写读同源校验（不合规不落盘；摘要由写入方重算）
# ---------------------------------------------------------------------------


def test_apply_rejects_invalid_reason_without_writing(tmp_path):
    root, _sha_orphan, _sha_kept = _gc_space(tmp_path)
    plan = G.scan(str(root), "alpha")
    folds_path = root / "alpha" / "__files__" / "folds.json"
    before = folds_path.read_bytes()

    with pytest.raises(G.PageGcError) as excinfo:
        G.apply(str(root), "alpha", plan.plan_hash, reason="bogus")

    assert excinfo.value.code == G.E_INVALID_REASON
    assert folds_path.read_bytes() == before, "非法 reason 不得改动 folds.json"


def test_write_folds_rejects_invalid_fold_without_writing(tmp_path):
    root = _objects_space(tmp_path, [])
    bad = F.Fold(
        fold_id="fold_0011223344556677",
        created_at="2026-01-01T00:00:00+00:00",
        reason="bogus",
        keep={},
        drop=(),
        objects_digest="0" * 64,
    )

    with pytest.raises(StructureError) as excinfo:
        F.write_folds(str(root), "alpha", [bad])

    assert excinfo.value.detail_code == "invalid_folds_manifest"
    assert not (root / "alpha" / "__files__" / "folds.json").exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("fold_id", "bad"),
        ("created_at", ""),
        ("reason", "manual-ish"),
        ("keep", {"not-a-sha": 1}),
        ("keep", {"a" * 64: -1}),
        ("drop", ["not-a-sha"]),
        ("drop", ["a" * 64, "a" * 64]),
    ],
)
def test_write_folds_rejects_each_invalid_field(tmp_path, field, value):
    from dataclasses import replace

    root = _objects_space(tmp_path, [])
    bad = replace(_fold(), **{field: value}, objects_digest="0" * 64)

    with pytest.raises(StructureError) as excinfo:
        F.write_folds(str(root), "alpha", [bad])
    assert excinfo.value.detail_code == "invalid_folds_manifest"
    assert not (root / "alpha" / "__files__" / "folds.json").exists()


def test_write_folds_recomputes_digest(tmp_path):
    root = _objects_space(tmp_path, [])
    fold = F.Fold(
        fold_id="fold_0011223344556677",
        created_at="2026-01-01T00:00:00+00:00",
        reason="manual",
        keep={"c" * 64: 7},
        drop=("b" * 64,),
        objects_digest="0" * 64,  # 调用方伪造值：写入方必须重算
    )

    written = F.write_folds(str(root), "alpha", [fold])

    expected = F.objects_digest({"c" * 64: 7}, ("b" * 64,))
    assert written.entries[0].objects_digest == expected
    assert F.read_folds(str(root), "alpha").entries[0].trusted is True


def test_write_folds_rejects_duplicate_fold_id(tmp_path):
    root = _objects_space(tmp_path, [])
    fold = _fold()
    with pytest.raises(StructureError) as excinfo:
        F.write_folds(str(root), "alpha", [fold, fold])
    assert excinfo.value.detail_code == "invalid_folds_manifest"


# ---------------------------------------------------------------------------
# 6) P3-2：keep 缺失不降级（行为级）
# ---------------------------------------------------------------------------


def test_integrity_missing_but_fold_keep_is_broken(tmp_path):
    root, _sha = _missing_object_space(tmp_path, _fold(keep={"d" * 64: 9}))

    result = B.load_space(str(root), integrity=True)

    assert not result.usable
    alpha = next(p for p in result.integrity["pages"] if p["page_id"] == fsfix.ALPHA_ID)
    assert alpha["state"] == I.BROKEN


# ---------------------------------------------------------------------------
# 7) P3-1：purge 对硬链接对象 fail-closed（写路径审计）
# ---------------------------------------------------------------------------


def test_purge_rejects_hardlinked_object(tmp_path):
    root, sha_orphan, _sha_kept = _gc_space(tmp_path)
    plan = G.scan(str(root), "alpha")
    G.apply(str(root), "alpha", plan.plan_hash)

    target = root / O.object_rel("alpha", sha_orphan)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"elsewhere")
    target.unlink()
    try:
        os.link(victim, target)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")

    with pytest.raises(fsops.PathGuardError) as excinfo:
        G.purge(str(root), "alpha", plan.plan_hash)

    assert excinfo.value.code == fsops.E_HARDLINK_TARGET
    assert target.exists(), "硬链接对象不得被删除"

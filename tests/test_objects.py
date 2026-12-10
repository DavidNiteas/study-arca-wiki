"""`adapters/filesystem/objects.py`：Page 自持对象存储（version-chain M1-A 底座）。

覆盖：两级分片路径、内容寻址校验、同 Page 幂等、流式写入、目录枚举、安全边界，
以及「对象只属于单个 Page」（同 sha 在两个 Page 就是两份字节，零去重）。
"""

from __future__ import annotations

import hashlib
import os
import subprocess

import pytest

from arca_wiki import fsops
from arca_wiki.adapters.filesystem import objects as O

WINDOWS = os.name == "nt"

PAYLOAD = b"object payload\n"
PAYLOAD_SHA = hashlib.sha256(PAYLOAD).hexdigest()


def _space(tmp_path):
    root = tmp_path / "space"
    root.mkdir()
    return root


def _object_path(root, page, sha):
    return root / O.object_rel(page, sha).replace("/", os.sep)


def _junction(link, target) -> bool:
    """建 junction（不需要管理员）；失败返回 False 由用例 skip。"""

    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True, encoding="utf-8", errors="replace",
    )
    return result.returncode == 0


# ---------------------------------------------------------------------------
# 路径与分片
# ---------------------------------------------------------------------------


def test_object_path_is_two_level_shard(tmp_path):
    assert O.object_rel("alpha", PAYLOAD_SHA) == (
        f"alpha/__files__/objects/{PAYLOAD_SHA[:2]}/{PAYLOAD_SHA[2:4]}/{PAYLOAD_SHA}"
    )
    # 根页（page_rel 为空串）落在 Space 根的 __files__/objects 下
    assert O.object_rel("", PAYLOAD_SHA).startswith("__files__/objects/")
    assert O.objects_rel("a/b") == "a/b/__files__/objects"


@pytest.mark.parametrize(
    "bad",
    ["", "xyz", "A" * 64, "0" * 63, "0" * 65, "g" * 64, "0" * 64 + "\n"],
)
def test_invalid_digest_rejected(bad):
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.object_rel("alpha", bad)
    assert excinfo.value.code == fsops.E_PATH_INVALID


@pytest.mark.parametrize("bad_page", ["../escape", "/abs", "C:/abs", "alpha/../beta"])
def test_page_path_escape_rejected(tmp_path, bad_page):
    root = _space(tmp_path)
    with pytest.raises(fsops.PathGuardError):
        O.put(root, bad_page, PAYLOAD)


# ---------------------------------------------------------------------------
# put / get / exists / verify
# ---------------------------------------------------------------------------


def test_put_writes_bytes_at_sharded_path(tmp_path):
    root = _space(tmp_path)
    result = O.put(root, "alpha", PAYLOAD)
    assert result.published is True
    assert result.sha256 == PAYLOAD_SHA
    assert result.size == len(PAYLOAD)
    on_disk = _object_path(root, "alpha", PAYLOAD_SHA)
    assert on_disk.is_file()
    assert on_disk.read_bytes() == PAYLOAD
    assert O.exists(root, "alpha", PAYLOAD_SHA) is True
    assert O.get(root, "alpha", PAYLOAD_SHA) == PAYLOAD


def test_put_same_page_same_sha_is_idempotent_noop(tmp_path):
    root = _space(tmp_path)
    first = O.put(root, "alpha", PAYLOAD)
    second = O.put(root, "alpha", PAYLOAD)
    assert first.published is True
    assert second.published is False
    assert second.sha256 == first.sha256


def test_put_is_scoped_to_one_page_no_dedupe(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    assert O.exists(root, "alpha", PAYLOAD_SHA) is True
    assert O.exists(root, "beta", PAYLOAD_SHA) is False
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.get(root, "beta", PAYLOAD_SHA)
    assert excinfo.value.code == fsops.E_PATH_MISSING
    # 两页各写一份 → 两处字节（零去重，不是硬链接/共享）
    assert O.put(root, "beta", PAYLOAD).published is True
    assert _object_path(root, "alpha", PAYLOAD_SHA).stat().st_ino != (
        _object_path(root, "beta", PAYLOAD_SHA).stat().st_ino
    )


def test_put_rejects_declared_digest_mismatch(tmp_path):
    root = _space(tmp_path)
    wrong = "f" * 64
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.put(root, "alpha", PAYLOAD, sha256=wrong)
    assert excinfo.value.code == O.E_OBJECT_DIGEST_MISMATCH
    # 失败不留残片：对象区里既没有对象，也没有暂存文件
    assert O.inventory(root, "alpha") == ()
    stage = root / "alpha" / "__files__" / "objects"
    if stage.is_dir():
        assert list(stage.iterdir()) == []


def test_get_detects_corrupt_bytes(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    target.write_bytes(b"tampered")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.get(root, "alpha", PAYLOAD_SHA)
    assert excinfo.value.code == O.E_OBJECT_CORRUPT


def test_verify_reports_present_and_missing(tmp_path):
    root = _space(tmp_path)
    missing = O.verify(root, "alpha", PAYLOAD_SHA)
    assert (missing.present, missing.ok, missing.reason) == (False, False, "missing")

    O.put(root, "alpha", PAYLOAD)
    good = O.verify(root, "alpha", PAYLOAD_SHA)
    assert (good.present, good.ok, good.size) == (True, True, len(PAYLOAD))

    _object_path(root, "alpha", PAYLOAD_SHA).write_bytes(b"tampered")
    bad = O.verify(root, "alpha", PAYLOAD_SHA)
    assert (bad.present, bad.ok, bad.reason) == (True, False, "sha_mismatch")


# ---------------------------------------------------------------------------
# probe（写路径语义的「在位」判定）+ overwrite 自愈
# ---------------------------------------------------------------------------


def test_probe_reports_absent_present_and_corrupt(tmp_path):
    root = _space(tmp_path)
    absent = O.probe(root, "alpha", PAYLOAD_SHA)
    assert (absent.present, absent.ok) == (False, False)

    O.put(root, "alpha", PAYLOAD)
    good = O.probe(root, "alpha", PAYLOAD_SHA)
    assert (good.present, good.ok, good.size) == (True, True, len(PAYLOAD))

    target = _object_path(root, "alpha", PAYLOAD_SHA)
    target.write_bytes(b"tampered")
    bad = O.probe(root, "alpha", PAYLOAD_SHA)
    assert (bad.present, bad.ok) == (True, False)
    assert bad.size == len(b"tampered")


def test_probe_rejects_hardlinked_object(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"elsewhere")
    target.unlink()
    try:
        os.link(victim, target)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.probe(root, "alpha", PAYLOAD_SHA)
    assert excinfo.value.code == fsops.E_HARDLINK_TARGET


def test_probe_rejects_directory_at_object_path(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    target.unlink()
    target.mkdir()
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.probe(root, "alpha", PAYLOAD_SHA)
    assert excinfo.value.code == fsops.E_PATH_INVALID


def test_put_overwrite_heals_corrupt_object(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    target.write_bytes(b"tampered")

    # 幂等语义下不会重写（present 即在位）；overwrite 才自愈
    assert O.put(root, "alpha", PAYLOAD, sha256=PAYLOAD_SHA).published is False
    assert target.read_bytes() == b"tampered"

    healed = O.put(root, "alpha", PAYLOAD, sha256=PAYLOAD_SHA, overwrite=True)
    assert healed.published is True
    assert target.read_bytes() == PAYLOAD
    assert O.verify(root, "alpha", PAYLOAD_SHA).ok is True


def test_put_overwrite_still_rejects_hardlinked_target(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"elsewhere")
    target.unlink()
    try:
        os.link(victim, target)
    except OSError:  # pragma: no cover
        pytest.skip("无法创建硬链接")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.put(root, "alpha", PAYLOAD, sha256=PAYLOAD_SHA, overwrite=True)
    assert excinfo.value.code == fsops.E_HARDLINK_TARGET


# ---------------------------------------------------------------------------
# 流式写入
# ---------------------------------------------------------------------------


def test_put_stream_matches_put_for_large_payload(tmp_path):
    import io

    root = _space(tmp_path)
    payload = bytes(range(256)) * 8192  # 2 MiB，跨多个块
    digest = hashlib.sha256(payload).hexdigest()
    result = O.put_stream(root, "alpha", io.BytesIO(payload), chunk=65536)
    assert result.sha256 == digest
    assert result.size == len(payload)
    assert O.get(root, "alpha", digest) == payload


def test_put_stream_declared_digest_mismatch_leaves_no_residue(tmp_path):
    import io

    root = _space(tmp_path)
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.put_stream(root, "alpha", io.BytesIO(PAYLOAD), sha256="0" * 64)
    assert excinfo.value.code == O.E_OBJECT_DIGEST_MISMATCH
    assert O.inventory(root, "alpha") == ()
    objects_dir = root / "alpha" / "__files__" / "objects"
    leftovers = [item.name for item in objects_dir.iterdir() if item.name.startswith(".stage")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# inventory
# ---------------------------------------------------------------------------


def test_inventory_ignores_stage_residue_and_bad_shapes(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    objects_dir = root / "alpha" / "__files__" / "objects"
    staged = objects_dir / ".stage-123-dead"
    staged.write_bytes(b"half")
    wrong_shard = objects_dir / "ab" / "cd" / PAYLOAD_SHA  # 分片与文件名不符
    wrong_shard.parent.mkdir(parents=True)
    wrong_shard.write_bytes(PAYLOAD)

    listed = O.inventory(root, "alpha")
    assert [item.sha256 for item in listed] == [PAYLOAD_SHA]
    assert listed[0].size == len(PAYLOAD)
    assert listed[0].relative == O.object_rel("alpha", PAYLOAD_SHA)


def test_inventory_absent_objects_dir_is_empty(tmp_path):
    root = _space(tmp_path)
    assert O.inventory(root, "alpha") == ()


# ---------------------------------------------------------------------------
# copy_out / 安全边界
# ---------------------------------------------------------------------------


def test_copy_out_writes_verified_bytes_outside_space(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    destination = tmp_path / "export" / "out.bin"
    returned = O.copy_out(root, "alpha", PAYLOAD_SHA, destination)
    assert returned == str(destination)
    assert destination.read_bytes() == PAYLOAD


def test_copy_out_refuses_corrupt_object(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    _object_path(root, "alpha", PAYLOAD_SHA).write_bytes(b"tampered")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.copy_out(root, "alpha", PAYLOAD_SHA, tmp_path / "out.bin")
    assert excinfo.value.code == O.E_OBJECT_CORRUPT
    assert not (tmp_path / "out.bin").exists()


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_objects_dir_as_junction_is_rejected_on_write(tmp_path):
    root = _space(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    objects_dir = root / "alpha" / "__files__" / "objects"
    objects_dir.parent.mkdir(parents=True)
    if not _junction(objects_dir, outside):
        pytest.skip("无法创建 junction")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.put(root, "alpha", PAYLOAD)
    assert excinfo.value.code == fsops.E_PATH_ESCAPE
    assert list(outside.iterdir()) == []  # 一个字节都没写出去


@pytest.mark.skipif(not WINDOWS, reason="junction 是 Windows 语义")
def test_object_file_as_junction_is_rejected_on_write(tmp_path):
    root = _space(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    target.parent.mkdir(parents=True)
    if not _junction(target, outside):
        pytest.skip("无法创建 junction")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.put(root, "alpha", PAYLOAD)
    assert excinfo.value.code == fsops.E_PATH_ESCAPE
    assert list(outside.iterdir()) == []


def test_object_is_hardlink_rejected_on_write(tmp_path):
    root = _space(tmp_path)
    victim = tmp_path / "victim.bin"
    victim.write_bytes(b"elsewhere")
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    target.parent.mkdir(parents=True)
    try:
        os.link(victim, target)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")
    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.put(root, "alpha", PAYLOAD)
    assert excinfo.value.code == fsops.E_HARDLINK_TARGET

# ---------------------------------------------------------------------------
# P3-1：probe 流式读（常量内存），不再整份读回
# ---------------------------------------------------------------------------


def test_probe_does_not_use_full_read_path(tmp_path, monkeypatch):
    """证据一：把全量读入口打挂，probe 仍能工作 → 它没有走 `read_guarded` 的整份读。"""

    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)

    def boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("probe 不应调用 fsops.read_guarded（那是整份读入内存）")

    monkeypatch.setattr(fsops, "read_guarded", boom)
    result = O.probe(root, "alpha", PAYLOAD_SHA)
    assert (result.present, result.ok, result.size) == (True, True, len(PAYLOAD))


def test_probe_streams_with_constant_memory(tmp_path):
    """证据二：16 MiB 对象探测的 Python 分配峰值远小于对象大小（逐块 os.read + 增量哈希）。"""

    import tracemalloc

    root = _space(tmp_path)
    size = 16 * 1024 * 1024
    big = b"x" * size
    digest = hashlib.sha256(big).hexdigest()
    target = _object_path(root, "alpha", digest)
    target.parent.mkdir(parents=True)
    target.write_bytes(big)
    del big

    tracemalloc.start()
    try:
        result = O.probe(root, "alpha", digest)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert (result.present, result.ok) == (True, True)
    assert peak < 4 * 1024 * 1024, f"峰值 {peak} 字节接近对象大小，说明仍在整份读入内存"


def test_measure_reports_actual_sha_for_corrupt_object(tmp_path):
    root = _space(tmp_path)
    O.put(root, "alpha", PAYLOAD)
    _object_path(root, "alpha", PAYLOAD_SHA).write_bytes(b"tampered")

    present, actual, size = O.measure(root, "alpha", PAYLOAD_SHA)
    assert present is True
    assert actual == hashlib.sha256(b"tampered").hexdigest()
    assert size == len(b"tampered")


# ---------------------------------------------------------------------------
# LFS 指针（blob-transport B1）：未拉取不是损坏
# ---------------------------------------------------------------------------


def _lfs_pointer(sha: str = "a" * 64, size: int = 123, *, newline: bytes = b"\n") -> bytes:
    return (
        b"version https://git-lfs.github.com/spec/v1" + newline
        + b"oid sha256:" + sha.encode("ascii") + newline
        + b"size " + str(size).encode("ascii") + newline
    )


def test_is_lfs_pointer_accepts_prefix_crlf_and_whitespace():
    assert O.is_lfs_pointer(_lfs_pointer()) is True
    assert O.is_lfs_pointer(_lfs_pointer(newline=b"\r\n")) is True
    assert O.is_lfs_pointer(b"  \r\n" + _lfs_pointer()) is True
    assert O.is_lfs_pointer(b"\xef\xbb\xbf" + _lfs_pointer()) is True


def test_is_lfs_pointer_rejects_real_and_mid_content():
    assert O.is_lfs_pointer(PAYLOAD) is False
    assert O.is_lfs_pointer(b"") is False
    assert O.is_lfs_pointer(b"x version https://git-lfs.github.com/spec/v1\n") is False
    # 前缀不是完整首行（只近似）也不算
    assert O.is_lfs_pointer(b"version https://git-lfs.github.com/spec/v2\noid sha256:") is False
    # 只有 version 行、没有 oid → 不算指针（收严后的矩阵）
    assert O.is_lfs_pointer(
        b"version https://git-lfs.github.com/spec/v1\n"
    ) is False
    assert O.is_lfs_pointer(
        b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 63 + b"\n"
    ) is False
    # 真实字节恰以 version 开头但没有 oid → 不算指针
    assert O.is_lfs_pointer(
        b"version https://git-lfs.github.com/spec/v1 is just a line in my notes\n"
        b"no oid here\n"
    ) is False
    # oid 落在 1024 字节窗口之外 → 不算指针
    padding = b"x" * (O.LFS_POINTER_PROBE_BYTES + 64)
    assert O.is_lfs_pointer(
        b"version https://git-lfs.github.com/spec/v1\n" + padding + b"\noid sha256:" + b"a" * 64
    ) is False
    # oid 尾边界：65 位及更长 hex 不是合法 oid（不能只看前 64 位）
    assert O.is_lfs_pointer(
        b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"a" * 65 + b"\n"
    ) is False


def _write_pointer(root, sha=PAYLOAD_SHA):
    target = _object_path(root, "alpha", sha)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_lfs_pointer(sha))


def test_pointer_get_and_measure_raise_not_fetched(tmp_path):
    root = _space(tmp_path)
    _write_pointer(root)

    with pytest.raises(fsops.PathGuardError) as get_exc:
        O.get(root, "alpha", PAYLOAD_SHA)
    assert get_exc.value.code == O.E_OBJECT_NOT_FETCHED

    with pytest.raises(fsops.PathGuardError) as measure_exc:
        O.measure(root, "alpha", PAYLOAD_SHA)
    assert measure_exc.value.code == O.E_OBJECT_NOT_FETCHED

    # 判读窗口与 chunk 无关：小 chunk 也能识别指针
    with pytest.raises(fsops.PathGuardError) as small_chunk:
        O.measure(root, "alpha", PAYLOAD_SHA, chunk=8)
    assert small_chunk.value.code == O.E_OBJECT_NOT_FETCHED


def test_pointer_verify_and_probe_report_not_fetched_not_corrupt(tmp_path):
    root = _space(tmp_path)
    _write_pointer(root)

    verified = O.verify(root, "alpha", PAYLOAD_SHA)
    assert (verified.present, verified.ok, verified.reason) == (
        False,
        False,
        O.REASON_NOT_FETCHED,
    )

    probed = O.probe(root, "alpha", PAYLOAD_SHA)
    assert (probed.present, probed.ok, probed.reason) == (
        False,
        False,
        O.REASON_NOT_FETCHED,
    )


def test_pointer_can_be_healed_by_overwrite_put(tmp_path):
    root = _space(tmp_path)
    _write_pointer(root)
    # 幂等快路径会看到「文件在位」而不重写；显式 overwrite 才落地真实字节
    healed = O.put(root, "alpha", PAYLOAD, sha256=PAYLOAD_SHA, overwrite=True)
    assert healed.published is True
    assert O.get(root, "alpha", PAYLOAD_SHA) == PAYLOAD
    assert O.verify(root, "alpha", PAYLOAD_SHA).ok is True


# ---------------------------------------------------------------------------
# 硬链接显式放行（blob-transport B3）：allow_hardlinks
# ---------------------------------------------------------------------------


def _hardlink_alias(root, tmp_path, payload=PAYLOAD):
    """把对象落点改成指向 `tmp_path` 里一份外部文件的硬链接（nlink=2）。"""

    O.put(root, "alpha", payload)
    target = _object_path(root, "alpha", hashlib.sha256(payload).hexdigest())
    victim = tmp_path / "victim.bin"
    victim.write_bytes(payload)
    target.unlink()
    try:
        os.link(victim, target)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")
    assert target.stat().st_nlink > 1
    return target


def test_hardlinked_object_is_rejected_by_default(tmp_path):
    root = _space(tmp_path)
    _hardlink_alias(root, tmp_path)

    with pytest.raises(fsops.PathGuardError) as measure_exc:
        O.measure(root, "alpha", PAYLOAD_SHA)
    assert measure_exc.value.code == fsops.E_HARDLINK_TARGET

    with pytest.raises(fsops.PathGuardError) as get_exc:
        O.get(root, "alpha", PAYLOAD_SHA)
    assert get_exc.value.code == fsops.E_HARDLINK_TARGET

    verified = O.verify(root, "alpha", PAYLOAD_SHA)
    assert (verified.present, verified.ok, verified.reason) == (
        True,
        False,
        "hardlink_target",
    )
    with pytest.raises(fsops.PathGuardError) as probe_exc:
        O.probe(root, "alpha", PAYLOAD_SHA)
    assert probe_exc.value.code == fsops.E_HARDLINK_TARGET


def test_allow_hardlinks_reads_and_verifies_sha(tmp_path):
    root = _space(tmp_path)
    _hardlink_alias(root, tmp_path)

    present, actual, size = O.measure(root, "alpha", PAYLOAD_SHA, allow_hardlinks=True)
    assert (present, actual, size) == (True, PAYLOAD_SHA, len(PAYLOAD))
    assert O.get(root, "alpha", PAYLOAD_SHA, allow_hardlinks=True) == PAYLOAD
    assert O.verify(root, "alpha", PAYLOAD_SHA, allow_hardlinks=True).ok is True
    probed = O.probe(root, "alpha", PAYLOAD_SHA, allow_hardlinks=True)
    assert (probed.present, probed.ok) == (True, True)


def test_allow_hardlinks_still_detects_corrupt_bytes(tmp_path):
    """放行的是 nlink 守卫，不是 sha 校验：共享 inode 被改坏仍判坏。"""

    root = _space(tmp_path)
    target = _hardlink_alias(root, tmp_path)
    target.write_bytes(b"tampered through the link")  # 原位写穿共享 inode

    present, actual, size = O.measure(root, "alpha", PAYLOAD_SHA, allow_hardlinks=True)
    assert present is True
    assert actual != PAYLOAD_SHA
    verified = O.verify(root, "alpha", PAYLOAD_SHA, allow_hardlinks=True)
    assert (verified.present, verified.ok, verified.reason) == (
        True,
        False,
        "sha_mismatch",
    )


def test_put_overwrite_allowed_hardlink_breaks_link(tmp_path):
    """dedup 模式的自愈写走暂存 + os.replace：断链恢复唯一份，不写穿共享 inode。"""

    root = _space(tmp_path)
    target = _hardlink_alias(root, tmp_path)

    healed = O.put(
        root,
        "alpha",
        PAYLOAD,
        sha256=PAYLOAD_SHA,
        overwrite=True,
        allow_hardlinks=True,
    )
    assert healed.published is True
    assert target.read_bytes() == PAYLOAD
    assert target.stat().st_nlink == 1, "覆盖写应断开硬链接"
    assert O.verify(root, "alpha", PAYLOAD_SHA).ok is True


def test_hardlinked_pointer_reports_not_fetched_before_hardlink(tmp_path):
    """P3-2：判定顺序先指针后硬链接——硬链接的未拉取指针应报 not_fetched。"""

    root = _space(tmp_path)
    _write_pointer(root)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    alias = tmp_path / "pointer-alias"
    try:
        os.link(target, alias)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")
    assert target.stat().st_nlink > 1

    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.measure(root, "alpha", PAYLOAD_SHA)
    assert excinfo.value.code == O.E_OBJECT_NOT_FETCHED

    verified = O.verify(root, "alpha", PAYLOAD_SHA)
    assert (verified.present, verified.ok, verified.reason) == (
        False,
        False,
        O.REASON_NOT_FETCHED,
    )


def test_hardlinked_pointer_get_reports_not_fetched(tmp_path):
    """P3-3：`get` 也先指针后硬链接——硬链接的指针不报 hardlink 而是 not_fetched。"""

    root = _space(tmp_path)
    _write_pointer(root)
    target = _object_path(root, "alpha", PAYLOAD_SHA)
    alias = tmp_path / "pointer-alias-get"
    try:
        os.link(target, alias)
    except OSError:  # pragma: no cover - 少数文件系统不支持硬链接
        pytest.skip("无法创建硬链接")
    assert target.stat().st_nlink > 1

    with pytest.raises(fsops.PathGuardError) as excinfo:
        O.get(root, "alpha", PAYLOAD_SHA)
    assert excinfo.value.code == O.E_OBJECT_NOT_FETCHED

    # 真实字节的硬链接仍按违约（回归：不是所有硬链接都被放行）
    real_parent = tmp_path / "real"
    real_parent.mkdir()
    real = _space(real_parent)
    O.put(real, "alpha", PAYLOAD)
    real_target = _object_path(real, "alpha", PAYLOAD_SHA)
    real_alias = tmp_path / "real-alias"
    try:
        os.link(real_target, real_alias)
    except OSError:  # pragma: no cover
        pytest.skip("无法创建硬链接")
    with pytest.raises(fsops.PathGuardError) as hard_exc:
        O.get(real, "alpha", PAYLOAD_SHA)
    assert hard_exc.value.code == fsops.E_HARDLINK_TARGET

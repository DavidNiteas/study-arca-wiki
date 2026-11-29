"""store 的 FS 实现（P1.4）：落位 / 防护集成 / gitignore 联动 / 可重建性。

物理细节集中在这里（`test_cas.py` 只测接口面）；防护用例复用 P1.3 的构造手法
（junction / 硬链接 / 长路径），但断言的是 **store 的对外行为**，不碰内部实现。
"""

from __future__ import annotations

import os
import subprocess

import pytest

from arca_wiki import fsops
from arca_wiki import store as S
from storefix import (
    add_snapshot,
    digest_with_prefix,
    file_bytes,
    make_junction,
    make_store,
    readable_text,
    walk_files,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# 落位
# ---------------------------------------------------------------------------


def test_layout_paths(tmp_path):
    layout = S.StoreLayout.for_space(tmp_path)
    assert layout.wiki_dir.endswith(".wiki")
    assert layout.objects_dir.endswith(os.path.join(".wiki", "objects"))
    assert layout.ledger_path.endswith(os.path.join(".wiki", "ledger.jsonl"))
    assert layout.pins_path.endswith(os.path.join(".wiki", "pins.json"))
    assert layout.trash_dir.endswith(os.path.join(".wiki", "trash"))


def test_object_shard_relative_path(tmp_path):
    digest = "abcdef" + "0" * 58
    assert S.StoreLayout.object_relative(digest) == f"ab/cd/{digest}"


def test_object_lands_in_two_level_shard(tmp_path):
    store = make_store(tmp_path)
    body = b"sharded-object"
    digest = store.cas.put(body)
    path = os.path.join(
        store.layout.objects_dir, *store.layout.object_relative(digest).split("/")
    )
    assert os.path.isfile(path)
    assert file_bytes(path) == body
    assert os.path.basename(os.path.dirname(path)) == digest[2:4]
    assert os.path.basename(os.path.dirname(os.path.dirname(path))) == digest[0:2]


def test_store_only_writes_inside_dotwiki(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    store.pins.add(S.PinTarget(S.TARGET_OBJECT, store.cas.put(b"x")), added_at="2026-01-01")
    add_snapshot(store, "s2")
    stray = [path for path in walk_files(tmp_path) if not path.startswith(".wiki/")]
    assert stray == []


def test_create_is_idempotent(tmp_path):
    store = make_store(tmp_path)
    store.create().create()
    assert os.path.isdir(store.layout.objects_dir)


def test_missing_ledger_and_pins_are_empty(tmp_path):
    store = S.FilesystemStore.open(tmp_path)
    assert store.ledger.read().records == ()
    assert store.pins.load().entries == ()
    assert store.head() is None


# ---------------------------------------------------------------------------
# 账本物理形态
# ---------------------------------------------------------------------------


def test_ledger_is_jsonl_text_with_lf(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    add_snapshot(store, "s2")
    data = file_bytes(store.layout.ledger_path)
    assert b"\r" not in data
    assert data.count(b"\n") == 2
    assert data.endswith(b"\n")


def test_ledger_append_never_rewrites_prefix(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    before = file_bytes(store.layout.ledger_path)
    add_snapshot(store, "s2")
    after = file_bytes(store.layout.ledger_path)
    assert after.startswith(before)


def test_ledger_half_line_repaired_on_next_append(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    with open(store.layout.ledger_path, "ab") as handle:
        handle.write(b'{"seq":2,"kind":"snap')  # 半行（崩溃残留）
    read = store.ledger.read()
    assert read.trailing_partial_bytes > 0
    add_snapshot(store, "s2")
    reread = store.ledger.read()
    assert [record.snap_id for record in reread.records] == ["s1", "s2"]
    assert reread.trailing_partial_bytes == 0
    assert b"snap" in file_bytes(store.layout.ledger_path)  # 新行完整写入
    assert reread.issues == ()


def test_ledger_missing_file_created_on_first_append(tmp_path):
    store = make_store(tmp_path)
    assert not os.path.exists(store.layout.ledger_path)
    add_snapshot(store, "s1")
    assert os.path.isfile(store.layout.ledger_path)


# ---------------------------------------------------------------------------
# 防护集成（P1.3 四段式防护在 store 上仍然生效）
# ---------------------------------------------------------------------------


def test_junction_at_shard_dir_blocks_object_write(tmp_path):
    store = make_store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    shard = os.path.join(store.layout.objects_dir, "ab")
    if not make_junction(shard, outside):
        pytest.skip("无法创建 junction（需要 NTFS）")
    body, digest = digest_with_prefix("ab")
    with pytest.raises(S.CasError) as info:
        store.cas.put(body)
    assert info.value.code == fsops.E_PATH_ESCAPE
    assert list(outside.iterdir()) == []  # 越界写入没有任何效果


def test_junction_at_shard_dir_blocks_object_read(tmp_path):
    store = make_store(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    body, digest = digest_with_prefix("ab")
    with open(outside / digest, "wb") as handle:
        handle.write(body)
    shard = os.path.join(store.layout.objects_dir, "ab")
    if not make_junction(shard, outside):
        pytest.skip("无法创建 junction（需要 NTFS）")
    with pytest.raises(S.CasError):
        store.cas.get(digest)


def test_hardlinked_object_is_not_trusted(tmp_path):
    store = make_store(tmp_path)
    digest = store.cas.put(b"real-bytes")
    target = os.path.join(
        store.layout.objects_dir, *store.layout.object_relative(digest).split("/")
    )
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"other-bytes")
    os.unlink(target)
    try:
        os.link(outside, target)
    except OSError:  # pragma: no cover - 极少数卷不支持
        pytest.skip("无法创建硬链接")
    with pytest.raises(S.CasError) as info:
        store.cas.verify(digest)
    assert info.value.code == "object_corrupt"


def test_long_space_path_roundtrip(tmp_path):
    root = tmp_path
    for index in range(4):
        root = root / (f"segment{index}" + "x" * 34)
    store = S.FilesystemStore.open(root)
    body = b"long-path-object"
    try:
        digest = store.cas.put(body)
        assert len(str(root)) > 200
        assert store.cas.get(digest) == body
        add_snapshot(store, "s1")
        assert store.head().snap_id == "s1"
    finally:
        fsops.remove_tree(str(root))


# ---------------------------------------------------------------------------
# trash（FS）
# ---------------------------------------------------------------------------


def test_trash_layout_and_entries(tmp_path):
    store = make_store(tmp_path)
    blob = store.cas.put(b"orphan")
    store.trash.sink(S.Orphan(digest=blob, size=6))
    day = store.trash.today()
    assert store.trash.entries() == (f"{day}/{blob}",)
    assert store.trash.dates() == (day,)
    assert os.path.isfile(os.path.join(store.layout.trash_dir, day, blob))
    assert not store.cas.exists(blob)


def test_trash_clock_injection_and_purge_by_date(tmp_path):
    store = make_store(tmp_path)
    first = store.cas.put(b"one")
    second = store.cas.put(b"two")
    S.FilesystemTrash(store.layout, clock=lambda: "2026-01-01").sink(
        S.Orphan(digest=first, size=3)
    )
    S.FilesystemTrash(store.layout, clock=lambda: "2026-02-01").sink(
        S.Orphan(digest=second, size=3)
    )
    assert store.trash.dates() == ("2026-01-01", "2026-02-01")
    removed = store.trash.purge("2026-01-01")
    assert removed == (f"2026-01-01/{first}",)
    assert store.trash.dates() == ("2026-02-01",)
    assert store.trash.entries()  # 另一天仍在


def test_trash_rejects_bad_date(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(S.TrashInvalid):
        store.trash.purge("2026-13-99")
    with pytest.raises(S.TrashInvalid):
        store.trash.entries("yesterday")


def test_trash_sink_missing_object_reports(tmp_path):
    store = make_store(tmp_path)
    with pytest.raises(S.GcError):
        store.trash.sink(S.Orphan(digest=S.digest_of(b"ghost"), size=1))


def test_trash_does_not_touch_ledger(tmp_path):
    store = make_store(tmp_path)
    blob = store.cas.put(b"orphan")
    before = file_bytes(store.layout.ledger_path) if os.path.exists(store.layout.ledger_path) else b""
    store.trash.sink(S.Orphan(digest=blob, size=6))
    after = file_bytes(store.layout.ledger_path) if os.path.exists(store.layout.ledger_path) else b""
    assert before == after  # GC 不改账本（历史只追加）


# ---------------------------------------------------------------------------
# 残留（暂存）可见但不自动清
# ---------------------------------------------------------------------------


def test_staging_residue_is_reported_in_inventory(tmp_path):
    store = make_store(tmp_path)
    os.makedirs(store.layout.staging_dir, exist_ok=True)
    leftover = os.path.join(store.layout.staging_dir, ".stage-dead")
    with open(leftover, "wb") as handle:
        handle.write(b"half")
    residue = store.cas.inventory().residue
    assert ".staging/.stage-dead" in residue


def test_pins_staging_residue_is_reported_in_inventory(tmp_path, monkeypatch):
    """D-5(b)：`.wiki/.stage-*`（pins/ledger 原子替换的暂存）也要在清单里可见。"""

    from arca_wiki import fsops

    store = make_store(tmp_path)
    store.pins.add(S.PinTarget(S.TARGET_SNAPSHOT, "s1"), added_at="2026-01-01")

    real_stage = fsops.stage_bytes

    def stage_then_die(*args, **kwargs):
        real_stage(*args, **kwargs)
        raise OSError("simulated crash after staging")

    monkeypatch.setattr(fsops, "stage_bytes", stage_then_die)
    with pytest.raises(OSError):
        store.pins.add(S.PinTarget(S.TARGET_OBJECT, S.digest_of(b"x")), added_at="2026-01-01")
    monkeypatch.undo()

    residue = S.FilesystemStore.open(tmp_path).cas.inventory().residue
    assert any(name.startswith(".stage-") for name in residue), residue


def test_successful_stream_write_leaves_no_staging(tmp_path):
    import io

    store = make_store(tmp_path)
    store.cas.put_stream(io.BytesIO(b"chunked"))
    assert not os.path.isdir(store.layout.staging_dir) or not os.listdir(
        store.layout.staging_dir
    )


# ---------------------------------------------------------------------------
# verify_all
# ---------------------------------------------------------------------------


def test_verify_all_reports_corrupt_object(tmp_path):
    store = make_store(tmp_path)
    good = store.cas.put(b"good")
    bad = store.cas.put(b"bad")
    path = os.path.join(store.layout.objects_dir, *store.layout.object_relative(bad).split("/"))
    with open(path, "wb") as handle:
        handle.write(b"tampered")
    ok, broken = store.cas.verify_all()
    assert good in ok
    assert broken == (bad,)


# ---------------------------------------------------------------------------
# 可重建性（索引可重建的性质；本批不落 SQLite 索引）
# ---------------------------------------------------------------------------


def test_rebuild_index_is_deterministic(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    add_snapshot(store, "s2")
    assert store.rebuild_index().digest() == S.FilesystemStore.open(tmp_path).rebuild_index().digest()


def test_rebuild_index_survives_derived_file_loss(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    before = store.rebuild_index()
    # 派生数据本批不落盘；这里显式验证「就算有人写了一个派生缓存再删掉」也不影响重建
    cache = os.path.join(store.layout.wiki_dir, "index.json")
    with open(cache, "w", encoding="utf-8") as handle:
        handle.write("{}")
    os.unlink(cache)
    after = store.rebuild_index()
    assert after.digest() == before.digest()
    assert after.canonical() == before.canonical()


def test_rebuild_index_from_copied_tree(tmp_path):
    import shutil

    store = make_store(tmp_path / "a")
    add_snapshot(store, "s1")
    store.pins.add(S.PinTarget(S.TARGET_OBJECT, store.cas.put(b"x")), added_at="2026-01-01")
    shutil.copytree(store.layout.wiki_dir, str(tmp_path / "b" / ".wiki"))
    copied = S.FilesystemStore.open(tmp_path / "b")
    assert copied.rebuild_index().digest() == store.rebuild_index().digest()


def test_rebuild_index_ignores_byte_domain_junk(tmp_path):
    """派生索引只依赖「账本 + pins + 对象清单」：trash / 暂存残留的增删不改变它。"""

    import shutil

    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    before = store.rebuild_index().digest()
    os.makedirs(store.layout.staging_dir, exist_ok=True)
    with open(os.path.join(store.layout.staging_dir, ".stage-junk"), "wb") as handle:
        handle.write(b"junk")
    os.makedirs(os.path.join(store.layout.trash_dir, "2026-01-01"), exist_ok=True)
    with open(os.path.join(store.layout.trash_dir, "2026-01-01", "x"), "wb") as handle:
        handle.write(b"trash")
    after_junk = store.rebuild_index().digest()
    shutil.rmtree(os.path.join(store.layout.trash_dir, "2026-01-01"))
    os.unlink(os.path.join(store.layout.staging_dir, ".stage-junk"))
    assert store.rebuild_index().digest() == before == after_junk


def test_rebuild_index_reflects_full_logical_state(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    add_snapshot(store, "s2")
    store.ledger.append_compress(from_seq=1, to_seq=1, folded_into="s2")
    index = store.rebuild_index()
    assert index.head_snap == "s2"
    assert index.active == ("s2",)
    assert index.folded == ("s1",)
    assert index.compressions == 1
    assert index.ledger_records == 3
    assert [entry["snap_id"] for entry in index.chain] == ["s2"]


# ---------------------------------------------------------------------------
# gitignore 联动（防漂移）
# ---------------------------------------------------------------------------


def test_gitignore_ignores_byte_domain_only():
    text = readable_text(os.path.join(REPO, ".gitignore"))
    lines = {line.strip() for line in text.splitlines()}
    assert ".wiki/objects/" in lines
    assert ".wiki/trash/" in lines
    assert ".wiki/ledger.jsonl" not in lines
    assert ".wiki/pins.json" not in lines


def test_git_check_ignore_matches_byte_domain():
    paths = [
        ".wiki/objects/ab/cd/deadbeef",
        ".wiki/trash/2026-01-01/deadbeef",
        ".wiki/.stage-1-abcdef",
        ".wiki/ledger.jsonl",
        ".wiki/pins.json",
    ]
    result = subprocess.run(
        ["git", "check-ignore", "--stdin"],
        input=("\n".join(paths) + "\n").encode("utf-8"),
        capture_output=True,
        cwd=REPO,
    )
    if result.returncode not in (0, 1):  # pragma: no cover - 没有 git 的环境
        pytest.skip("git 不可用")
    ignored = {line.strip() for line in result.stdout.decode("utf-8").splitlines() if line.strip()}
    assert ".wiki/objects/ab/cd/deadbeef" in ignored
    assert ".wiki/trash/2026-01-01/deadbeef" in ignored
    assert ".wiki/.stage-1-abcdef" in ignored
    assert ".wiki/ledger.jsonl" not in ignored
    assert ".wiki/pins.json" not in ignored


# ---------------------------------------------------------------------------
# P1.6 前置清偿 · D-13：CAS 读侧流式 copy_out（正常 / 大文件分块 / 越界目标拒）
# ---------------------------------------------------------------------------


def test_copy_out_writes_object_bytes_to_target(tmp_path):
    store = make_store(tmp_path)
    body = b"copy me\n" * 3
    digest = store.cas.put(body)
    target = tmp_path / "out" / "copy.bin"
    target.parent.mkdir()

    written = store.cas.copy_out(digest, str(target))

    assert written == len(body)
    assert file_bytes(target) == body


def test_copy_out_streams_large_object_without_whole_file_get(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    body = b"0123456789abcdef" * (128 * 1024)  # 2 MiB
    digest = store.cas.put(body)
    target = tmp_path / "big.bin"

    def boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("copy_out 不得整块调用 get()（读侧必须流式）")

    monkeypatch.setattr(S.FilesystemCas, "get", boom)

    written = store.cas.copy_out(digest, str(target), chunk_size=4096)

    assert written == len(body)
    assert file_bytes(target) == body


def test_copy_out_rejects_target_in_managed_byte_domain(tmp_path):
    store = make_store(tmp_path)
    digest = store.cas.put(b"payload")
    inside = os.path.join(store.layout.objects_dir, "smuggled.bin")

    with pytest.raises(S.CasError) as info:
        store.cas.copy_out(digest, inside)
    assert info.value.code == "object_write_failed"
    assert not os.path.exists(inside)

    with pytest.raises(S.CasError):
        store.cas.copy_out(digest, str(tmp_path / "missing-parent" / "x.bin"))


@pytest.mark.skipif(os.name != "nt", reason="大小写不敏感是 Windows 卷语义；POSIX 下是不同目录")
def test_copy_out_rejects_case_variant_managed_target(tmp_path):
    """P2-D：受管域比较必须 normcase 规范化，否则 `.wiki\\OBJECTS\\x` 能绕过检查。"""

    store = make_store(tmp_path)
    digest = store.cas.put(b"payload")
    variant_dir = os.path.join(str(tmp_path), ".wiki", "OBJECTS")
    os.makedirs(variant_dir, exist_ok=True)  # Windows 下与 objects/ 是同一目录
    variant = os.path.join(variant_dir, "smuggled.json")

    with pytest.raises(S.CasError) as info:
        store.cas.copy_out(digest, variant)

    assert info.value.code == "object_write_failed"
    assert "受管字节域" in info.value.message
    assert not os.path.exists(variant)

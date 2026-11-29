"""崩溃安全（P1.4 核心价值）：**注入 → 重启 → 状态必须可判定**。

每种注入都在一个明确的可注入点上发生，注入后**新建 store 对象**（模拟进程重启），
断言状态只能是「旧版 / 新版」二者之一，而不是半吊子：

| # | 注入点 | 重启后必须成立 |
|---|---|---|
| 1 | 账本追加一半（`append_bytes` 只写一半后抛） | 半行不生效：前 N 条有效，尾段计入 partial |
| 2 | 账本写完整行后、返回前抛 | 该行**生效**（写落在盘上），重放同号会被判重复 |
| 3 | 直接往账本尾部塞半行字节 | 读侧跳过 + 报 `ledger_half_line`；下次追加前截掉 |
| 4 | 对象发布前抛（`publish_staged`） | 对象不存在、无暂存残渣；`get` = `object_missing` |
| 5 | 对象流式写入中途断（流抛错） | 同上（`put_stream` 不落半文件） |
| 6 | 对象最终路径上是半文件（外部非原子写） | `verify` = `object_corrupt`，`get(verify=True)` 同 |
| 7 | pins 原子替换被中断（`publish_staged` 抛） | pins 文件仍是旧版（或不存在），无半截 JSON |
| 8 | trash 移动到一半失败 | 已移动的在 trash、未移动的仍在池中；旧 plan 失效 |

崩溃语义的**边界**（如实写在 `docs/store-crash-semantics.md`）：不做目录 `fsync`，
所以「目录项掉电持久」不在承诺内；承诺的是文件内容 fsync + `os.replace` 原子可见。
"""

from __future__ import annotations

import io
import os

import pytest

from arca_wiki import fsops
from arca_wiki import store as S
from storefix import (
    DAY,
    MemoryTrash,
    RootScenario,
    add_snapshot,
    file_bytes,
    make_store,
    remove_object,
    scanner,
)


# ---------------------------------------------------------------------------
# 账本
# ---------------------------------------------------------------------------


def test_crash_mid_append_leaves_no_half_record(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")

    real = fsops.append_bytes

    def half_then_crash(path, data):
        real(path, data[: len(data) // 2])
        raise OSError("simulated crash mid-append")

    monkeypatch.setattr(fsops, "append_bytes", half_then_crash)
    with pytest.raises(OSError):
        add_snapshot(store, "s2")
    monkeypatch.setattr(fsops, "append_bytes", real)

    restarted = S.FilesystemStore.open(tmp_path)  # ← 进程重启
    read = restarted.ledger.read()
    assert [record.snap_id for record in read.records] == ["s1"]
    assert read.trailing_partial_bytes > 0
    assert not any(isinstance(record, S.SnapshotRecord) and record.snap_id == "s2" for record in read.records)
    assert read.head_seq == 1


def test_crash_after_complete_append_keeps_record(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")

    real = fsops.append_bytes

    def write_then_crash(path, data):
        real(path, data)
        raise OSError("simulated crash after write, before ack")

    monkeypatch.setattr(fsops, "append_bytes", write_then_crash)
    with pytest.raises(OSError):
        add_snapshot(store, "s2")
    monkeypatch.setattr(fsops, "append_bytes", real)

    restarted = S.FilesystemStore.open(tmp_path)
    read = restarted.ledger.read()
    assert [record.snap_id for record in read.records] == ["s1", "s2"]
    assert read.trailing_partial_bytes == 0
    # 重放同号必须被拒：调用方靠「读账本」判定到底是旧版还是新版
    with pytest.raises(S.LedgerRejected) as info:
        add_snapshot(restarted, "s2")
    assert info.value.code == "ledger_duplicate_snapshot"


def test_half_line_tail_is_repaired_before_next_append(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    with open(store.layout.ledger_path, "ab") as handle:
        handle.write(b'{"seq":2,"kind":"snap')  # 崩溃残留的半行

    restarted = S.FilesystemStore.open(tmp_path)
    assert restarted.ledger.read().trailing_partial_bytes == len(b'{"seq":2,"kind":"snap')
    add_snapshot(restarted, "s2")

    final = S.FilesystemStore.open(tmp_path)
    read = final.ledger.read()
    assert [record.snap_id for record in read.records] == ["s1", "s2"]
    assert read.trailing_partial_bytes == 0
    assert read.issues == ()
    # 半行被截掉，而不是被拼进新行
    assert b'"seq":2,"kind":"snap{"' not in file_bytes(final.layout.ledger_path)


def test_crash_does_not_lose_earlier_objects_from_protection(tmp_path):
    store = make_store(tmp_path)
    record, digests = add_snapshot(store, "s1")
    digest = next(iter(digests))
    with open(store.layout.ledger_path, "ab") as handle:
        handle.write(b'{"seq":2,"kind":"snap')

    restarted = S.FilesystemStore.open(tmp_path)
    plan = scanner(restarted).scan()
    assert digest not in {orphan.digest for orphan in plan.orphans}
    assert any(problem.startswith("ledger:ledger_half_line") for problem in plan.problems)


def test_complete_line_without_newline_blocks_append(tmp_path):
    """D-3：尾段是**完整记录**只是缺换行 → 不改账本字节，拒绝追加并要求人工确认。"""

    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    add_snapshot(store, "s2")
    raw = file_bytes(store.layout.ledger_path)
    assert raw.endswith(b"\n")
    with open(store.layout.ledger_path, "wb") as handle:
        handle.write(raw[:-1])  # 去掉最后一个换行：s2 那行悬空（完整但未提交）

    restarted = S.FilesystemStore.open(tmp_path)
    read = restarted.ledger.read()
    assert [issue.code for issue in read.issues] == ["ledger_uncommitted_line"]
    assert [record.snap_id for record in read.records] == ["s1"]
    before = file_bytes(restarted.layout.ledger_path)
    with pytest.raises(S.LedgerRejected) as info:
        add_snapshot(restarted, "s3")
    assert info.value.code == "ledger_uncommitted_line"
    assert file_bytes(restarted.layout.ledger_path) == before  # 字节一个都没动


# ---------------------------------------------------------------------------
# 对象
# ---------------------------------------------------------------------------


def test_crash_before_object_publish_leaves_no_object(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    body = b"object-that-never-lands"

    def boom(*_args, **_kwargs):
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(fsops, "publish_staged", boom)
    with pytest.raises(OSError):
        store.cas.put(body)
    monkeypatch.undo()

    restarted = S.FilesystemStore.open(tmp_path)
    digest = S.digest_of(body)
    assert restarted.cas.inventory().objects == {}
    assert restarted.cas.inventory().residue == ()
    with pytest.raises(S.ObjectMissing):
        restarted.cas.get(digest)


def test_crash_during_stream_write_leaves_no_object(tmp_path):
    store = make_store(tmp_path)
    body = b"x" * 5000

    class Broken(io.BytesIO):
        def read(self, size: int = -1) -> bytes:
            chunk = super().read(1024)
            if self.tell() >= 2048:
                raise OSError("simulated stream failure")
            return chunk

    with pytest.raises(OSError):
        store.cas.put_stream(Broken(body))

    restarted = S.FilesystemStore.open(tmp_path)
    assert restarted.cas.inventory().objects == {}
    staging = restarted.layout.staging_dir
    assert not os.path.isdir(staging) or not os.listdir(staging)


def test_half_written_object_is_detected_as_corrupt(tmp_path):
    store = make_store(tmp_path)
    body = b"full-bytes"
    digest = store.cas.put(body)
    path = os.path.join(store.layout.objects_dir, *store.layout.object_relative(digest).split("/"))
    with open(path, "wb") as handle:
        handle.write(body[:4])  # 非原子写入者的半文件

    restarted = S.FilesystemStore.open(tmp_path)
    assert restarted.cas.size(digest) == 4
    with pytest.raises(S.CasError) as info:
        restarted.cas.verify(digest)
    assert info.value.code == "object_corrupt"
    with pytest.raises(S.CasError):
        restarted.cas.get(digest)
    assert restarted.cas.get(digest, verify=False) == body[:4]
    ok, broken = restarted.cas.verify_all()
    assert broken == (digest,)


def test_object_missing_after_crash_is_not_resurrected(tmp_path):
    store = make_store(tmp_path)
    record, digests = add_snapshot(store, "s1")
    digest = next(iter(digests))
    remove_object(store, digest)  # 模拟外部删除/trash 已搬走

    restarted = S.FilesystemStore.open(tmp_path)
    with pytest.raises(S.ObjectMissing):
        restarted.cas.get(digest)
    plan = scanner(restarted).scan()
    assert plan.missing == (digest,)
    assert digest not in {orphan.digest for orphan in plan.orphans}


# ---------------------------------------------------------------------------
# pins
# ---------------------------------------------------------------------------


def test_crash_during_pin_replace_keeps_old_file(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.pins.add(S.PinTarget(S.TARGET_SNAPSHOT, "keep-me"), added_at=DAY)
    before = file_bytes(store.layout.pins_path)

    def boom(*_args, **_kwargs):
        raise OSError("simulated crash before replace")

    monkeypatch.setattr(fsops, "publish_staged", boom)
    with pytest.raises(OSError):
        store.pins.add(S.PinTarget(S.TARGET_OBJECT, S.digest_of(b"new")), added_at=DAY)
    monkeypatch.undo()

    restarted = S.FilesystemStore.open(tmp_path)
    assert file_bytes(restarted.layout.pins_path) == before
    assert restarted.pins.load().snapshot_ids() == {"keep-me"}
    assert restarted.pins.load().object_digests() == frozenset()
    # 中断不留半截 JSON：能正常解析，且旧版可继续演进
    restarted.pins.add(S.PinTarget(S.TARGET_OBJECT, S.digest_of(b"new")), added_at=DAY)
    assert restarted.pins.load().object_digests() == {S.digest_of(b"new")}


def test_pins_staging_leftover_does_not_corrupt_table(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.pins.add(S.PinTarget(S.TARGET_SNAPSHOT, "s1"), added_at=DAY)

    real = fsops.stage_bytes

    def stage_then_die(*args, **kwargs):
        real(*args, **kwargs)  # 暂存写成功……
        raise OSError("simulated crash after staging")

    monkeypatch.setattr(fsops, "stage_bytes", stage_then_die)
    with pytest.raises(OSError):
        store.pins.add(S.PinTarget(S.TARGET_OBJECT, S.digest_of(b"x")), added_at=DAY)
    monkeypatch.undo()

    restarted = S.FilesystemStore.open(tmp_path)
    assert restarted.pins.load().snapshot_ids() == {"s1"}  # 表没被半个写入污染


# ---------------------------------------------------------------------------
# GC / trash
# ---------------------------------------------------------------------------


def test_crash_during_apply_leaves_determinable_state(tmp_path):
    store = make_store(tmp_path)
    scenario = RootScenario(store)
    orphans = sorted(orphan.digest for orphan in scanner(store).scan().orphans)
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest), fail_on=orphans[1])
    plan_hash = scanner(store, trash).scan().hash
    with pytest.raises(S.GcApplyIncomplete):
        scanner(store, trash).apply(plan_hash)

    restarted = S.FilesystemStore.open(tmp_path)
    left = restarted.cas.inventory().objects
    assert orphans[0] not in left  # 已进 trash
    assert orphans[1] in left  # 未动
    assert set(trash.entries()) == {f"{DAY}/{orphans[0]}"}
    # 旧计划已失效（状态变了），重新 scan 才允许继续
    with pytest.raises(S.PlanStale):
        scanner(restarted, trash).apply(plan_hash)
    new_plan = scanner(restarted, trash).scan()
    assert [orphan.digest for orphan in new_plan.orphans] == [orphans[1]]


def test_apply_after_restart_uses_fresh_state(tmp_path):
    store = make_store(tmp_path)
    store.cas.put(b"orphan-one")
    plan = scanner(store).scan()
    restarted = S.FilesystemStore.open(tmp_path)
    result = scanner(restarted, MemoryTrash(remove=lambda digest: remove_object(restarted, digest))).apply(
        plan.hash
    )
    assert len(result.moved) == 1


def test_write_side_validation_never_leaves_bad_line(tmp_path):
    """坏字段必须在**落盘前**拒绝：否则读侧跳过 = 静默丢一次快照。"""

    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    before = file_bytes(store.layout.ledger_path)
    payload = S.RecoveryPayload(snapshot_document=S.digest_of(b"doc"), objects=())
    for kwargs in (
        {"snap_id": "bad id"},
        {"snap_id": "s2", "label": "x" * 500},
        {"snap_id": "s2", "trigger": "y" * 500},
    ):
        with pytest.raises(S.LedgerRejected):
            store.ledger.append_snapshot(
                snap_id=kwargs.get("snap_id", "s2"),
                label=kwargs.get("label", "s2"),
                trigger=kwargs.get("trigger", "manual"),
                semantic_hash=payload.snapshot_document,
                recovery_payload=payload,
            )
    with pytest.raises(S.LedgerRejected):
        store.ledger.append_pin_event(action="merge", target_kind="object", target_id=payload.snapshot_document)
    assert file_bytes(store.layout.ledger_path) == before
    assert store.ledger.read().issues == ()


# ---------------------------------------------------------------------------
# 重启不变式（三件套各自的机器可判定形状）
# ---------------------------------------------------------------------------


def test_restart_invariant_triplet(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    body = b"blob-for-s2"
    payload = S.RecoveryPayload(snapshot_document=store.cas.put(body), objects=())
    store.ledger.append_snapshot(
        snap_id="s2",
        label="s2",
        trigger="manual",
        semantic_hash=payload.snapshot_document,
        recovery_payload=payload,
    )

    restarted = S.FilesystemStore.open(tmp_path)
    # 账本：记录序列 + head 可判定
    assert [record.snap_id for record in restarted.ledger.read().records] == ["s1", "s2"]
    assert restarted.head().snap_id == "s2"
    # CAS：清单与引用一致（没有「引用在、对象不在」的缺口）
    plan = scanner(restarted).scan()
    assert plan.missing == ()
    # pins：空表可读
    assert restarted.pins.load().entries == ()

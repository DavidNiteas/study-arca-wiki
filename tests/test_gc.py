"""GC（P1.4）：四类根的**显式枚举**、孤儿判定、plan-hash 绑定、trash 流转。

本文件的中心是 `RootScenario`（`storefix.py`）：一张状态图让四类根**各自独立**保护
一个对象，并留下两个孤儿。任何一类根被实现漏掉，对应那条用例必红。
"""

from __future__ import annotations

import pytest

from arca_wiki import store as S
from storefix import (
    DAY,
    MemoryTrash,
    RootScenario,
    add_snapshot,
    make_store,
    pin_object,
    remove_object,
    scanner,
)


@pytest.fixture()
def store(tmp_path) -> S.FilesystemStore:
    return make_store(tmp_path)


@pytest.fixture()
def scenario(store) -> RootScenario:
    return RootScenario(store)


# ---------------------------------------------------------------------------
# 口径（改这里 = 改设计，必须同步 01 §2.4）
# ---------------------------------------------------------------------------


def test_root_kind_table_matches_design():
    """四类根 = 活跃账本引用 ∪ pin 快照 ∪ pin 对象 ∪ 压缩终态（01 §2.4）。"""

    assert S.GC_ROOT_KINDS == (
        "ledger_active",
        "pin_snapshot",
        "pin_object",
        "compress_terminal",
    )


def test_gc_roots_docstring_requires_design_sync():
    doc = S.gc_roots.__doc__ or ""
    assert "01-目标与设计.md" in doc and "§2.4" in doc
    assert "tests/test_gc.py" in doc


def test_canonical_json_is_sorted_and_compact():
    assert S.canonical_json({"b": 1, "a": [2, {"d": 3, "c": 4}]}) == '{"a":[2,{"c":4,"d":3}],"b":1}'


def test_canonical_json_rejects_float():
    with pytest.raises(S.GcError):
        S.canonical_json({"x": 1.5})


# ---------------------------------------------------------------------------
# 四类根：每类一条独立保护用例
# ---------------------------------------------------------------------------


def test_scenario_1_active_chain_protects(scenario: RootScenario):
    roots = S.gc_roots(scenario.store.view, scenario.store.pins.load())
    assert roots.kinds_of(scenario.E) == ("ledger_active",)
    assert scenario.E in roots.digests


def test_scenario_2_pin_snapshot_protects_folded_snapshot(scenario: RootScenario):
    roots = S.gc_roots(scenario.store.view, scenario.store.pins.load())
    assert roots.kinds_of(scenario.B) == ("pin_snapshot",)
    assert scenario.store.view.state_of("s2") == "folded"  # pin 不看活跃性


def test_scenario_3_pin_object_protects_direct_object(scenario: RootScenario):
    roots = S.gc_roots(scenario.store.view, scenario.store.pins.load())
    assert roots.kinds_of(scenario.X) == ("pin_object",)
    assert S.chain_view(scenario.store.read()).references().get(scenario.X) is None


def test_scenario_4_compress_terminal_protects_old_terminal(scenario: RootScenario):
    roots = S.gc_roots(scenario.store.view, scenario.store.pins.load())
    assert scenario.store.view.state_of("s3") == "folded"  # 老终态已被后续压缩折叠
    assert roots.kinds_of(scenario.C) == ("compress_terminal",)


def test_scenario_root_counts(scenario: RootScenario):
    plan = scanner(scenario.store).scan()
    # 每条快照只引 1 个摘要（snapshot_document），因此每类根计数都是 1
    assert plan.roots_by_kind == {
        "ledger_active": 2,  # s5(terminal)+s6 两个活跃快照的文档摘要
        "pin_snapshot": 1,
        "pin_object": 1,
        "compress_terminal": 2,  # s3 老终态 + s5 当前终态
    }
    assert plan.protected_count == len(S.gc_roots(scenario.store.view, scenario.store.pins.load()).digests)


# ---------------------------------------------------------------------------
# 孤儿判定
# ---------------------------------------------------------------------------


def test_scenario_compress_creates_orphan_candidates(scenario: RootScenario):
    plan = scanner(scenario.store).scan()
    orphans = {orphan.digest: orphan for orphan in plan.orphans}
    assert set(orphans) == {scenario.A, scenario.D}
    assert orphans[scenario.A].reason == "folded_range"
    assert orphans[scenario.A].last_referenced_seq == 1
    assert orphans[scenario.D].reason == "folded_range"
    assert orphans[scenario.D].last_referenced_seq == 4


def test_unreferenced_object_is_orphan(store):
    blob = store.cas.put(b"never-referenced")
    plan = scanner(store).scan()
    orphan = next(item for item in plan.orphans if item.digest == blob)
    assert orphan.reason == "unreferenced"
    assert orphan.last_referenced_seq is None
    assert orphan.size == len(b"never-referenced")


def test_orphans_are_sorted_by_digest(scenario: RootScenario):
    plan = scanner(scenario.store).scan()
    assert [orphan.digest for orphan in plan.orphans] == sorted(
        orphan.digest for orphan in plan.orphans
    )


def test_scan_is_deterministic(scenario: RootScenario):
    first = scanner(scenario.store).scan()
    second = scanner(scenario.store).scan()
    assert first.hash == second.hash
    assert first.canonical() == second.canonical()


def test_scan_has_no_side_effects(scenario: RootScenario):
    before = sorted(scenario.store.cas.inventory().objects)
    scanner(scenario.store).scan()
    assert sorted(scenario.store.cas.inventory().objects) == before
    assert scenario.store.trash.entries() == ()


def test_plan_hash_changes_when_object_added(scenario: RootScenario):
    before = scanner(scenario.store).scan().hash
    scenario.store.cas.put(b"new-blob")
    assert scanner(scenario.store).scan().hash != before


def test_plan_hash_changes_when_protection_changes(scenario: RootScenario):
    before = scanner(scenario.store).scan()
    pin_object(scenario.store, scenario.A)  # 把一个孤儿 pin 起来
    after = scanner(scenario.store).scan()
    assert after.hash != before.hash
    assert scenario.A not in {orphan.digest for orphan in after.orphans}


def test_plan_reports_residue_without_reclaiming_it(store):
    import os

    stray = os.path.join(store.layout.objects_dir, "stray.bin")
    with open(stray, "wb") as handle:
        handle.write(b"stray")
    plan = scanner(store).scan()
    assert "stray.bin" in plan.residue
    result = scanner(store).apply(plan.hash)
    assert result.moved == ()
    assert os.path.exists(stray), "残留只报告，不自动删"


def test_plan_reports_missing_referenced_object(store):
    record, digests = add_snapshot(store, "s1")
    digest = next(iter(digests))
    _remove_object(store, digest)
    plan = scanner(store).scan()
    assert plan.missing == (digest,)
    assert f"missing_object:{digest}" in plan.problems
    assert digest not in {orphan.digest for orphan in plan.orphans}


def test_missing_pin_target_reported_not_fatal(store):
    store.pins.add(S.PinTarget(S.TARGET_SNAPSHOT, "ghost"), added_at=DAY)
    plan = scanner(store).scan()
    assert "pin_snapshot_missing:ghost" in plan.problems


# ---------------------------------------------------------------------------
# plan-hash 绑定（防「看旧报告删新状态」）
# ---------------------------------------------------------------------------


def test_apply_rejects_stale_plan(scenario: RootScenario):
    plan = scanner(scenario.store).scan()
    scenario.store.cas.put(b"appears-after-scan")
    with pytest.raises(S.PlanStale) as info:
        scanner(scenario.store).apply(plan.hash)
    assert info.value.code == "gc_plan_stale"
    assert scenario.store.trash.entries() == ()  # 什么都没动
    assert scenario.store.cas.exists(scenario.A)


def test_apply_rejects_when_plan_has_problems(tmp_path):
    """D-2：计划里带账本诊断（这里是半行）→ 默认拒绝，一个对象都不动。"""

    store = make_store(tmp_path)
    blob = store.cas.put(b"orphan-blob")
    with open(store.layout.ledger_path, "ab") as handle:
        handle.write(b'{"seq":1,"kind":"snap')
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    plan = scanner(store, trash).scan()
    assert any(problem.startswith("ledger:ledger_half_line") for problem in plan.problems)
    with pytest.raises(S.GcError) as info:
        scanner(store, trash).apply(plan.hash)
    assert info.value.code == "gc_plan_problems"
    assert store.cas.exists(blob)
    assert trash.entries() == ()


def test_apply_can_proceed_with_problems_when_explicitly_allowed(tmp_path):
    """`allow_problems=True` = 操作者显式承担「账本有诊断时仍然回收」的风险。"""

    store = make_store(tmp_path)
    blob = store.cas.put(b"orphan-blob")
    with open(store.layout.ledger_path, "ab") as handle:
        handle.write(b'{"seq":1,"kind":"snap')
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    plan = scanner(store, trash).scan()
    result = scanner(store, trash).apply(plan.hash, allow_problems=True)
    assert blob in result.digests
    assert not store.cas.exists(blob)


def test_apply_rejects_after_pin_changes(scenario: RootScenario):
    plan = scanner(scenario.store).scan()
    pin_object(scenario.store, scenario.A)
    with pytest.raises(S.PlanStale):
        scanner(scenario.store).apply(plan.hash)
    assert scenario.store.cas.exists(scenario.A)


def test_apply_twice_with_same_hash_rejected(scenario: RootScenario):
    store = scenario.store
    plan = scanner(store).scan()
    scanner(store).apply(plan.hash)
    with pytest.raises(S.PlanStale):
        scanner(store).apply(plan.hash)


# ---------------------------------------------------------------------------
# apply / trash / purge
# ---------------------------------------------------------------------------


def test_apply_moves_orphans_to_trash(scenario: RootScenario):
    store = scenario.store
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    plan = scanner(store, trash).scan()
    result = scanner(store, trash).apply(plan.hash)
    assert set(result.digests) == {scenario.A, scenario.D}
    assert not store.cas.exists(scenario.A)
    assert not store.cas.exists(scenario.D)
    assert set(trash.entries()) == {f"{DAY}/{scenario.A}", f"{DAY}/{scenario.D}"}


def test_apply_reports_bytes_freed(scenario: RootScenario):
    store = scenario.store
    sizes = {orphan.digest: orphan.size for orphan in scanner(store).scan().orphans}
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    result = scanner(store, trash).apply(scanner(store, trash).scan().hash)
    assert result.bytes_freed == sum(sizes.values())


def test_apply_keeps_protected_objects(scenario: RootScenario):
    store = scenario.store
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    scanner(store, trash).apply(scanner(store, trash).scan().hash)
    for digest in (scenario.B, scenario.C, scenario.E, scenario.X):
        assert store.cas.exists(digest)


def test_apply_with_nothing_orphaned_moves_nothing(store):
    add_snapshot(store, "s1")
    trash = MemoryTrash()
    plan = scanner(store, trash).scan()
    result = scanner(store, trash).apply(plan.hash)
    assert result.moved == ()
    assert trash.entries() == ()


def test_apply_incomplete_reports_moved_prefix(scenario: RootScenario):
    store = scenario.store
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    plan = scanner(store, trash).scan()
    second = sorted(orphan.digest for orphan in plan.orphans)[1]
    trash.fail_on = second
    with pytest.raises(S.GcApplyIncomplete) as info:
        scanner(store, trash).apply(plan.hash)
    assert len(info.value.moved) == 1
    assert info.value.failed.digest == second
    # 已移动的在 trash，未移动的仍在池中——状态可判定
    assert store.cas.exists(second)
    assert len(trash.entries()) == 1


def test_purge_removes_trash_entries(scenario: RootScenario):
    store = scenario.store
    trash = MemoryTrash(remove=lambda digest: remove_object(store, digest))
    scanner(store, trash).apply(scanner(store, trash).scan().hash)
    removed = scanner(store, trash).purge(DAY)
    assert set(removed) == {f"{DAY}/{scenario.A}", f"{DAY}/{scenario.D}"}
    assert trash.entries() == ()


def test_trash_retention_is_caller_decided():
    dates = ["2026-01-01", "2026-01-20", "2026-03-01", "not-a-date"]
    assert S.expired_dates(dates, today="2026-03-10") == ("2026-01-01", "2026-01-20")
    assert S.TRASH_RETENTION_DAYS == 30


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _remove_object(store, digest: str) -> None:
    import os

    path = os.path.join(store.layout.objects_dir, *store.layout.object_relative(digest).split("/"))
    os.unlink(path)

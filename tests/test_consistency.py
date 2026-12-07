"""`adapters/filesystem/consistency.py`：读取一致性等级与读/写窗口骨架（契约 §12.3）。

判定的核心是「**不自己猜**」：`mixed` 是默认，`observed` 需要三件事同时成立
（调用方声明独占窗口 + 指纹未变 + 无受管写入），`atomic` 本后端恒不支持。
"""

from __future__ import annotations

import os

import pytest

import fsfix
from arca_wiki.adapters.filesystem import backend as B
from arca_wiki.adapters.filesystem import consistency as C
from arca_wiki.core.errors import CommandRejected


def _space(tmp_path):
    return fsfix.make_space(tmp_path)


def _tracker(root, *, trusted=False):
    return C.ConsistencyTracker(str(root), trusted_window=trusted)


# ---------------------------------------------------------------------------
# 能力声明
# ---------------------------------------------------------------------------


def test_atomic_is_declared_unsupported():
    assert C.CONSISTENCY_CAPABILITY["atomic"] is False


def test_observed_is_declared_conditional():
    assert C.CONSISTENCY_CAPABILITY["observed"] == "conditional"


def test_mixed_is_declared_available():
    assert C.CONSISTENCY_CAPABILITY["mixed"] is True


def test_levels_tuple_matches_contract_vocabulary():
    assert C.LEVELS == ("atomic", "observed", "mixed")


# ---------------------------------------------------------------------------
# 读窗口计数
# ---------------------------------------------------------------------------


def test_begin_read_increments_and_end_read_releases(tmp_path):
    tracker = _tracker(_space(tmp_path))
    window = tracker.begin_read()
    assert tracker.active_reads == 1
    outcome = tracker.end_read(window)
    assert tracker.active_reads == 0
    assert outcome.seq == window.seq


def test_end_read_of_foreign_window_rejected(tmp_path):
    tracker = _tracker(_space(tmp_path))
    other = _tracker(tmp_path)
    window = other.begin_read()
    with pytest.raises(CommandRejected) as excinfo:
        tracker.end_read(window)
    assert excinfo.value.code == "usage_error"


def test_double_end_read_rejected(tmp_path):
    tracker = _tracker(_space(tmp_path))
    window = tracker.begin_read()
    tracker.end_read(window)
    with pytest.raises(CommandRejected):
        tracker.end_read(window)


def test_outcomes_are_accumulated(tmp_path):
    tracker = _tracker(_space(tmp_path))
    for _ in range(3):
        tracker.end_read(tracker.begin_read())
    assert len(tracker.outcomes) == 3


# ---------------------------------------------------------------------------
# mixed / observed 判定
# ---------------------------------------------------------------------------


def test_open_directory_without_declaration_is_mixed(tmp_path):
    tracker = _tracker(_space(tmp_path))
    outcome = tracker.end_read(tracker.begin_read())
    assert outcome.level == C.LEVEL_MIXED
    assert "无法证明没有外部写者" in outcome.reason
    assert outcome.proven_lossless is False


def test_declared_quiet_window_is_observed(tmp_path):
    tracker = _tracker(_space(tmp_path), trusted=True)
    outcome = tracker.end_read(tracker.begin_read())
    assert outcome.level == C.LEVEL_OBSERVED
    assert outcome.proven_lossless is True


def test_external_change_during_window_degrades_to_mixed(tmp_path):
    root = _space(tmp_path)
    tracker = _tracker(root, trusted=True)
    window = tracker.begin_read()
    fsfix.write_text(root, "alpha/__index__.md", "外部写入\n")
    outcome = tracker.end_read(window)

    assert outcome.level == C.LEVEL_MIXED
    assert "改动" in outcome.reason
    assert any("alpha/__index__.md" in item for item in outcome.changed)


def test_managed_write_during_window_degrades_to_mixed(tmp_path):
    root = _space(tmp_path)
    tracker = _tracker(root, trusted=True)
    window = tracker.begin_read()
    write = tracker.begin_write()
    tracker.end_write(write, committed=True)
    outcome = tracker.end_read(window)

    assert outcome.level == C.LEVEL_MIXED
    assert outcome.wrote_during_window is True
    assert "受管写入" in outcome.reason


def test_mtime_only_change_is_detected(tmp_path):
    """指纹里 mtime 是关键：内容不变但被写过（touch）也算「窗口内可能变过」。"""

    root = _space(tmp_path)
    tracker = _tracker(root, trusted=True)
    window = tracker.begin_read()
    target = root / "alpha" / "__index__.md"
    data = target.read_bytes()
    target.write_bytes(data)  # 同字节重写 → mtime 变
    outcome = tracker.end_read(window)
    assert outcome.changed


def test_observed_since_requires_every_window_observed(tmp_path):
    root = _space(tmp_path)
    tracker = _tracker(root, trusted=True)
    tracker.end_read(tracker.begin_read())
    assert tracker.observed_since(0) is True
    window = tracker.begin_read()
    fsfix.write_text(root, "alpha/__index__.md", "改了\n")  # 落在窗口内
    tracker.end_read(window)
    assert tracker.observed_since(0) is False
    assert tracker.observed_since(1) is False


# ---------------------------------------------------------------------------
# 写窗口（§12.2 骨架）
# ---------------------------------------------------------------------------


def test_write_window_is_exclusive(tmp_path):
    tracker = _tracker(_space(tmp_path))
    window = tracker.begin_write()
    assert tracker.active_writes == 1
    with pytest.raises(CommandRejected) as excinfo:
        tracker.begin_write()
    assert excinfo.value.code == "capability_unsupported"
    tracker.end_write(window, committed=True)


def test_write_window_creates_and_removes_sibling_staging_dir(tmp_path):
    root = _space(tmp_path)
    tracker = _tracker(root)
    window = tracker.begin_write()
    assert window.same_volume is True
    assert os.path.isdir(window.stage_dir)
    assert os.path.dirname(window.stage_dir) == os.path.dirname(os.path.abspath(str(root)))
    tracker.end_write(window, committed=True)
    assert not os.path.exists(window.stage_dir)


def test_write_window_generation_advances_only_on_commit(tmp_path):
    tracker = _tracker(_space(tmp_path))
    write = tracker.begin_write()
    tracker.end_write(write, committed=False)
    assert tracker.write_generation == 0
    write = tracker.begin_write()
    tracker.end_write(write, committed=True)
    assert tracker.write_generation == 1


def test_write_window_rejects_foreign_window(tmp_path):
    tracker = _tracker(_space(tmp_path))
    other = _tracker(tmp_path)
    window = other.begin_write()
    with pytest.raises(CommandRejected):
        tracker.end_write(window, committed=False)
    other.end_write(window, committed=False)


def test_operation_id_is_reserved_for_p14(tmp_path):
    tracker = _tracker(_space(tmp_path))
    window = tracker.begin_write(operation_id="op-1")
    assert window.operation_id == "op-1"  # 骨架只透传，恢复日志留.4
    tracker.end_write(window, committed=True)


# ---------------------------------------------------------------------------
# 等级与 backend 的接线
# ---------------------------------------------------------------------------


def test_level_reflects_current_state(tmp_path):
    root = _space(tmp_path)
    untrusted = _tracker(root)
    assert untrusted.level() == C.LEVEL_MIXED
    trusted = _tracker(root, trusted=True)
    assert trusted.level() == C.LEVEL_OBSERVED
    window = trusted.begin_write()
    assert trusted.level() == C.LEVEL_MIXED
    trusted.end_write(window, committed=True)


def test_load_space_reports_mixed_by_default(tmp_path):
    result = B.load_space(str(_space(tmp_path)))
    assert result.consistency == C.LEVEL_MIXED
    assert result.consistency_reason


def test_load_space_can_report_observed_when_declared(tmp_path):
    root = _space(tmp_path)
    result = B.load_space(str(root), trusted_window=True)
    assert result.consistency == C.LEVEL_OBSERVED


def test_load_space_uses_given_tracker(tmp_path):
    root = _space(tmp_path)
    tracker = _tracker(root, trusted=True)
    B.load_space(str(root), tracker=tracker)
    assert len(tracker.outcomes) == 1


def test_inspect_consistency_matches_tracker_capability(tmp_path):
    cap = B.inspect(str(_space(tmp_path)))
    assert cap.to_dict()["consistency"]["atomic"] == C.CONSISTENCY_CAPABILITY["atomic"]
    assert cap.to_dict()["consistency"]["observed"] == C.CONSISTENCY_CAPABILITY["observed"]

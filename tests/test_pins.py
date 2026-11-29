"""pins 主表（P1.4）：模型不变式 + FS 原子替换写 + 账本轨迹镜像。"""

from __future__ import annotations

import json
import os

import pytest

from arca_wiki import store as S
from storefix import add_snapshot, make_store, readable_text, sha256


def object_target() -> S.PinTarget:
    return S.PinTarget(S.TARGET_OBJECT, sha256(b"blob"))


def snapshot_target() -> S.PinTarget:
    return S.PinTarget(S.TARGET_SNAPSHOT, "snap-1")


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------


def test_empty_pins_has_no_entries():
    pins = S.Pins.empty()
    assert len(pins) == 0
    assert pins.to_dict() == {"schema": "wiki-pins/v1", "entries": []}


def test_add_returns_new_table_and_keeps_original():
    pins = S.Pins.empty().add(object_target(), reason="evidence", added_at="2026-01-01T00:00:00+00:00")
    assert len(S.Pins.empty()) == 0
    assert len(pins) == 1
    entry = pins.entries[0]
    assert entry.reason == "evidence"
    assert entry.added_at == "2026-01-01T00:00:00+00:00"


def test_add_default_added_at_is_utc_iso():
    entry = S.Pins.empty().add(object_target()).entries[0]
    assert entry.added_at.endswith("+00:00")


def test_add_duplicate_raises_conflict():
    pins = S.Pins.empty().add(object_target())
    with pytest.raises(S.PinConflict) as info:
        pins.add(object_target())
    assert info.value.code == "pin_conflict"


def test_remove_drops_only_target():
    pins = S.Pins.empty().add(object_target()).add(snapshot_target())
    trimmed = pins.remove(S.TARGET_OBJECT, object_target().id)
    assert len(trimmed) == 1
    assert trimmed.has(S.TARGET_SNAPSHOT, "snap-1")


def test_remove_missing_raises_not_found():
    with pytest.raises(S.PinNotFound):
        S.Pins.empty().remove(S.TARGET_OBJECT, sha256(b"nope"))


def test_find_and_has():
    pins = S.Pins.empty().add(snapshot_target(), reason="r")
    assert pins.find(S.TARGET_SNAPSHOT, "snap-1").reason == "r"
    assert pins.find(S.TARGET_OBJECT, sha256(b"x")) is None
    assert pins.has(S.TARGET_SNAPSHOT, "snap-1")


def test_of_kind_helpers():
    pins = S.Pins.empty().add(object_target()).add(snapshot_target())
    assert pins.object_digests() == {object_target().id}
    assert pins.snapshot_ids() == {"snap-1"}
    assert len(pins.of_kind(S.TARGET_OBJECT)) == 1


def test_object_pin_requires_digest():
    with pytest.raises(S.PinsInvalid):
        S.PinTarget(S.TARGET_OBJECT, "not-a-digest")


def test_unknown_target_kind_rejected():
    with pytest.raises(S.PinsInvalid):
        S.PinTarget("page", "snap-1")


def test_encode_is_deterministic_and_lf_only():
    pins = S.Pins.empty().add(object_target(), added_at="2026-01-01")
    assert pins.encode() == pins.encode()
    assert pins.encode().endswith(b"\n")
    assert b"\r" not in pins.encode()
    assert json.loads(pins.encode())["schema"] == "wiki-pins/v1"


def test_digest_changes_with_table():
    empty = S.Pins.empty()
    pins = empty.add(object_target())
    assert pins.digest() != empty.digest()


def test_from_dict_rejects_wrong_schema():
    with pytest.raises(S.PinsInvalid):
        S.Pins.from_dict({"schema": "wiki-pins/v2", "entries": []})


def test_from_dict_rejects_extra_fields():
    with pytest.raises(S.PinsInvalid):
        S.Pins.from_dict({"schema": "wiki-pins/v1", "entries": [], "extra": 1})


def test_from_dict_rejects_duplicate_targets():
    payload = {
        "schema": "wiki-pins/v1",
        "entries": [
            {"target": {"kind": "snapshot", "id": "s1"}, "reason": "", "added_at": ""},
            {"target": {"kind": "snapshot", "id": "s1"}, "reason": "", "added_at": ""},
        ],
    }
    with pytest.raises(S.PinsInvalid):
        S.Pins.from_dict(payload)


def test_roundtrip_dict():
    pins = S.Pins.empty().add(object_target(), reason="r", added_at="2026-01-01")
    assert S.Pins.from_dict(json.loads(pins.encode())).entries == pins.entries


# ---------------------------------------------------------------------------
# FS 存储
# ---------------------------------------------------------------------------


def test_missing_file_loads_empty(tmp_path):
    store = make_store(tmp_path)
    assert store.pins.load().entries == ()
    assert not os.path.exists(store.layout.pins_path)


def test_save_and_reload(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), reason="evidence", added_at="2026-01-01")
    reloaded = S.FilesystemStore.open(tmp_path).pins.load()
    assert reloaded.entries[0].reason == "evidence"


def test_pins_file_lives_in_dotwiki_and_is_text(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), added_at="2026-01-01")
    text = readable_text(store.layout.pins_path)
    assert '"schema": "wiki-pins/v1"' in text
    assert store.layout.pins_path.endswith(os.path.join(".wiki", "pins.json"))


def test_save_leaves_no_staging_files(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), added_at="2026-01-01")
    leftovers = [name for name in os.listdir(store.layout.wiki_dir) if name.startswith(".stage")]
    assert leftovers == []


def test_save_replaces_whole_table(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), added_at="2026-01-01")
    store.pins.add(snapshot_target(), added_at="2026-01-01")
    store.pins.remove(S.TARGET_OBJECT, object_target().id)
    document = json.loads(readable_text(store.layout.pins_path))
    assert [entry["target"]["kind"] for entry in document["entries"]] == ["snapshot"]


def test_corrupt_pins_file_rejected(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), added_at="2026-01-01")
    with open(store.layout.pins_path, "w", encoding="utf-8") as handle:
        handle.write("{broken")
    with pytest.raises(S.PinsInvalid):
        S.FilesystemStore.open(tmp_path).pins.load()


def test_wrong_schema_on_disk_rejected(tmp_path):
    store = make_store(tmp_path)
    with open(store.layout.pins_path, "w", encoding="utf-8") as handle:
        json.dump({"schema": "other", "entries": []}, handle)
    with pytest.raises(S.PinsInvalid):
        S.FilesystemStore.open(tmp_path).pins.load()


# ---------------------------------------------------------------------------
# 账本轨迹镜像（账本只记变更，权威仍是 pins.json）
# ---------------------------------------------------------------------------


def test_add_records_pin_event_in_ledger(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    store.pins.add(snapshot_target(), reason="keep", added_at="2026-01-01")
    read = store.ledger.read()
    last = read.records[-1]
    assert isinstance(last, S.PinEventRecord)
    assert (last.action, last.target_kind, last.target_id) == ("add", "snapshot", "snap-1")


def test_remove_records_pin_event_in_ledger(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), added_at="2026-01-01")
    store.pins.remove(S.TARGET_OBJECT, object_target().id)
    last = store.ledger.read().records[-1]
    assert (last.action, last.target_kind) == ("remove", "object")


def test_pin_event_does_not_change_head(tmp_path):
    store = make_store(tmp_path)
    add_snapshot(store, "s1")
    store.pins.add(object_target(), added_at="2026-01-01")
    assert store.head().snap_id == "s1"


def test_pins_never_leak_into_object_store(tmp_path):
    store = make_store(tmp_path)
    store.pins.add(object_target(), added_at="2026-01-01")
    assert S.FilesystemStore.open(tmp_path).cas.inventory().objects == {}


# ---------------------------------------------------------------------------
# P1.6 前置清偿 · D-8：snapshot pin 目标必须是账本认得出的 snap_id 形态
# ---------------------------------------------------------------------------


def test_snapshot_target_rejects_ledger_incompatible_id():
    for bad in ("-leading-dash", "x" * 65, "has space", ""):
        with pytest.raises(S.PinsInvalid):
            S.PinTarget(S.TARGET_SNAPSHOT, bad)

    # 账本合法形态（字母数字起头、≤64 字符）全部放行
    for good in ("snap_0123456789abcdef", "s1", "snap-1:2.3", "A" * 64):
        assert S.PinTarget(S.TARGET_SNAPSHOT, good).id == good

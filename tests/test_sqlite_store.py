"""store 的 SQLite 实现（P1.9）：与 Memory/FS 后端跑同一组接口契约用例。

P14-14 的惯法：接口把语义钉在 `store/cas.py` / `ledger.py` / `pins.py`，各后端实现只
换物理载体。这里把**同一组断言**分别跑在 `MemoryCas` / `FilesystemCas` / `SqliteCas` 上；
SQLite 独有的边界（BLOB 上限、整块读、单文件）单列。
"""

from __future__ import annotations

import io
import os
import sqlite3

import pytest

from arca_wiki import sqlite_schema
from arca_wiki import store as S


# ---------------------------------------------------------------------------
# 后端工厂
# ---------------------------------------------------------------------------


@pytest.fixture(params=["memory", "sqlite", "filesystem"])
def cas(request, tmp_path):
    if request.param == "memory":
        return S.MemoryCas()
    if request.param == "sqlite":
        return S.SqliteCas(str(tmp_path / "cas.db"))
    return S.FilesystemStore.open(tmp_path / "fs").create().cas


def make_sqlite_cas(tmp_path, *, max_bytes=sqlite_schema.MAX_BLOB_BYTES):
    return S.SqliteCas(str(tmp_path / "cas.db"), max_bytes=max_bytes)


def make_ledger(tmp_path):
    return S.SqliteLedger(str(tmp_path / "store.db"))


def make_pins(tmp_path, space_id="space_t"):
    return S.SqlitePins(str(tmp_path / "store.db"), space_id=space_id)


def add_snapshot(ledger, snap_id="s1", *, parent=None, objects=()):
    return ledger.append_snapshot(
        snap_id=snap_id,
        label=f"label-{snap_id}",
        trigger="manual",
        semantic_hash="a" * 64,
        recovery_payload=S.RecoveryPayload("b" * 64, tuple(objects)),
        parent=parent,
    )


# ---------------------------------------------------------------------------
# CAS 契约（三后端对跑）
# ---------------------------------------------------------------------------


def test_put_returns_sha256_and_is_idempotent(cas):
    body = b"same-bytes"
    first = cas.put(body)
    second = cas.put(body)
    assert first == S.digest_of(body)
    assert first == second
    assert cas.get(first) == body


def test_get_verifies_digest(cas):
    body = b"payload"
    digest = cas.put(body)
    assert cas.get(digest, verify=False) == body
    assert cas.get(digest) == body


def test_invalid_digest_rejected(cas):
    with pytest.raises(S.InvalidDigest):
        cas.get("not-a-digest")
    with pytest.raises(S.InvalidDigest):
        cas.exists("ABC")


def test_missing_object_reports_object_missing(cas):
    with pytest.raises(S.ObjectMissing) as info:
        cas.get("f" * 64)
    assert info.value.code == "object_missing"


def test_exists_size_and_contains(cas):
    body = b"size-me"
    digest = cas.put(body)
    assert cas.exists(digest)
    assert digest in cas
    assert cas.size(digest) == len(body)
    with pytest.raises(S.ObjectMissing):
        cas.size("e" * 64)


def test_inventory_lists_objects(cas):
    a = cas.put(b"a")
    b = cas.put(b"bb")
    inventory = cas.inventory()
    assert inventory.objects[a] == 1
    assert inventory.objects[b] == 2
    assert inventory.total_bytes == 3
    assert len(inventory) == 2


def test_put_stream_matches_put(cas):
    body = b"chunked-stream" * 100
    digest = cas.put_stream(io.BytesIO(body), chunk_size=7)
    assert digest == S.digest_of(body)
    assert cas.get(digest) == body


def test_put_stream_rejects_text_stream(cas):
    with pytest.raises(S.CasError):
        cas.put_stream(io.StringIO("text"))  # type: ignore[arg-type]


def test_copy_out_writes_target(cas, tmp_path):
    body = b"copy-out-bytes"
    digest = cas.put(body)
    target = tmp_path / "out.bin"
    written = cas.copy_out(digest, str(target))
    assert written == len(body)
    assert target.read_bytes() == body


def test_zero_byte_object_roundtrip(cas):
    digest = cas.put(b"")
    assert cas.size(digest) == 0
    assert cas.get(digest) == b""


def test_verify_detects_corruption_memory_and_sqlite(tmp_path):
    memory = S.MemoryCas()
    digest = memory.put(b"good")
    memory.inject(digest, b"bad-bytes")
    with pytest.raises(S.CasError) as info:
        memory.verify(digest)
    assert info.value.code == "object_corrupt"

    sqlite = make_sqlite_cas(tmp_path)
    digest = sqlite.put(b"good")
    sqlite.inject(digest, b"bad-bytes")
    with pytest.raises(S.CasError) as info:
        sqlite.get(digest)
    assert info.value.code == "object_corrupt"


def test_put_verify_existing_heals_corruption(tmp_path):
    sqlite = make_sqlite_cas(tmp_path)
    digest = sqlite.put(b"good")
    sqlite.inject(digest, b"tampered")
    assert sqlite.put(b"good", verify_existing=True) == digest
    assert sqlite.get(digest) == b"good"


# ---------------------------------------------------------------------------
# CAS · SQLite 独有
# ---------------------------------------------------------------------------


def test_sqlite_cas_rejects_blob_over_limit(tmp_path):
    cas = make_sqlite_cas(tmp_path, max_bytes=4)
    with pytest.raises(S.CasError) as info:
        cas.put(b"12345")
    assert info.value.code == "object_write_failed"
    assert cas.inventory().objects == {}  # 拒绝后一个对象都不落


def test_sqlite_cas_put_stream_rejects_over_limit(tmp_path):
    cas = make_sqlite_cas(tmp_path, max_bytes=4)
    with pytest.raises(S.CasError):
        cas.put_stream(io.BytesIO(b"12345678"), chunk_size=2)
    assert not cas.exists(S.digest_of(b"12345678"))


def test_sqlite_cas_missing_db_is_object_missing(tmp_path):
    cas = S.SqliteCas(str(tmp_path / "absent.db"))
    with pytest.raises(S.ObjectMissing):
        cas.get("a" * 64)
    assert not (tmp_path / "absent.db").exists()  # 读路径不创建空库
    assert cas.inventory().objects == {}


def test_sqlite_cas_verify_all_reports_bad(tmp_path):
    cas = make_sqlite_cas(tmp_path)
    good = cas.put(b"good")
    bad = cas.put(b"bad")
    cas.inject(bad, b"tampered")
    ok, broken = cas.verify_all()
    assert good in ok
    assert broken == (bad,)


def test_sqlite_cas_drop(tmp_path):
    cas = make_sqlite_cas(tmp_path)
    digest = cas.put(b"drop-me")
    cas.drop(digest)
    assert not cas.exists(digest)
    cas.drop(digest)  # 幂等


def test_sqlite_cas_is_single_file(tmp_path):
    cas = make_sqlite_cas(tmp_path)
    cas.put(b"bytes")
    names = sorted(os.listdir(tmp_path))
    assert names == ["cas.db"]  # 无 -wal/-shm/-journal 旁文件


# ---------------------------------------------------------------------------
# 账本契约
# ---------------------------------------------------------------------------


def test_ledger_empty_read(tmp_path):
    ledger = make_ledger(tmp_path)
    read = ledger.read()
    assert read.records == ()
    assert read.head_seq is None
    assert ledger.head() is None


def test_ledger_append_snapshot_chain(tmp_path):
    ledger = make_ledger(tmp_path)
    first = add_snapshot(ledger, "s1")
    second = add_snapshot(ledger, "s2", parent="s1")
    assert (first.seq, second.seq) == (1, 2)
    assert second.parent == "s1"
    assert ledger.head().snap_id == "s2"
    assert [record.snap_id for record in ledger.view().walk()] == ["s1", "s2"]


def test_ledger_rejects_duplicate_snapshot(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    with pytest.raises(S.LedgerRejected):
        add_snapshot(ledger, "s1")


def test_ledger_rejects_parent_mismatch(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    with pytest.raises(S.LedgerRejected):
        add_snapshot(ledger, "s2", parent="ghost")


def test_ledger_persists_across_instances(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    reopened = make_ledger(tmp_path)
    assert reopened.head().snap_id == "s1"
    add_snapshot(reopened, "s2")
    assert make_ledger(tmp_path).head().snap_id == "s2"


def test_ledger_data_is_jsonl_with_lf(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    add_snapshot(ledger, "s2")
    data = ledger.data
    assert b"\r" not in data
    assert data.count(b"\n") == 2
    assert data.endswith(b"\n")


def test_ledger_append_never_rewrites_prefix(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    before = ledger.data
    add_snapshot(ledger, "s2")
    assert ledger.data.startswith(before)


def test_ledger_compress_and_audit(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    add_snapshot(ledger, "s2")
    compress = ledger.append_compress(from_seq=1, to_seq=1, folded_into="s2")
    assert compress.seq == 3
    view = ledger.view()
    assert view.head.snap_id == "s2"
    assert view.folded == frozenset({"s1"})
    expected = S.line_digest(ledger.read().line_of(1))  # type: ignore[arg-type]
    assert compress.audit_hashes == (expected,)


def test_ledger_pin_event(tmp_path):
    ledger = make_ledger(tmp_path)
    record = ledger.append_pin_event(
        action="add", target_kind="object", target_id="c" * 64, reason="hold"
    )
    assert record.seq == 1
    assert ledger.read().records[-1].kind == "pin"


def test_ledger_read_reports_seq_gap_after_external_delete(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    add_snapshot(ledger, "s2")
    conn = sqlite_schema.connect(str(tmp_path / "store.db"))
    try:
        conn.execute("DELETE FROM snapshots WHERE seq = 1")
    finally:
        conn.close()
    read = make_ledger(tmp_path).read()
    assert [record.seq for record in read.records] == [2]
    assert any(issue.code == "ledger_seq_gap" for issue in read.issues)


def test_ledger_failed_append_leaves_no_row(tmp_path):
    ledger = make_ledger(tmp_path)
    add_snapshot(ledger, "s1")
    before = ledger.data
    with pytest.raises(S.LedgerRejected):
        add_snapshot(ledger, "s1")  # 重复
    assert ledger.data == before


def test_ledger_matches_memory_semantics(tmp_path):
    sqlite = make_ledger(tmp_path)
    memory = S.MemoryLedger()
    for ledger in (sqlite, memory):
        add_snapshot(ledger, "s1")
        add_snapshot(ledger, "s2", parent="s1")
        ledger.append_compress(from_seq=1, to_seq=1, folded_into="s2")
        ledger.append_pin_event(action="add", target_kind="snapshot", target_id="s2", reason="r")
    assert [record.to_dict() for record in sqlite.read().records] == [
        record.to_dict() for record in memory.read().records
    ]
    assert sqlite.head().snap_id == memory.head().snap_id


# ---------------------------------------------------------------------------
# pins
# ---------------------------------------------------------------------------


def test_pins_empty_and_add_list(tmp_path):
    pins = make_pins(tmp_path)
    assert pins.load().entries == ()
    target = S.PinTarget(S.TARGET_OBJECT, "d" * 64)
    pins.add(target, reason="keep", added_at="2026-01-01T00:00:00+00:00")
    entries = pins.list()
    assert [entry.target.id for entry in entries] == ["d" * 64]
    assert entries[0].reason == "keep"


def test_pins_remove_and_missing(tmp_path):
    pins = make_pins(tmp_path)
    target = S.PinTarget(S.TARGET_SNAPSHOT, "s1")
    pins.add(target)
    pins.remove(S.TARGET_SNAPSHOT, "s1")
    assert pins.load().entries == ()
    with pytest.raises(S.PinNotFound):
        pins.remove(S.TARGET_SNAPSHOT, "s1")


def test_pins_duplicate_conflict(tmp_path):
    pins = make_pins(tmp_path)
    target = S.PinTarget(S.TARGET_OBJECT, "e" * 64)
    pins.add(target)
    with pytest.raises(S.PinConflict):
        pins.add(target)


def test_pins_save_replaces_whole_table(tmp_path):
    pins = make_pins(tmp_path)
    pins.add(S.PinTarget(S.TARGET_OBJECT, "1" * 64), added_at="2026-01-01")
    pins.add(S.PinTarget(S.TARGET_OBJECT, "2" * 64), added_at="2026-01-01")
    replacement = S.Pins((S.PinEntry(S.PinTarget(S.TARGET_OBJECT, "3" * 64), "r", "2026-02-01"),))
    pins.save(replacement)
    assert [entry.target.id for entry in pins.load().entries] == ["3" * 64]


def test_pins_scope_isolation(tmp_path):
    first = make_pins(tmp_path, space_id="space_a")
    second = make_pins(tmp_path, space_id="space_b")
    first.add(S.PinTarget(S.TARGET_OBJECT, "f" * 64))
    assert second.load().entries == ()
    assert len(first.load().entries) == 1


def test_pins_digest_stable(tmp_path):
    pins = make_pins(tmp_path)
    pins.add(S.PinTarget(S.TARGET_SNAPSHOT, "s1"), added_at="2026-01-01")
    assert make_pins(tmp_path).load().digest() == pins.load().digest()


def test_pins_uses_single_space_row_when_scope_omitted(tmp_path):
    db = str(tmp_path / "store.db")
    conn = sqlite_schema.connect(db, create=True)
    try:
        conn.execute("INSERT INTO spaces (space_id, root_id, revision) VALUES ('space_x','page_r','rev-1')")
    finally:
        conn.close()
    pins = S.SqlitePins(db)
    pins.add(S.PinTarget(S.TARGET_OBJECT, "a" * 64))
    assert S.SqlitePins(db, space_id="space_x").load().entries


# ---------------------------------------------------------------------------
# 门面
# ---------------------------------------------------------------------------


def test_sqlite_store_facade(tmp_path):
    db = str(tmp_path / "space.db")
    store = S.SqliteStore.create(db)
    assert store.head() is None
    digest = store.cas.put(b"x")
    assert store.cas.get(digest) == b"x"
    add_snapshot(store.ledger, "s1")
    assert store.head().snap_id == "s1"
    store.pins.add(S.PinTarget(S.TARGET_OBJECT, digest))
    assert len(store.pins.load().entries) == 1


def test_sqlite_store_is_single_db_file(tmp_path):
    db = str(tmp_path / "space.db")
    store = S.SqliteStore.create(db)
    store.cas.put(b"x")
    add_snapshot(store.ledger, "s1")
    assert sorted(os.listdir(tmp_path)) == ["space.db"]

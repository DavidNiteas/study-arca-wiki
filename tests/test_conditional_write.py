"""P1.10 R2 · 文件级条件写（乐观锁）：fsops 原语 + 账本/pins 接线 + SQLite 侧行级校验。"""

from __future__ import annotations

import hashlib

import pytest
import storefix
from arca_wiki import fsops as P
from arca_wiki import store as S
from arca_wiki.adapters.filesystem import backend
from arca_wiki.adapters.sqlite import backend as sqlite_backend
from arca_wiki.adapters.sqlite import schema as sqlite_schema
from arca_wiki.core.space.model import build_space
from arca_wiki.core.content.page import PageRecord

DOC = "a" * 64


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# fsops.write_guarded
# ---------------------------------------------------------------------------


def test_write_guarded_accepts_matching_sha(tmp_path):
    root = str(tmp_path)
    P.write_guarded(root, "a.txt", b"one")
    P.write_guarded(root, "a.txt", b"two", if_match_sha256=sha(b"one"))
    assert P.read_guarded(root, "a.txt").data == b"two"


def test_write_guarded_rejects_mismatched_sha_and_leaves_bytes(tmp_path):
    root = str(tmp_path)
    P.write_guarded(root, "a.txt", b"one")
    with pytest.raises(P.PathGuardError) as exc:
        P.write_guarded(root, "a.txt", b"two", if_match_sha256=sha(b"stale"))
    assert exc.value.code == P.E_REVISION_CONFLICT
    assert P.read_guarded(root, "a.txt").data == b"one"


def test_write_guarded_absent_sentinel_creates_once(tmp_path):
    root = str(tmp_path)
    P.write_guarded(root, "archive/v1.json", b"v1", if_match_sha256=P.MATCH_ABSENT)
    with pytest.raises(P.PathGuardError) as exc:
        P.write_guarded(root, "archive/v1.json", b"v2", if_match_sha256=P.MATCH_ABSENT)
    assert exc.value.code == P.E_REVISION_CONFLICT
    assert P.read_guarded(root, "archive/v1.json").data == b"v1"


def test_sha256_if_exists_reports_missing_as_none(tmp_path):
    root = str(tmp_path)
    assert P.sha256_if_exists(root, "nope.txt") is None
    P.write_guarded(root, "a.txt", b"x")
    assert P.sha256_if_exists(root, "a.txt") == sha(b"x")


def test_two_writers_with_same_expected_sha_second_is_rejected(tmp_path):
    """并发模拟：两个读到的旧摘要相同，第一个成功、第二个被拒绝。"""

    root = str(tmp_path)
    P.write_guarded(root, "card.json", b"v0")
    seen = P.sha256_if_exists(root, "card.json")
    P.write_guarded(root, "card.json", b"v1", if_match_sha256=seen)
    with pytest.raises(P.PathGuardError) as exc:
        P.write_guarded(root, "card.json", b"v2", if_match_sha256=seen)
    assert exc.value.code == P.E_REVISION_CONFLICT
    assert P.read_guarded(root, "card.json").data == b"v1"


# ---------------------------------------------------------------------------
# 账本 append
# ---------------------------------------------------------------------------


def _append(ledger, snap_id="s1", *, if_match_sha256=None):
    return ledger.append_snapshot(
        snap_id=snap_id,
        label=snap_id,
        trigger="manual",
        semantic_hash=DOC,
        recovery_payload=S.RecoveryPayload(DOC, ()),
        if_match_sha256=if_match_sha256,
    )


def test_memory_ledger_conditional_append():
    ledger = S.MemoryLedger()
    empty = sha(b"")
    _append(ledger, "s1", if_match_sha256=empty)
    with pytest.raises(S.LedgerRejected) as exc:
        _append(ledger, "s2", if_match_sha256=empty)
    assert exc.value.code == S.E_REVISION_CONFLICT
    assert [record.seq for record in ledger.read().records] == [1]


def test_fs_ledger_conditional_append(tmp_path):
    store = storefix.make_store(tmp_path)
    current = sha(store.ledger.data)
    _append(store.ledger, "s1", if_match_sha256=current)
    with pytest.raises(S.LedgerRejected) as exc:
        _append(store.ledger, "s2", if_match_sha256=current)
    assert exc.value.code == S.E_REVISION_CONFLICT
    assert store.ledger.view().head.snap_id == "s1"


def test_sqlite_ledger_conditional_append(tmp_path):
    store = S.SqliteStore.create(str(tmp_path / "s.db"))
    current = sha(store.ledger.data)
    _append(store.ledger, "s1", if_match_sha256=current)
    with pytest.raises(S.LedgerRejected) as exc:
        _append(store.ledger, "s2", if_match_sha256=current)
    assert exc.value.code == S.E_REVISION_CONFLICT
    assert store.ledger.view().head.snap_id == "s1"


# ---------------------------------------------------------------------------
# pins 替换
# ---------------------------------------------------------------------------


def test_fs_pins_conditional_save(tmp_path):
    from pathlib import Path

    store = storefix.make_store(tmp_path)
    old = store.pins.load()
    store.pins.save(old)
    old_sha = sha(Path(store.layout.pins_path).read_bytes())
    new = old.add(S.PinTarget(S.TARGET_OBJECT, "c" * 64), added_at="2026-01-01")
    store.pins.save(new, if_match_sha256=old_sha)

    with pytest.raises(S.PinsInvalid) as exc:
        store.pins.save(old, if_match_sha256=old_sha)
    assert exc.value.code == S.E_REVISION_CONFLICT


def test_sqlite_pins_conditional_save(tmp_path):
    store = S.SqliteStore.create(str(tmp_path / "s.db"))
    old = store.pins.load()
    expected = old.digest()
    new = old.add(S.PinTarget(S.TARGET_OBJECT, "c" * 64), added_at="2026-01-01")
    store.pins.save(new, if_match_sha256=expected)
    with pytest.raises(S.PinsInvalid) as exc:
        store.pins.save(old, if_match_sha256=expected)
    assert exc.value.code == "revision_conflict"


# ---------------------------------------------------------------------------
# save_space 的「覆盖」条件
# ---------------------------------------------------------------------------


def _one_page_space():
    page = PageRecord(
        page_id="page_root",
        parent_id=None,
        order="000000",
        title="根",
        content_profile="plain-markdown/v1",
        content="正文",
        revision="rev-1",
    )
    return build_space("space_cond", "page_root", [page])


def test_fs_save_space_rejects_stale_expected_sha(tmp_path):
    root = tmp_path / "space"
    model = _one_page_space()
    backend.save_space(model, str(root))
    assert (root / "index.md").read_bytes() == "正文".encode("utf-8")

    with pytest.raises(Exception) as exc:
        backend.save_space(
            model,
            str(root),
            expected_sha256={"index.md": sha(b"stale")},
        )
    assert getattr(exc.value, "code", "") == "revision_conflict"

    # 正确的前像摘要可以覆盖（P7.3：增量写只写变了的；先制造一次外部改动）
    (root / "index.md").write_bytes("外部改\n".encode("utf-8"))
    result = backend.save_space(
        model,
        str(root),
        expected_sha256={"index.md": sha("外部改\n".encode("utf-8"))},
    )
    assert "index.md" in result.published
    assert (root / "index.md").read_bytes() == "正文".encode("utf-8")
    # 字节未变时同一调用不发布任何产物（增量写语义），但仍是一次成功提交
    again = backend.save_space(
        model,
        str(root),
        expected_sha256={"index.md": sha("正文".encode("utf-8"))},
    )
    assert again.published == ()
    assert "index.md" in again.skipped


def test_sqlite_save_space_row_level_sha_check(tmp_path):
    db = str(tmp_path / "space.db")
    model = _one_page_space()
    sqlite_backend.save_space(model, db)
    bad = sqlite_backend.save_space
    with pytest.raises(Exception) as exc:
        bad(model, db, expected_file_sha256={"file_x": "c" * 64})
    assert getattr(exc.value, "code", "") == "revision_conflict"
    # absent 语义：该行不存在时成立
    sqlite_backend.save_space(model, db, expected_file_sha256={"file_x": "absent"})


def test_sqlite_schema_version_is_two_after_migration(tmp_path):
    db = tmp_path / "v.db"
    conn = sqlite_schema.connect(str(db), create=True)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        cols = {row[1] for row in conn.execute("PRAGMA table_info(pages)")}
        assert "generated" in cols
    finally:
        conn.close()

"""文件级条件写（乐观锁）：`fsops` 原语 + `save_space` 的覆盖条件。

版本 1.3.0：Space 级 CAS/账本/pins 与 SQLite 后端已退役，本文件只保留**文件系统
适配器**上的条件写语义（`fsops.write_guarded` / `save_space(expected_sha256=...)`）。
"""

from __future__ import annotations

import hashlib

import pytest
from arca_wiki import fsops as P
from arca_wiki.adapters.filesystem import backend
from arca_wiki.core.content.page import PageRecord
from arca_wiki.core.space.model import build_space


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
    assert (root / "__index__.md").read_bytes() == "正文".encode("utf-8")

    with pytest.raises(Exception) as exc:
        backend.save_space(
            model,
            str(root),
            expected_sha256={"__index__.md": sha(b"stale")},
        )
    assert getattr(exc.value, "code", "") == "revision_conflict"

    # 正确的前像摘要可以覆盖（：增量写只写变了的；先制造一次外部改动）
    (root / "__index__.md").write_bytes("外部改\n".encode("utf-8"))
    result = backend.save_space(
        model,
        str(root),
        expected_sha256={"__index__.md": sha("外部改\n".encode("utf-8"))},
    )
    assert "__index__.md" in result.published
    assert (root / "__index__.md").read_bytes() == "正文".encode("utf-8")
    # 字节未变时同一调用不发布任何产物（增量写语义），但仍是一次成功提交
    again = backend.save_space(
        model,
        str(root),
        expected_sha256={"__index__.md": sha("正文".encode("utf-8"))},
    )
    assert again.published == ()
    assert "__index__.md" in again.skipped

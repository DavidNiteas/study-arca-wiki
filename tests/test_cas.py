"""CAS 接口契约（P1.4）：`MemoryCas` 与 `FilesystemCas` 跑**同一组**断言。

02 P1.4 的要求是「store 单测对接口面，不触目录细节」——所以契约用例参数化在两个实现上；
分片路径、防护、gitignore 这类物理细节另在 `test_store_fs.py`。
"""

from __future__ import annotations

import hashlib
import io

import pytest

from arca_wiki import store as S
from storefix import ChunkReader, TextStream

BODIES = [b"", b"a", b"hello\n", b"\x00\x01\xff" * 10, "中文内容".encode("utf-8")]


@pytest.fixture(params=["memory", "fs"])
def cas(request, tmp_path):
    if request.param == "memory":
        return S.MemoryCas()
    return S.FilesystemCas(S.StoreLayout.for_space(tmp_path / "space"))


# ---------------------------------------------------------------------------
# 摘要原语
# ---------------------------------------------------------------------------


def test_digest_of_matches_hashlib():
    assert S.digest_of(b"abc") == hashlib.sha256(b"abc").hexdigest()


def test_require_digest_rejects_bad_shapes():
    for value in ("", "abc", "A" * 64, "a" * 63, "a" * 65, "g" * 64, None, 12):
        with pytest.raises(S.InvalidDigest):
            S.require_digest(value)


def test_is_digest_accepts_only_lowercase_hex_64():
    assert S.is_digest(hashlib.sha256(b"x").hexdigest())
    assert not S.is_digest("A" * 64)


def test_digest_stream_matches_digest_of():
    digest, size = S.digest_stream(io.BytesIO(b"payload" * 100))
    assert digest == S.digest_of(b"payload" * 100)
    assert size == len(b"payload") * 100


# ---------------------------------------------------------------------------
# put / get 往返
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body", BODIES)
def test_put_get_roundtrip(cas, body):
    digest = cas.put(body)
    assert S.is_digest(digest)
    assert cas.get(digest) == body


def test_put_returns_content_digest(cas):
    assert cas.put(b"abc") == S.digest_of(b"abc")


def test_put_is_idempotent(cas):
    first = cas.put(b"same")
    second = cas.put(b"same")
    assert first == second
    assert len(cas.inventory()) == 1


def test_put_without_verify_does_not_heal_corruption(cas):
    """默认 no-op：`put` 不偷偷重算（热路径），损坏必须显式修。"""

    digest = cas.put(b"original")
    _corrupt(cas, digest, b"tampered!")
    cas.put(b"original")  # 幂等 no-op
    with pytest.raises(S.CasError):
        cas.verify(digest)


def test_put_with_verify_existing_heals_corruption(cas):
    digest = cas.put(b"original")
    _corrupt(cas, digest, b"tampered!")
    assert cas.put(b"original", verify_existing=True) == digest
    assert cas.verify(digest) == digest
    assert cas.get(digest) == b"original"


def test_put_accepts_bytearray(cas):
    assert cas.put(bytearray(b"buf")) == S.digest_of(b"buf")


def test_put_rejects_text(cas):
    with pytest.raises(S.CasError):
        cas.put("text")  # type: ignore[arg-type]


def test_distinct_content_distinct_objects(cas):
    a = cas.put(b"one")
    b = cas.put(b"two")
    assert a != b
    assert cas.get(a) == b"one" and cas.get(b) == b"two"
    assert len(cas.inventory()) == 2


def test_empty_object_is_storable(cas):
    digest = cas.put(b"")
    assert cas.get(digest) == b""
    assert cas.size(digest) == 0


# ---------------------------------------------------------------------------
# 缺失 / 非法
# ---------------------------------------------------------------------------


def test_get_missing_raises_object_missing(cas):
    missing = S.digest_of(b"never-stored")
    with pytest.raises(S.ObjectMissing) as info:
        cas.get(missing)
    assert info.value.code == "object_missing"


def test_size_missing_raises_object_missing(cas):
    with pytest.raises(S.ObjectMissing):
        cas.size(S.digest_of(b"nope"))


def test_verify_missing_raises_object_missing(cas):
    with pytest.raises(S.ObjectMissing):
        cas.verify(S.digest_of(b"nope"))


def test_get_rejects_invalid_digest(cas):
    for value in ("ZZZ", "a" * 63, b"a" * 64):
        with pytest.raises(S.InvalidDigest):
            cas.get(value)  # type: ignore[arg-type]


def test_exists_rejects_invalid_digest(cas):
    with pytest.raises(S.InvalidDigest):
        cas.exists("nope")


def test_contains_works(cas):
    digest = cas.put(b"x")
    assert digest in cas
    assert "not-a-digest" not in cas


# ---------------------------------------------------------------------------
# verify / 损坏检测
# ---------------------------------------------------------------------------


def test_verify_returns_digest(cas):
    digest = cas.put(b"ok")
    assert cas.verify(digest) == digest


def test_verify_detects_corruption(cas, tmp_path):
    body = b"original"
    digest = cas.put(body)
    _corrupt(cas, digest, b"tampered!")
    with pytest.raises(S.CasError) as info:
        cas.verify(digest)
    assert info.value.code == "object_corrupt"


def test_get_verifies_by_default(cas):
    digest = cas.put(b"original")
    _corrupt(cas, digest, b"tampered!")
    with pytest.raises(S.CasError) as info:
        cas.get(digest)
    assert info.value.code == "object_corrupt"


def test_get_without_verify_returns_raw_bytes(cas):
    digest = cas.put(b"original")
    _corrupt(cas, digest, b"tampered!")
    assert cas.get(digest, verify=False) == b"tampered!"


def _corrupt(cas, digest: str, data: bytes) -> None:
    """把池里的对象改成别的字节（两个实现各自的显式注入入口）。"""

    if isinstance(cas, S.MemoryCas):
        cas.inject(digest, data)
        return
    import os

    layout = cas.layout
    path = os.path.join(layout.objects_dir, *layout.object_relative(digest).split("/"))
    assert os.path.isfile(path)
    with open(path, "wb") as handle:  # 直接破坏物理字节（模拟外部篡改）
        handle.write(data)


# ---------------------------------------------------------------------------
# 清单
# ---------------------------------------------------------------------------


def test_inventory_reports_objects_and_bytes(cas):
    a = cas.put(b"12345")
    b = cas.put(b"1234567890")
    inventory = cas.inventory()
    assert inventory.objects == {a: 5, b: 10}
    assert inventory.total_bytes == 15
    assert len(inventory) == 2


def test_inventory_empty_on_fresh_store(cas):
    inventory = cas.inventory()
    assert inventory.objects == {}
    assert inventory.residue == ()
    assert inventory.total_bytes == 0


def test_inventory_is_deterministic(cas):
    for index in range(5):
        cas.put(f"body-{index}".encode())
    assert cas.inventory() == cas.inventory()


# ---------------------------------------------------------------------------
# 流式
# ---------------------------------------------------------------------------


def test_put_stream_matches_put(cas):
    body = b"streamed-payload" * 100
    assert cas.put_stream(io.BytesIO(body)) == cas.put(body)


def test_put_stream_reads_in_chunks(cas):
    body = bytes(range(256)) * 8192  # 2 MiB
    reader = ChunkReader(body, chunk_size=128 * 1024)
    digest = cas.put_stream(reader, chunk_size=128 * 1024)
    assert digest == S.digest_of(body)
    assert reader.max_request <= 128 * 1024
    assert reader.read_calls >= 2
    assert cas.get(digest) == body


def test_put_stream_large_object_at_least_one_mib(cas):
    body = (b"0123456789abcdef" * 65536) + b"tail"  # 1 MiB + 4
    assert len(body) >= 1 << 20
    digest = cas.put_stream(io.BytesIO(body))
    assert cas.size(digest) == len(body)
    assert cas.get(digest) == body


def test_put_stream_idempotent(cas):
    body = b"same-stream"
    first = cas.put_stream(io.BytesIO(body))
    second = cas.put_stream(io.BytesIO(body))
    assert first == second
    assert len(cas.inventory()) == 1


def test_put_stream_rejects_text_stream(cas):
    with pytest.raises(S.CasError):
        cas.put_stream(TextStream())


def test_put_stream_rejects_bad_chunk_size(cas):
    with pytest.raises(S.CasError):
        cas.put_stream(io.BytesIO(b"x"), chunk_size=0)


def test_put_stream_failure_leaves_no_object(cas):
    from storefix import ExplodingStream

    body = b"x" * 1000
    with pytest.raises(OSError):
        cas.put_stream(ExplodingStream(body, fail_after=100))
    assert len(cas.inventory()) == 0

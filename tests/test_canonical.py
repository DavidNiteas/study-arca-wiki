"""JCS 规范化与语义哈希（契约 Snapshot §3）。

四组（编号沿用 tech-deep-dive §1.4）：

- `T` 官方/规范向量；`N` 数字；`S` 字符串与键序；`X` 非法输入、确定性、交叉验证、退役检查。

**关于「官方 6 组测试向量」**：`rfc8785==0.1.4` 的 wheel 只带 `__init__.py` / `_impl.py` /
`py.typed`（本机实测），官方 `testdata/input|output` 六个文件**没有随包分发**，本机也没有
网络可取。因此这里的固定向量取自 RFC 8785 正文 §3.2 与 Appendix B 的例子（其中 Appendix B
的数值向量与本单 tech-deep-dive 记录的完全一致），**体量证明交给 X5 的双实现交叉**：
1 万个随机结构（含浮点边界）在 `rfc8785` 与手写预言机之间逐字节比对。
"""

from __future__ import annotations

import json
import os
import random
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from arca_wiki.snapshot import canonical as canonical_mod
from arca_wiki.snapshot.canonical import (
    DEPTH_LIMIT,
    SAFE_MAX,
    SAFE_MIN,
    TREE_KEYS,
    CanonicalError,
    assert_canonical_agreement,
    canonical_json,
    canonical_json_reference,
    file_hash,
    loads_checked,
    page_hash,
    semantic_bytes,
    semantic_hash,
    tree_hash,
)

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT_SRC = ROOT / "src" / "arca_wiki" / "snapshot"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "rfc8785"


# ---------------------------------------------------------------------------
# T · 规范向量
# ---------------------------------------------------------------------------


#: RFC 8785 Appendix B 的数组示例（tech-deep-dive §1.3 也引用了同一组输入）
RFC_APPENDIX_B_ARRAY = [333333333.33333329, 1e30, 4.50, 2e-3, 1e-27]


@pytest.mark.parametrize("name", ["arrays", "french", "structures", "unicode", "values", "weird"])
def test_t1_official_six_vectors(name):
    """上游官方 6 组向量（`tests/fixtures/rfc8785/`）：**生产 + 预言机**双通过。

    输入是带空白与任意键序的 JSON 文本，期望值是它的 RFC 8785 规范字节（无尾随换行）。
    """

    raw = (FIXTURES / "input" / f"{name}.json").read_bytes()
    expected = (FIXTURES / "output" / f"{name}.json").read_bytes()
    value = json.loads(raw)
    assert canonical_json(value) == expected
    assert canonical_json_reference(value) == expected


#: RFC 8785 Appendix B 的 IEEE 754 位型 → 规范文本（逐字节取自上游 `test_impl.py`）。
#: `None` = 非有限值，必须被拒。
APPENDIX_B_NUMBERS: list[tuple[str, bytes | None]] = [
    ("0000000000000000", b"0"),
    ("8000000000000000", b"0"),
    ("0000000000000001", b"5e-324"),
    ("8000000000000001", b"-5e-324"),
    ("7fefffffffffffff", b"1.7976931348623157e+308"),
    ("ffefffffffffffff", b"-1.7976931348623157e+308"),
    ("4340000000000000", b"9007199254740992"),
    ("c340000000000000", b"-9007199254740992"),
    ("4430000000000000", b"295147905179352830000"),
    ("7fffffffffffffff", None),
    ("7ff0000000000000", None),
    ("44b52d02c7e14af5", b"9.999999999999997e+22"),
    ("44b52d02c7e14af6", b"1e+23"),
    ("44b52d02c7e14af7", b"1.0000000000000001e+23"),
    ("444b1ae4d6e2ef4e", b"999999999999999700000"),
    ("444b1ae4d6e2ef4f", b"999999999999999900000"),
    ("444b1ae4d6e2ef50", b"1e+21"),
    ("3eb0c6f7a0b5ed8c", b"9.999999999999997e-7"),
    ("3eb0c6f7a0b5ed8d", b"0.000001"),
    ("41b3de4355555553", b"333333333.3333332"),
    ("41b3de4355555554", b"333333333.33333325"),
    ("41b3de4355555555", b"333333333.3333333"),
    ("41b3de4355555556", b"333333333.3333334"),
    ("41b3de4355555557", b"333333333.33333343"),
    ("becbf647612f3696", b"-0.0000033333333333333333"),
    ("43143ff3c1cb0959", b"1424953923781206.2"),
]


@pytest.mark.parametrize(("hex_ieee", "expected"), APPENDIX_B_NUMBERS)
def test_t2_appendix_b_ieee754_table(hex_ieee, expected):
    (value,) = struct.unpack(">d", bytearray.fromhex(hex_ieee))
    if expected is None:
        with pytest.raises(CanonicalError):
            canonical_json(value)
        with pytest.raises(CanonicalError):
            canonical_json_reference(value)
        return
    assert canonical_json(value) == expected
    assert canonical_json_reference(value) == expected


#: RFC 8785 §3.2.3「Sorting of Object Properties」样本（RFC 正文以 JSON 转义书写，
#: 逻辑键 = U+1F600 emoji；UTF-16 序下它的前导代理 D83D 排在 `\ufb33` 之前）
RFC_323_SAMPLE = {
    "\u20ac": "Euro Sign",
    "\r": "Carriage Return",
    "\ufb33": "Hebrew Letter Dalet With Dagesh",
    "1": "One",
    "\U0001f600": "Emoji: Grinning Face",
    "\u0080": "Control",
    "\u00f6": "Latin Small Letter O With Diaeresis",
}


def test_t3_rfc_323_property_sorting_sample():
    """RFC §3.2.3 样本：键序按 UTF-16 码元（emoji 排在 `\\ufb33` **之前**）。"""

    expected = (
        '{"\\r":"Carriage Return","1":"One","\u0080":"Control",'
        '"\u00f6":"Latin Small Letter O With Diaeresis","\u20ac":"Euro Sign",'
        '"\U0001f600":"Emoji: Grinning Face",'
        '"\ufb33":"Hebrew Letter Dalet With Dagesh"}'
    )
    assert canonical_json(RFC_323_SAMPLE).decode("utf-8") == expected
    assert canonical_json_reference(RFC_323_SAMPLE).decode("utf-8") == expected


def test_t1_appendix_b_array_serialization():
    assert canonical_json(RFC_APPENDIX_B_ARRAY) == b"[333333333.3333333,1e+30,4.5,0.002,1e-27]"


def test_t2_literals_are_lowercase():
    assert canonical_json({"literals": [None, True, False]}) == b'{"literals":[null,true,false]}'


def test_t3_object_keys_sorted_without_whitespace():
    assert canonical_json({"b": 1, "a": [1, 2], "c": {"z": None}}) == b'{"a":[1,2],"b":1,"c":{"z":null}}'


def test_t4_arrays_keep_semantic_order():
    assert canonical_json({"items": [3, 1, 2]}) == b'{"items":[3,1,2]}'


def test_t5_boolean_and_none_are_not_numbers():
    """`True` 不得被当成整数 1（P1.2 的 `bool` 陷阱在哈希层同样致命）。"""

    assert canonical_json([True, 1, False, 0]) == b"[true,1,false,0]"


def test_t6_equals_reference_for_normative_examples():
    for value in (
        RFC_APPENDIX_B_ARRAY,
        {"literals": [None, True, False]},
        {"b": 1, "a": [1, 2], "c": {"z": None}},
        {"unicode": ["€", "é", "\U0001f600", "中文"]},
    ):
        assert_canonical_agreement(value)


# ---------------------------------------------------------------------------
# N · 数字
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1e-7, b"1e-7"),
        (1e-6, b"0.000001"),
        (1e20, b"100000000000000000000"),
        (1e21, b"1e+21"),
        (0.002, b"0.002"),
        (4.5, b"4.5"),
        (-0.0, b"0"),
        (0.0, b"0"),
        (1.0, b"1"),
        (-1.0, b"-1"),
        (1e30, b"1e+30"),
        (333333333.33333329, b"333333333.3333333"),
    ],
)
def test_n1_float_uses_shortest_roundtrip_and_jcs_thresholds(value, expected):
    assert canonical_json(value) == expected


def test_n2_negative_zero_is_zero():
    assert canonical_json([-0.0, 0.0]) == b"[0,0]"


def test_n3_safe_integer_boundary_accepts_max_and_rejects_beyond():
    assert canonical_json(SAFE_MAX) == str(SAFE_MAX).encode()
    assert canonical_json(SAFE_MIN) == str(SAFE_MIN).encode()
    with pytest.raises(CanonicalError) as info:
        canonical_json(SAFE_MAX + 1)
    assert info.value.code == "canonical_number_out_of_range"


def test_n4_huge_integer_rejected_not_rounded():
    """契约 §3：越界须拒绝而非舍入。"""

    with pytest.raises(CanonicalError):
        canonical_json(10**19)
    with pytest.raises(CanonicalError):
        semantic_bytes(10**19)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_n5_non_finite_float_rejected(value):
    with pytest.raises(CanonicalError):
        canonical_json(value)


def test_n6_semantics_forbid_floats_entirely():
    with pytest.raises(CanonicalError) as info:
        semantic_bytes({"size": 1.0})
    assert info.value.code == "canonical_float_in_semantics"


def test_n7_reader_rejects_float_and_exponent_notation():
    for text in ('{"a":1.5}', '{"a":1e3}', '{"a":NaN}', '{"a":Infinity}'):
        with pytest.raises(CanonicalError) as info:
            loads_checked(text)
        assert info.value.code in ("canonical_number_not_integer", "canonical_invalid_number")


def test_n8_reader_rejects_duplicate_keys():
    with pytest.raises(CanonicalError) as info:
        loads_checked('{"a":1,"a":2}')
    assert info.value.code == "canonical_duplicate_key"


def test_n9_reader_rejects_out_of_range_integer():
    with pytest.raises(CanonicalError) as info:
        loads_checked('{"n":%d}' % (10**29))
    assert info.value.code == "canonical_number_out_of_range"


def test_n10_integer_tokens_print_without_decimal_point():
    """投影里全是整数 ⇒ canonical 文本里不可能出现指数或小数点（tech-deep-dive 三层落地的第三层）。"""

    data = semantic_bytes({"size": 123456789, "order_rank": 7, "text": "1e3 只是字符串"})
    assert b"123456789" in data
    # 文本里的「1e3」来自字符串，不属于数字记号
    assert json.loads(data.decode("utf-8"))["size"] == 123456789


# ---------------------------------------------------------------------------
# S · 字符串与键序
# ---------------------------------------------------------------------------


def test_s1_control_characters_use_short_or_u00xx_escapes():
    text = "".join(chr(code) for code in range(0x20))
    produced = canonical_json(text).decode("utf-8")
    assert produced.startswith('"')
    # 逐条钉死：8/9/10/12/13 用短转义，其余 \u00xx 小写
    pairs = {0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r"}
    for code in range(0x20):
        expected = pairs.get(code) or "\\u%04x" % code
        assert expected in produced


def test_s2_del_and_u2028_are_not_escaped():
    assert canonical_json("\x7f") == '"\x7f"'.encode()
    assert canonical_json("\u2028") == '"\u2028"'.encode()


def test_s3_lone_surrogate_rejected():
    with pytest.raises(CanonicalError):
        canonical_json("\ud800")
    with pytest.raises(CanonicalError):
        canonical_json_reference("\ud800")


def test_s4_no_unicode_normalization():
    composed = "\u00e9"  # é
    decomposed = "e\u030a"  # e + combining ring
    assert canonical_json(composed) == ('"' + composed + '"').encode()
    assert canonical_json(decomposed) == ('"' + decomposed + '"').encode()
    assert canonical_json(composed) != canonical_json(decomposed)


def test_s5_key_order_uses_utf16_code_units_not_code_points():
    """`\\U00010000`（UTF-16 前导 D800）必须排在 `\\uffff` 之前——这是最易漏的漂移点。"""

    value = {"\uffff": 1, "\U00010000": 2, "\ue000": 3}
    expected = '{"\U00010000":2,"\ue000":3,"\uffff":1}'
    assert canonical_json(value).decode("utf-8") == expected
    assert canonical_json_reference(value).decode("utf-8") == expected
    assert_canonical_agreement(value)


def test_s6_empty_key_sorts_first():
    assert canonical_json({"": 1, "A": 2, "a": 3, "aa": 4}) == b'{"":1,"A":2,"a":3,"aa":4}'


def test_s7_naive_json_dumps_differs_from_jcs_on_keys():
    """反例钉死：`json.dumps(sort_keys=True)` 的码点序不是 JCS 的 UTF-16 序。"""

    value = {"\uffff": 1, "\U00010000": 2}
    naive = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert naive != canonical_json(value).decode("utf-8")
    assert naive.index("\uffff") < naive.index("\U00010000")


# ---------------------------------------------------------------------------
# X · 非法输入 / 确定性 / 双实现交叉 / 退役
# ---------------------------------------------------------------------------


def test_x1_non_string_key_rejected():
    with pytest.raises(CanonicalError) as info:
        canonical_json({1: "a"})
    assert info.value.code == "canonical_key_not_string"


def test_x2_depth_limit_raises_domain_error_not_recursion():
    deep = "leaf"
    for _ in range(DEPTH_LIMIT + 5):
        deep = [deep]
    with pytest.raises(CanonicalError) as info:
        canonical_json(deep)
    assert info.value.code == "canonical_too_deep"
    # 浅结构照常通过（闸门不能只会红）
    shallow = "leaf"
    for _ in range(8):
        shallow = [shallow]
    assert canonical_json(shallow)


def test_x3_digest_is_deterministic_across_hash_seeds():
    code = (
        "import sys, json;"
        "sys.path.insert(0, %r);"
        "from arca_wiki.snapshot.canonical import semantic_hash;"
        "print(semantic_hash({'b': [1, 2, {'z': 'x'}], 'a': 'a'}))" % str(ROOT / "src")
    )
    seen = set()
    for seed in ("0", "1", "2"):
        env = dict(os.environ, PYTHONHASHSEED=seed, PYTHONPATH=str(ROOT / "src"))
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, check=True, env=env, text=True
        )
        seen.add(out.stdout.strip())
    assert len(seen) == 1, seen


def test_x4_idempotent_roundtrip():
    value = {"pages": [{"page_id": "page_a", "order_rank": 0, "file_ids": ["file_1"]}], "n": 7}
    first = canonical_json(value)
    assert canonical_json(loads_checked(first)) == first


def test_x5_oracle_agreement_on_400k_floats():
    """40 万浮点双实现互验（返修轮从 1 万扩到 40 万，P1-1）。

    30 万个随机 64 位位型（剔除 NaN/Inf）+ 10 万个十进制风格值（1–17 位有效数字，
    10^-40…10^40），每个值都必须让 `rfc8785` 与手写预言机逐字节一致。
    """

    rng = random.Random(20261129)
    checked = 0
    mismatches: list[tuple[float, bytes, bytes]] = []

    def compare(value: float) -> bool:
        produced = canonical_json(value)
        expected = canonical_json_reference(value)
        if produced != expected:
            mismatches.append((value, produced, expected))
            return False
        return True

    bit_patterns = 0
    while bit_patterns < 300_000:
        (value,) = struct.unpack("<d", struct.pack("<Q", rng.getrandbits(64)))
        if value != value or value in (float("inf"), float("-inf")):
            continue
        if not compare(value):
            break
        checked += 1
        bit_patterns += 1

    for _ in range(100_000):
        digits = rng.randint(1, 17)
        mantissa = rng.randint(0, 10**digits - 1)
        exponent = rng.randint(-40, 40)
        value = float(f"{mantissa}e{exponent}") if rng.random() < 0.5 else float(mantissa) * (10.0**exponent)
        if value != value or value in (float("inf"), float("-inf")):
            continue
        if not compare(value):
            break
        checked += 1

    assert mismatches == [], mismatches[:1]
    assert checked >= 400_000, checked


def test_x5b_oracle_agreement_on_random_structures_with_pua_keys():
    """1 万随机结构（嵌套 dict/list/整数/浮点边界/字符串）+ **PUA 键**（P1-1）。

    初审指出 UTF-16 键序覆盖缺口：`U+E000–U+F8FF`（PUA）与 `U+F900–U+FFFF` 都排在
    非 BMP 字符的**前导代理之后**，正是码点序与 UTF-16 序分歧最大的一段。
    """

    rng = random.Random(20261130)
    boundary_floats = [
        0.0, -0.0, 1.0, -1.0, 1e-7, 1e-6, 1e20, 1e21, 1e30, 0.002, 4.5,
        5e-324, 1.7976931348623157e308, -1.7976931348623157e308,
        333333333.33333329, 2.0**-1022, 123456789.123456789,
    ]
    alphabet = [
        "", "a", "A", "0", "€", "é", "中文", "\U0001f600", "\t", "\n", '"', "\\", "\x00", "\x7f",
        "\ue000", "\ue0a0", "\uf8ff", "\uf900", "\uffff", "\U00010000", "\U0002f800",
    ]

    def leaf():
        choice = rng.random()
        if choice < 0.25:
            return rng.choice(boundary_floats)
        if choice < 0.5:
            return rng.randint(-(2**53) + 1, 2**53 - 1)
        if choice < 0.6:
            return rng.choice([True, False, None])
        if choice < 0.7:
            while True:
                (value,) = struct.unpack("<d", struct.pack("<Q", rng.getrandbits(64)))
                if value == value and abs(value) != float("inf"):
                    return value
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 4)))

    def build(depth: int = 0):
        if depth >= 4 or rng.random() < 0.4:
            return leaf()
        if rng.random() < 0.5:
            return [build(depth + 1) for _ in range(rng.randint(0, 4))]
        keys = ["k", "K", "", "ä", "\U0001f600", "z", "0", "\ue000", "\uffff", "\uf900"]
        return {rng.choice(keys) + str(index): build(depth + 1) for index in range(rng.randint(0, 4))}

    for _ in range(10_000):
        assert_canonical_agreement(build())


def test_x5c_pua_vs_non_bmp_key_order_differs_from_code_point_order():
    """PUA 键的序钉死：UTF-16 下 `\\U00010000` < `\\ue000` < `\\uffff`（码点序则相反）。"""

    value = {"\uffff": 1, "\ue000": 2, "\U00010000": 3}
    expected = '{"\U00010000":3,"\ue000":2,"\uffff":1}'
    assert canonical_json(value).decode("utf-8") == expected
    assert canonical_json_reference(value).decode("utf-8") == expected
    naive = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert naive != expected


def test_x6_hash_entry_is_unique_in_snapshot_module():
    """退役检查：snapshot 模块里不得出现 `json.dumps(`（哈希入口只有 canonical）。"""

    offenders = [
        path.name
        for path in SNAPSHOT_SRC.rglob("*.py")
        if "json.dumps(" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_x7_reference_implementation_is_not_used_by_production():
    """预言机只准出现在 canonical.py（定义处）与测试里，其他生产模块不得调用。"""

    users = [
        path.name
        for path in (ROOT / "src" / "arca_wiki").rglob("*.py")
        if "canonical_json_reference(" in path.read_text(encoding="utf-8")
    ]
    assert users == ["canonical.py"], users
    assert canonical_mod.__file__.endswith("canonical.py")


# ---------------------------------------------------------------------------
# 契约 §3 三式
# ---------------------------------------------------------------------------


def test_contract_hashes_are_plain_sha256_of_canonical_bytes():
    page = {"page_id": "page_a", "parent_id": "page_root", "order_rank": 0, "title": "A"}
    file_ = {"file_id": "file_1", "owner_page_id": "page_a", "filename": "a.md", "media_type": "text/markdown", "size": 3, "sha256": "0" * 64}
    assert page_hash(page) == semantic_hash(page)
    assert file_hash(file_) == semantic_hash(file_)
    assert len(page_hash(page)) == 64
    assert page_hash(page) != file_hash(file_)


def test_tree_hash_requires_exact_contract_keys():
    projection = {key: ({} if key in ("pages", "files", "relations", "aliases") else "x") for key in TREE_KEYS}
    projection["space_id"] = "space_test"
    projection["root_page_id"] = "page_root"
    assert tree_hash(projection) == semantic_hash({key: projection[key] for key in TREE_KEYS})

    extra = dict(projection, consistency={"kind": "atomic"})
    with pytest.raises(CanonicalError) as info:
        tree_hash(extra)
    assert info.value.code == "canonical_semantics_shape"

    missing = {key: projection[key] for key in TREE_KEYS[:-1]}
    with pytest.raises(CanonicalError):
        tree_hash(missing)


def test_gc_plan_canonical_agrees_with_jcs_for_plan_shape():
    """P14-9 的承诺复核：GC 计划的最小规范化与 JCS 在计划形状上逐字节一致。"""

    from arca_wiki.store.gc import canonical_json as gc_canonical

    plan = {
        "schema": "wiki-gc-plan/v1",
        "ledger_records": 3,
        "ledger_head_seq": 3,
        "chain_head": "snap_1",
        "object_count": 2,
        "total_bytes": 10,
        "protected_count": 2,
        "roots_by_kind": {"ledger_active": 1, "pin_object": 1},
        "orphans": [{"sha256": "a" * 64, "size": 3, "last_referenced_seq": None, "reason": "unreferenced"}],
        "residue": [],
        "missing": [],
        "problems": [],
    }
    assert gc_canonical(plan).encode("utf-8") == canonical_json(plan)

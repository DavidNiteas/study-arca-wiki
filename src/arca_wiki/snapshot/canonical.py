"""JCS（RFC 8785）规范化 + 语义哈希 —— 契约 Snapshot §3 的**唯一**哈希入口。

契约原文（§3）：

```text
canonical_json = UTF-8 JSON(对象键字典序, 无多余空白, 保留语义数组顺序,
                            数字禁止科学计数法歧义, 换行 LF)
page_hash = SHA256(canonical_json(PageSemantics))
file_hash = SHA256(canonical_json(FileSemantics))
tree_hash = SHA256(canonical_json({space_id,root_page_id,pages,files,relations,aliases}))
```

三层职责（**不要把这三层混掉**）：

1. **`canonical_json`**：JCS 本身（生产实现 = `rfc8785==0.1.4`，tech-deep-dive §1.3 选型）。
   接受 JSON 数据模型的全部数值形态（含浮点），只拒绝「JSON 表达不了的东西」：
   非字符串键、tuple 之外的未知类型、非有限浮点、孤立代理、超深嵌套。
2. **`semantic_bytes`**：**语义投影**的规范化。语义投影禁止浮点（契约 §3「数字禁止科学
   计数法歧义」+ tech-deep-dive §1.3 三层落地），整数限安全非负区间——越界**拒绝而非舍入**。
   所有 `*_hash` 与快照文档自身的摘要都走这一层。
3. **`canonical_json_reference`**：手写参考实现，**只作测试预言机**（tech-deep-dive 附录 A.1
   的 ~70 行版本，补齐错误类型）。生产代码绝不调用它；`assert_canonical_agreement` 让两者
   在 CI 里逐字节互验。

数字口径（实测来源见 tech-deep-dive §1.2）：`rfc8785` 采用 RFC 8785 Appendix B Note 1 的
safe-integer 口径（`|n| ≤ 2^53-1`）——**比 JCS 的最低要求更严，与契约「安全非负整数」字面
完全对齐**，所以本模块不自己再放宽。

深度上限 `DEPTH_LIMIT = 64`：JCS 是递归实现，超深结构会让哈希因解释器栈随机失败
（tech-deep-dive §1.2.7 实测：1000 层 `RecursionError`）。投影层主动设限，越界报
`canonical_too_deep` 而不是让 `RecursionError` 冒出来。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

import rfc8785

from .errors import (
    E_DISAGREEMENT,
    E_DUPLICATE_KEY,
    E_FLOAT_IN_SEMANTICS,
    E_INVALID_NUMBER,
    E_KEY_NOT_STRING,
    E_NOT_UTF8,
    E_NUMBER_NOT_INTEGER,
    E_NUMBER_OUT_OF_RANGE,
    E_SEMANTICS_SHAPE,
    E_TOO_DEEP,
    E_UNSUPPORTED_TYPE,
    CanonicalError,
)

#: JCS safe-integer 区间（RFC 8785 Appendix B Note 1；`rfc8785` 同口径）
SAFE_MIN = -(2**53) + 1
SAFE_MAX = 2**53 - 1

#: 投影层深度上限（越界报错，不交给 `RecursionError`）
DEPTH_LIMIT = 64

#: `tree_hash` 的**精确**输入键集（契约 §3）。多一个键都拒绝：consistency / coverage /
#: degradations / created_at 不是语义内容，混进来就会让「同一语义、不同观测证据」算出
#: 不同哈希（P15-2）。
TREE_KEYS: tuple[str, ...] = (
    "space_id",
    "root_page_id",
    "pages",
    "files",
    "relations",
    "aliases",
)


# ---------------------------------------------------------------------------
# 结构检查（两个规范化层共用，差别只在 allow_float）
# ---------------------------------------------------------------------------


def _check(value: Any, path: str, depth: int, *, allow_float: bool) -> None:
    if depth > DEPTH_LIMIT:
        raise CanonicalError(E_TOO_DEEP, f"嵌套深度超过 {DEPTH_LIMIT}（{path}）")
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        if not SAFE_MIN <= value <= SAFE_MAX:
            raise CanonicalError(
                E_NUMBER_OUT_OF_RANGE,
                f"整数超出安全区间 [{SAFE_MIN}, {SAFE_MAX}]：{value}（{path}）",
            )
        return
    if isinstance(value, float):
        if not allow_float:
            raise CanonicalError(
                E_FLOAT_IN_SEMANTICS,
                f"语义投影禁止浮点（{path}）：跨语言规范化会漂移；请用整数或字符串",
            )
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _check(item, f"{path}[{index}]", depth + 1, allow_float=allow_float)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalError(
                    E_KEY_NOT_STRING,
                    f"对象键必须是字符串（{path}）：{key!r}（不得隐式转成字符串）",
                )
            _check(item, f"{path}.{key}", depth + 1, allow_float=allow_float)
        return
    raise CanonicalError(
        E_UNSUPPORTED_TYPE,
        f"不可规范化的类型 {type(value).__name__}（{path}）：只接受 null/bool/str/int"
        + ("/float" if allow_float else "")
        + "/list/dict",
    )


def _dumps(value: Any, *, allow_float: bool) -> bytes:
    _check(value, "$", 0, allow_float=allow_float)
    try:
        return rfc8785.dumps(value)
    except rfc8785.CanonicalizationError as exc:  # NaN/Inf/孤立代理/越界整数
        raise CanonicalError(E_INVALID_NUMBER, f"rfc8785 拒绝该值：{exc}") from exc


# ---------------------------------------------------------------------------
# 生产入口
# ---------------------------------------------------------------------------


def canonical_json(value: Any) -> bytes:
    """RFC 8785 UTF-8 字节（键字典序 = UTF-16 码元序、无空白、数组保序）。

    `float` 允许通过（JCS 本身要处理 IEEE 754）；语义投影请用 `semantic_bytes`。
    """

    return _dumps(value, allow_float=True)


def semantic_bytes(value: Any) -> bytes:
    """语义投影的规范化字节：**禁止浮点**、整数限安全区间、深度受限。"""

    return _dumps(value, allow_float=False)


def sha256_hex(data: bytes) -> str:
    """裸 64 位小写 hex（与 v0 evidence/manifest 口径一致，P1.1 裁决不加前缀）。"""

    return hashlib.sha256(data).hexdigest()


def semantic_hash(value: Any) -> str:
    """`semantic_bytes(value)` 的 SHA-256（裸 hex）。"""

    return sha256_hex(semantic_bytes(value))


# ---------------------------------------------------------------------------
# 契约 §3 三式
# ---------------------------------------------------------------------------


def page_hash(page_semantics: Mapping[str, Any]) -> str:
    """`SHA256(canonical_json(PageSemantics))`。"""

    return semantic_hash(page_semantics)


def file_hash(file_semantics: Mapping[str, Any]) -> str:
    """`SHA256(canonical_json(FileSemantics))`。"""

    return semantic_hash(file_semantics)


def tree_hash(projection: Mapping[str, Any]) -> str:
    """`SHA256(canonical_json({space_id,root_page_id,pages,files,relations,aliases}))`。

    输入键集必须**精确**等于 `TREE_KEYS`：这是「不可只看一个 tree_hash」之外的另一道
    纪律——把 consistency/coverage 混进语义哈希会让同一语义在不同观测证据下算出不同值。
    """

    if not isinstance(projection, Mapping):
        raise CanonicalError(E_SEMANTICS_SHAPE, f"tree_hash 输入必须是映射：{type(projection).__name__}")
    keys = set(projection)
    if keys != set(TREE_KEYS):
        raise CanonicalError(
            E_SEMANTICS_SHAPE,
            f"tree_hash 输入键集必须是 {sorted(TREE_KEYS)}，实际 {sorted(keys)}"
            "（consistency/coverage/created_at 不是语义内容）",
        )
    return semantic_hash({key: projection[key] for key in TREE_KEYS})


# ---------------------------------------------------------------------------
# 读取（严格读：外部导入的快照文档在读取期就被拦，而不是悄悄重算）
# ---------------------------------------------------------------------------


def _reject_number(token: str) -> Any:
    raise CanonicalError(E_NUMBER_NOT_INTEGER, f"语义投影里出现非整数数值记法：{token!r}")


def _reject_constant(token: str) -> Any:
    raise CanonicalError(E_INVALID_NUMBER, f"语义投影里出现非有限常量：{token}")


def _pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: set[str] = set()
    for key, _ in items:
        if key in seen:
            raise CanonicalError(E_DUPLICATE_KEY, f"重复键：{key!r}（JCS 不接受重复键）")
        seen.add(key)
    return dict(items)


def loads_checked(data: str | bytes, *, allow_float: bool = False) -> Any:
    """严格读取语义投影：拒绝浮点/指数记法/重复键/NaN/越界整数/超深嵌套。

    与 `semantic_bytes` 是**同一口径的读写两面**：写侧不产生浮点，读侧见到浮点就报错
    （外部导入的 `arca-wiki/snapshot/v1` 若含 `1e3`，在此立即失败，而不是被悄悄重算成整数）。

    `allow_float=True` 是给**宿主数据**留的窄口（Native Extension payload：JCS 文本，
    真实宿主值可能含有限浮点）。即便放行浮点，`NaN`/`Infinity`、重复键、越界整数、
    超深嵌套仍一律拒绝——宽松 `json.loads` 会把 `NaN` 读成 `float('nan')`，那是 JSON 规范外的值。
    """

    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CanonicalError(E_NOT_UTF8, f"快照文档必须是 UTF-8：{exc}") from exc
    elif isinstance(data, str):
        text = data
    else:
        raise CanonicalError(E_UNSUPPORTED_TYPE, f"loads_checked 只接受 str/bytes：{type(data).__name__}")
    try:
        value = json.loads(
            text,
            parse_float=float if allow_float else _reject_number,
            parse_constant=_reject_constant,
            object_pairs_hook=_pairs,
        )
    except CanonicalError:
        raise
    except json.JSONDecodeError as exc:
        raise CanonicalError(E_NOT_UTF8, f"不是合法 JSON：{exc.msg}（第 {exc.lineno} 行）") from exc
    except RecursionError as exc:  # 深度攻击：不把解释器栈错误抛给调用方
        raise CanonicalError(E_TOO_DEEP, "嵌套过深，JSON 解析器拒绝") from exc
    # int 解析后仍要查安全区间与深度（`json` 会把 10**29 精确解析成大整数）
    _check(value, "$", 0, allow_float=allow_float)
    return value


# ---------------------------------------------------------------------------
# 手写参考实现 —— **只作测试预言机**
# ---------------------------------------------------------------------------

_ESCAPES: dict[int, str] = {code: "\\u%04x" % code for code in range(0x20)}
_ESCAPES.update(
    {0x08: "\\b", 0x0C: "\\f", 0x0A: "\\n", 0x0D: "\\r", 0x09: "\\t", 0x22: '\\"', 0x5C: "\\\\"}
)


def _ref_string(value: str) -> str:
    out = ['"']
    for char in value:
        code = ord(char)
        if 0xD800 <= code <= 0xDFFF:
            raise CanonicalError(E_INVALID_NUMBER, "孤立代理不能进 JCS 文本")
        out.append(_ESCAPES.get(code, char))
    out.append('"')
    return "".join(out)


def _ref_number(value: float) -> str:
    if value != value or value in (float("inf"), float("-inf")):
        raise CanonicalError(E_INVALID_NUMBER, "非有限浮点不能进 JCS 文本")
    if value == 0:
        return "0"  # -0.0 -> 0
    sign = "-" if value < 0 else ""
    text = repr(abs(value))  # 最短往返
    exponent = 0
    if "e" in text:
        text, _, exp = text.partition("e")
        exponent = int(exp)
    whole, _, frac = text.partition(".")
    raw = whole + frac
    point = len(whole)
    lead = len(raw) - len(raw.lstrip("0"))
    digits = raw[lead:]
    k = exponent + (point - lead) - 1  # tech-deep-dive §1.2.8 的坑：漏掉 (point-lead) 就整体偏移
    digits = digits.rstrip("0") or "0"
    if -6 <= k < 21:
        if k >= 0:
            if len(digits) <= k + 1:
                return sign + digits + "0" * (k + 1 - len(digits))
            return sign + digits[: k + 1] + "." + digits[k + 1 :]
        return sign + "0." + "0" * (-k - 1) + digits
    mantissa = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
    return sign + mantissa + "e" + ("+" if k >= 0 else "-") + str(abs(k))


def _ref_dump(value: Any, depth: int = 0) -> str:
    if depth > DEPTH_LIMIT:
        raise CanonicalError(E_TOO_DEEP, f"嵌套深度超过 {DEPTH_LIMIT}")
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        if not SAFE_MIN <= value <= SAFE_MAX:
            raise CanonicalError(E_NUMBER_OUT_OF_RANGE, f"整数超出安全区间：{value}")
        return str(value)
    if isinstance(value, float):
        return _ref_number(value)
    if isinstance(value, str):
        return _ref_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_ref_dump(item, depth + 1) for item in value) + "]"
    if isinstance(value, Mapping):
        for key in value:
            if not isinstance(key, str):
                raise CanonicalError(E_KEY_NOT_STRING, f"对象键必须是字符串：{key!r}")
        items = sorted(value.items(), key=lambda kv: kv[0].encode("utf-16-be"))
        return "{" + ",".join(_ref_string(k) + ":" + _ref_dump(v, depth + 1) for k, v in items) + "}"
    raise CanonicalError(E_UNSUPPORTED_TYPE, f"不可规范化的类型 {type(value).__name__}")


def canonical_json_reference(value: Any) -> bytes:
    """手写 JCS 参考实现（**测试预言机**；生产禁止调用）。"""

    return _ref_dump(value).encode("utf-8")


def assert_canonical_agreement(value: Any) -> None:
    """生产实现（`rfc8785`）与手写预言机必须逐字节一致；不一致即抛 `canonical_disagreement`。"""

    produced = canonical_json(value)
    expected = canonical_json_reference(value)
    if produced != expected:
        raise CanonicalError(
            E_DISAGREEMENT,
            f"rfc8785 与参考实现不一致：rfc8785={produced!r} reference={expected!r}",
        )


__all__ = [
    "DEPTH_LIMIT",
    "SAFE_MAX",
    "SAFE_MIN",
    "TREE_KEYS",
    "assert_canonical_agreement",
    "canonical_json",
    "canonical_json_reference",
    "file_hash",
    "loads_checked",
    "page_hash",
    "semantic_bytes",
    "semantic_hash",
    "sha256_hex",
    "tree_hash",
]

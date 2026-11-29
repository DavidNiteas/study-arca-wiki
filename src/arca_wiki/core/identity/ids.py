"""逻辑标识：命名空间 + 时间有序不透明 ID（契约 Page与File §1）。

契约要点与落法：

1. `space_id`/`page_id`/`file_id`/`relation_id` 均为不透明字符串，创建后不可变
   （`str` 天然不可变；本模块不提供任何改写入口）。
2. PageId/FileId 使用不同命名空间，**禁止互相转换或继承**：本模块没有任何
   `as_page_id(file_id)` 之类的转换函数；`validate_id(value, "page")` 遇到
   `file_` 前缀直接抛 `InvalidId`——命名空间不匹配即非法，而不是「换个类型继续用」。
3. 标题/slug/路径/飞书 token/数据库主键都不是逻辑 ID：本模块只认前缀 + 后缀形状，
   不认任何宿主字段。

ID 形状（本库自生成，ULID 风格，纯 stdlib）：

```text
page_  +  26 位 Crockford Base32  =  48 位 UTC 毫秒时间戳（10 字符） + 80 位随机熵（16 字符）
```

字典序即时间序；同毫秒内单调递进（进程内单调计数，避免同毫秒批量生成时乱序）。
Crockford Base32 跳过 I/L/O/U，因此不会与 0/1 混淆。

契约称 ID 为「不透明字符串」，所以**记录层校验只要求命名空间前缀 + 安全字符集**
（允许 `page_root`、`page_a` 这类手写/外部导入 ID）；严格的 26 位形状仅用于
本库自生成 ID 的自检（`is_canonical_id`）。见施工报告的偏离记录 D2。
"""

from __future__ import annotations

import re
import time
from secrets import token_bytes

from ..errors import InvalidId

#: Crockford Base32（去掉 I/L/O/U）
CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

#: 后缀长度：10 位时间（48 bit）+ 16 位随机（80 bit）
TIME_CHARS = 10
RANDOM_CHARS = 16
ID_SUFFIX_LENGTH = TIME_CHARS + RANDOM_CHARS

#: 随机熵字节数（80 bit）
RANDOM_ENTROPY_BYTES = RANDOM_CHARS * 5 // 8

#: 48 位毫秒时间戳上限
MAX_TIMESTAMP_MS = (1 << 48) - 1

#: 命名空间 → 前缀
NAMESPACE_PREFIX: dict[str, str] = {
    "space": "space_",
    "page": "page_",
    "file": "file_",
    "relation": "rel_",
}

#: 前缀 → 命名空间
PREFIX_NAMESPACE: dict[str, str] = {prefix: name for name, prefix in NAMESPACE_PREFIX.items()}

NAMESPACES = tuple(NAMESPACE_PREFIX)

#: 记录层可接受的后缀字符集（不透明 ID 的安全子集：排除分隔符/空白/控制字符）
_SAFE_SUFFIX_RE = re.compile(r"^[A-Za-z0-9_-]+$")

#: 严格形状（本库自生成）
_CANONICAL_SUFFIX_RE = re.compile(rf"^[{CROCKFORD_ALPHABET}]{{{ID_SUFFIX_LENGTH}}}$")

#: 进程内单调状态：(毫秒, 随机数)
_LAST: tuple[int, int] = (0, 0)

_RANDOM_MASK = (1 << (RANDOM_ENTROPY_BYTES * 8)) - 1


def _encode(value: int, length: int) -> str:
    """把整数编码为定长 Crockford Base32（大端）。"""

    chars: list[str] = []
    for _ in range(length):
        chars.append(CROCKFORD_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def _decode(text: str) -> int:
    value = 0
    for char in text:
        value = (value << 5) | CROCKFORD_ALPHABET.index(char)
    return value


def split_id(value: str) -> tuple[str, str]:
    """拆成 (命名空间, 后缀)。前缀未知或形状非法抛 `InvalidId`。"""

    if not isinstance(value, str):
        raise InvalidId(f"ID 必须是字符串：{value!r}")
    for prefix, namespace in PREFIX_NAMESPACE.items():
        if value.startswith(prefix):
            suffix = value[len(prefix) :]
            if not suffix:
                raise InvalidId(f"ID 缺少后缀：{value!r}")
            return namespace, suffix
    raise InvalidId(f"ID 前缀不属于已知命名空间 {NAMESPACES}：{value!r}")


def validate_id(value: str, namespace: str) -> str:
    """校验 ID 属于指定命名空间且形状合法，返回原值。

    命名空间不匹配时抛 `InvalidId`——这就是「不同命名空间禁止互转」的执行点。
    """

    if namespace not in NAMESPACE_PREFIX:
        raise InvalidId(f"未知命名空间：{namespace!r}")
    actual, suffix = split_id(value)
    if actual != namespace:
        raise InvalidId(f"命名空间不匹配：期望 {namespace}，实际 {actual}（{value!r}）")
    if not _SAFE_SUFFIX_RE.match(suffix):
        raise InvalidId(f"ID 后缀含非法字符：{value!r}")
    return value


def validate_space_id(value: str) -> str:
    return validate_id(value, "space")


def validate_page_id(value: str) -> str:
    return validate_id(value, "page")


def validate_file_id(value: str) -> str:
    return validate_id(value, "file")


def validate_relation_id(value: str) -> str:
    return validate_id(value, "relation")


def is_valid_id(value: object, namespace: str) -> bool:
    """不抛异常的形状检查。"""

    try:
        validate_id(value, namespace)  # type: ignore[arg-type]
    except InvalidId:
        return False
    return True


def is_canonical_id(value: object, namespace: str) -> bool:
    """严格形状检查：命名空间前缀 + 26 位大写 Crockford 后缀。"""

    if not isinstance(value, str):
        return False
    try:
        actual, suffix = split_id(value)
    except InvalidId:
        return False
    if actual != namespace:
        return False
    return bool(_CANONICAL_SUFFIX_RE.match(suffix))


def timestamp_of(value: str, namespace: str | None = None) -> int:
    """从严格形状 ID 解出毫秒时间戳（仅供诊断/排序断言）。"""

    actual, suffix = split_id(value)
    if namespace is not None and actual != namespace:
        raise InvalidId(f"命名空间不匹配：期望 {namespace}，实际 {actual}（{value!r}）")
    if not _CANONICAL_SUFFIX_RE.match(suffix):
        raise InvalidId(f"ID 不是严格形状，无法解出时间戳：{value!r}")
    return _decode(suffix[:TIME_CHARS])


def mint_id(
    namespace: str,
    *,
    timestamp_ms: int | None = None,
    entropy: bytes | None = None,
) -> str:
    """生成一个 ID。

    - `timestamp_ms`：UTC 毫秒时间戳；缺省取当前时钟。
    - `entropy`：80 位随机熵（测试可注入以固定取值）；缺省取 `secrets.token_bytes`。

    进程内保证单调：同毫秒内新 ID 的后缀严格大于上一个；时钟回拨则钳到上次时间戳。
    显式注入 `entropy` 时不做单调修正（用例需要确定性）。
    """

    global _LAST

    if namespace not in NAMESPACE_PREFIX:
        raise InvalidId(f"未知命名空间：{namespace!r}")

    now_ms = int(time.time() * 1000) if timestamp_ms is None else int(timestamp_ms)
    if not 0 <= now_ms <= MAX_TIMESTAMP_MS:
        raise InvalidId(f"时间戳超出 48 位范围：{now_ms}")

    if entropy is not None:
        if len(entropy) != RANDOM_ENTROPY_BYTES:
            raise InvalidId(f"熵必须为 {RANDOM_ENTROPY_BYTES} 字节，实际 {len(entropy)}")
        random_part = int.from_bytes(entropy, "big")
    else:
        random_part = int.from_bytes(token_bytes(RANDOM_ENTROPY_BYTES), "big")
        last_ms, last_random = _LAST
        if now_ms < last_ms:
            now_ms = last_ms
        if now_ms == last_ms:
            random_part = max(random_part, last_random + 1)
            if random_part > _RANDOM_MASK:
                now_ms = min(last_ms + 1, MAX_TIMESTAMP_MS)
                random_part &= _RANDOM_MASK
        _LAST = (now_ms, random_part)

    return NAMESPACE_PREFIX[namespace] + _encode(now_ms, TIME_CHARS) + _encode(random_part, RANDOM_CHARS)


def new_space_id(**kwargs: object) -> str:
    return mint_id("space", **kwargs)  # type: ignore[arg-type]


def new_page_id(**kwargs: object) -> str:
    return mint_id("page", **kwargs)  # type: ignore[arg-type]


def new_file_id(**kwargs: object) -> str:
    return mint_id("file", **kwargs)  # type: ignore[arg-type]


def new_relation_id(**kwargs: object) -> str:
    return mint_id("relation", **kwargs)  # type: ignore[arg-type]

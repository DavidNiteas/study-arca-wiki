"""同级顺序：六位非负整数字符串（契约 Page与File §2）。

契约原文（摘要）：

- `order`：六位非负整数字符串，同级按字典序排序。
- 同级 order 唯一；插入优先使用间隙，间隙不足时对该同级组确定性重编号。
- 重编号只改变 order，不改变 PageId、正文和引用。

六位定宽使「字典序 == 数值序」，所以契约承诺的是可观察先后，不是编码本身。

本模块提供的三件原语：

- `between_order(prev, next)`：在相邻两个 order 之间取间隙值（头插/尾插同样适用）；
  间隙不足抛 `OrderExhausted`（core 自定义异常，P1.6 映射为 forge 错误码）。
- `renumber(sibling_orders)`：确定性重编号——保序压缩为等距序列。
- `equidistant_orders(count)`：把 n 个位置铺成等距序列（显式重排时用）。

步长 `DEFAULT_STEP = 1024`：插入时留出可继续细分的间隙；头/尾插入空间不够时取
剩余区间的一半，避免一次跳到底（跳底会让下一次追加立刻耗尽）。
"""

from __future__ import annotations

import re
from typing import Sequence

from ..errors import InvalidOrder, OrderExhausted

ORDER_DIGITS = 6
ORDER_BASE = 10
ORDER_MAX_VALUE = 10**ORDER_DIGITS - 1  # 999999
ORDER_MIN = "0" * ORDER_DIGITS  # "000000"
ORDER_MAX = str(ORDER_MAX_VALUE)  # "999999"

#: 间隙插入的默认步长
DEFAULT_STEP = 1024

_ORDER_RE = re.compile(rf"^\d{{{ORDER_DIGITS}}}$")


def validate_order(value: str) -> str:
    """六位非负整数字符串，否则抛 `InvalidOrder`。"""

    if not isinstance(value, str):
        raise InvalidOrder(f"order 必须是字符串：{value!r}")
    if not _ORDER_RE.match(value):
        raise InvalidOrder(f"order 必须是 {ORDER_DIGITS} 位非负整数字符串：{value!r}")
    return value


def is_valid_order(value: object) -> bool:
    return isinstance(value, str) and bool(_ORDER_RE.match(value))


def order_value(value: str) -> int:
    return int(validate_order(value))


def format_order(number: int) -> str:
    if not isinstance(number, int) or isinstance(number, bool):
        raise InvalidOrder(f"order 数值必须是整数：{number!r}")
    if not 0 <= number <= ORDER_MAX_VALUE:
        raise InvalidOrder(f"order 数值越界：{number}")
    return str(number).zfill(ORDER_DIGITS)


def initial_order() -> str:
    """首个同级项的 order（契约示例：根页 "000000"）。"""

    return ORDER_MIN


def between_order(prev: str | None, next: str | None) -> str:
    """在 prev 与 next 之间取一个新 order。

    - `prev=None` 表示插到同级最前；`next=None` 表示插到最后。
    - 两端都为空时返回 `initial_order()`。
    - 两端相同/逆序、或间隙不足（相邻且差 1）→ 抛 `OrderExhausted`。

    调用方拿到 `OrderExhausted` 后应对该同级组 `renumber` 并重试一次。
    """

    if prev is None and next is None:
        return initial_order()

    if prev is None:
        assert next is not None
        next_value = order_value(next)
        candidate = next_value - DEFAULT_STEP
        if candidate < 0:
            candidate = next_value // 2 if next_value > 0 else -1
        if candidate < 0:
            raise OrderExhausted(f"同级头部无间隙：next={next}")
        return format_order(candidate)

    if next is None:
        prev_value = order_value(prev)
        candidate = prev_value + DEFAULT_STEP
        if candidate > ORDER_MAX_VALUE:
            candidate = prev_value + (ORDER_MAX_VALUE - prev_value) // 2
        if candidate <= prev_value:
            raise OrderExhausted(f"同级尾部无间隙：prev={prev}")
        return format_order(candidate)

    prev_value = order_value(prev)
    next_value = order_value(next)
    if prev_value >= next_value:
        raise InvalidOrder(f"prev 必须小于 next：prev={prev} next={next}")
    gap = next_value - prev_value
    if gap < 2:
        raise OrderExhausted(f"同级间隙不足：prev={prev} next={next}")
    return format_order(prev_value + gap // 2)


def equidistant_orders(count: int) -> tuple[str, ...]:
    """把 `count` 个位置铺成等距序列（从 000000 起，整数均分 0..999999）。"""

    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        raise InvalidOrder(f"count 必须是非负整数：{count!r}")
    if count == 0:
        return ()
    step = ORDER_MAX_VALUE // count
    return tuple(format_order(index * step) for index in range(count))


def renumber(sibling_orders: Sequence[str]) -> tuple[str, ...]:
    """确定性重编号：保序压缩为等距序列。

    输入是该同级组当前的 order 集合（顺序任意）；返回**按输入排序后**逐个对应的
    新 order。调用方用 `zip(sorted(sibling_orders), renumber(...))` 建 old→new 映射。
    只改 order，不改 PageId/正文/引用（契约 Page §2）。
    """

    validated = sorted(validate_order(item) for item in sibling_orders)
    return equidistant_orders(len(validated))


def sort_orders(sibling_orders: Sequence[str]) -> tuple[str, ...]:
    """按 order 字典序排序（同级阅读次序）。"""

    return tuple(sorted(validate_order(item) for item in sibling_orders))

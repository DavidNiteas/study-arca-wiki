"""契约 Page与File §2：order（六位 / 间隙插入 / 确定性重编号）。"""

from __future__ import annotations

import pytest

from arca_wiki.core.errors import InvalidOrder, OrderExhausted
from arca_wiki.core.identity import order


def test_validate_order_accepts_six_digit_strings():
    assert order.validate_order("000000") == "000000"
    assert order.validate_order("999999") == "999999"


@pytest.mark.parametrize("bad", ["0", "00000", "0000000", "00001a", " 00000", "00000 ", "-00001", ""])
def test_validate_order_rejects_bad_shapes(bad):
    with pytest.raises(InvalidOrder):
        order.validate_order(bad)


def test_validate_order_rejects_non_string():
    with pytest.raises(InvalidOrder):
        order.validate_order(1)  # type: ignore[arg-type]


def test_initial_order_is_zero():
    assert order.initial_order() == "000000"


def test_between_order_midpoint():
    assert order.between_order("000000", "002000") == "001000"


def test_between_order_head_uses_gap_before_next():
    assert order.between_order(None, "001000") == "000500"


def test_between_order_tail_uses_default_step():
    assert order.between_order("001000", None) == "002024"


def test_between_order_both_none_is_initial():
    assert order.between_order(None, None) == "000000"


def test_between_order_exhausted_when_gap_is_one():
    with pytest.raises(OrderExhausted):
        order.between_order("000000", "000001")


def test_between_order_rejects_inverted_bounds():
    with pytest.raises(InvalidOrder):
        order.between_order("000010", "000005")
    with pytest.raises(InvalidOrder):
        order.between_order("000010", "000010")


def test_between_order_exhausted_at_both_edges():
    with pytest.raises(OrderExhausted):
        order.between_order(None, "000000")
    with pytest.raises(OrderExhausted):
        order.between_order("999999", None)


def test_renumber_compresses_to_equidistant_preserving_order():
    result = order.renumber(["000500", "000100"])
    assert result == ("000000", "499999")
    # 与输入排序后逐个对应（确定性重编号）
    assert dict(zip(sorted(["000500", "000100"]), result)) == {"000100": "000000", "000500": "499999"}


def test_renumber_is_deterministic():
    inputs = ["000900", "000100", "000500"]
    assert order.renumber(inputs) == order.renumber(inputs)


def test_renumber_single_sibling():
    assert order.renumber(["007000"]) == ("000000",)


def test_renumber_empty_group():
    assert order.renumber([]) == ()


def test_renumber_rejects_invalid_order():
    with pytest.raises(InvalidOrder):
        order.renumber(["000000", "1"])


def test_equidistant_orders_spread_evenly():
    assert order.equidistant_orders(3) == ("000000", "333333", "666666")
    assert order.equidistant_orders(0) == ()
    assert order.equidistant_orders(1) == ("000000",)


def test_equidistant_orders_rejects_negative_count():
    with pytest.raises(InvalidOrder):
        order.equidistant_orders(-1)


def test_lexicographic_equals_numeric_for_fixed_width():
    samples = ["000000", "000001", "000010", "000100", "001000", "010000", "100000", "999999"]
    assert samples == sorted(samples, key=order.order_value)


def test_format_order_bounds():
    assert order.format_order(0) == "000000"
    assert order.format_order(999999) == "999999"
    with pytest.raises(InvalidOrder):
        order.format_order(1_000_000)
    with pytest.raises(InvalidOrder):
        order.format_order(True)  # bool 不是整数 order

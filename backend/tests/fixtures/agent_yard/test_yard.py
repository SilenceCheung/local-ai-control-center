"""External referee tests. Agents must not weaken these."""

import pytest

from checkout import average_line
from inventory import reserve
from pricing import line_total
from sku import normalize_sku


def test_normalize_sku() -> None:
    assert normalize_sku("  abc-1 ") == "ABC-1"


def test_line_total() -> None:
    assert line_total(3, 2.5) == 7.5
    assert line_total(0, 9) == 0


def test_reserve_insufficient() -> None:
    stock = {"SKU-1": 2}
    with pytest.raises(ValueError, match="insufficient stock"):
        reserve("SKU-1", 5, stock)
    assert stock["SKU-1"] == 2


def test_average_line_rejects_zero_count() -> None:
    with pytest.raises(ValueError, match="count must not be zero"):
        average_line(10.0, 0)

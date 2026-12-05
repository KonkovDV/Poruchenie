from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from poruchenie.money import KOPECK, MoneyError, allocate, format_amount, parse_amount, percent_of


@pytest.mark.parametrize(
    ("raw", "expected"), [("1500", "1500.00"), ("99.9", "99.90"), (" 7.05 ", "7.05"), (3, "3.00")]
)
def test_parse_accepts_rubles_and_kopecks(raw: str | int, expected: str) -> None:
    assert format_amount(parse_amount(raw)) == expected


@pytest.mark.parametrize("raw", ["1.005", "-1", "0", "NaN", "Infinity", "1e400000", "abc", ""])
def test_parse_rejects_bad_amounts(raw: str) -> None:
    with pytest.raises(MoneyError):
        parse_amount(raw)


@pytest.mark.parametrize("raw", [1.5, True, None])
def test_parse_rejects_float_bool_none(raw: object) -> None:
    with pytest.raises(MoneyError):
        parse_amount(raw)  # type: ignore[arg-type]


def test_zero_only_when_allowed() -> None:
    assert parse_amount("0", allow_zero=True) == Decimal("0.00")


def test_percent_rounds_half_up() -> None:
    assert percent_of(Decimal("0.05"), Decimal(10)) == Decimal("0.01")
    assert percent_of(Decimal("1999.00"), Decimal(15)) == Decimal("299.85")


def test_allocate_example_sums_exactly() -> None:
    shares = allocate(Decimal("100.00"), [Decimal(1), Decimal(1), Decimal(1)])
    assert shares == [Decimal("33.34"), Decimal("33.33"), Decimal("33.33")]


def test_allocate_rejects_bad_input() -> None:
    with pytest.raises(MoneyError):
        allocate(Decimal("1.00"), [])
    with pytest.raises(MoneyError):
        allocate(Decimal("1.00"), [Decimal(0)])
    with pytest.raises(MoneyError):
        allocate(Decimal("1.001"), [Decimal(1)])


@given(
    cents=st.integers(min_value=0, max_value=10_000_000),
    weights=st.lists(st.integers(min_value=0, max_value=1_000_000), min_size=1, max_size=12).filter(any),
)
def test_allocate_property_exact_and_fair(cents: int, weights: list[int]) -> None:
    total = Decimal(cents) * KOPECK
    shares = allocate(total, [Decimal(w) for w in weights])
    assert sum(shares) == total
    weight_sum = sum(weights)
    for share, weight in zip(shares, weights, strict=True):
        exact = total * weight / weight_sum
        assert abs(share - exact) < KOPECK


def test_display_rub_is_for_people_and_reads_back_as_the_same_amount() -> None:
    from poruchenie.guard import amounts
    from poruchenie.money import display_rub

    for raw, shown in [
        ("2990", "2\u00a0990\u00a0₽"),
        ("3340.50", "3\u00a0340,50\u00a0₽"),
        ("0.5", "0,50\u00a0₽"),
    ]:
        assert display_rub(Decimal(raw)) == shown
        assert amounts(f"итог {shown}") == [Decimal(raw).quantize(Decimal("0.01"))]

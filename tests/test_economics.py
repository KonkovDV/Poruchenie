"""Модель оборота `scripts/economics.py`: формула, разброс и реестр допущений."""

from __future__ import annotations

import pytest
from economics import ASSUMPTIONS, base, spread, summary


def test_base_case_is_the_formula_written_by_hand() -> None:
    v = {a.key: a.base for a in ASSUMPTIONS}
    requests = v["links"] / (1 - v["late"] * v["lost"])  # сейчас магазин выдаёт links ссылок
    orders = requests * v["late"] * v["lost"] * v["won"]
    kept = v["margin"] - v["commission"] - v["tax"] - v["refunds"]
    profit = orders * v["check"] * kept - v["model_rub"] * (v["links"] + orders)
    result = base()
    assert result.orders == pytest.approx(orders)
    assert result.profit == pytest.approx(profit)


def test_spread_brackets_the_base_case_and_repeats_with_the_same_seed() -> None:
    low, high = spread()
    assert low < base().profit < high
    assert spread() == (low, high)


def test_every_assumption_has_ordered_bounds_and_a_source() -> None:
    keys = [a.key for a in ASSUMPTIONS]
    assert len(keys) == len(set(keys))
    for a in ASSUMPTIONS:
        assert a.low <= a.base <= a.high, a.key
        assert a.source.strip(), a.key


def test_summary_says_it_is_a_model() -> None:
    assert "в 80% исходов модели" in summary()

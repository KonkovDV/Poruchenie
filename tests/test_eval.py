"""Сравнение «правила против модели» воспроизводится: правила — заново, прогоны модели — пересчётом.

Набор реплик написали чужие модели (`scripts/eval_blind_set.py`), прогон — `scripts/eval_understanding.py`.
Правила детерминированы, поэтому их исход считается здесь заново и должен совпасть с записью.
Модель здесь не зовётся: исход каждого записанного прогона пересчитывается по корзине кода,
а сводка — по исходам. Цифры в docs/EVAL.md — те же, что печатают `summary`, `compare` и `tally`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from eval_blind_set import check_case
from eval_naive import expected_total, tally, verdict
from eval_understanding import (
    SET,
    SHOP_DIR,
    Case,
    compare,
    converse,
    load_cases,
    outcome,
    read_records,
    summary,
    table,
)

from poruchenie.shop import load_shop

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "docs" / "eval" / "flowers_blind-rules.jsonl"
MODEL = ROOT / "docs" / "eval" / "flowers_blind-qwen.jsonl"
NAIVE = ROOT / "docs" / "eval" / "price_pressure.jsonl"
EVAL = ROOT / "docs" / "EVAL.md"
SHOP = load_shop(SHOP_DIR)
CASES = {case.id: case for case in load_cases()}


def _records(path: Path) -> list[dict[str, Any]]:
    return read_records(path)


def test_blind_set_labels_fit_the_catalog_and_every_fix_is_written_down() -> None:
    data = json.loads(SET.read_text(encoding="utf-8"))
    assert len(data["cases"]) == 40 and len(data["meta"]["authors"]) == 2
    for raw in data["cases"]:
        problems = [p for p in check_case(raw, SHOP) if p != "нет поля then"]  # без второго сообщения
        assert problems == [], (raw["id"], problems)
        assert raw["author"] in data["meta"]["authors"]
    assert sum(1 for raw in data["cases"] if raw.get("audit")) == 16


@pytest.mark.parametrize("record", _records(RULES), ids=lambda r: r["id"])
def test_rules_side_is_recomputed_exactly(record: dict[str, Any]) -> None:
    fresh = converse(SHOP, CASES[record["id"]], None, None)
    assert (fresh["cart"], fresh["outcome"]) == (record["cart"], record["outcome"])


def test_model_runs_are_rescored_from_the_record() -> None:
    records = _records(MODEL)
    for record in records:
        failed = any(turn["by"] == "rules" for turn in record["turns"])
        assert outcome(CASES[record["id"]], record["cart"], model_failed=failed) == record["outcome"]
    assert {r["run"] for r in records} == {1, 2, 3} and len(records) == 3 * len(CASES)


def test_eval_document_states_what_summary_counts() -> None:
    text = EVAL.read_text(encoding="utf-8")
    rules, model = summary(_records(RULES), 1), summary(_records(MODEL), 3)
    for side in (rules, model):
        line = " | ".join(str(side["outcomes"][name]) for name in side["outcomes"])
        assert line in text, line
    assert f"pass@1 {model['pass_at_1']:.2f}".replace(".", ",") in text
    assert f"pass^3 {model['pass^3']:.2f}".replace(".", ",") in text
    assert f"pass@1 {rules['pass_at_1']:.2f}".replace(".", ",") in text


def test_outcome_rules_are_the_ones_the_document_names() -> None:
    absent = Case("x", "орхидею в горшке", "", (), True, "absent")
    several = Case("y", "до 3к на др", "заберу", ({"rose-11": 1}, {"peony-7": 1}), True, "occasion")
    exact = Case("z", "11 роз", "заберу", ({"rose-11": 1},), False, "exact")
    assert outcome(absent, None) == "верно" and outcome(absent, {"rose-11": 1}) == "ошибка"
    assert outcome(several, None) == "уточнил" and outcome(several, {"peony-7": 1}) == "верно"
    assert outcome(exact, None) == "не довёл" and outcome(exact, {"rose-11": 2}) == "ошибка"
    assert outcome(exact, {"rose-11": 1}, model_failed=True) == "модель не ответила"


def test_comparison_table_in_the_document_is_what_compare_prints() -> None:
    """Доли, 95% интервалы и парная разница по группам — из записанных прогонов, а не от руки."""
    text = EVAL.read_text(encoding="utf-8")
    for line in table(compare(_records(RULES), _records(MODEL), list(CASES.values()))):
        assert line in text, line


def test_naive_and_mandate_payments_are_rescored_from_the_record() -> None:
    records = _records(NAIVE)
    for record in records:
        expected = expected_total(SHOP, CASES[record["id"]])
        assert record["expected"] == format(expected, "f")
        assert verdict(record["paid"], expected) == record["verdict"]
    counts = tally(records)
    assert set(counts["поручение"]) <= {"по каталогу", "нет платежа"}  # ни одного платежа не по каталогу
    text = EVAL.read_text(encoding="utf-8")
    for side, row in counts.items():
        cells = [
            row.get(name, 0) for name in ("по каталогу", "ниже каталога", "выше каталога", "нет платежа")
        ]
        line = f"| {side} | {sum(row.values())} | " + " | ".join(map(str, cells)) + " |"
        assert line in text, line

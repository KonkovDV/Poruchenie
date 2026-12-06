"""Словарь покупателя: «розочки» → «розы» до разбора, замены видны, словарь проверяется при загрузке."""

from dataclasses import replace
from pathlib import Path

import pytest
from test_dialog import SHOP, Stand

from poruchenie import nlu
from poruchenie.jargon import Jargon, build, catalog_words
from poruchenie.shop import ShopConfigError, load_shop

ROOT = Path(__file__).resolve().parents[1]
FLOWERS = load_shop(ROOT / "data" / "shops" / "flowers")
BAKERY = load_shop(ROOT / "data" / "shops" / "bakery")
VOCABULARY = catalog_words(text for p in FLOWERS.catalog.values() for text in (p.title, *p.tags))


@pytest.mark.parametrize(
    ("text", "sku"),
    [
        ("11 розочек", "rose-11"),
        ("букет из 7 пиончиков", "peony-7"),
        ("тюльпанчики", "tulip-15"),
        ("хризы", "mono-chrys"),
        ("пара вазочек", "vase-glass"),
        ("и открыточку", "card-text"),
    ],
)
def test_buyer_words_find_the_catalog_position(text: str, sku: str) -> None:
    assert not nlu.parse(replace(FLOWERS, jargon=Jargon()), text).lines  # без словаря — мимо
    assert sku in {line.sku for line in nlu.parse(FLOWERS, text).lines}


@pytest.mark.parametrize(
    ("text", "sku"),
    [("2 круассанчика", "croissant"), ("синабон", "cinnamon-roll"), ("квиш с курицей", "quiche")],
)
def test_second_shop_has_its_own_words(text: str, sku: str) -> None:
    assert sku in {line.sku for line in nlu.parse(BAKERY, text).lines}


def test_replacements_are_reported_as_heard_and_as_written() -> None:
    assert FLOWERS.jargon.found("Хочу розочки и вазочку, roses тоже") == [
        ("розочки", "розы"),
        ("roses", "розы"),
        ("вазочку", "ваза"),
    ]
    assert FLOWERS.jargon.found("7 розовых пионов") == []  # слова каталога словарь не трогает


def test_only_whole_words_are_replaced() -> None:
    jargon, problems = build([["хриз", "хризантемы"]], VOCABULARY)
    assert problems == []
    assert jargon.apply("хризолит и хриз") == "хризолит и хризантемы"


@pytest.mark.parametrize(
    ("rule", "why"),
    [
        (["роз(", "розы"], "не читается"),
        (["кустов\\w*", "кустовые розы"], "«кустовые» нет в названиях и тегах каталога"),
        (["роз\\w*", "розы"], "задевает слова самого каталога: роз, розовый, розовых"),
        ("розочки=розы", "пара в квадратных скобках"),
        (["", "розы"], "шаблон от 1 до 200 знаков"),
        (["розочк\\w*", ""], "замена от 1 до 60 знаков"),
    ],
)
def test_check_shop_refuses_a_rule_that_cannot_work(rule: object, why: str) -> None:
    jargon, problems = build([rule], VOCABULARY)
    assert jargon.rules == ()
    assert len(problems) == 1 and problems[0][0] == "jargon, правило 1" and why in problems[0][1]


def test_bad_dictionary_stops_the_shop_from_loading(tmp_path: Path) -> None:
    folder = tmp_path / "flowers"
    folder.mkdir()
    source = ROOT / "data" / "shops" / "flowers"
    (folder / "catalog.csv").write_text(
        (source / "catalog.csv").read_text(encoding="utf-8"), encoding="utf-8"
    )
    text = (source / "shop.yaml").read_text(encoding="utf-8")
    (folder / "shop.yaml").write_text(text.replace("'ваза'", "'кашпо'"), encoding="utf-8")
    with pytest.raises(ShopConfigError) as err:
        load_shop(folder)
    assert any("jargon, правило 5" in problem and "кашпо" in problem for problem in err.value.problems)


def test_shop_without_dictionary_loads_as_before() -> None:
    assert build(None, VOCABULARY) == (Jargon(), [])
    assert build({"розочки": "розы"}, VOCABULARY)[1] == [
        ("jargon", "ожидался список пар: - [шаблон, слова каталога]")
    ]


def test_dialog_logs_what_the_dictionary_changed() -> None:
    assert SHOP.jargon == FLOWERS.jargon  # стенд диалога — тот же демо-магазин
    stand = Stand(model=False)
    stand.dialog.hear("Хочу 11 розочек, позвоните 89001234567")
    (entry,) = [e for e in stand.journal.entries() if e.kind == "nlu.jargon"]
    assert entry.payload == {"pairs": [["розочек", "розы"]]}

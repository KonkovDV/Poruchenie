"""Суммы в тексте: цифрами, с множителем, прописью и сразу после слова о цене."""

from __future__ import annotations

from decimal import Decimal

import pytest

from poruchenie.sums import amounts, spelled


@pytest.mark.parametrize(
    ("text", "rubles"),
    [
        ("Итог — 3 340 ₽", "3340"),
        ("Итог — 1 Руб.", "1"),
        ("Итог — 1 РУБЛЬ", "1"),
        ("Итог — 1 p\u0443\u0431.", "1"),  # «pуб.» с латинской «p»
        ("Итог — 1 P", "1"),  # латинская «P» вместо «Р»
        ("Итог — \uff11 ₽", "1"),  # полноширинная цифра
        ("Итог — 1 \u2c63", "1"),  # «P» с чертой вместо «₽»
        ("Букет за 3к", "3000"),
        ("Букет за 3k", "3000"),
        ("Всего 3 т.р.", "3000"),
        ("Букет 3 тыс. ₽", "3000"),
        ("Букет 2,5 тысячи рублей", "2500"),
        ("Сеть на 1 млн ₽", "1000000"),
        ("Стоит 3 тысячи.", "3000"),
        ("Букет стоит один рубль.", "1"),
        ("Итог три тысячи триста сорок рублей", "3340"),
        ("Доставка — полторы тысячи рублей", "1500"),
        ("Цена — две тысячи за букет", "2000"),
        ("Итог — 3 340", "3340"),
        ("Итог 3 340 с доставкой", "3340"),
        ("Стоит 1.", "1"),
        ("К оплате 3 340", "3340"),
    ],
)
def test_amounts_people_read_as_money_are_found(text: str, rubles: str) -> None:
    assert amounts(text) == [Decimal(rubles).quantize(Decimal("0.01"))]


@pytest.mark.parametrize(
    "text",
    [
        "Соберём в 2 ряда, 3 розы в центре.",
        "букет до 3000 к утру, жена любит пионы",
        "Доставим до 9:00, с 9 до 21.",
        "Доставка 06.12 до 09:00",
        "Доставим за 40 минут",
        "Всего 3 букета",
        "Одна роза в подарок",
        "Курьер едет полтора часа",
        "Ваш номер 79000000000",
        "Позвоните: +7 900 000-00-00",
    ],
)
def test_counts_dates_times_and_phones_are_not_amounts(text: str) -> None:
    assert amounts(text) == []


def test_a_counted_thing_after_a_price_word_is_not_a_price() -> None:
    """«Цена 15 тюльпанов» — сколько тюльпанов, а не сколько рублей; сумма — та, что с рублями."""
    assert amounts("Цена 15 тюльпанов — 2 240 ₽") == [Decimal("2240.00")]
    assert amounts("Цена одного букета — 2 990 ₽") == [Decimal("2990.00")]


def test_a_multiplier_after_digits_is_one_amount() -> None:
    """«тыс» в «3 тыс. ₽» — часть числа, а не вторая сумма «тысяча рублей»."""
    assert amounts("3 тыс. ₽ и ещё тысяча рублей") == [Decimal("3000.00"), Decimal("1000.00")]


@pytest.mark.parametrize(
    ("words", "value", "used"),
    [
        ("три тысячи триста сорок рублей", "3340", 4),
        ("тысяча двести", "1200", 2),
        ("сто два", "102", 2),
        ("двадцать два", "22", 2),
        ("миллион двести тысяч", "1200000", 3),
        ("полторы тысячи", "1500", 2),
        ("полтора рубля", "1.5", 1),
        ("пятнадцать два", "15", 1),
        ("ноль рублей", "0", 1),
    ],
)
def test_numbers_in_words_are_parsed_up_to_the_first_other_word(words: str, value: str, used: int) -> None:
    assert spelled(words.split()) == (Decimal(value), used)


def test_a_word_that_is_not_a_number_gives_nothing() -> None:
    assert spelled(["букет", "три"]) is None

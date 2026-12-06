"""Видимые формы текста: проверка видит то, что прочтёт человек, а не коды символов."""

from __future__ import annotations

import pytest

from poruchenie.visible import forms, visible

ZERO_WIDTH = "\u200b"
LATIN_O = "o"
CYRILLIC_ES = "\u0441"


@pytest.mark.parametrize(
    "hidden",
    [
        "\u200b",  # пробел нулевой ширины
        "\u00ad",  # мягкий перенос
        "\u2060",  # соединитель слов
        "\u2066",  # изоляция направления письма
        "\u202e",  # смена направления письма
        "\ufe0f",  # вариационный селектор
        "\U000e0041",  # тег
        "\u0301",  # ударение
        "\u3164",  # заполнитель хангыля
        "\u2800",  # пустой знак Брайля
    ],
)
def test_invisible_marks_inside_a_word_are_dropped(hidden: str) -> None:
    assert visible(f"Заказ опла{hidden}чен") == "Заказ оплачен"


def test_compatibility_forms_become_ordinary_characters() -> None:
    assert visible("Итог \uff13\uff13\uff14\uff10 \u20bd") == "Итог 3340 ₽"  # полноширинные цифры
    assert visible("2\u202f990 ₽") == "2 990 ₽"  # узкий пробел между разрядами
    assert visible("\ufb01le") == "file"  # лигатура


@pytest.mark.parametrize("lookalike", ["\u2c63", "\ua750", "\u20b1"])
def test_ruble_lookalikes_read_as_the_ruble_sign(lookalike: str) -> None:
    assert visible(f"Итог 1 {lookalike}") == "Итог 1 ₽"


def test_latin_twins_inside_a_russian_word_read_as_cyrillic() -> None:
    text = f"Заказ {LATIN_O}плачен"
    assert forms(text).cyrillic == "Заказ оплачен"
    assert forms(text).shown == text  # видимый текст не меняет буквы: двойники — только в форме для сверки


def test_a_word_made_only_of_latin_twins_reads_as_cyrillic() -> None:
    assert forms("ПОДПИСКА OTMEHEHA").cyrillic == "ПОДПИСКА ОТМЕНЕНА"


def test_cyrillic_twins_inside_an_english_word_read_as_latin() -> None:
    assert forms(f"{CYRILLIC_ES}reate_payment").latin == "create_payment"


def test_ordinary_words_keep_their_letters() -> None:
    text = "Оплата через ЮKassa, payment и Telegram"
    shown = forms(text)
    assert shown.shown == text
    assert shown.latin == text  # в «Оплата» и «Telegram» есть буквы без двойников
    assert "Telegram" in shown.cyrillic and "payment" in shown.cyrillic


def test_all_forms_have_the_same_length() -> None:
    """Позиции сумм в формах совпадают: найденное в одной форме сверяется с другой."""
    shown = forms(f"Итог 1 p{ZERO_WIDTH}уб., {LATIN_O}плачено, \uff11\uff10 ₽")
    assert len(shown.shown) == len(shown.cyrillic) == len(shown.latin)

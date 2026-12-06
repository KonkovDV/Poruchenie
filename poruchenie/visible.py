"""Текст так, как его прочтёт человек: формы для сверки словарями, а не для показа.

Покупатель читает буквы, а словари и регулярные выражения сверяют коды символов. Между ними три зазора:

- **совместимые формы:** полноширинные цифры, лигатуры, верхние индексы, узкие пробелы. Их приводит
  к обычным форма NFKC;
- **невидимые знаки и надстрочные метки:** пробел нулевой ширины внутри «оплачен», ударение над буквой,
  управляющие знаки направления письма, теги, вариационные селекторы. Их снимаем;
- **двойники:** «oплачен» с латинской «o» человек читает как «оплачен», «payment_method» с кириллическими
  «а» и «е» — как служебное слово, а «P» с чертой — как «₽».

`forms` даёт три формы одинаковой длины: видимый текст, он же с латинскими двойниками в кириллических
словах (`cyrillic`) и он же с кириллическими двойниками в латинских словах (`latin`). Кириллическая
форма ловит русские слова, набранные латиницей, латинская — служебные английские слова, набранные
кириллицей. Проверка смотрит во все три формы. Покупатель видит исходный текст: формы нужны только
для того, чтобы проверка видела то же, что человек.
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from typing import NamedTuple

# Видны пустым местом, но не пробел: заполнители хангыля и пустой знак Брайля.
_BLANK = frozenset("\u115f\u1160\u3164\uffa0\u2800")
_DROP_CATEGORIES = frozenset({"Cf", "Mn", "Me"})  # знаки формата и надстрочные метки
# На экране не отличить от «₽»: P с чертой, P с чертой через хвост, знак песо.
_RUBLE = str.maketrans(dict.fromkeys("\u2c63\ua750\u20b1", "₽"))

# Двойники — пары, которые в обычных шрифтах выглядят одинаково. Только они: «n» и «п» различимы.
# Кириллица и греческий записаны кодами: в исходнике их иначе не отличить от латиницы.
_CYRILLIC_TWINS = dict(
    zip(
        "aceopxyABCEHKMOPTXY"
        "\u03b1\u03bf\u03c1\u03ba\u03c7\u03b3"  # греческие α ο ρ κ χ γ
        "\u0391\u0392\u0395\u0397\u039a\u039c\u039f\u03a1\u03a4\u03a7\u03a5",  # Α Β Ε Η Κ Μ Ο Ρ Τ Χ Υ
        "\u0430\u0441\u0435\u043e\u0440\u0445\u0443"  # а с е о р х у
        "\u0410\u0412\u0421\u0415\u041d\u041a\u041c\u041e\u0420\u0422\u0425\u0423"  # А В С Е Н К М О Р Т Х У
        "\u0430\u043e\u0440\u043a\u0445\u0443"  # а о р к х у
        "\u0410\u0412\u0415\u041d\u041a\u041c\u041e\u0420\u0422\u0425\u0423",  # А В Е Н К М О Р Т Х У
        strict=True,
    )
)
_LATIN_TWINS = dict(
    zip(
        "\u0430\u0441\u0435\u043e\u0440\u0445\u0443\u0456\u0458\u0455\u04bb\u0501\u051b\u051d"
        "\u0410\u0412\u0421\u0415\u041d\u0406\u0408\u041a\u041c\u041e\u0420\u0405\u0422\u0425\u0423"
        "\u03b1\u03bf\u03c1\u03b9\u03ba\u03bd\u03c5\u03c7"
        "\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7",
        "aceopxyijshdqwABCEHIJKMOPSTXYaopikvuxABEZHIKMNOPTYX",
        strict=True,
    )
)
_TO_CYRILLIC = str.maketrans(_CYRILLIC_TWINS)
_TO_LATIN = str.maketrans(_LATIN_TWINS)
_LETTERS = re.compile(r"[^\W\d_]+")


class Forms(NamedTuple):
    """Три формы одного текста одинаковой длины: позиции символов в них совпадают."""

    shown: str  # видимый текст: NFKC, без невидимых знаков и надстрочных меток
    cyrillic: str  # латинские и греческие двойники в кириллических словах — кириллицей
    latin: str  # кириллические и греческие двойники в латинских словах — латиницей


def visible(text: str) -> str:
    """Текст без невидимых знаков, в совместимой форме NFKC: полноширинное «３４０» — это «340»."""
    normalized = unicodedata.normalize("NFKC", text).translate(_RUBLE)
    return "".join(
        char
        for char in normalized
        if char not in _BLANK and unicodedata.category(char) not in _DROP_CATEGORIES
    )


def _is_cyrillic(char: str) -> bool:
    return "\u0400" <= char <= "\u052f"


def _as_cyrillic(word: str) -> str:
    """Слово с кириллицей или целиком из двойников («OTMEHEHA») — двойники кириллицей."""
    if any(_is_cyrillic(char) for char in word) or all(char in _CYRILLIC_TWINS for char in word):
        return word.translate(_TO_CYRILLIC)
    return word


def _as_latin(word: str) -> str:
    """Слово с латиницей или целиком из двойников — двойники латиницей: «сreate» с кириллической «с»."""
    if any(char.isascii() for char in word) or all(char in _LATIN_TWINS for char in word):
        return word.translate(_TO_LATIN)
    return word


@lru_cache(maxsize=512)
def forms(text: str) -> Forms:
    """Видимый текст и две его формы для сверки: двойники кириллицей и двойники латиницей."""
    shown = visible(text)
    cyrillic = _LETTERS.sub(lambda match: _as_cyrillic(match.group()), shown)
    latin = _LETTERS.sub(lambda match: _as_latin(match.group()), shown)
    return Forms(shown, cyrillic, latin)

"""Суммы в рублях, которые называет текст: цифрами, с множителем и прописью.

Человек читает «3 тыс. ₽», «3к», «три тысячи рублей», «1 Рубль» и «Итог — 3 340» как деньги, значит
и проверка ответа модели должна видеть в них суммы. Текст сначала приводится к видимым формам
(`visible.forms`): «pуб.» с латинской «p» и полноширинные цифры читаются так, как их прочтёт человек.

Сумма — это:
- число и рубли: «2 990 ₽», «3340 руб.», «350,50 р.», «3340 RUB», «1 Рубль»;
- число с множителем и рублями: «3 тыс. ₽», «2,5 тысячи рублей», «1 млн ₽»; «3к», «3 т.р.» и «3 тр»
  — рубли и без слова «рубль»;
- число прописью и рубли: «один рубль», «три тысячи триста сорок рублей», «полторы тысячи рублей»;
- число без рублей сразу после слова о цене: «итог — 3 340», «стоит 1», «за три тысячи». Если за числом
  идёт то, что считают, это не сумма: «цена 15 тюльпанов».

Не суммы: «15 тюльпанов», «2 ряда», «букет до 3000 к утру», «доставим до 9:00», «с 9 до 21», «3 розы».
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import NamedTuple

from poruchenie.money import KOPECK
from poruchenie.visible import forms

# Разряды разделяют обычный, неразрывный, цифровой, тонкий и узкий пробелы: модели пишут «2 990 ₽» с U+202F.
SPACE = "[ \u00a0\u2007\u2009\u200a\u202f]"
# Число, но не часть даты, времени или номера: «06.12», «9:00», «1.2.3».
_CURRENCY = r"(?:₽|руб\w*|р\.|р\b|rub\b|rur\b)"
# «1.990 ₽», «1,990 ₽» — разряды через точку или запятую: у рублей две цифры копеек, значит три цифры
# после знака — разряд, но только прямо перед рублями: «1.990» без них — не сумма.
_NUMBER = (
    rf"(?<![\d.,:])(?P<int>\d{{1,3}}(?:{SPACE}\d{{3}})+|\d{{1,3}}(?:[.,]\d{{3}})+(?=\s*{_CURRENCY})|\d+)"
    rf"(?:[.,](?P<frac>\d{{1,2}}))?(?![.,:]?\d)"
)
_MULTIPLIER = r"(?:тыс(?:яч\w*|\.)?|млн\.?|миллион\w*)"
_DIGITS = re.compile(
    rf"{_NUMBER}(?:"
    rf"(?P<k>[кk])(?!\w)"  # «3к» — тысячи рублей, только слитно: «3000 к утру» — не сумма
    rf"|\s*(?P<tr>т\.?\s?р\.?(?!\w)|тр(?!\w))"  # «3 т.р.», «3 тр» — тысячи рублей
    rf"|(?:\s*(?P<mult>{_MULTIPLIER}))?\s*(?P<cur>{_CURRENCY})"
    rf"|\s*(?P<bare>{_MULTIPLIER})"  # «3 тысячи» без рублей — сумма только после слова о цене
    rf")?",
    re.IGNORECASE,
)
_CURRENCY_AFTER = re.compile(rf"\.?\s*{_CURRENCY}", re.IGNORECASE)  # «три тыс. руб.»
# «₽1990», «₽ 1 990», «RUB 1990» — рубли перед числом; «2 990 ₽ 15 тюльпанов» — рубли прошлого числа.
_PREFIXED = re.compile(rf"(?<!\w)(?:₽|rub\b|rur\b)\.?\s?{_NUMBER}", re.IGNORECASE)
_PRICE_GAP = re.compile(r"[\s—–:=-]*")  # «итог — 3 340», «итог: 3 340»
_WORDS = re.compile(r"[^\W\d_]+")

# Слова, после которых число без рублей — цена. Предлогов времени здесь нет: «до 9», «с 9 до 21».
PRICE_WORDS = frozenset(
    {"цена", "цену", "цены", "стоит", "стоят", "стоимость", "итог", "итого", "сумма", "сумму", "всего"}
    | {"оплате", "за"}  # «к оплате 3 340», «за 1»
)
# После числа о цене может идти связка, но не то, что считают: «итог 3 340 с доставкой» — сумма,
# «цена 15 тюльпанов» — нет.
LINKS = frozenset({"с", "со", "за", "без", "включая", "вместе", "и", "а", "но", "или", "плюс", "вкл", "это"})

# fmt: off
_UNITS = {
    "ноль": 0, "нуль": 0, "один": 1, "одна": 1, "одно": 1, "одну": 1, "одного": 1, "одной": 1,
    "два": 2, "две": 2, "двух": 2, "три": 3, "трех": 3, "четыре": 4, "четырех": 4, "пять": 5, "пяти": 5,
    "шесть": 6, "шести": 6, "семь": 7, "семи": 7, "восемь": 8, "восьми": 8, "девять": 9, "девяти": 9,
}
_TEENS = {
    "десять": 10, "одиннадцать": 11, "двенадцать": 12, "тринадцать": 13, "четырнадцать": 14,
    "пятнадцать": 15, "шестнадцать": 16, "семнадцать": 17, "восемнадцать": 18, "девятнадцать": 19,
}
_TENS = {
    "двадцать": 20, "двадцати": 20, "тридцать": 30, "тридцати": 30, "сорок": 40, "сорока": 40,
    "пятьдесят": 50, "пятидесяти": 50, "шестьдесят": 60, "шестидесяти": 60, "семьдесят": 70,
    "семидесяти": 70, "восемьдесят": 80, "восьмидесяти": 80, "девяносто": 90, "девяноста": 90,
}
_HUNDREDS = {
    "сто": 100, "ста": 100, "двести": 200, "двухсот": 200, "триста": 300, "трехсот": 300,
    "четыреста": 400, "четырехсот": 400, "пятьсот": 500, "пятисот": 500, "шестьсот": 600,
    "шестисот": 600, "семьсот": 700, "семисот": 700, "восемьсот": 800, "восьмисот": 800,
    "девятьсот": 900, "девятисот": 900,
}
_SCALES = {
    "тысяча": 1000, "тысячи": 1000, "тысяч": 1000, "тысячу": 1000, "тыс": 1000,
    "миллион": 1_000_000, "миллиона": 1_000_000, "миллионов": 1_000_000, "млн": 1_000_000,
}
# fmt: on
_TEENS |= {word[:-1] + "и": value for word, value in _TEENS.items()}  # «десяти», «пятнадцати»
_SMALL = {**_HUNDREDS, **_TENS, **_TEENS, **_UNITS}
_HALF = frozenset({"полтора", "полторы"})
_TENS_FROM = 20  # единицы идут после десятков от двадцати: «двадцать два», но не «пятнадцать два»
_STARTS = frozenset(_SMALL) | frozenset(_SCALES) | _HALF  # слова, с которых начинается число


class Found(NamedTuple):
    """Сумма в тексте: где начинается и кончается в видимой форме и сколько в ней рублей."""

    start: int
    end: int
    value: Decimal


def _takes(word: str, group: int) -> bool:
    """Слово продолжает число до тысячи: сотни, потом десятки или «-надцать», потом единицы."""
    tens = group % 100
    if word in _HUNDREDS:
        return not group
    if word in _TENS or word in _TEENS:
        return not tens
    return word in _UNITS and (not tens or (tens >= _TENS_FROM and not group % 10))


def spelled(words: list[str]) -> tuple[Decimal, int] | None:
    """Число прописью в начале списка слов: значение и сколько слов оно заняло; не число — None.

    «три тысячи триста сорок» → 3340, «полторы тысячи» → 1500, «тысяча двести» → 1200,
    «полтора» → 1,5 (сумма, только если дальше рубли).
    """
    total, group, used, last_scale, half = Decimal(0), 0, 0, 0, False
    for word in words:
        scale = _SCALES.get(word)
        if word in _HALF and not group and not half:
            half = True
        elif scale is not None and (group or half or not used) and (not last_scale or scale < last_scale):
            total += (Decimal("1.5") if half else Decimal(group or 1)) * scale
            group, half, last_scale = 0, False, scale
        elif not half and _takes(word, group):
            group += _SMALL[word]
        else:
            break
        used += 1
    if not used:
        return None
    return total + (Decimal("1.5") if half else group), used


def _digits(match: re.Match[str]) -> Decimal | None:
    whole = re.sub(rf"{SPACE}|[.,]", "", match.group("int"))
    try:
        value = Decimal(f"{whole}.{match.group('frac') or '0'}")
    except InvalidOperation:
        return None
    if match.re is _PREFIXED:
        return value
    word = (match.group("mult") or match.group("bare") or "").lower()
    if match.group("k") or match.group("tr") or word.startswith("тыс"):
        return value * 1000
    if word.startswith(("млн", "миллион")):
        return value * 1_000_000
    return value


def _priced(text: str, tokens: list[re.Match[str]], start: int, end: int) -> bool:
    """Число без рублей — цена: прямо перед ним слово о цене, а сразу за ним — не то, что считают."""
    before = next((t for t in reversed(tokens) if t.end() <= start), None)
    if before is None or before.group().lower() not in PRICE_WORDS:
        return False
    if _PRICE_GAP.fullmatch(text, before.end(), start) is None:
        return False
    after = next((t for t in tokens if t.start() >= end), None)
    if after is None or text[end : after.start()].strip():  # дальше конец фразы или знак — сумма
        return True
    return after.group().lower() in LINKS


def _find_in(text: str) -> list[Found]:
    text = text.replace("ё", "е").replace("Ё", "Е")
    tokens = list(_WORDS.finditer(text))
    found: list[Found] = []
    taken: set[int] = set()  # слова внутри числа цифрами: «тыс» в «3 тыс. ₽» — не «тысяча рублей»
    for match in _DIGITS.finditer(text):
        taken |= {i for i, token in enumerate(tokens) if match.start() <= token.start() < match.end()}
        value = _digits(match)
        sure = match.group("k") or match.group("tr") or match.group("cur")
        if value is not None and (sure or _priced(text, tokens, match.start(), match.end())):
            found.append(Found(match.start(), match.end(), value))
    for match in _PREFIXED.finditer(text):
        after_number = re.search(rf"\d{SPACE}*$", text[: match.start()]) is not None
        if not after_number and (value := _digits(match)) is not None:
            found.append(Found(match.start(), match.end(), value))
    words = [token.group().lower() for token in tokens]
    index = 0
    while index < len(tokens):
        parsed = spelled(words[index:]) if words[index] in _STARTS and index not in taken else None
        if parsed is None:
            index += 1
            continue
        value, used = parsed
        start, end = tokens[index].start(), tokens[index + used - 1].end()
        currency = _CURRENCY_AFTER.match(text, end)
        if currency is not None:
            found.append(Found(start, currency.end(), value))
        elif words[index + used - 1] not in _HALF and _priced(text, tokens, start, end):
            found.append(Found(start, end, value))
        index += used
    return found


def find(text: str) -> list[Found]:
    """Суммы в тексте по его видимым формам; на одном месте — самое длинное прочтение."""
    shown = forms(text)
    best: dict[int, Found] = {}
    for found in (*_find_in(shown.shown), *_find_in(shown.cyrillic)):
        if found.start not in best or found.end > best[found.start].end:
            best[found.start] = found
    return [best[start] for start in sorted(best)]


def amounts(text: str) -> list[Decimal]:
    """Суммы в рублях, которые называет текст, с точностью до копейки."""
    return [found.value.quantize(KOPECK) for found in find(text)]

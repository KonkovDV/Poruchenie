"""Персональные данные покупателя не уходят в модель (152-ФЗ).

Перед отправкой модели номера карт, телефоны, почта, адреса, паспорт, ИНН и СНИЛС заменяются
метками [КАРТА], [ТЕЛЕФОН], [ПОЧТА], [АДРЕС], [ПАСПОРТ], [ИНН], [СНИЛС]; второе другое значение
того же вида получает [ТЕЛЕФОН-2] и так далее. Настоящие значения остаются в памяти процесса,
в хранилище меток разговора: по ним код заполняет контакт для чека, а модель видит только метку.
Номер карты не хранится и там: платит покупатель на странице ЮKassa, агенту номер не нужен.

Поиск эвристический и осторожный. Карта — 13–19 цифр, проходящих проверку Луна; телефон —
российский номер в форматах +7 и 8 и мобильный из десяти цифр с 9; адрес — слова «ул.»,
«проспект», «д.», «кв.» и подобные рядом с номером дома, название улицы с номером после
«доставка», «адрес», «привезите» («доставка, Садовая 5») и улица-прилагательное с номером дома
(«Тверская 12»); паспорт — 4 + 6 цифр через пробел или после слова «паспорт»; ИНН человека
(12 цифр) и СНИЛС — только с верной контрольной суммой. ИНН организации (10 цифр) — не ПДн.
Номера заказов, цены и даты под эти правила не попадают.

Эвристика — не гарантия: адрес без улицы и номера («у метро, третий подъезд») она не найдёт.
Поэтому это второй рубеж; первый — модель не получает ни одного инструмента ЮKassa и не видит
чужих заказов, а в модели угроз маскирование записано как остаточный риск.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable
from typing import Literal

Kind = Literal["card", "phone", "email", "address", "passport", "inn", "snils"]
LABELS: dict[Kind, str] = {
    "card": "КАРТА",
    "phone": "ТЕЛЕФОН",
    "email": "ПОЧТА",
    "address": "АДРЕС",
    "passport": "ПАСПОРТ",
    "inn": "ИНН",
    "snils": "СНИЛС",
}
CARD_DIGITS = range(13, 20)
CARD_GROUP_MIN = 3  # карту пишут группами 4-4-4-4, 4-6-5 или 4-4-4-4-3: короче трёх цифр группы нет
_LUHN_DOUBLE = (0, 2, 4, 6, 8, 1, 3, 5, 7, 9)  # удвоенная цифра минус 9, если вышло больше 9

# Пробелы внутри чисел: обычный, неразрывный, цифровой, тонкий, волосяной и узкий неразрывный.
# Узкие ставят телефоны и модели: «4111 1111 1111 1111» с U+202F — та же карта.
_S = " \u00a0\u2007\u2009\u200a\u202f"
_SP = f"[{_S}]"
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Цифры, приклеенные к буквам («карта4111…»), тоже ищем; через дефис к другим цифрам — нет:
# так пишут идентификаторы платежей ЮKassa, а не карты.
_DIGIT_RUN = re.compile(rf"(?<![\d-])\d+(?:[{_S}-]\d+)*(?![\d-])")
_PHONE = re.compile(
    rf"(?<![\d+])(?:\+7|8|7)[{_S}-]?\(?\d{{3}}\)?[{_S}-]?\d{{3}}[{_S}-]?\d{{2}}[{_S}-]?\d{{2}}(?!\d)"
)
_ORDER_SIGN = re.compile(r"[№#]\s*$")  # «заказ № 80012345678» — номер заказа, а не телефон
_MOBILE = re.compile(
    rf"(?<![\d-])9\d{{2}}[{_S}-]?\d{{3}}[{_S}-]?\d{{2}}[{_S}-]?\d{{2}}(?![\d-])"
)  # 9161234567
_PASSPORT = re.compile(
    rf"(?<![\d-])\d{{2}}[{_S}]?\d{{2}}[{_S}]\d{{6}}(?![\d-])"  # 45 10 123456, 4510 123456
    rf"|(?i:паспорт\w*)[^\d]{{0,20}}?(\d{{4}}[{_S}]?\d{{6}})(?![\d-])"  # паспорт: 4510123456
)
_SNILS = re.compile(rf"(?<![\d-])\d{{3}}-\d{{3}}-\d{{3}}[{_S}-]\d{{2}}(?![\d-])|(?<![\d-])\d{{11}}(?![\d-])")
_INN = re.compile(r"(?<![\d-])\d{12}(?![\d-])")  # ИНН человека и ИП; ИНН организации — не ПДн

# Номер дома или квартиры: 5, 15а, 101к2, 12/1, 5-12.
_NUM = r"\d+(?:[а-яёa-z]\d*){0,2}(?:[/-]\d+(?:[а-яёa-z]\d*)?)?"
_UNIT = (
    r"(?i:д\.|д\b|дом\b|доме\b|корп\.|корпус[еа]?\b|к\.|стр\.|строени[ея]\b|кв\.|кв\b|квартир[аеуы]\b"
    r"|под\.|подъезд[еа]?\b|эт\.|этаж[еа]?\b|оф\.|офис[еа]?\b)"
)
_HOUSE_UNIT = r"(?i:д\.|д\b|дом\b|доме\b|кв\.|кв\b|квартир[аеуы]\b)"
_STREET_TYPES = (
    r"улиц[аеуы]\b|проспект[аеу]?\b|пр-к?т\b|переул(?:ок|ке|ка)\b|бульвар[аеу]?\b|шоссе\b"
    r"|набережн(?:ая|ой|ую)\b|проезд[аеу]?\b|площад[иь]\b|микрорайон[аеу]?\b"
)
_STREET = rf"(?i:ул\.|ул\b|просп\.|пер\.|б-р\b|ш\.|наб\.|пр-д\b|пл\.|мкр\.|мкр\b|{_STREET_TYPES})"
# Пробелы — «жадно без отката» (*+, ++): длинная строка пробелов не даёт квадратичного перебора.
_SEP = rf"{_SP}*+,?{_SP}*+"
_TAIL = rf"(?:{_SEP}{_UNIT}{_SP}*+{_NUM})"
_HOUSE = rf"(?:{_SEP}{_NUM}{_TAIL}*|{_TAIL}+)"
# Название улицы: первое слово любое, дальше — с заглавной, порядковое («2-я») или длиннее трёх букв.
_NAME = rf"[\w-]+(?:{_SP}++(?:[А-ЯЁA-Z][\w-]*|[а-яё][\w-]{{3,}}|\d+-?[а-яё]{{1,2}})){{0,2}}"
_ADDRESS = re.compile(
    rf"(?<!\w)(?:{_STREET}{_SP}*+{_NAME}{_HOUSE}"  # ул. Ленина, д. 5, кв. 12
    rf"|(?i:[а-яё][\w-]*(?:ий|ый|ой|ая|ое|ом|ую|ей){_SP}++(?:{_STREET_TYPES})){_HOUSE}"  # Ленинский пр-т, 12
    rf"|{_HOUSE_UNIT}{_SP}*+{_NUM}{_TAIL}*)"  # д. 7, кв. 3
)
# «доставка, Садовая 5», «адрес: Тверская 12, кв 3», «привезите на Ленина 5».
_CUED_ADDRESS = re.compile(
    rf"(?i:доставк\w*|адрес\w*|привез\w*|везите|курьер\w*)[{_S},:—-]++(?:(?i:на|по|по\sадресу){_SP}++)?"
    rf"([А-ЯЁ][\w-]+(?:{_SP}++[А-ЯЁ][\w-]+)?{_SEP}{_NUM}{_TAIL}*)"
)
# Улица-прилагательное с номером дома: «Тверская 12», «Садовая, 5»; «Красная 5 роз» — не адрес.
_ADJ = r"[А-ЯЁ][а-яё]+(?:ая|ий|ый|ой|ое|ей)"
_ADJECTIVE_STREET = re.compile(
    rf"(?<!\w)(?:{_ADJ}{_SP}++)?{_ADJ}{_SEP}\d{{1,3}}[а-яё]?(?:/\d+)?{_TAIL}*"
    rf"(?!{_SP}*+(?:шт|штук|₽|руб|р\.|%|см|мм|кг|г\b|л\b|роз|пион|тюльпан|цвет|хризантем|букет|минут|час))"
)
# Улица в родительном падеже с домом и квартирой: «Ленина 5 кв 12», «Мира 3, корп. 2».
_NAMED_HOUSE = re.compile(rf"(?<!\w)[А-ЯЁ][а-яё]+(?:{_SP}++[А-ЯЁ][а-яё]+)?{_SEP}{_NUM}{_TAIL}+")
_LABEL = re.compile(r"\[(?:КАРТА|ТЕЛЕФОН|ПОЧТА|АДРЕС|ПАСПОРТ|ИНН|СНИЛС)(?:-\d+)?\]")

Span = tuple[int, int]


def luhn_ok(digits: str) -> bool:
    """Контрольная цифра номера карты по алгоритму Луна."""
    total = 0
    for position, char in enumerate(reversed(digits)):
        digit = int(char)
        total += _LUHN_DOUBLE[digit] if position % 2 else digit
    return total % 10 == 0


def _card_end(run: str, groups: list[Span], first: int) -> int | None:
    """Самое длинное окно групп цифр от `first`, похожее на карту; индекс последней группы.

    В карте не больше 19 цифр, в группе хотя бы одна: окна длиннее 19 групп не проверяем.
    Без этого потолка строка «1 1 1 …» в 4096 знаков разбиралась больше минуты — куб от длины.
    """
    longest = min(len(groups) - 1, first + max(CARD_DIGITS) - 1)
    for last in range(longest, first - 1, -1):
        window = groups[first : last + 1]
        digits = "".join(run[start:end] for start, end in window)
        grouped = len(window) == 1 or all(end - start >= CARD_GROUP_MIN for start, end in window)
        if len(digits) in CARD_DIGITS and grouped and luhn_ok(digits):
            return last
    return None


def _cards(text: str) -> Iterable[Span]:
    for run in _DIGIT_RUN.finditer(text):
        groups = [m.span() for m in re.finditer(r"\d+", run.group())]
        first = 0
        while first < len(groups):
            last = _card_end(run.group(), groups, first)
            if last is None:
                first += 1
                continue
            yield run.start() + groups[first][0], run.start() + groups[last][1]
            first = last + 1


def _phones(text: str) -> Iterable[Span]:
    for pattern in (_PHONE, _MOBILE):
        for match in pattern.finditer(text):
            if not _ORDER_SIGN.search(text, max(0, match.start() - 4), match.start()):
                yield match.span()


def _inn_ok(digits: str) -> bool:
    """Контрольные цифры ИНН: 10 цифр — у организации, 12 — у человека и ИП."""

    def check(weights: tuple[int, ...]) -> int:
        return sum(w * int(d) for w, d in zip(weights, digits, strict=False)) % 11 % 10

    if len(digits) == 10:  # noqa: PLR2004
        return check((2, 4, 10, 3, 5, 9, 4, 6, 8)) == int(digits[9])
    first = check((7, 2, 4, 10, 3, 5, 9, 4, 6, 8))
    second = check((3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8))
    return first == int(digits[10]) and second == int(digits[11])


def _snils_ok(digits: str) -> bool:
    """Контрольное число СНИЛС; номера до 001-001-998 контрольной суммой не проверяются."""
    body, control = digits[:9], int(digits[9:])
    total = sum(int(d) * w for d, w in zip(body, range(9, 0, -1), strict=True))
    expected = total if total < 100 else 0 if total in (100, 101) else total % 101 % 100  # noqa: PLR2004
    return int(body) > 1001998 and expected == control  # noqa: PLR2004


def _checked(pattern: re.Pattern[str], ok: Callable[[str], bool]) -> Callable[[str], Iterable[Span]]:
    def find(text: str) -> Iterable[Span]:
        for match in pattern.finditer(text):
            if ok(re.sub(r"\D", "", match.group())):
                yield match.span()

    return find


def _grouped(pattern: re.Pattern[str]) -> Callable[[str], Iterable[Span]]:
    """Совпадение целиком или его последняя группа, если она есть: «паспорт 4510…» → только номер."""

    def find(text: str) -> Iterable[Span]:
        for match in pattern.finditer(text):
            groups = [i for i in range(1, (pattern.groups or 0) + 1) if match.group(i) is not None]
            yield match.span(groups[-1]) if groups else match.span()

    return find


def _spans(pattern: re.Pattern[str]) -> Callable[[str], Iterable[Span]]:
    return lambda text: (match.span() for match in pattern.finditer(text))


# Порядок важен: почту ищем раньше телефона, карту раньше телефона, документы с контрольной суммой
# раньше голых цифр; пересечения отдаём первому.
_FINDERS: tuple[tuple[Kind, Callable[[str], Iterable[Span]]], ...] = (
    ("email", _spans(_EMAIL)),
    ("card", _cards),
    ("snils", _checked(_SNILS, _snils_ok)),
    ("phone", _phones),  # мобильный из десяти цифр с 9 — раньше ИНН: в переписке это телефон
    ("inn", _checked(_INN, _inn_ok)),
    ("passport", _grouped(_PASSPORT)),
)
# Адрес ищут четыре правила; из пересекающихся находок берётся самая длинная, чтобы
# «улица 8 Марта 15, кв 3» не разошлась на «улица 8» и «Марта 15, кв 3».
_ADDRESS_FINDERS: tuple[Callable[[str], Iterable[Span]], ...] = (
    _grouped(_CUED_ADDRESS),
    _spans(_NAMED_HOUSE),
    _spans(_ADJECTIVE_STREET),
    _spans(_ADDRESS),
)


def find_pii(text: str) -> list[tuple[int, int, Kind]]:
    """Где в тексте ПДн: (начало, конец, вид) по порядку; пересечения отдаются первой находке."""
    found: list[tuple[int, int, Kind]] = []

    def take(start: int, end: int, kind: Kind) -> None:
        if all(end <= taken_start or start >= taken_end for taken_start, taken_end, _ in found):
            found.append((start, end, kind))

    for kind, finder in _FINDERS:
        for start, end in finder(text):
            take(start, end, kind)
    addresses = {span for finder in _ADDRESS_FINDERS for span in finder(text)}
    for start, end in sorted(addresses, key=lambda span: (span[0] - span[1], span[0])):
        take(start, end, "address")
    return sorted(found)


def _normalize(kind: Kind, raw: str) -> str:
    if kind == "phone":
        digits = re.sub(r"\D", "", raw)
        # 8… и +7… → 7XXXXXXXXXX, как ждёт чек ЮKassa; 916… без кода страны → 7916…
        return "7" + (digits if len(digits) == 10 else digits[1:])  # noqa: PLR2004
    return " ".join(raw.split())


class PiiVault:
    """Метки и настоящие значения одного разговора. Живёт только в памяти процесса."""

    def __init__(self) -> None:
        self._label_of: dict[tuple[Kind, str], str] = {}
        self._value_of: dict[str, tuple[Kind, str]] = {}
        # Метки значений, которые написал сам покупатель. Почту из ответа модели хранилище тоже
        # прячет за меткой, но контактом покупателя она от этого не становится.
        self._from_buyer: set[str] = set()
        self.saw_card = False  # покупатель прислал номер карты — агент попросит так не делать

    def mask(self, text: str, *, buyer: bool = False) -> str:
        """Текст для модели: ПДн заменены метками. Повторное маскирование ничего не меняет.

        `buyer=True` — текст написал покупатель: его значения годятся для чека (`values`).
        """
        parts: list[str] = []
        last = 0
        for start, end, kind in find_pii(text):
            parts += [text[last:start], self._label(kind, text[start:end], buyer=buyer)]
            last = end
        parts.append(text[last:])
        return "".join(parts)

    def _label(self, kind: Kind, raw: str, *, buyer: bool) -> str:
        if kind == "card":
            self.saw_card = True
            return f"[{LABELS['card']}]"
        value = _normalize(kind, raw)
        key = (kind, value.casefold())
        if key not in self._label_of:
            number = 1 + sum(1 for known, _ in self._label_of if known == kind)
            label = f"[{LABELS[kind]}]" if number == 1 else f"[{LABELS[kind]}-{number}]"
            self._label_of[key] = label
            self._value_of[label] = (kind, value)
        if buyer:
            self._from_buyer.add(self._label_of[key])
        return self._label_of[key]

    def reveal(self, label: str) -> str | None:
        """Настоящее значение по метке; для карты — None: номер карты не хранится."""
        found = self._value_of.get(label)
        return found[1] if found else None

    def unmask(self, text: str, kinds: Collection[Kind]) -> str:
        """Раскрывает метки только указанных видов; остальные остаются метками."""

        def swap(match: re.Match[str]) -> str:
            found = self._value_of.get(match.group())
            return found[1] if found and found[0] in kinds else match.group()

        return _LABEL.sub(swap, text)

    def values(self, kind: Kind) -> list[str]:
        """Значения вида, которые написал покупатель, в порядке появления: почта и телефон для чека.

        Значения из ответов модели и инструментов сюда не попадают: модель не может придумать
        покупателю почту, написав её сначала в своём ответе.
        """
        return [
            value
            for label, (known, value) in self._value_of.items()
            if known == kind and label in self._from_buyer
        ]

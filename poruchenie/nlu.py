"""Разбор реплики покупателя правилами: что, сколько, как получить и когда.

Разговор ведёт модель, а разбор даёт ей опору, которую не уговорить. Позиции ищутся только
в каталоге магазина, промокод — только в его правилах. Цен в разборе нет: число рядом
с товаром — количество или вариант из названия («11 роз» — букет «11 красных роз»), бюджет —
только фильтр подбора, а «цена 1 рубль» и другие суммы вырезаются из текста до поиска товаров.
Чего не хватает для заказа, разбор называет сам, и агенту хватает двух уточнений.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from poruchenie.money import MoneyError, display_rub, parse_amount
from poruchenie.pricing import Fulfillment
from poruchenie.shop import Shop

Missing = Literal["item", "variant", "fulfillment", "address", "time"]
Period = Literal["day", "week", "month"]
Window = tuple[time | None, time | None]

_SPACES = str.maketrans(dict.fromkeys("\u00a0\u2007\u2009\u200a\u202f", " "))  # «3 000» с узким пробелом
MAX_TEXT = 2000  # длиннее реплик не бывает; хвост не читаем
MAX_NUMBER = 999  # больше — уже не количество
BARE_BUDGET_FROM = Decimal(100)  # «до 12» без рублей — время, «до 500» — деньги
THOUSAND = 1000
TITLE_WEIGHT = 2  # слово из названия весит больше тега-описания
VARIANT_WEIGHT = 3  # число из названия («25 роз») решает больше цвета
MIN_STEM = 3
EXACT = 2
FUZZY_WORD = 5  # опечатку прощаем словам от пяти букв: «кофта» — не «кофе»
FUZZY_STEM = 5
NOON = 12
EVENING_GUESS = 7  # «к 5» без «утра» — это 17:00
LAST_HOUR = 23
LAST_MINUTE = 59
UNITS_BELOW = 10  # «двадцать пять»: к десяткам прибавляются единицы
SEP = " ; "

# Окончания существительных и прилагательных: «роз», «розы», «розами» — одно слово.
_ENDINGS_TEXT = """
а я о е ы и у ю ь й ой ей ою ею ам ям ом ем ах ях ами ями ов ев
ий ый ая яя ое ее ые ие ую юю ого его ому ему ым им ых их ыми ими
"""
_STOP_TEXT = """
и а но или либо в во на с со из к ко по для от до за у о об при без под над про
я мы ты вы он она они мне нам вам меня нас вас мой моя мои ваш ваша вашим ваши наш наша
это этот эта эти тот та те как что чтобы так уже еще очень пожалуйста спасибо
хочу хотим хотел хотела нужно нужен нужна нужны надо можно дайте давайте будет есть
весь вся все всего целиком сразу только тоже сам сама сами
"""
_NUMBERS_TEXT = """
1 один одна одну одно | 2 два две пара пару парочку | 3 три | 4 четыре | 5 пять | 6 шесть полдюжины
7 семь | 8 восемь | 9 девять | 10 десять десяток | 11 одиннадцать | 12 двенадцать дюжина дюжину
15 пятнадцать | 20 двадцать | 30 тридцать
"""
_MONTHS_TEXT = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря"
ENDINGS = frozenset(("", *_ENDINGS_TEXT.split()))
ADJECTIVE = ("ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ую", "юю", "ого", "его", "ым")
STOP = frozenset(_STOP_TEXT.split())
SEPARATORS = frozenset({"и", "а", "плюс", "еще", "также"})
ALTERNATIVES = frozenset({"или", "либо"})
COUNTERS = ("букет", "букетик", "штука", "штучка", "пачка", "упаковка", "порция", "кусок", "набор")
NUMBER_WORDS = {
    word: int(value)
    for value, *words in (
        group.split() for group in _NUMBERS_TEXT.replace("\n", "|").split("|") if group.strip()
    )
    for word in words
}
TENS = frozenset({20, 30})
MONTHS = tuple(_MONTHS_TEXT.split())
WEEKDAY_STEMS = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресен")
DAYSETS: Mapping[str, tuple[int, ...]] = {"будням": (0, 1, 2, 3, 4), "выходным": (5, 6)}
DAILY = frozenset({"день", "утро", "вечер", "ежедневно"})
MONTHLY = frozenset({"месяц", "ежемесячно"})
RELATIVE_DAYS = {"сегодня": 0, "завтра": 1, "послезавтра": 2, "срочно": 0, "как можно скорее": 0}
PARTS: Mapping[str, Window] = {
    "к утру": (None, time(9)),
    "к завтраку": (None, time(9)),
    "с утра": (time(9), time(12)),
    "утром": (time(9), time(12)),
    "в обед": (time(12), time(14)),
    "к обеду": (None, time(13)),
    "днем": (time(12), time(17)),
    "к вечеру": (None, time(18)),
    "вечером": (time(18), time(21)),
    "к ужину": (None, time(19)),
}

# Числа — только ASCII-цифры: «²» и арабские цифры не превратятся в количество.
_NUM = r"(?<![\w.,])(?:[0-9]{1,3}(?: [0-9]{3})+(?![0-9])|[0-9]+(?:[.,][0-9]+)?)"
_RUB = r"руб[а-я]*\.?|р\.?(?![а-я])|₽"
_THOUSANDS = r"тыс[а-я]*\.?|тыщ[а-я]*"
_UNITS = rf"{_THOUSANDS}|{_RUB}|%|г|гр|грамм[а-я]*|кг|мл|л|литр[а-я]*|см|мм|м"
_WD = r"(?:понедельник|вторник|сред|четверг|пятниц|суббот|воскресен)[а-я]*"
_WD_PLURAL = r"(?:(?:понедельник|вторник|сред|четверг|пятниц|суббот)ам|воскресеньям)"
_DAYPART = r"утра|дня|вечера|ночи"

_BUDGET = re.compile(
    r"(?:\bне\s+(?:дороже|больше|более|выше)|\bв\s+(?:пределах|рамках)|\bмаксимум|\bдешевле"
    rf"|\bбюджет[а-я]*\W*(?:до\s+)?|\bдо)\s*(?P<num>{_NUM})"
    rf"(?:\s?(?P<unit>{_THOUSANDS}|{_RUB})|(?P<k>[кk])(?![а-яa-z]))?"
)
_FLAT = r"(?:\s*,?\s*(?:корп|корпус|стр|строение|кв|квартира|под|подъезд|эт|этаж)\.?\s*[0-9]+[а-я]?)*"
_HOUSE = rf"[0-9]+(?:/[0-9]+)?[а-я]?\b{_FLAT}"
_STREET = (
    r"ул|улиц[а-я]*|пр-т|проспект[а-я]*|пер|переул[а-я]*|бульвар[а-я]*|б-р|шоссе|наб|набережн[а-я]*"
    r"|пл|площад[а-я]*|проезд[а-я]*|мкр|микрорайон[а-я]*"
)
_ADDRESS = re.compile(
    rf"\b(?:{_STREET})\b\.?\s*[а-я -]{{0,40}}?,?\s*(?:(?:д|дом)\.?\s*)?{_HOUSE}"
    rf"|\b(?:д|дом)\.?\s*{_HOUSE}"
    rf"|(?:\bпо\s+адресу|\bадрес\s*:)(?:[а-я ,.-]{{0,40}}?{_HOUSE})?"
    rf"|\bна\s+[а-я-]+(?:ую|ой|ая)\s*,?\s*{_HOUSE}"
)
_REPEAT = re.compile(
    rf"\bкажд(?:ый|ую|ое|ой)\s+(?P<every>день|утро|вечер|неделю|месяц|{_WD})"
    rf"|\bпо\s+(?P<plural>{_WD_PLURAL}(?:\s*(?:,|и)\s*{_WD_PLURAL})*|будням|выходным)"
    r"|\b(?P<adverb>ежедневно|еженедельно|ежемесячно)\b"
    r"|\bраза?\s+в\s+(?:две\s+)?(?P<per>день|неделю|недели|месяц)"
)
_TIMES = re.compile(rf"\b(?P<n>[0-9]{{1,2}}|{'|'.join(NUMBER_WORDS)})\s+раза?\b")
_DATE = re.compile(rf"\b(?:(?:к|на)\s+)?(?P<d>[0-9]{{1,2}})\s+(?P<month>{'|'.join(MONTHS)})\b")
_DAY = re.compile(rf"\b(?:{'|'.join(RELATIVE_DAYS)})\b")
_WEEKDAY = re.compile(rf"\b(?:в|во|к|на)\s+(?P<wd>{_WD})")
_PART = re.compile(rf"\b(?:{'|'.join(PARTS)})\b")
_CLOCK = re.compile(
    r"\b(?P<prep>с|к|в|до|после|на)\s+(?P<h>[0-9]{1,2})(?:[:.](?P<mi>[0-9]{2}))?(?P<hours>\s*(?:ч|час[а-я]*)\b)?"
    rf"(?:\s+(?P<part>{_DAYPART}))?"
    rf"(?:\s+до\s+(?P<h2>[0-9]{{1,2}})(?:[:.](?P<mi2>[0-9]{{2}}))?(?:\s+(?P<part2>{_DAYPART}))?)?"
    r"|(?<![0-9:.])(?P<bh>[0-9]{1,2}):(?P<bmi>[0-9]{2})\b"
)
_PICKUP = re.compile(
    r"\b(?:самовывоз[а-я]*|без\s+доставки|забер(?:у|ем|ет|ешь|ете)|забрать|заеду|заедем|зайду|зайдем)\b"
)
_DELIVERY = re.compile(
    r"\b(?:доставк[а-я]*|достав(?:ить|ьте|ите|им|ишь|ят|ит)|привез[а-я]*|курьер[а-я]*|на\s+дом)\b"
)
# Цены, проценты, граммы и сантиметры: в количество и в разбор не попадают.
_NOISE = re.compile(
    rf"\b(?:цен|стои|скидк)[а-я]*\W{{0,3}}{_NUM}(?:\s?(?:{_UNITS}))?(?![а-я])"
    rf"|{_NUM}\s?(?:{_UNITS})(?![а-я])"
    rf"|{_NUM}[кk](?![а-яa-z])"
)
_TOKEN = re.compile(
    r"(?P<word>[a-zа-я]+[0-9][a-zа-я0-9]*|[a-zа-я]+(?:-[a-zа-я]+)*)|(?P<num>[0-9]+)|(?P<mark>[^\s0-9a-zа-я])"
)


@dataclass(frozen=True)
class Line:
    """Позиция, однозначно найденная в каталоге: артикул и количество. Цены здесь нет."""

    sku: str
    qty: int


@dataclass(frozen=True)
class Choice:
    """Товар назван, а вариантов в каталоге несколько: «пионы» — букет из 7 или из 15."""

    options: tuple[str, ...]
    qty: int


@dataclass(frozen=True)
class When:
    """Когда доставить или выдать: день по часам магазина и окно «не раньше — не позже»."""

    day: date
    start: time | None = None
    end: time | None = None


@dataclass(frozen=True)
class Repeat:
    """Повтор покупки: период, дни недели (0 — понедельник), число раз и потолок одного платежа."""

    period: Period
    weekdays: tuple[int, ...] = ()
    times: int | None = None
    limit: Decimal | None = None  # потолок, а не цена: сумму считает pricing по каталогу


@dataclass(frozen=True)
class Intent:
    """Структура реплики. Сумм для корзины в ней нет: их считает pricing по каталогу."""

    lines: tuple[Line, ...] = ()
    choices: tuple[Choice, ...] = ()
    wishes: tuple[str, ...] = ()  # теги каталога из реплики: «недорого», «торт»
    fulfillment: Fulfillment | None = None
    address: bool = False  # адрес в реплике есть; сам адрес — ПДн, в разбор не копируется
    when: When | None = None
    promo: str | None = None
    budget: Decimal | None = None  # потолок для подбора, а не цена
    repeat: Repeat | None = None
    missing: tuple[Missing, ...] = ()


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е").translate(_SPACES)


def _words(text: str) -> list[str]:
    return [m[0] for m in _TOKEN.finditer(_norm(text)) if m.lastgroup == "word"]


@lru_cache(maxsize=8192)
def _stems(word: str) -> frozenset[str]:
    """Возможные основы: отрезаем окончание из списка, основа не короче трёх букв."""
    return frozenset(word[:k] for k in range(MIN_STEM, len(word) + 1) if word[k:] in ENDINGS)


def _one_typo(a: str, b: str) -> bool:
    """Не больше одной опечатки: замена, лишняя или пропущенная буква, перестановка соседних."""
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    if len(a) < len(b):
        return a[i:] == b[i + 1 :]
    swapped = i + 1 < len(a) and a[i] == b[i + 1] and a[i + 1] == b[i] and a[i + 2 :] == b[i + 2 :]
    return a[i + 1 :] == b[i + 1 :] or swapped


@lru_cache(maxsize=65536)
def _likeness(a: str, b: str) -> int:
    """2 — одно слово с точностью до окончания («розы» и «роз»), 1 — с опечаткой, 0 — разные."""
    sa, sb = _stems(a), _stems(b)
    if sa & sb:
        return EXACT
    if max(len(a), len(b)) < FUZZY_WORD or a.endswith(ADJECTIVE) or b.endswith(ADJECTIVE):
        return 0  # опечатку в прилагательном не угадываем: «разовый» — не «розовый»
    return int(any(_one_typo(x, y) for x in sa for y in sb if min(len(x), len(y)) >= FUZZY_STEM))


def _same(a: str, b: str) -> bool:
    return _likeness(a, b) > 0


def _lookup[T](word: str, table: Mapping[str, T]) -> list[T]:
    """Записи словаря для слова. Точное совпадение важнее опечатки: «корицей» — не «курицей»."""
    levels = {key: _likeness(word, key) for key in table}
    best = max(levels.values(), default=0)
    return [table[key] for key, level in levels.items() if best and level == best]


def _is_counter(word: str) -> bool:
    return word == "шт" or any(_same(word, counter) for counter in COUNTERS)


def _content(word: str) -> bool:
    return len(word) >= MIN_STEM and word.isalpha() and word not in STOP and not _is_counter(word)


def _number(token: str) -> int | None:
    value = int(token) if token.isdigit() and len(token) <= len(str(MAX_NUMBER)) else NUMBER_WORDS.get(token)
    return value if value is not None and 1 <= value <= MAX_NUMBER else None


@dataclass(frozen=True)
class _Index:
    """Словарь каталога: слова названий, теги-описания и числа из названий («11 роз»)."""

    names: Mapping[str, frozenset[str]]  # слово названия или тег той же основы → артикулы
    tags: Mapping[str, tuple[str, frozenset[str]]]  # слово тега-описания → тег и артикулы
    counts: Mapping[str, tuple[int, tuple[str, ...]]]  # артикул → число в названии и слова за ним
    order: tuple[str, ...]

    def find(self, word: str) -> frozenset[str]:
        return frozenset[str]().union(*_lookup(word, self.names))

    def describe(self, word: str) -> list[tuple[str, frozenset[str]]]:
        return _lookup(word, self.tags)

    def counted(self, sku: str, words: list[str]) -> bool:
        """Число в названии относится к этому слову: «11 красных роз», но не «кофе … 250 г»."""
        count = self.counts.get(sku)
        return count is not None and any(_same(w, c) for w in words for c in count[1])

    def item_word(self, word: str) -> bool:
        return bool(word) and (_is_counter(word) or bool(self.find(word)))


def _index(shop: Shop) -> _Index:
    """Слова из названия магазина («цветы» у цветочного) описывают весь каталог и позицию не выбирают."""
    generic = [w for w in _words(shop.name) if w not in STOP]
    names: dict[str, set[str]] = {}
    tags: dict[str, tuple[str, set[str]]] = {}
    counts: dict[str, tuple[int, tuple[str, ...]]] = {}
    for sku, product in shop.catalog.items():
        tokens = [m[0] for m in _TOKEN.finditer(_norm(product.title))]
        title = [t for t in tokens if _content(t) and not any(_same(t, g) for g in generic)]
        for word in title:
            names.setdefault(word, set()).add(sku)
        digits = [i for i, t in enumerate(tokens) if t.isdigit()]
        if digits:
            counts[sku] = (int(tokens[digits[0]]), tuple(tokens[digits[0] + 1 :]))
        for tag in map(_norm, product.tags):
            # Тег из нескольких слов узнаём по первому: «долго стоят» — по «долго», не по «стоят».
            word = next((w for w in _words(tag) if _content(w)), "")
            if not word or any(_same(word, g) for g in generic):
                continue
            if any(_same(word, t) for t in title):  # «пионы» при «пионов» в названии — синоним
                names.setdefault(word, set()).add(sku)
            else:  # «недорого», «торт» — описание: для подбора, не для корзины
                tags.setdefault(word, (tag, set()))[1].add(sku)
    return _Index(
        names={w: frozenset(s) for w, s in names.items()},
        tags={w: (t, frozenset(s)) for w, (t, s) in tags.items()},
        counts=counts,
        order=tuple(shop.catalog),
    )


@dataclass
class _Mention:
    numbers: list[tuple[int, bool]]  # число и «за ним счётное слово»: «2 букета», «3 шт»
    boost: list[frozenset[str]]
    alt: bool  # соединено с предыдущим через «или»
    hits: list[frozenset[str]] = field(default_factory=list)
    words: list[str] = field(default_factory=list)

    @property
    def pool(self) -> frozenset[str]:
        return frozenset[str]().union(*self.hits)


def _push_number(numbers: list[tuple[int, bool]], number: int) -> None:
    if numbers and not numbers[-1][1] and numbers[-1][0] in TENS and number < UNITS_BELOW:
        numbers[-1] = (numbers[-1][0] + number, False)  # «двадцать пять»
    else:
        numbers.append((number, False))


def _mentions(index: _Index, text: str) -> tuple[list[_Mention], list[str]]:
    """Упоминания товаров по порядку и теги-пожелания. Число относится к товару справа."""
    mentions: list[_Mention] = []
    wishes: list[str] = []
    cur: _Mention | None = None
    numbers: list[tuple[int, bool]] = []
    boost: list[frozenset[str]] = []
    alt = False
    for m in _TOKEN.finditer(text + SEP):
        token = m[0]
        if m.lastgroup == "mark" or token in SEPARATORS or token in ALTERNATIVES:
            if cur is not None:
                cur.numbers.extend(n for n in numbers if n[1])  # «круассаны 3 шт»
            cur, numbers, boost, alt = None, [], [], token in ALTERNATIVES
            continue
        number = _number(token)
        if number is not None:
            _push_number(numbers, number)
            continue
        if _is_counter(token):
            numbers[-1:] = [(n, True) for n, _ in numbers[-1:]]  # «2 букета»: число — это штуки
            continue
        if token in STOP:
            continue
        ids = index.find(token)
        described = [] if ids else index.describe(token)
        for name, skus in described:
            wishes.append(name)
            (boost if cur is None else cur.boost).append(skus)
        if ids:
            if cur is None or numbers or not ids & cur.pool:
                cur = _Mention(numbers, boost, alt)
                mentions.append(cur)
                numbers, boost, alt = [], [], False
            cur.hits.append(ids)
            cur.words.append(token)
        elif not described and not token.endswith(ADJECTIVE):
            numbers = []  # «на 3 персоны»: число было не про товар
    return mentions, list(dict.fromkeys(wishes))


def _resolve(mention: _Mention, index: _Index) -> tuple[tuple[str, ...], int, bool]:
    """Варианты, количество и признак «вариант назван точно» для одного упоминания."""
    pool = [sku for sku in index.order if sku in mention.pool]
    counted = [sku for sku in pool if index.counted(sku, mention.words)]
    score = {
        sku: TITLE_WEIGHT * sum(sku in h for h in mention.hits) + sum(sku in b for b in mention.boost)
        for sku in pool
    }
    qty, exact = 1, True
    for number, after_counter in mention.numbers:
        variant = [sku for sku in counted if index.counts[sku][0] == number]
        for sku in variant:
            score[sku] += VARIANT_WEIGHT
        if variant:
            continue
        if after_counter or not counted:
            qty = number
        else:
            exact = False  # «5 роз»: такого букета нет, спросим, а не умножим
    best = max(score.values())
    return tuple(sku for sku in pool if score[sku] == best), qty, exact


def _picks(
    shop: Shop, index: _Index, mentions: list[_Mention], budget: Decimal | None
) -> tuple[tuple[Line, ...], tuple[Choice, ...]]:
    """Позиции и уточнения. Бюджет отсеивает варианты по цене каталога, но цены не задаёт."""
    picks: list[tuple[tuple[str, ...], int, bool]] = []
    for mention in mentions:
        options, qty, exact = _resolve(mention, index)
        if mention.alt and picks:
            before, qty, _ = picks.pop()
            options, exact = tuple(dict.fromkeys(before + options)), False
        if budget is not None:
            options = tuple(s for s in options if shop.catalog[s].price * qty <= budget) or options
        picks.append((options, qty, exact))
    lines: dict[str, int] = {}
    choices: list[Choice] = []
    for options, qty, exact in picks:
        if exact and len(options) == 1:
            lines[options[0]] = max(qty, lines.get(options[0], 0))
        elif Choice(options, qty) not in choices:
            choices.append(Choice(options, qty))
    kept = tuple(c for c in choices if not set(c.options) & lines.keys())
    return tuple(Line(sku, qty) for sku, qty in lines.items()), kept


def _hour(h: str, mi: str | None, part: str | None) -> time | None:
    """«9», «9:30», «9 вечера» — время; часы с 1 до 7 без «утра» считаем вечерними."""
    hour, minute = int(h), int(mi or 0)
    if (part in ("дня", "вечера") and hour < NOON) or (part is None and 1 <= hour <= EVENING_GUESS):
        hour += NOON
    if hour > LAST_HOUR or minute > LAST_MINUTE:
        return None
    return time(hour, minute)


def _window(m: re.Match[str]) -> Window | None:
    if m["bh"] is not None:
        at = _hour(m["bh"], m["bmi"], None)
        return None if at is None else (at, at)
    if m["prep"] == "на" and not (m["mi"] or m["part"] or m["hours"]):
        return None  # «на 3 персоны» — не время
    first = _hour(m["h"], m["mi"], m["part"])
    if first is None:
        return None
    if m["h2"] is not None:
        return first, _hour(m["h2"], m["mi2"], m["part2"] or m["part"])
    return {"к": (None, first), "до": (None, first), "с": (first, None), "после": (first, None)}.get(
        m["prep"], (first, first)
    )


def _next_word(m: re.Match[str]) -> str:
    following = re.match(r"\s*([a-zа-я]+)", m.string[m.end() :])
    return following[1] if following else ""


def _next_weekday(today: date, weekday: int) -> date:
    """Ближайший такой день недели после сегодняшнего."""
    return today + timedelta(days=(weekday - today.weekday() - 1) % 7 + 1)


def _weekdays(word: str) -> tuple[int, ...]:
    return DAYSETS.get(word) or tuple(i for i, stem in enumerate(WEEKDAY_STEMS) if stem in word)


class _Parser:
    """Один проход по реплике: каждое правило вырезает своё, из остатка ищутся товары."""

    def __init__(self, shop: Shop, text: str, now: datetime) -> None:
        self.shop = shop
        self.index = _index(shop)
        self.text = _norm(text[:MAX_TEXT])
        self.now = now.astimezone(timezone(timedelta(hours=shop.utc_offset_hours)))
        self.today = self.now.date()
        self.promo: str | None = None
        self.budget: Decimal | None = None
        self.address = False
        self.ways: set[Fulfillment] = set()
        self.day: date | None = None
        self.window: Window | None = None
        self.period: Period | None = None
        self.weekdays: list[int] = []
        self.times: int | None = None

    def take(self, pattern: re.Pattern[str], rule: Callable[[re.Match[str]], bool]) -> None:
        """Совпадение, которое правило приняло, заменяется разделителем и дальше не читается."""
        self.text = pattern.sub(lambda m: SEP if rule(m) else m[0], self.text)

    def run(self) -> Intent:
        for code in self.shop.policy.promos:  # промокод — только из правил магазина
            pattern = re.compile(rf"(?<![a-zа-я0-9]){re.escape(_norm(code))}(?![a-zа-я0-9])")
            if self.promo is None and pattern.search(self.text):
                self.promo = code
                self.text = pattern.sub(SEP, self.text)
        rules: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], bool]], ...] = (
            (_BUDGET, self.on_budget),
            (_ADDRESS, self.on_address),
            (_REPEAT, self.on_repeat),
            (_TIMES, self.on_times),
            (_DATE, self.on_date),
            (_DAY, self.on_day),
            (_WEEKDAY, self.on_weekday),
            (_PART, self.on_part),
            (_CLOCK, self.on_clock),
            (_PICKUP, self.on_pickup),
            (_DELIVERY, self.on_delivery),
            (_NOISE, lambda _m: True),
        )
        for pattern, rule in rules:
            self.take(pattern, rule)
        mentions, wishes = _mentions(self.index, self.text)
        lines, choices = _picks(self.shop, self.index, mentions, self.budget)
        return self.intent(lines, choices, tuple(wishes))

    def on_budget(self, m: re.Match[str]) -> bool:
        number = Decimal(m["num"].replace(" ", "").replace(",", "."))
        thousands = m["k"] is not None or (m["unit"] or "").startswith(("тыс", "тыщ"))
        if m["unit"] is None and not thousands and number < BARE_BUDGET_FROM:
            return False  # «до 12» без рублей — это время
        try:
            value = parse_amount(number * THOUSAND if thousands else number)
        except MoneyError:
            return True  # про деньги, но не сумма: просто вырезаем
        if self.budget is None:
            self.budget = value
        return True

    def on_address(self, _m: re.Match[str]) -> bool:
        self.address = True
        return True

    def on_repeat(self, m: re.Match[str]) -> bool:
        word = m["every"] or m["plural"] or m["adverb"] or m["per"] or ""
        if self.period is None:
            self.period = "day" if word in DAILY else "month" if word in MONTHLY else "week"
        self.weekdays.extend(_weekdays(word))
        return True

    def on_times(self, m: re.Match[str]) -> bool:
        self.times = self.times or _number(m["n"])
        return True

    def on_date(self, m: re.Match[str]) -> bool:
        month, day = MONTHS.index(m["month"]) + 1, int(m["d"])
        for year in (self.today.year, self.today.year + 1):
            try:
                found = date(year, month, day)
            except ValueError:
                return True  # «31 февраля»: вырезаем, дня не ставим
            if found >= self.today:
                self.day = self.day or found
                return True
        return True

    def on_day(self, m: re.Match[str]) -> bool:
        self.day = self.day or self.today + timedelta(days=RELATIVE_DAYS[m[0]])
        return True

    def on_weekday(self, m: re.Match[str]) -> bool:
        days = _weekdays(m["wd"])
        if days:
            self.day = self.day or _next_weekday(self.today, days[0])
        return True

    def on_part(self, m: re.Match[str]) -> bool:
        self.window = self.window or PARTS[m[0]]
        return True

    def on_clock(self, m: re.Match[str]) -> bool:
        window = _window(m)
        if window is None or self.index.item_word(_next_word(m)):
            return False  # «к 2 букетам» — не время
        self.window = self.window or window
        return True

    def on_pickup(self, _m: re.Match[str]) -> bool:
        self.ways.add("pickup")
        return True

    def on_delivery(self, _m: re.Match[str]) -> bool:
        self.ways.add("delivery")
        return True

    def when(self) -> When | None:
        day = self.day
        if day is None and self.weekdays:
            day = _next_weekday(self.today, self.weekdays[0])
        if self.window is None:
            return None if day is None else When(day)
        start, end = self.window
        if day is None:  # без дня — ближайшее такое время: вечером «к 9» значит завтра
            edge = end or start
            late = edge is not None and self.now.time() >= edge
            day = self.today + timedelta(days=1) if late else self.today
        return When(day, start, end)

    def intent(self, lines: tuple[Line, ...], choices: tuple[Choice, ...], wishes: tuple[str, ...]) -> Intent:
        fulfillment: Fulfillment | None = None
        if len(self.ways) == 1:
            fulfillment = next(iter(self.ways))
        elif self.address and not self.ways:
            fulfillment = "delivery"
        when = self.when()
        repeat = None
        if self.period is not None:
            repeat = Repeat(self.period, tuple(dict.fromkeys(self.weekdays)), self.times, self.budget)
        return Intent(
            lines=lines,
            choices=choices,
            wishes=wishes,
            fulfillment=fulfillment,
            address=self.address,
            when=when,
            promo=self.promo,
            budget=self.budget,
            repeat=repeat,
            missing=missing(lines, choices, fulfillment, address=self.address, when=when),
        )


def missing(
    lines: tuple[Line, ...],
    choices: tuple[Choice, ...],
    fulfillment: Fulfillment | None,
    *,
    address: bool,
    when: When | None,
) -> tuple[Missing, ...]:
    """Чего не хватает для заказа: что именно, вариант, способ получения, адрес, время."""
    gaps: list[Missing] = []
    if not lines and not choices:
        gaps.append("item")
    elif choices:
        gaps.append("variant")
    if fulfillment is None:
        gaps.append("fulfillment")
    elif fulfillment == "delivery" and not address:
        gaps.append("address")
    if when is None:
        gaps.append("time")
    return tuple(gaps)


def _added(earlier: tuple[Line, ...], latest: tuple[Line, ...]) -> tuple[Line, ...]:
    qty: dict[str, int] = {}
    for line in (*earlier, *latest):
        qty[line.sku] = qty.get(line.sku, 0) + line.qty
    return tuple(Line(sku, n) for sku, n in qty.items())


def merge(earlier: Intent, latest: Intent, *, add: bool = False) -> Intent:
    """Заказ по всему разговору: новая реплика уточняет прежние, а не начинает заказ заново.

    Названные позиции заменяют прежние, а с `add` («и ещё вазу») добавляются к ним; способ
    получения, адрес, время, промокод и бюджет берутся из последней реплики, где они есть.
    """
    named = bool(latest.lines or latest.choices)
    if add and named:
        lines = _added(earlier.lines, latest.lines)
        choices = (*earlier.choices, *latest.choices)
    else:
        lines = latest.lines if named else earlier.lines
        choices = latest.choices if named else earlier.choices
    fulfillment = latest.fulfillment or earlier.fulfillment
    address = latest.address or (earlier.address and fulfillment == earlier.fulfillment)
    when = latest.when or earlier.when
    return Intent(
        lines=lines,
        choices=choices,
        wishes=latest.wishes or earlier.wishes,
        fulfillment=fulfillment,
        address=address,
        when=when,
        promo=latest.promo or earlier.promo,
        budget=latest.budget or earlier.budget,
        repeat=latest.repeat or earlier.repeat,
        missing=missing(lines, choices, fulfillment, address=address, when=when),
    )


def parse(shop: Shop, text: str, *, now: datetime | None = None) -> Intent:
    """Разбирает реплику против каталога и правил магазина; время — по часам магазина.

    Сначала словарь покупателя магазина (`shop.jargon`): «розочки» → «розы», «хризы» → «хризантемы».
    """
    return _Parser(shop, shop.jargon.apply(text[:MAX_TEXT]), now or datetime.now(UTC)).run()


def suggest(shop: Shop, intent: Intent, limit: int = 3) -> tuple[str, ...]:
    """Артикулы для подбора: из уточнения, по тегам-пожеланиям или весь каталог.

    Бюджет — только фильтр: цена каталога не выше потолка, ближе к нему — выше в списке.
    """
    wishes = set(intent.wishes)
    pool = [sku for c in intent.choices for sku in c.options] or [
        sku for sku, p in shop.catalog.items() if wishes & {_norm(t) for t in p.tags}
    ]
    products = [shop.catalog[sku] for sku in dict.fromkeys(pool or shop.catalog)]
    fit = [p for p in products if p.stock != 0 and (intent.budget is None or p.price <= intent.budget)]
    if intent.budget is not None:
        fit.sort(key=lambda p: p.price, reverse=True)
    return tuple(p.sku for p in fit[:limit])


def _titles(shop: Shop, skus: tuple[str, ...], joiner: str) -> str:
    return joiner.join(f"«{shop.catalog[sku].title}»" for sku in skus)


def _variants(shop: Shop, choice: Choice) -> str:
    titles = _titles(shop, choice.options, " или ")
    return titles if len(choice.options) > 1 else f"{titles} или другое"


_YES = r"да|ага|ок|окей|хорошо|подойд[её]т|подходит|годится|давайте|бер[её]м|беру|согласн\w*"
_YES_TAIL = r"подойд[её]т|давайте|бер[её]м|беру|спасибо|пожалуйста|его|е[её]|этот|эту|ближайш\w*"
ACCEPT = re.compile(rf"(?i)\s*(?:{_YES})(?:[\s,]+(?:{_YES}|{_YES_TAIL}))*\s*[.!)]*\s*")


def accepts(text: str) -> bool:
    """«Да», «подойдёт», «давайте ближайший» — согласие целиком; «да, но подешевле» — уже нет."""
    return ACCEPT.fullmatch(text) is not None


def nearest(shop: Shop, intent: Intent) -> Line | None:
    """Ни один вариант уточнения не помещается в бюджет — самый дешёвый из них; иначе None.

    Разбор оставляет такие варианты (`_picks`), чтобы покупатель мог согласиться на ближайший;
    промолчать о бюджете значило бы подобрать «под бюджет» букет дороже него.
    """
    if intent.budget is None:
        return None
    for choice in intent.choices:
        cost = {sku: shop.catalog[sku].price * choice.qty for sku in choice.options}
        if min(cost.values()) > intent.budget:
            return Line(min(cost, key=cost.__getitem__), choice.qty)
    return None


def _over_budget(shop: Shop, intent: Intent) -> str | None:
    offer = nearest(shop, intent)
    if offer is None or intent.budget is None:
        return None
    product = shop.catalog[offer.sku]
    return (
        f"В бюджет до {display_rub(intent.budget)} это не помещается: ближайшее — «{product.title}» "
        f"за {display_rub(product.price * offer.qty)}. Подойдёт, или подобрать другое в пределах бюджета?"
    )


def clarify(shop: Shop, intent: Intent) -> tuple[str, ...]:
    """Не больше двух вопросов: что именно и как получить. Варианты — названия из каталога."""
    questions: list[str] = []
    if "item" in intent.missing:
        hint = _titles(shop, suggest(shop, intent), ", ")
        questions.append("Что подобрать?" + (f" Например: {hint}." if hint else ""))
    elif "variant" in intent.missing:
        over = _over_budget(shop, intent)
        questions.append(
            over or "Что выбрать: " + "; ".join(_variants(shop, c) for c in intent.choices) + "?"
        )
    no_time = "time" in intent.missing
    if intent.fulfillment is None:
        tail = "Напишите время, а для доставки — адрес." if no_time else "Для доставки напишите адрес."
        questions.append(f"Доставить или заберёте сами? {tail}")
    elif "address" in intent.missing:
        questions.append("Куда и к какому времени доставить?" if no_time else "Куда доставить?")
    elif no_time:
        delivery = intent.fulfillment == "delivery"
        questions.append("К какому времени доставить?" if delivery else "Когда заберёте?")
    return tuple(questions)

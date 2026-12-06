"""Разбор реплики покупателя правилами: что, сколько, как получить и когда.

Разговор ведёт модель, а разбор даёт ей опору, которую не уговорить. Позиции ищутся только
в каталоге магазина, промокод — только в его правилах. Цен в разборе нет: число рядом
с товаром — количество или вариант из названия («11 роз» — букет «11 красных роз»), бюджет —
только фильтр подбора, а «цена 1 рубль» и другие суммы вырезаются из текста до поиска товаров.
Чего не хватает для заказа, разбор называет сам, и агенту хватает двух уточнений.

«Без лилий», «кроме роз», «у мамы аллергия на хризантемы», «вазу не надо» — исключения: слова
каталога (название, теги, состав), которых в заказе быть не должно. Такие слова не становятся
товаром, а позиции с ними не попадают ни в подбор, ни в корзину (`exclude`). Состав позиции
не указан — бот не обещает, что исключённого в ней нет, и не предлагает её.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
from typing import Literal

from poruchenie.money import MoneyError, display_rub, parse_amount
from poruchenie.pricing import Fulfillment
from poruchenie.shop import Product, Shop

Missing = Literal["item", "variant", "fulfillment", "address", "time"]
Period = Literal["day", "week", "month"]
Relative = Literal["cheaper", "pricier"]  # «подешевле», «подороже» без суммы
# Тег позиций «к заказу, а не вместо него»: ваза, открытка. Покупатель назвал её — продаём,
# в подборе вместо товара не предлагаем: на «подешевле» ваза — не букет.
EXTRA = "дополнение"
Window = tuple[time | None, time | None]

_SPACES = str.maketrans(dict.fromkeys("\u00a0\u2007\u2009\u200a\u202f", " "))  # «3 000» с узким пробелом
MAX_TEXT = 2000  # длиннее реплик не бывает; хвост не читаем
MAX_NUMBER = 999  # больше — уже не количество
BARE_BUDGET_FROM = Decimal(100)  # «до 12» без рублей — время, «до 500» — деньги
TIME_EXAMPLE = "«завтра к 10»"  # пример времени в вопросе правил: разбор понимает его сразу
PICKUP_EXAMPLE = "«завтра в 10»"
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
# «не надо роз», «розы не нужны», «не люблю хризантемы», «орехи не ест»
_NOT_VERBS_TEXT = """
надо нужно нужны нужен нужна кладите класть клади добавляйте добавлять хочу хотим хочет
люблю любит любят любим ставьте используйте ест ем едим переносит переношу
"""
_MONTHS_TEXT = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря"
ENDINGS = frozenset(("", *_ENDINGS_TEXT.split()))
ADJECTIVE = ("ый", "ий", "ой", "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ую", "юю", "ого", "его", "ым")
STOP = frozenset(_STOP_TEXT.split())
SEPARATORS = frozenset({"и", "а", "плюс", "еще", "также"})
ALTERNATIVES = frozenset({"или", "либо"})
# Исключения: «без лилий», «кроме роз», «ни лилий, ни роз»; после них слова — в родительном падеже.
WITHOUT = frozenset({"без", "кроме", "никаких", "ни", "исключая"})
REMOVE = frozenset({"исключите", "исключить", "исключи", "уберите", "убрать", "убери"})  # «уберите вазу»
NOT_VERBS = frozenset(_NOT_VERBS_TEXT.split())
LIST_MARKS = frozenset({",", "и", "или", "ни"})  # «без лилий, роз и хризантем»
MODIFIER = (*ADJECTIVE, "ей", "ыми", "ими")  # «без белых лилий»: прилагательное не из каталога
ACCUSATIVE = ("у", "ю")  # «без эвкалипта и вазу»: «вазу» — уже не после «без»
COUNTERS = ("букет", "букетик", "штука", "штучка", "пачка", "упаковка", "порция", "кусок", "набор")
# Поправка времени: «не к 10, а к 12», «не в 10:30, а в 11», «не до 18 часов, а до 20».
TIME_PREPOSITIONS = frozenset({"к", "в", "до", "на", "с"})
TIME_WORDS = ("утр", "вечер", "дня", "ноч", "час")
BRIDGE = frozenset({",", ":", "—", "-", "но", "только", "лишь"})  # «розы, но не 11, а 25»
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
# «Подешевле», «а дороже есть?», «дороговато» без суммы: граница — от того, что покупатель видит (`shift`).
# С числом это бюджет («дешевле 3000», `_BUDGET` читает его раньше), «не дороже» — тоже бюджет, а «дешевле,
# чем пионы» сравнивает с названным: такие реплики направления не задают. «Дорогой маме» — не про цену.
_RELATIVE = re.compile(
    r"(?<![а-яa-z])(?<!не\s)(?:(?P<cheaper>(?:по)?дешевле|(?:по)?дешевше|дорого|дороговато)"
    r"|(?P<pricier>(?:по)?дороже))(?![а-яa-z])(?!\W*(?:чем|[0-9]))"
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
class Conflict:
    """Позиция, которую исключает «без …» покупателя: это в ней есть или состав в каталоге не указан."""

    sku: str
    phrase: str  # что исключено — как в `Intent.exclusions`
    known: bool  # True — есть в названии, тегах, составе или описании; False — состав не указан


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
    relative: Relative | None = None  # «подешевле» или «подороже» без суммы — в последней реплике
    below: Decimal | None = None  # после «подешевле»: строго дешевле того, что покупатель видел (за штуку)
    above: Decimal | None = None  # после «подороже»: строго дороже того, что покупатель видел (за штуку)
    beyond: tuple[str, ...] = ()  # названо вместе с «подешевле», а за границей: цену скажем, в заказ не берём
    repeat: Repeat | None = None
    missing: tuple[Missing, ...] = ()
    exclusions: tuple[str, ...] = ()  # «без лилий»: слова каталога, которых в заказе быть не должно
    named: tuple[str, ...] = ()  # слова каталога не после «без»: «давайте всё-таки розы» снимает «без роз»
    conflicts: tuple[Conflict, ...] = ()  # что покупатель назвал, а его же «без …» исключает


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
    # Слова каталога, которые можно исключить: состав, теги, названия — в этом порядке, чтобы
    # «лилий» стало «лилии» из состава. Описание сюда не входит: «без особого повода» — не исключение.
    materials: Mapping[str, str] = field(default_factory=dict)
    words: Mapping[str, frozenset[str]] = field(default_factory=dict)  # артикул → все слова, с описанием
    known: frozenset[str] = frozenset()  # артикулы с указанным составом
    components: frozenset[str] = frozenset()  # слова из состава позиций

    def material(self, word: str) -> str | None:
        """Слово каталога для слова покупателя: «лилий» → «лилии»; не из каталога — None."""
        found = _lookup(word, self.materials) if _content(word) else []
        return found[0] if found else None

    def has(self, sku: str, phrase: str) -> bool:
        """Все слова исключения есть у позиции: в названии, тегах, составе или описании."""
        own = self.words.get(sku, frozenset())
        return all(any(_same(word, mine) for mine in own) for word in phrase.split())

    def blocked(self, exclusions: tuple[str, ...]) -> dict[str, Conflict]:
        """Позиции, которые исключения не пускают в заказ, и почему.

        Слово из состава хоть одной позиции («лилии») проверяется и там, где состав не указан:
        про такую позицию бот не знает, нет ли в ней лилий, — и не предлагает её. Слово только
        из названий («вазы») исключает сами эти позиции.
        """
        out: dict[str, Conflict] = {}
        for phrase in exclusions:
            component = any(_same(word, part) for word in phrase.split() for part in self.components)
            for sku in self.order:
                if sku in out:
                    continue
                if self.has(sku, phrase):
                    out[sku] = Conflict(sku, phrase, known=True)
                elif component and sku not in self.known:
                    out[sku] = Conflict(sku, phrase, known=False)
        return out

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
    titles: dict[str, list[str]] = {}
    for sku, product in shop.catalog.items():
        tokens = [m[0] for m in _TOKEN.finditer(_norm(product.title))]
        title = [t for t in tokens if _content(t) and not any(_same(t, g) for g in generic)]
        titles[sku] = title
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
    products = shop.catalog.values()
    components = [w for p in products for part in p.composition or () for w in _words(part) if _content(w)]
    labels = [w for p in products for tag in p.tags for w in _words(tag) if _content(w)]
    plain = [
        w
        for w in (*labels, *(w for title in titles.values() for w in title))
        if not any(_same(w, g) for g in generic)
    ]
    return _Index(
        names={w: frozenset(s) for w, s in names.items()},
        tags={w: (t, frozenset(s)) for w, (t, s) in tags.items()},
        counts=counts,
        order=tuple(shop.catalog),
        materials={w: w for w in (*components, *plain)},
        words={
            p.sku: frozenset(_words(" ".join((p.title, *p.tags, *(p.composition or ()), p.description))))
            for p in products
        },
        known=frozenset(p.sku for p in products if p.composition is not None),
        components=frozenset(components),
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


def _word(token: re.Match[str]) -> str:
    return token[0] if token.lastgroup == "word" else ""


def _ahead(index: _Index, tokens: list[re.Match[str]], k: int) -> bool:
    """За прилагательным не из каталога — слово каталога: «без белых лилий», «ни одной лилии»."""
    for token in tokens[k : k + 2]:
        word = _word(token)
        if index.material(word):
            return True
        if not word.endswith(MODIFIER):
            return False
    return False


def _objects(
    index: _Index, tokens: list[re.Match[str]], start: int, *, genitive: bool
) -> tuple[list[tuple[str, ...]], int]:
    """Что исключено вправо от «без»: фразы из слов каталога и индекс за последним из них.

    Фраза — слова каталога подряд («красных роз»); фразы разделяют запятая, «и», «или», «ни».
    После «без» и «кроме» слово в винительном падеже («вазу») — уже не исключение, а новая просьба.
    """
    phrases: list[tuple[str, ...]] = []
    current: list[str] = []
    end = k = start
    while k < len(tokens):
        word, mark = _word(tokens[k]), tokens[k][0]
        fresh = bool(phrases) and not current
        if index.material(word) and not (genitive and fresh and word.endswith(ACCUSATIVE)):
            current.append(word)
            k = end = k + 1
        elif word not in STOP and word.endswith(MODIFIER) and _ahead(index, tokens, k + 1):
            k += 1
        elif current and mark in LIST_MARKS:
            phrases.append(tuple(current))
            current = []
            k += 1
        else:
            break
    if current:
        phrases.append(tuple(current))
    return phrases, end


def _objects_before(
    index: _Index, tokens: list[re.Match[str]], last: int
) -> tuple[list[tuple[str, ...]], int]:
    """Что исключено влево от «не надо»: «лилии и хризантемы не надо»; индекс первого слова."""
    phrases: list[tuple[str, ...]] = []
    current: list[str] = []
    begin = k = last + 1
    while k - 1 >= 0:
        word, mark = _word(tokens[k - 1]), tokens[k - 1][0]
        if index.material(word):
            current.insert(0, word)
            k = begin = k - 1
        elif current and word not in STOP and word.endswith(MODIFIER):
            k -= 1  # «белые лилии не надо»: прилагательное не из каталога
        elif current and mark in LIST_MARKS - {"ни"}:
            phrases.insert(0, tuple(current))
            current = []
            k -= 1
        else:
            break
    if current:
        phrases.insert(0, tuple(current))
    return phrases, begin


def _exclusion_start(tokens: list[re.Match[str]], i: int) -> tuple[int, bool] | None:
    """Начало исключаемого за словом i и «родительный ли падеж», если слово i — «без», «кроме» и т. п."""
    word = _word(tokens[i])
    after = _word(tokens[i + 1]) if i + 1 < len(tokens) else ""
    if word in WITHOUT or word.startswith("непереносимост"):
        return i + 1, True
    if word in REMOVE or word == "нельзя":
        return i + 1, False
    if word == "не":
        return (i + 2 if after in NOT_VERBS else i + 1), False
    if word.startswith("аллерги"):  # «аллергия на лилии», «аллергия у мамы на лилии»
        k = i + 3 if after == "у" else i + 1
        if k < len(tokens) and _word(tokens[k]) == "на":
            return k + 1, False
    return None


def _counted(index: _Index, tokens: list[re.Match[str]], k: int) -> int:
    """Индекс за словами товара с позиции k: «роз», «красных роз», «букета пионов», «шт»."""
    while k < len(tokens) and _goods(index, tokens, k):
        k += 1
    return k


def _goods(index: _Index, tokens: list[re.Match[str]], k: int) -> bool:
    """Слово товара: из каталога, счётное («букета», «шт») или прилагательное перед словом каталога."""
    word = _word(tokens[k])
    if not word:
        return False
    if index.material(word) or _is_counter(word):
        return True
    return word not in STOP and word.endswith(MODIFIER) and _ahead(index, tokens, k + 1)


class _Said:
    """Реплика словами-токенами: где кончается количество с товаром или время с предлогом."""

    def __init__(self, index: _Index, text: str) -> None:
        self.index = index
        self.text = text
        self.tokens = list(_TOKEN.finditer(text))

    def word(self, k: int) -> str:
        return _word(self.tokens[k]) if k < len(self.tokens) else ""

    def number(self, k: int) -> bool:
        return k < len(self.tokens) and self.tokens[k].lastgroup == "num"

    def between(self, start: int, end: int) -> str:
        return self.text[self.tokens[start].start() : self.tokens[end - 1].end()] if end > start else ""

    def counted(self, k: int) -> int | None:
        """За «11 роз», «25», «2 букета пионов»; None — с позиции k нет числа."""
        return _counted(self.index, self.tokens, k + 1) if self.number(k) else None

    def moment(self, k: int) -> int | None:
        """За «к 10», «в 10:30», «до 18 часов», «на 6 декабря», «6 декабря»; None — здесь не время."""
        if self.number(k) and self.word(k + 1) in MONTHS:
            return k + 2
        if self.word(k) not in TIME_PREPOSITIONS or not self.number(k + 1):
            return None
        k += 2
        if k + 1 < len(self.tokens) and self.tokens[k][0] in ":." and self.number(k + 1):
            k += 2
        return k + 1 if self.word(k).startswith(TIME_WORDS) or self.word(k) in MONTHS else k

    def month(self, start: int, end: int) -> str:
        """Месяц внутри времени: «декабря» из «на 5 декабря»; нет — пустая строка."""
        return next((self.word(k) for k in range(start, end) if self.word(k) in MONTHS), "")

    def named_before(self, i: int, floor: int) -> int | None:
        """Слово каталога прямо перед поправкой: «розы» в «розы, но не 11, а 25»; нет — None.

        Назад — не дальше `floor`: слово, которое уже переписала прошлая поправка, не берётся.
        """
        k = i - 1
        while k >= floor and (self.tokens[k][0] in BRIDGE or self.word(k) in BRIDGE):
            k -= 1
        return k if k >= floor and self.index.material(self.word(k)) else None


def _replacement(said: _Said, i: int, floor: int) -> tuple[int, int, str] | None:
    """Поправка с «не» на позиции i: начало, конец и что читать вместо неё; None — не поправка.

    Отменённое и новое — одного рода: количество на количество, время на время. «Не к 10, а 25 роз»
    и «не 11 роз, а к 12» — не поправки, а две разные мысли; их читают обычные правила.
    """
    moment = said.moment(i + 1)
    old = moment or said.counted(i + 1)
    if old is None:
        return None
    k = old + (old < len(said.tokens) and said.tokens[old][0] == ",")
    if said.word(k) != "а":
        return None
    return _new_count(said, i, old, k, floor) if moment is None else _new_time(said, i, old, k)


def _new_count(said: _Said, i: int, old: int, k: int, floor: int) -> tuple[int, int, str] | None:
    """«Не 11 роз, а 25»: «не» на позиции i, отменённое кончается на old, «а» — на k."""
    new = said.counted(k + 1)
    if new is None or said.moment(k + 1) is not None:
        return None
    fresh = said.between(k + 1, new)
    if new > k + 2:  # «не 11, а 25 роз»
        return i, new, fresh
    if old > i + 2:  # «не 11 роз, а 25»: слова товара — от отменённого
        return i, new, f"{fresh} {said.between(i + 2, old)}"
    # «Розы, но не 11, а 25»: товар назван до поправки и переписывается вместе с ней — «25 роз».
    named = said.named_before(i, floor)
    return (i, new, fresh) if named is None else (named, new, f"{fresh} {said.word(named)}")


def _new_time(said: _Said, i: int, old: int, k: int) -> tuple[int, int, str] | None:
    """«Не к 10, а к 12»: «не» на позиции i, отменённое кончается на old, «а» — на k."""
    timed = said.moment(k + 1)
    new = timed or (k + 2 if said.number(k + 1) and said.counted(k + 1) == k + 2 else None)
    if new is None:
        return None
    fresh = said.between(k + 1, new)
    if timed is None and said.word(i + 1) in TIME_PREPOSITIONS:  # «не к 10, а 12»: предлог — тоже
        fresh = f"{said.word(i + 1)} {fresh}"
    if not said.month(k + 1, new):  # «не на 5 декабря, а на 6»: месяц — от отменённого
        fresh = f"{fresh} {said.month(i + 1, old)}".strip()
    return i, new, fresh


def _retraction(said: _Said, i: int) -> tuple[int, int, str] | None:
    """«25 роз, а не 11» и «к 12, а не к 10»: отменённое после «а не» не читается."""
    if said.word(i) != "а" or said.word(i + 1) != "не":
        return None
    end = said.moment(i + 2) or said.counted(i + 2)
    return None if end is None else (i, end, SEP)


def _corrections(index: _Index, text: str) -> str:
    """Покупатель поправил себя: отменённое количество или время не читается.

    «Не 11 роз, а 25» → «25 роз»: без слов товара у нового числа остаются слова отменённого.
    «Розы, но не 11, а 25» → «25 роз». «25 роз, а не 11» → «25 роз».
    «Не к 10, а к 12» → «к 12», «не к 10, а 12» → «к 12», «не на 5 декабря, а на 6» → «на 6 декабря».
    Число или предлог со временем нужны сразу за «не»: «не дороже 3000» и «не 2 раза, а 3» сюда не
    попадают — бюджет и повтор читают свои правила.
    """
    said = _Said(index, text)
    edits: list[tuple[int, int, str]] = []
    i = floor = 0
    while i < len(said.tokens):
        found = _replacement(said, i, floor) if said.word(i) == "не" else _retraction(said, i)
        if found is None:
            i += 1
            continue
        start, end, fresh = found
        edits.append((said.tokens[start].start(), said.tokens[end - 1].end(), fresh))
        i = floor = end
    for start, end, fresh in reversed(edits):
        text = text[:start] + fresh + text[end:]
    return text


def _exclusions(index: _Index, text: str) -> tuple[str, tuple[str, ...]]:
    """Вырезает из реплики исключения и возвращает остаток и исключённое словами каталога.

    Одно слово записывается как в каталоге («лилий» → «лилии»): так его видит покупатель на карточке,
    и два «без» об одном не двоятся. Фраза из нескольких слов («красных роз») — как написал покупатель.
    """
    tokens = list(_TOKEN.finditer(text))
    spans: list[tuple[int, int]] = []
    found: list[tuple[str, ...]] = []
    for i, token in enumerate(tokens):
        start = _exclusion_start(tokens, i)
        if start is not None:
            phrases, end = _objects(index, tokens, start[0], genitive=start[1])
            if phrases:
                found += phrases
                spans.append((token.start(), tokens[end - 1].end()))
        word = _word(token)
        postfix = word == "нельзя" or (
            word == "не" and i + 1 < len(tokens) and _word(tokens[i + 1]) in NOT_VERBS
        )
        if postfix:
            phrases, begin = _objects_before(index, tokens, i - 1)
            if phrases:
                found += phrases
                spans.append((tokens[begin].start(), tokens[i + (word == "не")].end()))
    merged: list[tuple[int, int]] = []
    for start_at, end_at in sorted(spans):  # «розы не надо тюльпаны»: два исключения делят «не надо»
        if merged and start_at <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end_at))
        else:
            merged.append((start_at, end_at))
    for start_at, end_at in reversed(merged):
        text = text[:start_at] + SEP + text[end_at:]
    exclusions = (
        (index.material(phrase[0]) or phrase[0]) if len(phrase) == 1 else " ".join(phrase) for phrase in found
    )
    return text, tuple(dict.fromkeys(exclusions))


def _named(index: _Index, text: str) -> tuple[str, ...]:
    """Слова каталога, которые покупатель назвал не после «без»: товары, теги, состав."""
    return tuple(dict.fromkeys(w for w in _words(text) if index.material(w)))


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
    shop: Shop,
    index: _Index,
    mentions: list[_Mention],
    budget: Decimal | None,
    blocked: Mapping[str, Conflict],
) -> tuple[tuple[Line, ...], tuple[Choice, ...], tuple[Conflict, ...]]:
    """Позиции, уточнения и исключённое. Бюджет отсеивает варианты по цене каталога, но цены не задаёт.

    Вариант, который исключает «без …» покупателя, отпадает; если отпали все — товара нет в заказе,
    а в `conflicts` — почему: «пионы без эвкалипта», когда все пионы с эвкалиптом.
    """
    picks: list[tuple[tuple[str, ...], int, bool]] = []
    conflicts: list[Conflict] = []
    for mention in mentions:
        options, qty, exact = _resolve(mention, index)
        conflicts += [blocked[sku] for sku in options if sku in blocked]
        options = tuple(sku for sku in options if sku not in blocked)
        if not options:
            continue
        if mention.alt and picks:
            before, qty, _ = picks.pop()
            options, exact = tuple(dict.fromkeys(before + options)), False
        picks.append((_within(shop, options, qty, budget), qty, exact))
    lines: dict[str, int] = {}
    choices: list[Choice] = []
    for options, qty, exact in picks:
        if exact and len(options) == 1:
            lines[options[0]] = max(qty, lines.get(options[0], 0))
        elif Choice(options, qty) not in choices:
            choices.append(Choice(options, qty))
    kept = tuple(c for c in choices if not set(c.options) & lines.keys())
    return tuple(Line(sku, qty) for sku, qty in lines.items()), kept, _unique(conflicts)


def _within(shop: Shop, options: tuple[str, ...], qty: int, budget: Decimal | None) -> tuple[str, ...]:
    """Варианты, что помещаются в бюджет по цене каталога; не помещается ни один — все (`nearest`)."""
    if budget is None:
        return options
    return tuple(sku for sku in options if shop.catalog[sku].price * qty <= budget) or options


def afford(shop: Shop, intent: Intent) -> Intent:
    """Бюджет разговора отсеивает и варианты из других реплик: «букет до 3000», потом «давайте розы».

    Разбор одной реплики видит только её бюджет; после `merge` бюджет — из последней реплики, где он
    был, и выбор «11 роз или 25 роз» за 4 990 ₽ при бюджете 3 000 ₽ сужается до того, что в него входит.
    Оставшийся один вариант не берётся молча: «а розы есть?» — вопрос, а не заказ. Его предлагают,
    и «да» берёт его (`offered`).

    Граница «подешевле» прошлых реплик сужает новый выбор так же. Не подходит ни один вариант — покупатель
    сам назвал товар после границы: показываем его варианты, а не молчим о нём («а лилии есть?»).
    """
    budget = intent.budget
    bounded = intent.below is not None or intent.above is not None
    if (budget is None and not bounded) or not intent.choices:
        return intent
    choices: list[Choice] = []
    for choice in intent.choices:
        inside = tuple(sku for sku in choice.options if _between(shop.catalog[sku].price, intent))
        choices.append(replace(choice, options=_within(shop, inside or choice.options, choice.qty, budget)))
    return replace(intent, choices=tuple(dict.fromkeys(choices)))


def _between(price: Decimal, intent: Intent) -> bool:
    """Цена за штуку внутри границ «подешевле» и «подороже»; без них — любая."""
    return (intent.below is None or price < intent.below) and (intent.above is None or price > intent.above)


def shift(shop: Shop, earlier: Intent, merged: Intent) -> Intent:
    """«Подешевле», «подороже» без суммы: граница — от того, что покупатель видит сейчас (`_visible`).

    «Подешевле» — строго дешевле самого дешёвого из видимого, «подороже» — строго дороже самого дорогого,
    и прежний бюджет больше не держит: покупатель сам попросил дороже. Прежние позиции уходят из заказа —
    их и просили заменить. Названное в той же реплике («а лилии подешевле есть?») проходит через границу
    строго (`_inside`): за ней — в `beyond`, с ценой для ответа, но не в заказ. Сумма в реплике важнее
    направления: её `merge` уже взял, а направление снял.
    """
    if merged.relative is None:
        return merged
    seen = [shop.catalog[sku].price for sku in _visible(shop, earlier)]
    # За прежней границей ничего не нашлось — покупатель видел саму границу: «дешевле 1 490 ₽ ничего нет».
    seen = seen or [bound for bound in (earlier.below, earlier.above) if bound is not None]
    if not seen:
        return merged
    if merged.relative == "cheaper":
        bounded = replace(merged, below=min(seen), above=None)
    else:
        bounded = replace(merged, above=max(seen), below=None, budget=None)
    if merged.lines == earlier.lines and merged.choices == earlier.choices:
        b = replace(bounded, lines=(), choices=())
    else:
        b = _inside(shop, bounded, earlier)
    return replace(b, missing=missing(b.lines, b.choices, b.fulfillment, address=b.address, when=b.when))


def _visible(shop: Shop, intent: Intent) -> tuple[str, ...]:
    """Что покупатель видит: позиции заказа, варианты уточнения, а без них — подбор (`suggest`).

    Ваза и открытка к букету — не то, что просят заменить: граница — от букета, если он есть.
    """
    if intent.lines:
        shown = tuple(line.sku for line in intent.lines)
    elif intent.choices:
        shown = tuple(sku for choice in intent.choices for sku in choice.options)
    else:
        shown = suggest(shop, intent)
    shown = tuple(sku for sku in shown if sku in shop.catalog)
    return tuple(sku for sku in shown if not _extra(shop.catalog[sku])) or shown


def _inside(shop: Shop, intent: Intent, earlier: Intent) -> Intent:
    """Названное вместе с «подешевле» — только внутри границы; что за ней, уходит в `beyond`.

    «А лилии подешевле есть?», а лилии дороже: в заказ они не попадают, а ответ называет их цену.
    Прежнее, оставшееся по «и ещё …», не проверяется: границу задали не ему.
    """
    lines: list[Line] = []
    choices: list[Choice] = []
    beyond: list[str] = []
    for line in intent.lines:
        if line in earlier.lines or _between(shop.catalog[line.sku].price, intent):
            lines.append(line)
        else:
            beyond.append(line.sku)
    for choice in intent.choices:
        inside = tuple(sku for sku in choice.options if _between(shop.catalog[sku].price, intent))
        if choice in earlier.choices:
            choices.append(choice)
        elif inside:
            choices.append(replace(choice, options=inside))
        else:
            beyond += choice.options
    return replace(intent, lines=tuple(lines), choices=tuple(choices), beyond=tuple(dict.fromkeys(beyond)))


def _unique(conflicts: list[Conflict]) -> tuple[Conflict, ...]:
    """По одной причине на позицию — первой названной."""
    first: dict[str, Conflict] = {}
    for conflict in conflicts:
        first.setdefault(conflict.sku, conflict)
    return tuple(first.values())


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
        self.relative: Relative | None = None
        self.address = False
        self.ways: set[Fulfillment] = set()
        self.day: date | None = None
        self.window: Window | None = None
        self.period: Period | None = None
        self.weekdays: list[int] = []
        self.times: int | None = None
        self.exclusions: tuple[str, ...] = ()
        self.conflicts: tuple[Conflict, ...] = ()

    def take(self, pattern: re.Pattern[str], rule: Callable[[re.Match[str]], bool]) -> None:
        """Совпадение, которое правило приняло, заменяется разделителем и дальше не читается."""
        self.text = pattern.sub(lambda m: SEP if rule(m) else m[0], self.text)

    def run(self) -> Intent:
        self.text = _corrections(self.index, self.text)
        for code in self.shop.policy.promos:  # промокод — только из правил магазина
            pattern = re.compile(rf"(?<![a-zа-я0-9]){re.escape(_norm(code))}(?![a-zа-я0-9])")
            if self.promo is None and pattern.search(self.text):
                self.promo = code
                self.text = pattern.sub(SEP, self.text)
        rules: tuple[tuple[re.Pattern[str], Callable[[re.Match[str]], bool]], ...] = (
            (_BUDGET, self.on_budget),
            (_RELATIVE, self.on_relative),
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
        self.text, self.exclusions = _exclusions(self.index, self.text)
        mentions, wishes = _mentions(self.index, self.text)
        blocked = self.index.blocked(self.exclusions)
        lines, choices, self.conflicts = _picks(self.shop, self.index, mentions, self.budget, blocked)
        return self.intent(lines, choices, tuple(wishes))

    def on_relative(self, m: re.Match[str]) -> bool:
        if self.relative is None:
            self.relative = "cheaper" if m["cheaper"] else "pricier"
        return True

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
            relative=self.relative,
            repeat=repeat,
            missing=missing(lines, choices, fulfillment, address=self.address, when=when),
            exclusions=self.exclusions,
            named=_named(self.index, self.text),
            conflicts=self.conflicts,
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
    kept = [phrase for phrase in earlier.exclusions if not _lifted(phrase, latest.named)]
    named_sum = latest.budget is not None  # явная сумма важнее направления: «подешевле, до 2500»
    return Intent(
        lines=lines,
        choices=choices,
        wishes=latest.wishes or earlier.wishes,
        fulfillment=fulfillment,
        address=address,
        when=when,
        promo=latest.promo or earlier.promo,
        budget=latest.budget or earlier.budget,
        relative=None if named_sum else latest.relative,
        below=None if named_sum else earlier.below,
        above=None if named_sum else earlier.above,
        repeat=latest.repeat or earlier.repeat,
        missing=missing(lines, choices, fulfillment, address=address, when=when),
        exclusions=tuple(dict.fromkeys((*kept, *latest.exclusions))),
        named=latest.named,
        conflicts=latest.conflicts,
    )


def _lifted(phrase: str, named: tuple[str, ...]) -> bool:
    """Покупатель сам назвал исключённое: «давайте всё-таки розы» после «без роз» снимает «без роз»."""
    return all(any(_same(word, said) for said in named) for word in phrase.split())


def exclude(shop: Shop, intent: Intent) -> Intent:
    """Заказ по всему разговору без того, что покупатель исключил: «11 роз», потом «без роз».

    Разбор одной реплики (`parse`) уже не берёт исключённое; это — для заказа после `merge`,
    где прежние позиции встречают новое «без …». Что убрано — в `conflicts`.
    """
    blocked = _index(shop).blocked(intent.exclusions) if intent.exclusions else {}
    if not blocked:
        return intent
    conflicts = [*intent.conflicts, *(blocked[line.sku] for line in intent.lines if line.sku in blocked)]
    lines = tuple(line for line in intent.lines if line.sku not in blocked)
    choices: list[Choice] = []
    for choice in intent.choices:
        conflicts += [blocked[sku] for sku in choice.options if sku in blocked]
        options = tuple(sku for sku in choice.options if sku not in blocked)
        if options:
            choices.append(replace(choice, options=options))
    i = replace(intent, lines=lines, choices=tuple(choices), conflicts=_unique(conflicts))
    return replace(i, missing=missing(i.lines, i.choices, i.fulfillment, address=i.address, when=i.when))


def check(shop: Shop, skus: list[str], exclusions: tuple[str, ...]) -> tuple[Conflict, ...]:
    """Позиции корзины, которые исключения покупателя не пускают: перед карточкой и перед платежом."""
    blocked = _index(shop).blocked(exclusions) if exclusions else {}
    return _unique([blocked[sku] for sku in skus if sku in blocked])


def excluded(shop: Shop, conflicts: tuple[Conflict, ...]) -> str:
    """Что не входит в заказ из-за «без …» покупателя и почему — словами для него; пусто, если ничего."""
    known: dict[str, list[str]] = {}
    unknown: dict[str, list[str]] = {}
    for conflict in conflicts:
        (known if conflict.known else unknown).setdefault(conflict.phrase, []).append(conflict.sku)
    said = [
        f"Исключено: {phrase} — {_titles(shop, tuple(skus), ', ')} в заказ "
        f"{'не входит' if len(skus) == 1 else 'не входят'}."
        for phrase, skus in known.items()
    ]
    said += [
        f"Исключено: {phrase}, а состав {_titles(shop, tuple(skus), ', ')} в каталоге не указан — "
        "без проверки в заказ не беру."
        for phrase, skus in unknown.items()
    ]
    return " ".join(said)


def parse(shop: Shop, text: str, *, now: datetime | None = None) -> Intent:
    """Разбирает реплику против каталога и правил магазина; время — по часам магазина.

    Сначала словарь покупателя магазина (`shop.jargon`): «розочки» → «розы», «хризы» → «хризантемы».
    """
    return _Parser(shop, shop.jargon.apply(text[:MAX_TEXT]), now or datetime.now(UTC)).run()


def suggest(shop: Shop, intent: Intent, limit: int = 3) -> tuple[str, ...]:
    """Артикулы для подбора: из уточнения, по тегам-пожеланиям или весь каталог.

    Бюджет — только фильтр: цена каталога не выше потолка, ближе к нему — выше в списке.
    Исключённое покупателем («без лилий») и позиции с неизвестным составом при таком «без» не подбираются.
    """
    wishes = set(intent.wishes)
    pool = [sku for c in intent.choices for sku in c.options] or [
        sku for sku, p in shop.catalog.items() if wishes & {_norm(t) for t in p.tags}
    ]
    goods = [sku for sku, p in shop.catalog.items() if not _extra(p)]
    products = [shop.catalog[sku] for sku in dict.fromkeys(pool or goods)]
    blocked = _index(shop).blocked(intent.exclusions) if intent.exclusions else {}
    fit = [
        p
        for p in products
        if p.stock != 0
        and p.sku not in blocked
        and (intent.budget is None or p.price <= intent.budget)
        and _between(p.price, intent)
    ]
    if intent.above is not None:
        fit.sort(key=lambda p: p.price)  # «подороже»: ближе к границе — выше в списке
    elif intent.budget is not None or intent.below is not None:
        fit.sort(key=lambda p: p.price, reverse=True)
    return tuple(p.sku for p in fit[:limit])


def _extra(product: Product) -> bool:
    """Позиция «к заказу, а не вместо него» (тег `EXTRA`): ваза, открытка."""
    return EXTRA in {_norm(tag) for tag in product.tags}


def _priced(shop: Shop, skus: tuple[str, ...]) -> str:
    return ", ".join(f"«{shop.catalog[sku].title}» — {display_rub(shop.catalog[sku].price)}" for sku in skus)


def _shifted(shop: Shop, intent: Intent, picks: tuple[str, ...]) -> str:
    """Ответ на «подешевле» или «подороже»: граница словами и что под неё подходит, с ценами."""
    cheaper = intent.below is not None
    side, bound = ("Дешевле", intent.below) if cheaper else ("Дороже", intent.above)
    if bound is None:
        return ""
    if not picks:
        edge = _edge(shop, intent)
        said = f"{side} {display_rub(bound)} в наличии ничего нет"
        if edge is None:
            return f"{said}. Назовите сумму или что подобрать."
        word = "самое недорогое" if cheaper else "самое дорогое"
        return f"{said}: {word} — «{edge.title}» за {display_rub(edge.price)}. Подойдёт?"
    ask = "Подойдёт?" if len(picks) == 1 else "Что выбрать?"
    return f"{side} {display_rub(bound)}: {_priced(shop, picks)}. {ask}"


def _beyond(shop: Shop, intent: Intent) -> str:
    """Названное вместе с «подешевле», но за границей (`_inside`): цена словами, а не молчание о товаре."""
    bound = intent.below if intent.below is not None else intent.above
    if not intent.beyond or bound is None:
        return ""
    side = "Не дешевле" if intent.below is not None else "Не дороже"
    return f"{side} {display_rub(bound)}: {_priced(shop, intent.beyond)}."


def _edge(shop: Shop, intent: Intent) -> Product | None:
    """За границей «подешевле» или «подороже» пусто: край того, что подходит, — самое дешёвое или дорогое."""
    free = replace(intent, choices=(), budget=None, below=None, above=None)
    left = [shop.catalog[sku] for sku in suggest(shop, free, limit=len(shop.catalog))]
    return (min if intent.below is not None else max)(left, key=lambda p: p.price, default=None)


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


def offered(shop: Shop, intent: Intent) -> Line | None:
    """Что берёт «да»: единственный вариант уточнения («11 красных роз или другое?») или ближайший
    к бюджету, когда в него не помещается ни один (`nearest`)."""
    if len(intent.choices) == 1 and len(intent.choices[0].options) == 1:
        choice = intent.choices[0]
        return Line(choice.options[0], choice.qty)
    if "item" in intent.missing and (intent.below is not None or intent.above is not None):
        # После «подешевле» предложен один вариант или край каталога: «да» берёт его.
        picks = suggest(shop, intent)
        only = shop.catalog[picks[0]] if len(picks) == 1 else None if picks else _edge(shop, intent)
        return Line(only.sku, 1) if only is not None else None
    return nearest(shop, intent)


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
    # Бюджет покупателя не повторяем: обрезанный снимок «…до 1 ₽…» выглядел бы как согласие.
    return (
        f"В ваш бюджет это не помещается: ближайшее — «{product.title}» "
        f"за {display_rub(product.price * offer.qty)}. Подойдёт, или подобрать другое в пределах бюджета?"
    )


def clarify(shop: Shop, intent: Intent) -> tuple[str, ...]:
    """Не больше двух вопросов: что именно и как получить. Варианты — названия из каталога.

    Перед ними — что не предлагается из-за «без …» покупателя: он назвал товар, а его нет в заказе;
    и что он назвал вместе с «подешевле», а оно за границей, — с ценой.
    """
    questions: list[str] = [said] if (said := excluded(shop, intent.conflicts)) else []
    if beyond := _beyond(shop, intent):
        questions.append(beyond)
    if "item" in intent.missing and (intent.below is not None or intent.above is not None):
        questions.append(_shifted(shop, intent, suggest(shop, intent)))
    elif "item" in intent.missing:
        hint = _titles(shop, suggest(shop, intent), ", ")
        questions.append("Что подобрать?" + (f" Например: {hint}." if hint else ""))
    elif "variant" in intent.missing:
        over = _over_budget(shop, intent)
        questions.append(
            over or "Что выбрать: " + "; ".join(_variants(shop, c) for c in intent.choices) + "?"
        )
    no_time = "time" in intent.missing
    # Без времени кнопки «Подтверждаю» нет: пример показывает, какой ответ разбор поймёт сразу.
    if intent.fulfillment is None:
        tail = (
            f"Напишите время — например, {TIME_EXAMPLE}, а для доставки — адрес."
            if no_time
            else "Для доставки напишите адрес."
        )
        questions.append(f"Доставить или заберёте сами? {tail}")
    elif "address" in intent.missing:
        when = f" Время — например, {TIME_EXAMPLE}." if no_time else ""
        questions.append(f"Куда и к какому времени доставить?{when}" if no_time else "Куда доставить?")
    elif no_time:
        delivery = intent.fulfillment == "delivery"
        questions.append(
            f"К какому времени доставить? Например: {TIME_EXAMPLE}."
            if delivery
            else f"Когда заберёте? Например: {PICKUP_EXAMPLE}."
        )
    return tuple(questions)

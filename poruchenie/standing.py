"""Постоянное поручение: повторные доставки в рамках, которые покупатель подписал сам.

Разовое поручение — корзина, которую покупатель подтверждает кнопкой, пока сидит у экрана. В AP2 это
Cart Mandate. Постоянное поручение — то же подписанное поручение, к которому добавлены рамки повторов.
При списании покупателя у экрана нет (в AP2 это Intent Mandate), поэтому всё, на что он согласился,
записано в документе:

- **Состав и сумма одной доставки — подписанная корзина.** Если цена в каталоге изменилась, код не спишет
  ни старую сумму, ни новую. Поручение останавливается, а покупатель узнаёт, что изменилось.
- **Даты доставок — списком (`days`).** Списание идёт накануне доставки в `CHARGE_AT` по часам магазина.
  Общий предел — сумма доставки, умноженная на число доставок; он есть на карточке.
- **Первую доставку покупатель оплачивает по ссылке, с 3-D Secure.** Карта сохраняется только для этих
  доставок (`save_payment_method`). Номер способа оплаты знает код; модель его не видит.
- **Перед каждым списанием — напоминание.** Его покупатель получает за `NOTICE` до списания, с теми же
  условиями. Списание — не раньше чем через `MIN_NOTICE` после напоминания. Если напоминание не ушло
  вовремя, доставка пропускается, и денег за неё нет.
- **Банк отклонил автосписание — повтора нет.** Деньги не списаны. Поручение стоит на паузе, пока
  покупатель не напишет «продолжить»; владелец получает тревогу. Неясный исход тоже ставит паузу.
- **«Стоп», «отвяжите карту», «отмените подписку»** — списаний больше нет (`autopay.revoked` в журнале).

Каждое автосписание — отдельная операция шлюза денег (`gateway.Ledger`). Её код — «поручение/номер
доставки». У операции те же правила, что у любого платежа:

- журнал пишется до вызова;
- запрос несёт ключ идемпотентности;
- после потерянного ответа — поиск, а не повтор;
- на одну доставку — одна операция.

Состояние восстанавливается из журнала (`Book.restore`): разговор живёт в памяти процесса, а постоянное
поручение — неделями. Контакт для чека в журнал не пишется: это персональные данные, а запись журнала
не удалить. Контакт лежит в отдельном файле (`Contacts`) и стирается, когда поручение выполнено
или остановлено.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from poruchenie.canonical import JsonValue
from poruchenie.checker import verify_total
from poruchenie.gateway import GatewayError, Intent, Ledger, send
from poruchenie.journal import Journal
from poruchenie.mandate import Mandate, MandateError, Receiving, describe, order_sheet, recall
from poruchenie.mcp import Caller
from poruchenie.money import display_rub, format_amount
from poruchenie.pricing import PricedCart, cart_from_document
from poruchenie.receipt import Customer, ReceiptError, payment_arguments
from poruchenie.reconcile import Expected
from poruchenie.shop import Shop

EVERY = timedelta(days=7)
NOTICE = timedelta(hours=24)  # напоминание — за сутки до списания
MIN_NOTICE = timedelta(hours=12)  # списание — не раньше чем через 12 часов после напоминания
LATE = timedelta(hours=6)  # опоздали со списанием больше чем на 6 часов — доставка пропускается
CHARGE_AT = time(9, 0)  # час списания накануне доставки, по часам магазина
DEFAULT_COUNT = 4
MIN_COUNT = 2  # постоянное поручение — хотя бы две доставки, иначе это разовое
MAX_COUNT = 12  # больше трёх месяцев еженедельных доставок одним поручением не подписывается
SOONEST = timedelta(days=3)  # вторая доставка — не раньше чем через три дня после разговора

State = Literal["active", "paused", "stopped", "finished"]
Step = Literal["idle", "finish", "wait", "notify", "charge", "skip", "reprice"]

# --- что сказал покупатель ------------------------------------------------------------------

_STEMS = ("понедельник", "вторник", "сред", "четверг", "пятниц", "суббот", "воскресень")
_DAY = "(" + "|".join(_STEMS) + r")\w*"
_EVERY_DAY = re.compile(rf"\bкажд\w*\s+{_DAY}")  # «каждую пятницу», «каждый понедельник»
_ON_DAYS = re.compile(r"\bпо\s+(" + "|".join(_STEMS) + r")\w*ам\b")  # «по пятницам», не «по пятницу»
_WEEKLY = re.compile(r"\b(кажд\w*\s+недел\w*|раз\s+в\s+недел\w*|еженедельн\w*)")
_EVERY = (
    "каждый понедельник",
    "каждый вторник",
    "каждую среду",
    "каждый четверг",
    "каждую пятницу",
    "каждую субботу",
    "каждое воскресенье",
)
_WORDS = {"один": 1, "одну": 1, "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5, "шесть": 6}
_NUMBER = r"(\d{1,2}|" + "|".join(_WORDS) + ")"
_COUNTS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(rf"\b{_NUMBER}\s+раз(а)?\b(?!\s+в\b)"), 1),  # «4 раза»; «один раз в неделю» — не число
    (re.compile(rf"\bна\s+{_NUMBER}\s+недел"), 1),  # «на 6 недель»
    (re.compile(rf"\bна\s+{_NUMBER}\s+месяц"), 4),  # «на два месяца» — восемь недель
    (re.compile(r"\bна\s+месяц"), 4),
)
# «Только один раз», «без повторов», «разово» — повтор снят. «Один раз в неделю» сюда не попадает: его
# раньше узнаёт `heard`, а это выражение проверяется, только когда повтора в сообщении нет.
ONCE = re.compile(r"\b(только\s+(один\s+раз|сейчас|в\s+этот\s+раз)|без\s+повтор\w*|разово|один\s+раз)\b")
RESUME = re.compile(
    r"^\s*(продолж\w*|возобнов\w*)(\s+(подписк\w*|поручени\w*|доставк\w*))?\s*[.!]*\s*$", re.I
)
# Согласие на повторы — отдельными словами покупателя после вопроса: «повторять», «да, повторять», «да».
# Описание вроде «она каждую пятницу ходит в театр» повторов не включает (ЗоЗПП, ст. 16, п. 3.1).
CONSENT = re.compile(r"^\W*(да\W*)?(повторя\w*|повтор\w*\s+нужн\w*|подписыва\w*)?\W*$", re.I)
# Отказ от действующего поручения словами покупателя. Только пока оно действует: в обычном заказе
# «отмените доставку» — это «заберу сам», а не отказ от списаний.
_STOP = r"(отмен|останов|приостанов|прекрат|отключ|выключ|заверш|законч)"
_WHAT = r"(поручени|доставк|подписк|повтор|заказ|списани|автосписани)"
_NOT_BEFORE = r"(?<!\bне\s)(?<!\bне\sнадо\s)(?<!\bне\sнужно\s)(?<!\bне\sхочу\s)"
REFUSED = re.compile(
    rf"{_NOT_BEFORE}\b{_STOP}\w*\s+(?:\w+\s+){{0,2}}{_WHAT}"  # «отмените постоянное поручение»
    rf"|\b{_WHAT}\w*\s+(?:(?!не\b)\w+\s+){{0,2}}{_STOP}"  # «доставки прекратите»; «… не отменяйте» — нет
    rf"|\bотка[зж]\w*\s+от\s+(?:\w+\s+)?{_WHAT}"  # «отказываюсь от доставок»
    r"|\bбольше\s+не\s+(?:\w+\s+)?(привоз|присыл|достав|вез|спис|сним|над|нуж)"  # «больше не привозите»
    r"|\bне\s+(?:надо|нужно)\s+больше\b"  # «не надо больше»
    r"|^\W*(стоп|stop|хватит|отмена|отмените|прекратите|остановите)\b"  # «стоп, пожалуйста», «хватит уже»
)
ASKS = re.compile(r"^\s*(как|где|можно\s+ли|могу\s+ли|а\s+как|что\s+будет)\b.*\?\s*$")


def refused(text: str) -> Literal["stop", "ask"] | None:
    """Отказ от действующего поручения («stop»), вопрос, как остановить («ask»), или ни то ни другое."""
    normalized = " ".join(text.lower().replace("ё", "е").split())
    if REFUSED.search(normalized) is None:
        return None
    return "ask" if ASKS.match(normalized) else "stop"


def offer_text(repeat: Repeat) -> str:
    """Вопрос о повторах: включаются они только ответом покупателя, а не описанием его недели."""
    every = "каждую неделю" if repeat.weekday is None else _EVERY[repeat.weekday]
    return (
        f"Вы написали про повтор. Повторять эту доставку {every}, {_deliveries(repeat.count)}, "
        "с автосписанием с сохранённой карты накануне каждой? Если да — напишите «повторять», и я соберу "
        "поручение с повторами. Иначе заказ разовый."
    )


STOP_BUTTON = "Остановить"
STOP_BUTTON_HOW = f"нажмите «{STOP_BUTTON}» или напишите «стоп»"


@dataclass(frozen=True)
class Repeat:
    """Повтор из слов покупателя: день недели доставки (0 — понедельник; None — «каждую неделю»)."""

    weekday: int | None
    count: int


def _number(word: str) -> int:
    return int(word) if word.isdigit() else _WORDS[word]


def heard(text: str) -> Repeat | None:
    """«Каждую пятницу», «по пятницам на месяц», «раз в неделю 6 раз» — повтор; иначе None.

    Повтор лишь предлагает рамки: деньги двинет только «Подтверждаю» под карточкой с ними.
    """
    norm = " ".join(text.lower().replace("ё", "е").split())
    day = _EVERY_DAY.search(norm) or _ON_DAYS.search(norm)
    if day is None and _WEEKLY.search(norm) is None:
        return None
    weekday = _STEMS.index(day[1]) if day is not None else None
    count = DEFAULT_COUNT
    for pattern, scale in _COUNTS:
        if found := pattern.search(norm):
            count = _number(found[1]) * scale if found.groups() else scale
            break
    return Repeat(weekday, max(MIN_COUNT, min(count, MAX_COUNT)))


def plan_days(repeat: Repeat, first: date | None, today: date) -> tuple[date, ...]:
    """Даты доставок. Первая — день из разговора или ближайший нужный день недели после сегодня.

    Следующие — тот же день недели: если первую покупатель просил «завтра», а дальше «по пятницам»,
    вторая доставка — ближайшая пятница после первой.
    """
    weekday = repeat.weekday
    if first is None:
        first = today + timedelta(days=1)
        if weekday is not None:
            first += timedelta(days=(weekday - first.weekday()) % 7)
    second = first + EVERY
    if weekday is not None:
        second = first + timedelta(days=(weekday - first.weekday()) % 7 or 7)
    if second < today + SOONEST:  # напоминание о второй должно успеть уйти не раньше завтрашнего дня
        second += EVERY
    return (first, *(second + EVERY * k for k in range(repeat.count - 1)))


# --- рамки в подписанном документе ------------------------------------------------------------


@dataclass(frozen=True)
class Terms:
    """Рамки постоянного поручения из подписанного документа (`doc["standing"]`)."""

    days: tuple[date, ...]
    charge_at: time = CHARGE_AT
    utc_offset_hours: int = 3

    @property
    def count(self) -> int:
        return len(self.days)

    def charge_moment(self, delivery: int) -> datetime:
        """Когда списывается доставка `delivery` (с нуля; нулевая оплачена по ссылке) — в UTC."""
        zone = timezone(timedelta(hours=self.utc_offset_hours))
        day = self.days[delivery] - timedelta(days=1)
        return datetime.combine(day, self.charge_at, zone).astimezone(UTC)

    def to_document(self, per_delivery: Decimal) -> dict[str, JsonValue]:
        return {
            "days": [day.isoformat() for day in self.days],
            "charge_at": f"{self.charge_at:%H:%M}",
            "utc_offset_hours": self.utc_offset_hours,
            "notice_hours": int(NOTICE.total_seconds() // 3600),
            "limit": format_amount(per_delivery * self.count),
        }

    @classmethod
    def from_document(cls, doc: object) -> Terms | None:
        if (
            not isinstance(doc, dict)
            or not isinstance(days := doc.get("days"), list)
            or len(days) < MIN_COUNT
        ):
            return None
        return cls(
            tuple(date.fromisoformat(str(day)) for day in days),
            time.fromisoformat(str(doc.get("charge_at", "09:00"))),
            int(doc.get("utc_offset_hours", 3)),
        )


def of(mandate: Mandate | None) -> Terms | None:
    """Рамки повторов поручения; у разового поручения их нет."""
    return Terms.from_document(mandate.doc.get("standing")) if mandate is not None else None


def _plural(count: int, one: str, few: str, many: str) -> str:
    tail = count % 100
    if 11 <= tail <= 14:  # noqa: PLR2004 — «11 доставок», а не «11 доставка»
        return many
    return one if count % 10 == 1 else few if 2 <= count % 10 <= 4 else many  # noqa: PLR2004


def _deliveries(count: int) -> str:
    return f"{count} {_plural(count, 'доставка', 'доставки', 'доставок')}"


def card_text(terms: Terms, per_delivery: Decimal) -> str:
    """Рамки на карточке поручения: покупатель подтверждает ровно их."""
    days = ", ".join(f"{day:%d.%m}" for day in terms.days)
    limit = display_rub(per_delivery * terms.count)
    return (
        f" Постоянное поручение: {_deliveries(terms.count)} — {days}, каждая {display_rub(per_delivery)}, "
        f"всего не больше {limit}. Первую оплачиваете по ссылке, и карта сохранится только "
        "для этих доставок. "
        f"Следующие спишутся накануне в {terms.charge_at:%H:%M}, а за сутки до списания я напомню. "
        "Остановить можно словом «стоп» в любой момент."
    )


# --- состояние и план -------------------------------------------------------------------------


@dataclass
class Standing:
    """Действующее постоянное поручение: документ, способ оплаты и то, что уже сделано по доставкам."""

    mandate: Mandate
    terms: Terms
    method: str  # сохранённый способ оплаты ЮKassa; модель его не видит
    buyer: str  # канал и номер покупателя из подписанного документа: «tg:123»
    buyer_print: str  # отпечаток покупателя для шлюза денег и для отказа от списаний
    noticed: dict[int, datetime] = field(default_factory=dict)
    handled: dict[int, str] = field(default_factory=dict)  # доставка → charged, declined, skipped
    state: State = "active"

    @property
    def id(self) -> str:
        return self.mandate.id

    @property
    def amount(self) -> Decimal:
        return Decimal(self.mandate.total)

    def order(self, delivery: int) -> str:
        """Код операции в шлюзе денег и в описании платежа: «M-…/2» — вторая доставка."""
        return f"{self.mandate.id}/{delivery + 1}"

    def next(self) -> int:
        """Ближайшая доставка, по которой ещё ничего не решено; нулевая оплачена по ссылке."""
        return max(self.handled, default=0) + 1


@dataclass(frozen=True)
class Plan:
    step: Step
    delivery: int
    at: datetime | None = None


def plan(standing: Standing, now: datetime, *, priced: bool) -> Plan:
    """Что делать с поручением сейчас. Чистая функция: деньги двигает `Book.tick`.

    Окно доставки: напоминание — от `NOTICE` до списания, списание — не раньше `MIN_NOTICE` после
    напоминания и не позже `LATE` после назначенного часа. Опоздали — пропуск, а не списание задним числом.
    """
    delivery = standing.next()
    if standing.state != "active" or delivery >= standing.terms.count:
        return Plan("idle" if standing.state != "active" else "finish", delivery)
    due = standing.terms.charge_moment(delivery)
    noticed = standing.noticed.get(delivery)
    step: Step = "notify" if noticed is None else "charge"
    start = due - NOTICE if noticed is None else max(due, noticed + MIN_NOTICE)
    deadline = due + LATE - (MIN_NOTICE if noticed is None else timedelta(0))
    if now < start:
        return Plan("wait", delivery, start)
    if now > deadline:
        return Plan("skip", delivery)
    return Plan(step if priced else "reprice", delivery)


# --- контакт для чеков ------------------------------------------------------------------------


class Contacts:
    """Почта или телефон для чеков автосписаний — в своём файле, чтобы их можно было стереть.

    Без файла контакты живут в памяти процесса (тесты, стенд). Файл пишется целиком через
    временный рядом с ним, права — только владельцу.
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._data: dict[str, dict[str, str]] = {}
        if path is not None and path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self._data = {str(key): dict(value) for key, value in raw.items() if isinstance(value, dict)}

    def put(self, mandate: str, customer: Customer, address: str | None = None) -> None:
        self._data[mandate] = {k: str(v) for k, v in customer.to_json().items()}
        if address:
            self._data[mandate]["address"] = address  # куда везти следующие доставки — для листа заказа
        self._save()

    def address(self, mandate: str) -> str | None:
        return self._data.get(mandate, {}).get("address")

    def get(self, mandate: str) -> Customer | None:
        found = self._data.get(mandate)
        return Customer(email=found.get("email"), phone=found.get("phone")) if found else None

    def forget(self, mandate: str) -> None:
        if self._data.pop(mandate, None) is not None:
            self._save()

    def _save(self) -> None:
        if self._path is None:
            return
        fd, temp = tempfile.mkstemp(dir=self._path.parent, prefix=".contacts-")
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(self._data, out, ensure_ascii=False)
        Path(temp).chmod(0o600)
        Path(temp).replace(self._path)


# --- книга постоянных поручений ---------------------------------------------------------------


@dataclass(frozen=True)
class Tools:
    """Что нужно книге от канала: касса, шлюз, магазин, связь с покупателем и с сотрудниками.

    `tell` возвращает, дошло ли сообщение: напоминание засчитывается, только если оно ушло.
    `watch` ставит автосписание под наблюдение до чека, как платёж по ссылке.
    """

    caller: Caller
    ledger: Ledger
    shop: Shop
    tell: Callable[[str, str], bool]
    alarm: Callable[[str, str], None]
    watch: Callable[[str, Expected, str], None] | None = None
    staff: Callable[[str, str, str], None] | None = None  # лист заказа: покупатель, платёж, текст
    # Напоминание с кнопкой «Остановить» (ст. 16.1 п. 4.2 ЗоЗПП: отказ от подписки — так же просто, как
    # согласие); без него напоминание уходит через `tell`, и отказ — словом «стоп».
    notice: Callable[[str, str], bool] | None = None


class Book:
    """Все постоянные поручения магазина: из журнала после перезапуска, новые — по первой оплате."""

    def __init__(self, journal: Journal, contacts: Contacts | None = None) -> None:
        self.journal = journal
        self.contacts = contacts if contacts is not None else Contacts()
        self.items: dict[str, Standing] = {}

    @classmethod
    def restore(cls, journal: Journal, contacts: Contacts | None = None) -> Book:
        """Состояние по записям журнала, в их порядке: отказ от списаний действует на то, что было до него."""
        book = cls(journal, contacts)
        for entry in journal.entries():
            if entry.kind == "standing.started":
                book._started(str(entry.payload["mandate"]), str(entry.payload["method"]))
            elif entry.kind == "autopay.revoked" and (buyer := entry.payload.get("buyer")):
                book._stop_buyer(str(buyer), record=False, now=datetime.fromisoformat(entry.at))
            elif entry.kind.startswith("standing.") and (found := book.items.get(entry.ref)) is not None:
                book._replay(found, entry.kind, entry.payload)
        return book

    def _started(self, mandate_id: str, method: str) -> Standing | None:
        try:
            mandate = recall(self.journal, mandate_id)
        except MandateError:
            return None
        terms = of(mandate)
        if terms is None:
            return None
        buyer = str(mandate.doc["buyer"])
        standing = Standing(mandate, terms, method, buyer, self.journal.fingerprint("buyer", buyer))
        self.items[mandate_id] = standing
        return standing

    @staticmethod
    def _replay(standing: Standing, kind: str, payload: Mapping[str, Any]) -> None:
        delivery = int(payload.get("delivery", 0))
        if kind == "standing.noticed":
            standing.noticed[delivery] = datetime.fromisoformat(str(payload["at"]))
        elif kind in ("standing.charged", "standing.declined", "standing.skipped"):
            standing.handled[delivery] = kind.removeprefix("standing.")
        if kind in ("standing.declined", "standing.paused"):
            standing.state = "paused"
        elif kind == "standing.resumed":
            standing.state = "active"
        elif kind in ("standing.stopped", "standing.finished"):
            standing.state = "finished" if kind == "standing.finished" else "stopped"

    def _log(self, standing: Standing, kind: str, payload: dict[str, JsonValue], now: datetime) -> None:
        self.journal.append(kind, standing.id, {"mandate": standing.id, **payload}, now=now)
        self._replay(standing, kind, payload)
        if standing.state in ("stopped", "finished"):
            self.contacts.forget(standing.id)

    # --- начало, пауза, отказ ---------------------------------------------------------------

    def start(
        self,
        mandate: Mandate,
        payment: Mapping[str, Any] | None,
        contact: Customer | None,
        now: datetime,
        address: str | None = None,
    ) -> tuple[str, str | None]:
        """Первая доставка оплачена и чек сверен: поручение начинает действовать.

        Возвращает текст покупателю и тревогу сотрудникам (или None). Карту ЮKassa не сохранила —
        автосписаний не будет, а покупатель узнаёт, что дальше — по его сообщению.
        """
        terms = of(mandate)
        if terms is None or mandate.id in self.items:
            return "", None
        method = _saved_method(payment)
        if method is None or contact is None:
            text = (
                "Первая доставка оплачена, но карта для следующих не сохранилась, поэтому сама я больше "
                "ничего не спишу. Понадобится следующая доставка — напишите, пришлю ссылку."
            )
            return (
                text,
                f"Постоянное поручение {mandate.id}: способ оплаты не сохранён — автосписаний не будет.",
            )
        self.journal.append(
            "standing.started", mandate.id, {"mandate": mandate.id, "method": method}, now=now
        )
        standing = self._started(mandate.id, method)
        if standing is None:  # pragma: no cover — поручение только что записано в журнал тем же процессом
            return "", None
        self.contacts.put(mandate.id, contact, address)
        return f"Постоянное поручение {mandate.id} действует. {self._next_text(standing)}", None

    def _next_text(self, standing: Standing) -> str:
        delivery = standing.next()
        if delivery >= standing.terms.count:
            return ""
        day = standing.terms.days[delivery]
        left = standing.terms.count - delivery
        return (
            f"Следующая доставка — {day:%d.%m}: {display_rub(standing.amount)} спишу накануне в "
            f"{standing.terms.charge_at:%H:%M}, а за сутки напомню. Осталось {_deliveries(left)}. "
            "Остановить — слово «стоп»."
        )

    def of_buyer(self, buyer: str) -> list[Standing]:
        return [standing for standing in self.items.values() if standing.buyer == buyer]

    def revoked(self, buyer_print: str, now: datetime, *, quote: str = "", by: str = "buyer") -> list[str]:
        """Покупатель отказался от списаний: все его поручения остановлены. Номера остановленных.

        `quote` — слова отказа (покупателя или сотрудника, `by="staff"`): в журнале они — довод в споре.
        """
        evidence: dict[str, JsonValue] = {
            "reason": "revoked",
            "by": by,
            **({"quote": quote} if quote else {}),
        }
        return self._stop_buyer(buyer_print, record=True, now=now, evidence=evidence)

    def paid_ahead(self, buyer: str, now: datetime) -> list[str]:
        """Доставки, уже оплаченные автосписанием, но ещё не наступившие: «доставка 2 из 4 (18.12) по M-…»."""
        found = []
        for standing in self.of_buyer(buyer):
            zone = timezone(timedelta(hours=standing.terms.utc_offset_hours))
            today = now.astimezone(zone).date()
            for delivery, how in sorted(standing.handled.items()):
                if how == "charged" and standing.terms.days[delivery] >= today:
                    found.append(f"{self._label(standing, delivery)} по поручению {standing.id}")
        return found

    def _stop_buyer(
        self,
        buyer_print: str,
        *,
        record: bool,
        now: datetime,
        evidence: dict[str, JsonValue] | None = None,
    ) -> list[str]:
        stopped = []
        for standing in self.items.values():
            if standing.buyer_print == buyer_print and standing.state in ("active", "paused"):
                if record:
                    self._log(standing, "standing.stopped", evidence or {"reason": "revoked"}, now)
                else:
                    standing.state = "stopped"
                    self.contacts.forget(standing.id)
                stopped.append(standing.id)
        return stopped

    def resume(self, buyer: str, now: datetime) -> str | None:
        """«Продолжить» после отказа банка или неясного исхода: со следующей доставки, по тем же рамкам."""
        paused = [standing for standing in self.of_buyer(buyer) if standing.state == "paused"]
        if not paused:
            return None
        standing = paused[-1]
        self._log(standing, "standing.resumed", {}, now)
        return f"Поручение {standing.id} снова действует. {self._next_text(standing)}"

    # --- ход часов ----------------------------------------------------------------------------

    def tick(self, now: datetime, tools: Tools) -> None:
        """Напоминания, списания и пропуски, срок которых настал."""
        for standing in [s for s in self.items.values() if s.state == "active"]:
            priced = verify_total(standing.mandate.doc, tools.shop).ok
            step = plan(standing, now, priced=priced)
            if step.step == "notify":
                self._notify(standing, step.delivery, now, tools)
            elif step.step == "charge":
                self._charge(standing, step.delivery, now, tools)
            elif step.step == "skip":
                self._skip(standing, step.delivery, "напоминание или списание не успели в срок", now, tools)
            elif step.step == "reprice":
                self._reprice(standing, now, tools)
            elif step.step == "finish":
                self._log(standing, "standing.finished", {}, now)
                tools.tell(
                    standing.buyer,
                    f"Постоянное поручение {standing.id} выполнено: {_deliveries(standing.terms.count)}. "
                    "Сохранённая карта больше не используется.",
                )

    @staticmethod
    def _label(standing: Standing, delivery: int) -> str:
        """«доставка 2 из 4 (18.12)» — номер, всего и день доставки по часам магазина."""
        return f"доставка {delivery + 1} из {standing.terms.count} ({standing.terms.days[delivery]:%d.%m})"

    def _notify(self, standing: Standing, delivery: int, now: datetime, tools: Tools) -> None:
        due = standing.terms.charge_moment(delivery)
        zone = timezone(timedelta(hours=standing.terms.utc_offset_hours))
        local, today = due.astimezone(zone), now.astimezone(zone).date()
        when = (
            f"завтра в {local:%H:%M}"
            if local.date() == today + timedelta(days=1)
            else f"{local:%d.%m в %H:%M}"
        )
        text = (
            f"Напоминание по постоянному поручению {standing.id}: {when} спишу "
            f"{display_rub(standing.amount)} — {self._label(standing, delivery)}. "
            f"Если пора остановиться, {STOP_BUTTON_HOW if tools.notice else 'напишите «стоп»'} — и "
            "списаний больше не будет."
        )
        if (tools.notice or tools.tell)(standing.buyer, text):
            moment: dict[str, JsonValue] = {
                "delivery": delivery,
                "at": now.isoformat(timespec="seconds"),
                "due": due.isoformat(),
            }
            self._log(standing, "standing.noticed", moment, now)

    def _skip(self, standing: Standing, delivery: int, why: str, now: datetime, tools: Tools) -> None:
        self._log(standing, "standing.skipped", {"delivery": delivery, "reason": why}, now)
        label = self._label(standing, delivery)
        text = f"{label.capitalize()} пропущена: {why}. Деньги за неё не списаны. {self._next_text(standing)}"
        tools.tell(standing.buyer, text.strip())
        tools.alarm(standing.buyer, f"Постоянное поручение {standing.id}: пропущена {label} — {why}.")

    def _reprice(self, standing: Standing, now: datetime, tools: Tools) -> None:
        self._log(standing, "standing.stopped", {"reason": "price"}, now)
        tools.tell(
            standing.buyer,
            f"Цены в магазине изменились, и доставка по поручению {standing.id} стоила бы уже не "
            f"{display_rub(standing.amount)}. По прежнему поручению ничего не спишу — оно остановлено. "
            "Продолжить по новой цене — напишите, соберу новую карточку.",
        )
        tools.alarm(
            standing.buyer, f"Постоянное поручение {standing.id} остановлено: цена в каталоге изменилась."
        )

    def _charge(self, standing: Standing, delivery: int, now: datetime, tools: Tools) -> None:
        """Автосписание доставки: резерв товара, операция шлюза, один вызов, исход — в журнал и покупателю."""
        order, cart, shop = standing.order(delivery), cart_from_document(standing.mandate.doc), tools.shop
        goods = [(shop.catalog[line.sku], line.qty) for line in cart.lines if line.sku in shop.catalog]
        if short := tools.ledger.stock.hold(order, goods, now):
            missing = ", ".join(f"«{shop.catalog[item.sku].title}»" for item in short)
            self._skip(standing, delivery, f"нет товара: {missing}", now, tools)
            return
        try:
            arguments = self._arguments(standing, delivery, cart, self.contacts.get(standing.id), shop)
            intent = Intent("payment", order, cart.total, now, buyer=standing.buyer_print)
            operation = tools.ledger.begin(order, intent)
        except (GatewayError, ReceiptError) as exc:
            tools.ledger.stock.release(order, f"автосписание не начато: {exc}", now)
            self._not_started(standing, delivery, exc, now, tools)
            return
        sent = send(tools.caller, tools.ledger, operation, arguments, now=now)
        result = sent.outcome.result if sent.status == "created" and sent.outcome.result is not None else {}
        status, payment_id = result.get("status"), sent.object_id
        if status == "succeeded" and payment_id is not None:
            tools.ledger.stock.sell(order, goods, now)
            self._charged(standing, delivery, payment_id, now, tools)
            if tools.watch is not None:
                tools.watch(
                    payment_id,
                    Expected.of(payment_id, order, arguments, kassa=tools.ledger.kassa),
                    standing.buyer,
                )
            return
        tools.ledger.stock.release(order, f"автосписание не прошло: {status or sent.status}", now)
        if status != "canceled":
            why = "касса не приняла списание" if sent.status == "refused" else "исход списания пока не ясен"
            self._pause(standing, delivery, why, now, tools)
            return
        label = self._label(standing, delivery)
        self._log(standing, "standing.declined", {"delivery": delivery, "payment": payment_id}, now)
        tools.tell(
            standing.buyer,
            f"Банк не провёл списание {display_rub(standing.amount)} — {label}. Деньги не списаны, "
            "и повторять списание я не буду: поручение на паузе. Продолжить со следующей доставки — "
            "напишите «продолжить». Эта доставка нужна — напишите, пришлю ссылку на оплату.",
        )
        tools.alarm(
            standing.buyer,
            f"Постоянное поручение {standing.id}: банк отклонил автосписание, {label}. "
            "Поручение на паузе, покупателю сказано.",
        )

    def _charged(
        self, standing: Standing, delivery: int, payment_id: str, now: datetime, tools: Tools
    ) -> None:
        self._log(standing, "standing.charged", {"delivery": delivery, "payment": payment_id}, now)
        if tools.staff is not None:
            contact = self.contacts.get(standing.id)
            head = (
                f"Оплачена {self._label(standing, delivery)} по постоянному поручению {standing.id} "
                f"на {display_rub(standing.amount)} — собрать и передать:"
            )
            sheet = order_sheet(
                standing.mandate.doc,
                head=head,
                address=self.contacts.address(standing.id),
                phone=contact.phone if contact is not None else None,
                day=standing.terms.days[delivery],
            )
            tools.staff(standing.buyer, payment_id, sheet)
        tools.tell(
            standing.buyer,
            f"Списано {display_rub(standing.amount)} по постоянному поручению {standing.id}: "
            f"{self._label(standing, delivery)}. Чек пришлю, когда ЮKassa его зарегистрирует.",
        )

    def _not_started(
        self, standing: Standing, delivery: int, exc: GatewayError | ReceiptError, now: datetime, tools: Tools
    ) -> None:
        """Операция не началась. Прежняя ещё не ясна — ждём; платёж по доставке уже есть — он и засчитан."""
        if isinstance(exc, GatewayError) and exc.code in ("ORDER_BUSY", "BUYER_BUSY"):
            return  # следующий ход часов попробует снова, а неясное разбирают поиск и владелец
        order = standing.order(delivery)
        done = [op.object_id for op in tools.ledger.of(order) if op.state == "ok" and op.object_id]
        if isinstance(exc, GatewayError) and exc.code == "PAYMENT_EXISTS" and done:
            self._charged(standing, delivery, str(done[-1]), now, tools)  # поиск нашёл потерянный платёж
            return
        self._pause(standing, delivery, f"автосписание не начато ({exc.code})", now, tools)

    def _pause(self, standing: Standing, delivery: int, why: str, now: datetime, tools: Tools) -> None:
        self._log(standing, "standing.paused", {"delivery": delivery, "reason": why}, now)
        tools.tell(
            standing.buyer,
            f"Списание по постоянному поручению {standing.id} не прошло: {why}. Повторно списывать не буду — "
            "поручение на паузе, сотрудник магазина разберётся и напишет.",
        )
        label = self._label(standing, delivery)
        tools.alarm(standing.buyer, f"Постоянное поручение {standing.id} на паузе: {why} — {label}.")

    @staticmethod
    def _arguments(
        standing: Standing, delivery: int, cart: PricedCart, contact: Customer | None, shop: Shop
    ) -> dict[str, JsonValue]:
        """Аргументы автосписания: та же корзина и чек, код доставки в описании, сохранённый способ оплаты.

        Контакта для чека нет (файл контактов потерян) — отказ `NO_CONTACT`: без чека не списываем.
        """
        if contact is None:
            raise ReceiptError("NO_CONTACT", "нет почты или телефона для чека")
        order = standing.order(delivery)
        signed = Receiving.from_document(standing.mandate.doc.get("receiving"))
        when = None
        if signed is not None:
            day = standing.terms.days[delivery]
            when = Receiving(signed.way, day, signed.start, signed.end, signed.utc_offset_hours).label()
        arguments = payment_arguments(order, cart, contact, shop, description=describe(order, cart, when))
        arguments["payment_method_id"] = standing.method
        return arguments


def _saved_method(payment: Mapping[str, Any] | None) -> str | None:
    """Сохранённый способ оплаты из `get_payment`: у MCP — `payment_method_id`, у API — `payment_method`."""
    if payment is None or payment.get("status") != "succeeded":
        return None
    method = payment.get("payment_method")
    if isinstance(method, Mapping):
        return str(method["id"]) if method.get("saved") is True and method.get("id") else None
    found = payment.get("payment_method_id")
    return str(found) if found else None

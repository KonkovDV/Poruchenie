"""Канал Telegram: бот магазина ведёт тот же разговор, что `dialog`, и зовёт сотрудников.

Bot API — POST JSON на https://api.telegram.org/bot<токен>/<метод> через urllib: адрес постоянный,
перенаправления не выполняются, у каждого вызова таймаут. Токен — в переменной окружения из
`telegram.token_env` в shop.yaml; в текстах ошибок, в журнале и в выводе бота его нет. Обновления
бот забирает долгим опросом `getUpdates` со сдвигом `offset`. Вызов повторяется, только когда он
точно не исполнен: соединение не установлено или Telegram ответил 429 с `retry_after`. После
таймаута, обрыва или ответа 5xx `sendMessage` не повторяется: сообщение могло дойти, а второе
такое же хуже потерянного.

Покупатель пишет боту в личный чат: один `Dialog` на чат, покупатель `tg:<id>`, канал `telegram`.
Кнопки ответа — встроенная клавиатура; в данных кнопки «Подтверждаю» — номер поручения, нажатие
уходит в `Dialog.press`. Телефон для чека покупатель может отдать кнопкой: номер берёт код,
модель видит метку. Ссылку на оплату бот наблюдает сам (`watch.py`): «Оплата получена»,
«Оплачено» после чека, напоминание. Группы и каналы бот не обслуживает.

Чат сотрудников (`telegram.staff_chat_id`) получает просьбы позвать человека и тревоги
наблюдения; команды `/reply` и `/resume` принимаются только оттуда. Разговоры живут в памяти
процесса: после перезапуска бот их не помнит, а деньги и согласия остаются в журнале.
"""

from __future__ import annotations

import functools
import http.client
import json
import math
import os
import re
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from http import HTTPStatus
from pathlib import Path
from typing import Any, Literal

import yaml

from poruchenie import __version__, standing
from poruchenie.demo_dialog import llm_section
from poruchenie.dialog import (
    CANCEL_SUBSCRIPTION,
    CONFIRM,
    TOOLS,
    UNLINK_CARD,
    DailyLimit,
    Dialog,
    Model,
    Reply,
)
from poruchenie.gateway import GatewayError, Kassa, Ledger
from poruchenie.journal import Journal, open_file
from poruchenie.kassa_api import kassa_client, kassa_label, kassa_secret_missing
from poruchenie.llm import Budget, LlmClient, LlmConfigError, load_llm_config
from poruchenie.mandate import order_sheet
from poruchenie.mcp import Caller, McpClient, NoRedirect
from poruchenie.mcp_sim import McpSimulator, SimulatorTransport, WallClock
from poruchenie.money import CURRENCY, display_rub, format_amount
from poruchenie.pricing import cart_from_document
from poruchenie.receipt import ReceiptError, email_only, receipt_items
from poruchenie.reconcile import Expected, ReconcileError, read_payment, read_receipts
from poruchenie.shop import (
    ENV_NAME_RE,
    TELEGRAM_HOST,
    Shop,
    ShopConfigError,
    TelegramSettings,
    load_shop,
    telegram_token_env_for,
)
from poruchenie.stock import Available
from poruchenie.watch import Message, PaymentWatch, Watchlist, offer_fact

API_URL = f"https://{TELEGRAM_HOST}"
TOKEN_RE = re.compile(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,100}")  # вид токена от @BotFather: «число:строка»
METHOD_RE = re.compile(r"[A-Za-z]{1,40}")
COMMAND_RE = re.compile(r"/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]{1,64}))?(?:\s+(.*))?", re.DOTALL)
TARGET_RE = re.compile(r"([0-9]{1,20})(?:\s+(.*))?", re.DOTALL)  # «/resume 123», «/reply 123 текст»
HTTP_TIMEOUT = 15.0  # обычный вызов Bot API, секунд
POLL_SECONDS = 25  # долгий опрос: Telegram держит getUpdates до 25 с, если нового нет
ATTEMPTS = 3  # попыток на вызов, который точно не исполнен
MAX_PAUSE = 60.0  # потолок паузы перед повтором и после сбоя getUpdates, секунд
MAX_RESPONSE_BYTES = 4 << 20
MAX_TEXT = 4096  # предел сообщения Telegram в единицах UTF-16
SEPARATORS = ("\n\n", "\n", ". ", "; ", ", ", " ")  # где резать длинный текст: абзац, строка, фраза, слово
FOLLOW_UP = timedelta(seconds=15)  # шаг поиска платежа с потерянным ответом кассы
MAX_CHATS = 1000  # разговоров в памяти; сверх — забывается самый давний без открытой оплаты
RECENT = 3  # сколько прошлых реплик покупателя показать сотруднику вместе с просьбой
QUOTE_CHARS = 300
RU_DIGITS = 11  # 79001234567
LOCAL_DIGITS = 10  # 9001234567
CHANNEL = "telegram"

GREET_COMMANDS = frozenset({"start", "help"})
STAFF_COMMANDS = frozenset({"resume", "reply", "stock", "restock"})
CONFIRM_DATA = "ok:"  # данные кнопки «Подтверждаю»: ok:<номер поручения>
SIM_DATA = "sim:"  # данные кнопки оплаты на симуляторе: sim:<номер платежа>
STOP_DATA = "standing:stop"  # кнопка «Остановить» под напоминанием о списании по постоянному поручению
REVOKE_DATA = {CANCEL_SUBSCRIPTION: "revoke:subscription", UNLINK_CARD: "revoke:card"}
# Цвет кнопок (Bot API 9.4, поле `style`): согласие — зелёное, отзыв карты и подписки — красное.
# Старые приложения Telegram покажут обычные кнопки: смысл несёт текст, а не цвет.
STYLE = {CONFIRM: "success", CANCEL_SUBSCRIPTION: "danger", UNLINK_CARD: "danger"}
REVOKE_BUTTON = {data: button for button, data in REVOKE_DATA.items()}
SIM_PAY = "Оплатить на симуляторе"
PHONE_BUTTON = "Отправить телефон для чека"
PHONE_KEYBOARD: dict[str, Any] = {
    "keyboard": [[{"text": PHONE_BUTTON, "request_contact": True}]],
    "resize_keyboard": True,
    "one_time_keyboard": True,
    "input_field_placeholder": "или напишите почту",
}
REMOVE_KEYBOARD: dict[str, Any] = {"remove_keyboard": True}

ONLY_TEXT = "Я понимаю только текст — напишите, пожалуйста, словами."
STAFF_ONLY = "Эта команда — для сотрудников магазина: она работает только в их чате."
STALE = "Эта кнопка устарела — напишите, что нужно сделать."
FORGOTTEN = (
    "Бот перезапускался и не помнит этот заказ, поэтому кнопка ничего не сделала и по ней ничего "
    "не списано. Напишите, что нужно, — соберу заказ заново."
)
NOT_OWN_PHONE = f"Для чека нужен ваш собственный номер: нажмите «{PHONE_BUTTON}» или напишите почту для чека."
FOREIGN_PHONE = "Чек по телефону приходит только на российский номер. Напишите, пожалуйста, почту для чека."
RESUMED = "Сотрудник магазина вернул разговор помощнику — я снова отвечаю здесь."
NO_NEW_LINK = (
    "ссылка на оплату истекла или платёж отменён, а нового поручения на ту же корзину бот не "
    "выпустил: ЮKassa не подтвердила, что прежний платёж закрыт, или разговор у сотрудника. "
    "Свяжитесь с покупателем (/reply)."
)
STAFF_SAYS = "Сотрудник магазина: "
STAFF_HELP = (
    "Команды чата сотрудников:\n"
    "/reply <номер чата> <текст> — ответить покупателю от имени магазина;\n"
    "/resume <номер чата> — вернуть разговор помощнику;\n"
    "/stock — сколько чего бот может продать сейчас: остаток каталога минус продажи и резервы;\n"
    "/restock — числа каталога снова верны: завезли столько же, сколько записано;\n"
    "/stop <номер чата> — остановить постоянные поручения покупателя, если он отказался по телефону.\n"
    "Номер чата — в уведомлении «Покупатель зовёт сотрудника» и в листе заказа."
)
STOP_HOW = (
    "Остановить постоянное поручение просто: напишите «стоп» — новых списаний не будет. Уже оплаченную "
    "доставку привезём в срок или вернём за неё деньги — как скажете."
)
NO_STAFF = (
    "ВНИМАНИЕ: чат сотрудников не задан (telegram.staff_chat_id). О «позовите человека» и тревогах "
    "оплаты знает только этот вывод, а вернуть разговор помощнику после просьбы позвать человека нельзя."
)

Failure = Literal["config", "not_sent", "unknown", "refused"]


class TelegramError(Exception):
    """Вызов Bot API не удался. В тексте — метод и причина; токена и адреса в нём нет.

    `kind`: config — токена нет или он не похож на токен; not_sent — запрос не ушёл;
    unknown — запрос ушёл, ответа нет (таймаут, обрыв, 5xx); refused — Telegram отказал.
    """

    def __init__(
        self,
        method: str,
        kind: Failure,
        detail: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{method}: {detail}")
        self.method = method
        self.kind: Failure = kind
        self.detail = detail
        self.status = status
        self.retry_after = retry_after


def _json(raw: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _seconds(value: object) -> float | None:
    """Пауза из `retry_after` или заголовка Retry-After, не больше `MAX_PAUSE`."""
    if isinstance(value, bool) or (isinstance(value, float) and not math.isfinite(value)):
        return None
    if isinstance(value, int | float):  # сравнение до float(): огромное целое не переполняет float
        return float(min(max(value, 0), MAX_PAUSE))
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,5}", value.strip()):
        return min(float(value), MAX_PAUSE)
    return None


def _http_failure(method: str, exc: urllib.error.HTTPError) -> TelegramError:
    """Ответ не 2xx: описание Telegram и пауза из `parameters.retry_after`. Адреса в тексте нет."""
    code = exc.code
    with exc:
        try:
            raw = exc.read(4096)
        except (OSError, http.client.HTTPException):
            raw = b""
    data = _json(raw) or {}
    if HTTPStatus.MULTIPLE_CHOICES <= code < HTTPStatus.BAD_REQUEST:
        detail = f"HTTP {code}: перенаправление не выполняю — токен уходит только на {API_URL}"
        return TelegramError(method, "refused", detail, status=code)
    if code >= HTTPStatus.INTERNAL_SERVER_ERROR:
        return TelegramError(
            method, "unknown", f"HTTP {code}: запрос ушёл, ответа по существу нет", status=code
        )
    description = " ".join(str(data.get("description", "")).split())[:200]
    parameters = data.get("parameters")
    wait = parameters.get("retry_after") if isinstance(parameters, dict) else None
    retry = _seconds(wait if wait is not None else exc.headers.get("Retry-After"))
    detail = f"HTTP {code}: {description}" if description else f"HTTP {code}"
    return TelegramError(method, "refused", detail, status=code, retry_after=retry)


def _reason(reason: object) -> str:
    return reason if isinstance(reason, str) else f"{type(reason).__name__}: {reason}"


def _scrub(failure: TelegramError, token: str) -> TelegramError:
    """Токен не выходит наружу, даже если его повторил сервер или текст сетевой ошибки."""
    if token not in failure.detail:
        return failure
    detail = failure.detail.replace(token, "<токен>")
    return TelegramError(
        failure.method, failure.kind, detail, status=failure.status, retry_after=failure.retry_after
    )


def token_state(token_env: str, environ: Mapping[str, str]) -> str:
    """Есть ли токен бота в окружении — для check-shop; сам токен не выводится."""
    token = environ.get(token_env, "").strip()
    if not token:
        return "не задан"
    return "задан" if TOKEN_RE.fullmatch(token) else "задан, но это не токен бота от @BotFather"


class BotApi:
    """Bot API одного бота: адрес постоянный, токен читается из окружения на каждый вызов.

    `network` — обработчик https вместо сети, для тестов: запросы идут через те же NoRedirect
    и разбор ошибок urllib, что и вживую, но мимо прокси из окружения.
    """

    def __init__(
        self,
        token_env: str,
        *,
        environ: Mapping[str, str] | None = None,
        network: urllib.request.HTTPSHandler | None = None,
        timeout: float = HTTP_TIMEOUT,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not ENV_NAME_RE.match(token_env):
            raise ValueError(f"имя переменной окружения с токеном бота: {token_env!r}")
        self.token_env = token_env
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._timeout = timeout
        self._sleep = sleep
        handlers: list[urllib.request.BaseHandler] = [NoRedirect()]
        if network is not None:
            handlers += [urllib.request.ProxyHandler({}), network]
        self._opener = urllib.request.build_opener(*handlers)

    def __repr__(self) -> str:
        return f"BotApi(token_env={self.token_env!r})"

    def call(
        self, method: str, params: Mapping[str, Any] | None = None, *, timeout: float | None = None
    ) -> Any:
        """Вызов метода; ответ — поле `result`. Повтор — только если запрос точно не исполнен.

        Соединение не установлено или 429 — пауза и повтор, всего не больше `ATTEMPTS` попыток.
        Таймаут, обрыв и 5xx не повторяются: Telegram мог вызов уже исполнить.
        """
        wait = self._timeout if timeout is None else timeout
        attempt = 1
        while True:
            try:
                return self._post(method, params or {}, wait)
            except TelegramError as exc:
                again = exc.kind == "not_sent" or exc.status == HTTPStatus.TOO_MANY_REQUESTS
                if not again or attempt >= ATTEMPTS:
                    raise
                pause = (
                    exc.retry_after if exc.retry_after is not None else min(2.0 ** (attempt - 1), MAX_PAUSE)
                )
                self._sleep(pause)
                attempt += 1

    def updates(self, offset: int | None, wait: int) -> list[Mapping[str, Any]]:
        """Новые сообщения и нажатия кнопок; `wait` — сколько секунд Telegram держит запрос."""
        params: dict[str, Any] = {"timeout": wait, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            params["offset"] = offset
        result = self.call("getUpdates", params, timeout=wait + self._timeout)
        if not isinstance(result, list):
            raise TelegramError("getUpdates", "unknown", "ответ — не список обновлений")
        return [
            update
            for update in result
            if isinstance(update, dict) and _int(update.get("update_id")) is not None
        ]

    def _post(self, method: str, params: Mapping[str, Any], timeout: float) -> Any:
        if not METHOD_RE.fullmatch(method):
            raise ValueError(f"метод Bot API — слово латиницей, а не {method!r}")
        token = self._environ.get(self.token_env, "").strip()
        if not token:
            raise TelegramError(
                method, "config", f"нет токена бота: задайте переменную окружения {self.token_env}"
            )
        if not TOKEN_RE.fullmatch(token):
            # Строгий вид токена до сборки адреса: иначе http.client напечатал бы адрес с токеном в ошибке.
            raise TelegramError(
                method, "config", f"в {self.token_env} не токен бота: нужен вид «123456:ABC…»"
            )
        url = f"{API_URL}/bot{token}/{method}"
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or parts.hostname != TELEGRAM_HOST or parts.port is not None:
            raise TelegramError(method, "refused", f"токен уходит только на https://{TELEGRAM_HOST}")
        try:
            body = json.dumps(params, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise TelegramError(method, "not_sent", "параметры не сводятся к JSON") from None
        headers = {"Content-Type": "application/json", "User-Agent": f"poruchenie/{__version__}"}
        request = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310 — https и хост проверены выше
        failure: TelegramError
        try:
            with self._opener.open(request, timeout=timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            failure = _http_failure(method, exc)
        except urllib.error.URLError as exc:  # соединение, TLS, отправка: до Telegram запрос не дошёл
            failure = TelegramError(method, "not_sent", f"соединение не установлено: {_reason(exc.reason)}")
        except TimeoutError:
            failure = TelegramError(method, "unknown", f"нет ответа за {timeout:g} с — исход неизвестен")
        except (OSError, http.client.HTTPException) as exc:  # запрос ушёл, ответ потерян
            failure = TelegramError(
                method, "unknown", f"ответ не получен ({type(exc).__name__}) — исход неизвестен"
            )
        else:
            data = _json(raw) if len(raw) <= MAX_RESPONSE_BYTES else None
            if data is not None and data.get("ok") is True and "result" in data:
                return data["result"]
            failure = TelegramError(
                method, "unknown", "ответ не прочитан: нет ok и result — исход неизвестен"
            )
        # Исключение создаётся вне блока except: в цепочке причин нет ошибки urllib с адресом и токеном.
        raise _scrub(failure, token)


def _units(text: str) -> int:
    """Длина в единицах UTF-16 — так Telegram считает предел сообщения."""
    return len(text.encode("utf-16-le")) // 2


def _fit(text: str, limit: int) -> int:
    """Сколько первых знаков `text` укладывается в `limit` единиц UTF-16."""
    size = min(len(text), limit)
    while size > 1 and (over := _units(text[:size]) - limit) > 0:
        size -= max(1, (over + 1) // 2)
    return size


def split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Текст длиннее предела Telegram — несколько сообщений: режем по абзацу, строке, фразе, слову."""
    parts: list[str] = []
    rest = text.strip()
    while rest:
        size = _fit(rest, limit)
        if size < len(rest):
            head = rest[:size]
            for separator in SEPARATORS:
                cut = head.rfind(separator)
                if cut > size // 2:
                    size = cut + len(separator)
                    break
        parts.append(rest[:size].rstrip())
        rest = rest[size:].lstrip()
    return parts


def _command(text: str, username: str | None) -> tuple[str, str] | None:
    """`/имя@бот аргументы` → (имя, аргументы); команда другому боту — None."""
    match = COMMAND_RE.fullmatch(text.strip())
    if match is None:
        return None
    name, addressee, rest = match.groups()
    if addressee is not None and (username is None or addressee.casefold() != username.casefold()):
        return None
    return name.lower(), (rest or "").strip()


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= QUOTE_CHARS else text[: QUOTE_CHARS - 1] + "…"


def _russian_phone(raw: object) -> str | None:
    """Номер из контакта Telegram → 7XXXXXXXXXX. Не российский — None: метки ПДн знают только такие."""
    digits = re.sub(r"\D", "", raw) if isinstance(raw, str) else ""
    if len(digits) == RU_DIGITS and digits[0] in "78":
        return "7" + digits[1:]
    if len(digits) == LOCAL_DIGITS and digits.startswith("9"):
        return "7" + digits
    return None


def _order_state(dialog: Dialog) -> str:
    """Где заказ — для уведомления сотруднику."""
    cart, mandate = dialog.cart, dialog.mandate
    if dialog.paid:
        return "Заказ оплачен, чек зарегистрирован."
    if dialog.link is not None:
        return (
            "Покупатель отказался, пока создавался платёж: ссылку бот не отправил, оплаты нет."
            if dialog.withheld
            else "Ссылка на оплату отправлена, оплаты пока нет."
        )
    if cart is None:
        return "Корзины пока нет."
    total = display_rub(cart.total)
    if mandate is None:
        return f"В корзине на {total}, заказ не подтверждён."
    if mandate.status == "issued":
        return f"Карточка заказа на {total} ждёт «{CONFIRM}»."
    return f"Заказ на {total} подтверждён, платёж создаётся."


def _recent() -> deque[str]:
    return deque(maxlen=RECENT)


@dataclass
class Chat:
    """Личный чат покупателя: разговор и то, что бот показал ему в Telegram."""

    id: int
    user: int
    dialog: Dialog
    keyboard: int | None = None  # сообщение с действующей встроенной клавиатурой
    phone_keyboard: bool = False  # показана кнопка «Отправить телефон для чека»
    sim_offered: bool = False  # под ссылкой показана кнопка оплаты на симуляторе
    search_at: datetime | None = None  # когда снова искать платёж с потерянным ответом кассы
    escalated: bool = False  # поиск не подтвердил платёж: разбирает владелец
    link_alarmed: bool = False
    recent: deque[str] = field(default_factory=_recent)
    previous: Dialog | None = None  # оплаченный заказ до нынешнего: вопросы о его статусе — к нему


def _quiet(_: str) -> None:
    return None


class TelegramBot:
    """Бот магазина: личные чаты покупателей, чат сотрудников, наблюдение за ссылками на оплату."""

    def __init__(
        self,
        shop: Shop,
        api: BotApi,
        *,
        caller: Caller,
        journal: Journal,
        clock: Callable[[], datetime],
        model: Model | None = None,
        budget: Budget | None = None,
        limit: DailyLimit | None = None,
        ledger: Ledger | None = None,
        pay: Callable[[str], object] | None = None,
        log: Callable[[str], None] = _quiet,
        sleep: Callable[[float], None] = time.sleep,
        book: standing.Book | None = None,
    ) -> None:
        self.shop, self.api, self.caller, self.journal, self.clock = shop, api, caller, journal, clock
        self.model, self.budget, self.limit = model, budget, limit
        self.ledger = ledger if ledger is not None else Ledger(journal=journal, clock=clock)
        self.staff = shop.telegram.staff_chat_id if shop.telegram is not None else None
        self._pay = pay  # касса — симулятор: кнопка под ссылкой «оплачивает» её
        self._log = log
        self._sleep = sleep
        self._zone = timezone(timedelta(hours=shop.utc_offset_hours))
        self.chats: OrderedDict[int, Chat] = OrderedDict()
        self.watchlist = Watchlist()
        self.watched: dict[str, int] = {}  # платёж → чат покупателя
        # Постоянные поручения — из журнала: подписка живёт неделями, а разговоры — в памяти процесса.
        self.book = book if book is not None else standing.Book.restore(journal)
        self.autopaid: set[str] = set()  # автосписания под наблюдением до чека: разговор они не трогают
        # Платёж → разговор и подписанный документ: исход оплаты дойдёт и без разговора в памяти.
        self.orders: dict[str, tuple[str, dict[str, Any]]] = {}
        self.sheets: set[str] = set()  # платежи, по которым лист заказа сотрудникам уже ушёл
        self._rewatch()
        self.offset: int | None = None
        self.username: str | None = None
        self._ignored: set[int] = set()

    # --- цикл -----------------------------------------------------------------------------

    def start(self) -> str:
        """Проверка токена (`getMe`) и имя бота: в группе команды пишут как /resume@имя_бота.

        Потом — нет ли у бота webhook (`getWebhookInfo`): пока он задан, Telegram отклоняет `getUpdates`,
        и бот молчал бы, оставляя в выводе только сбои опроса. Отказ — до первого покупателя. Webhook
        не снимается сам: его мог поставить другой сервис магазина. Адрес не выводится — только хост:
        в пути webhook часто лежит секрет.
        """
        me = self.api.call("getMe")
        username = me.get("username") if isinstance(me, dict) else None
        if not isinstance(username, str):
            raise TelegramError("getMe", "unknown", "в ответе нет имени бота")
        hook = self.api.call("getWebhookInfo")
        url = hook.get("url") if isinstance(hook, dict) else None
        if isinstance(url, str) and url:
            host = urllib.parse.urlsplit(url).hostname or "адрес не разобран"
            raise TelegramError(
                "getWebhookInfo",
                "refused",
                f"у бота задан webhook на {host}: пока он есть, Telegram отклоняет getUpdates. "
                "Если webhook не нужен — снимите его методом deleteWebhook, "
                "иначе возьмите для «Поручения» отдельного бота",
            )
        self.username = username
        if self.staff is None:
            self._log(NO_STAFF)
        return username

    def step(self, wait: int = 0) -> int:
        """Один круг: обновления (ждать до `wait` с), их обработка, сроки оплат. Число обновлений."""
        updates = self.api.updates(self.offset, wait)
        for update in updates:
            self.offset = max(self.offset or 0, int(update["update_id"]) + 1)
            self._safely(f"обновление {update['update_id']}", functools.partial(self.handle, update))
        self.tick()
        self.journal.commit()
        return len(updates)

    def run(self, stop: Callable[[], bool] = lambda: False) -> None:
        """Цикл до `stop()`. Сбой getUpdates — пауза 1, 2, 4… с (до минуты) или `retry_after` и снова."""
        failures = 0
        while not stop():
            try:
                self.step(self._wait())
            except TelegramError as exc:
                if exc.kind == "config" or exc.status == HTTPStatus.UNAUTHORIZED:
                    raise
                failures += 1
                pause = (
                    exc.retry_after if exc.retry_after is not None else min(2.0 ** (failures - 1), MAX_PAUSE)
                )
                if exc.status == HTTPStatus.CONFLICT:
                    self._log("Telegram: у бота задан webhook или запущен второй процесс — оставьте один")
                self._log(f"getUpdates: {exc.detail}; пауза {pause:g} с")
                self._sleep(pause)
            else:
                failures = 0

    def close(self) -> None:
        """Остановка: подтвердить Telegram обработанные обновления, иначе после запуска они придут снова.

        Telegram считает обновление прочитанным только по следующему `getUpdates` со сдвигом за ним.
        Обновление, пришедшее в ответ на этот вызов, не подтверждено и придёт после запуска.
        """
        if self.offset is None:
            return
        try:
            self.api.call("getUpdates", {"offset": self.offset, "timeout": 0, "limit": 1})
        except TelegramError as exc:
            self._log(f"getUpdates при остановке: {exc.detail}")

    def tick(self) -> None:
        """Сроки без участия покупателя: поиск платежа с потерянным ответом и наблюдение за оплатой."""
        now = self.clock()
        for chat in [c for c in self.chats.values() if c.search_at is not None and c.search_at <= now]:
            self._safely(f"чат {chat.id}: поиск платежа", functools.partial(self._search, chat, now))
        self._safely("наблюдение за оплатой", functools.partial(self._watch, now))
        self._safely("постоянные поручения", functools.partial(self._standing, now))

    def handle(self, update: Mapping[str, Any]) -> None:
        """Одно обновление: сообщение или нажатие кнопки."""
        message, query = update.get("message"), update.get("callback_query")
        if isinstance(message, dict):
            self._message(message)
        elif isinstance(query, dict):
            self._callback(query)

    def _safely(self, what: str, action: Callable[[], object]) -> None:
        try:
            action()
        except Exception as exc:  # noqa: BLE001 — сбой одного разговора не останавливает бота для остальных
            self._log(f"{what}: сбой обработки ({type(exc).__name__}), бот работает дальше")

    def _wait(self) -> int:
        """Сколько секунд держать долгий опрос: до ближайшей проверки оплаты или поиска платежа."""
        now = self.clock()
        moments = [chat.search_at for chat in self.chats.values() if chat.search_at is not None]
        if (due := self.watchlist.due(now)) is not None:
            moments.append(due)
        if not moments:
            return POLL_SECONDS
        return max(0, min(POLL_SECONDS, math.ceil((min(moments) - now).total_seconds())))

    # --- покупатель -----------------------------------------------------------------------

    def _message(self, message: Mapping[str, Any]) -> None:
        chat_raw, sender = _dict(message.get("chat")), _dict(message.get("from"))
        chat_id, user = _int(chat_raw.get("id")), _int(sender.get("id"))
        if chat_id is None or user is None or sender.get("is_bot") is True:
            return
        if chat_id == self.staff:
            self._staff(message, user)
            return
        if chat_raw.get("type") != "private":
            self._ignore(chat_id, chat_raw.get("type"))
            return
        text, contact = message.get("text"), message.get("contact")
        if isinstance(text, str):
            self._text(chat_id, user, text)
        elif isinstance(contact, dict):
            self._contact(chat_id, user, contact)
        else:
            self._send(chat_id, ONLY_TEXT)

    def _ignore(self, chat_id: int, kind: object) -> None:
        """Группы и каналы бот не обслуживает; id чата — в вывод, чтобы найти чат сотрудников."""
        if chat_id not in self._ignored:
            self._ignored.add(chat_id)
            self._log(
                f"чат {chat_id} ({kind}): бот отвечает только в личных чатах и чате сотрудников — "
                f"сообщения отсюда пропускает; чат сотрудников задаёт telegram.staff_chat_id"
            )

    def _text(self, chat_id: int, user: int, text: str) -> None:
        command = _command(text, self.username)
        name = command[0] if command is not None else None
        if name in STAFF_COMMANDS:
            self._send(chat_id, STAFF_ONLY)
            return
        chat, new = self._open(chat_id, user)
        if new or name in GREET_COMMANDS:
            greeting = chat.dialog.greet()
            if greeting is not None:
                self._deliver(chat, greeting)
        if name not in GREET_COMMANDS:
            self._turn(chat, text)

    def _contact(self, chat_id: int, user: int, contact: Mapping[str, Any]) -> None:
        """Телефон кнопкой: только свой и только российский; дальше — как реплика с номером."""
        chat, new = self._open(chat_id, user)
        if new and (greeting := chat.dialog.greet()) is not None:
            self._deliver(chat, greeting)
        if _int(contact.get("user_id")) != user:
            self._send(chat_id, NOT_OWN_PHONE)
            return
        phone = _russian_phone(contact.get("phone_number"))
        if phone is None:
            self._send(chat_id, FOREIGN_PHONE)
            return
        self._turn(chat, f"Телефон для чека: +{phone}")

    def _open(self, chat_id: int, user: int) -> tuple[Chat, bool]:
        chat = self.chats.get(chat_id)
        if chat is not None:
            self.chats.move_to_end(chat_id)
            return chat, False
        self._make_room()
        dialog = self._new_dialog(user)
        chat = Chat(chat_id, user, dialog)
        self.chats[chat_id] = chat
        self._log(f"чат {chat_id}: новый разговор {dialog.ref}")
        return chat, True

    def _new_dialog(self, user: int) -> Dialog:
        return Dialog(
            self.shop,
            buyer=f"tg:{user}",
            channel=CHANNEL,
            model=self.model,
            budget=self.budget,
            limit=self.limit,
            journal=self.journal,
            clock=self.clock,
            caller=self.caller,
            ledger=self.ledger,
            staffed=self.staff is not None,
        )

    def _next_order(self, chat: Chat) -> None:
        """Заказ оплачен, покупатель начал новый: новый разговор в том же чате, прежний — для вопросов."""
        paid, dialog = chat.dialog, self._new_dialog(chat.user)
        chat.previous, chat.dialog = paid, dialog
        chat.search_at, chat.escalated, chat.link_alarmed, chat.sim_offered = None, False, False, False
        self._drop_keyboard(chat)
        self._log(f"чат {chat.id}: заказ разговора {paid.ref} оплачен, новый заказ — разговор {dialog.ref}")

    def _make_room(self) -> None:
        """Сверх `MAX_CHATS` забывается самый давний разговор без открытой оплаты и без сотрудника."""
        if len(self.chats) < MAX_CHATS:
            return
        open_payments = {watch.payment_id for watch in self.watchlist.open}
        for chat_id, chat in self.chats.items():
            dialog = chat.dialog
            busy = dialog.payment_id in open_payments or chat.search_at is not None
            if not busy and dialog.human_since is None:
                del self.chats[chat_id]
                self._log(f"чат {chat_id}: разговор забыт — в памяти больше {MAX_CHATS} разговоров")
                return

    def _turn(self, chat: Chat, text: str) -> None:
        if chat.dialog.wants_new_order(text):
            self._next_order(chat)
        previous = chat.previous
        if previous is not None and chat.dialog.payment_id is None and previous.answers_status(text):
            # «Где мой чек?» о прошлом, оплаченном заказе: отвечает его разговор по свежему чтению кассы.
            chat.recent.append(text)
            self._send(chat.id, previous.hear(text).text)
            return
        dialog = chat.dialog
        if standing.RESUME.match(text) and (resumed := self.book.resume(dialog.buyer, self.clock())):
            chat.recent.append(text)
            self._send(chat.id, resumed)  # «продолжить» после паузы — постоянному поручению, не разговору
            return
        said = standing.refused(text)
        if said is not None and self._has_standing(dialog.buyer):
            # «Отмените поручение», «больше не привозите», «стоп, пожалуйста» — отказ, пока поручение
            # действует; вопрос «как отменить?» — ответ, а не остановка.
            chat.recent.append(text)
            if said == "ask":
                self._send(chat.id, STOP_HOW)
            else:
                self._stop_standing(chat.id, dialog.buyer, text, by="buyer")
            return
        paused, calls = dialog.human_since is not None, dialog.calls
        before = tuple(chat.recent)
        chat.recent.append(text)
        self._deliver(chat, dialog.hear(text))
        self._revoked(chat)
        if paused:  # разговор у сотрудника: он видит каждую реплику покупателя
            self._to_staff(f"Чат {chat.id}, покупатель: {text}")
        elif dialog.human_since is not None:
            self._call_staff(chat, text, before)
        elif dialog.calls > calls:  # чата сотрудников нет: о вызове знает только этот вывод
            self._log(
                f"чат {chat.id}: покупатель зовёт сотрудника, а чата сотрудников нет (разговор {dialog.ref})"
            )
        self._track(chat)

    def _callback(self, query: Mapping[str, Any]) -> None:
        query_id = query.get("id")
        if not isinstance(query_id, str):
            return
        self._answer(query_id)  # сразу: часики на кнопке гаснут, пока касса создаёт платёж
        message = _dict(query.get("message"))
        chat_raw = _dict(message.get("chat"))
        chat_id, message_id = _int(chat_raw.get("id")), _int(message.get("message_id"))
        user, data = _int(_dict(query.get("from")).get("id")), query.get("data")
        private = chat_raw.get("type") == "private"  # кнопок в группах бот не показывает
        if chat_id is None or message_id is None or chat_id == self.staff or not private:
            return
        chat = self.chats.get(chat_id)
        if chat is not None and chat.user != user:
            return
        self._unmark(chat_id, message_id)  # нажатая клавиатура больше не нужна
        if chat is None:
            self._send(chat_id, FORGOTTEN)
            return
        if chat.keyboard == message_id:
            chat.keyboard = None
        self._press(chat, data if isinstance(data, str) else "")

    def _press(self, chat: Chat, data: str) -> None:
        dialog = chat.dialog
        if data.startswith(SIM_DATA):
            self._simulate(chat, data.removeprefix(SIM_DATA))
            return
        if data == STOP_DATA:
            if not self._stop_standing(chat.id, dialog.buyer, f"кнопка «{standing.STOP_BUTTON}»", by="buyer"):
                self._send(chat.id, "Действующих постоянных поручений нет — списывать нечего.")
            return
        if data.startswith(CONFIRM_DATA):
            reply = dialog.press(CONFIRM, mandate=data.removeprefix(CONFIRM_DATA) or None)
        elif data in REVOKE_BUTTON:
            reply = dialog.press(REVOKE_BUTTON[data])
        else:
            self._send(chat.id, STALE)
            return
        self._deliver(chat, reply)
        self._revoked(chat)
        self._track(chat)

    def _simulate(self, chat: Chat, payment_id: str) -> None:
        """Касса — симулятор: покупатель «платит» по ссылке кнопкой, дальше — то же наблюдение."""
        dialog = chat.dialog
        if self._pay is None or payment_id != dialog.payment_id or dialog.paid:
            self._send(chat.id, STALE)
            return
        try:
            self._pay(payment_id)
        except ValueError:  # симулятор: платёж уже оплачен или отменён
            self._send(chat.id, "Симулятор не принял оплату: ссылка уже оплачена или отменена.")
            return
        self._log(f"чат {chat.id}: симулятор провёл оплату по ссылке")

    # --- что видит покупатель -------------------------------------------------------------

    def _deliver(self, chat: Chat, reply: Reply) -> None:
        """Ответ разговора в чат: текст, затем карточка поручения; кнопки — под последним сообщением."""
        dialog = chat.dialog
        labels = list(reply.buttons)
        offer = dialog.link is not None and not dialog.paid and not dialog.withheld
        if self._pay is not None and offer and not chat.sim_offered:
            labels.append(SIM_PAY)
            chat.sim_offered = True
        inline = self._inline(chat, labels)
        if inline is not None:
            self._drop_keyboard(chat)
        texts = [text for text in (reply.text, reply.card) if text]
        for index, text in enumerate(texts):
            last = index == len(texts) - 1
            markup = inline if last else None
            sent = self._send(chat.id, text, markup or self._reply_keyboard(chat, offer=last))
            if last and inline is not None:
                chat.keyboard = sent

    def _inline(self, chat: Chat, labels: Sequence[str]) -> dict[str, Any] | None:
        rows = [
            [{"text": label, "callback_data": data, **({"style": STYLE[label]} if label in STYLE else {})}]
            for label in dict.fromkeys(labels)
            if (data := self._button_data(chat.dialog, label)) is not None
        ]
        return {"inline_keyboard": rows} if rows else None

    def _button_data(self, dialog: Dialog, label: str) -> str | None:
        mandate = dialog.mandate
        if label == CONFIRM:
            return CONFIRM_DATA + mandate.id if mandate is not None and mandate.status == "issued" else None
        if label == SIM_PAY:
            return SIM_DATA + dialog.payment_id if dialog.payment_id is not None else None
        return REVOKE_DATA.get(label)

    def _reply_keyboard(self, chat: Chat, *, offer: bool) -> dict[str, Any] | None:
        """Кнопка «Отправить телефон для чека», пока контакт нужен; потом — убрать её."""
        wanted = self._wants_phone(chat.dialog)
        if offer and wanted and not chat.phone_keyboard:
            chat.phone_keyboard = True
            return PHONE_KEYBOARD
        if chat.phone_keyboard and not wanted:
            chat.phone_keyboard = False
            return REMOVE_KEYBOARD
        return None

    def _wants_phone(self, dialog: Dialog) -> bool:
        """Заказ собран, а контакта для чека нет: телефон можно отдать кнопкой, не набирая."""
        if dialog.cart is None or dialog.contact is not None or dialog.mandate is not None:
            return False
        if dialog.link is not None or dialog.human_since is not None:
            return False
        if any(gap != "item" for gap in dialog.intent.missing):
            return False
        info = getattr(self.caller, "server_info", None)
        return not (isinstance(info, Mapping) and email_only(info))  # «Чеки от ЮKassa» — только почта

    def _drop_keyboard(self, chat: Chat) -> None:
        if chat.keyboard is not None:
            self._unmark(chat.id, chat.keyboard)
            chat.keyboard = None

    def _send(self, chat_id: int, text: str, markup: Mapping[str, Any] | None = None) -> int | None:
        """Сообщение в чат; длинное — частями, клавиатура — под последней. Номер последней части."""
        parts = split_text(text)
        sent: int | None = None
        for index, part in enumerate(parts):
            params: dict[str, Any] = {
                "chat_id": chat_id,
                "text": part,
                "link_preview_options": {"is_disabled": True},
            }
            if markup is not None and index == len(parts) - 1:
                params["reply_markup"] = markup
            try:
                result = self.api.call("sendMessage", params)
            except TelegramError as exc:
                tail = " Повторно не отправляю: сообщение могло дойти." if exc.kind == "unknown" else ""
                self._log(f"чат {chat_id}: сообщение не доставлено — {exc.detail}.{tail}")
                sent = None
                continue
            sent = _int(_dict(result).get("message_id"))
        return sent

    def _answer(self, query_id: str) -> None:
        try:
            self.api.call("answerCallbackQuery", {"callback_query_id": query_id})
        except TelegramError as exc:
            self._log(f"answerCallbackQuery: {exc.detail}")

    def _unmark(self, chat_id: int, message_id: int) -> None:
        params = {"chat_id": chat_id, "message_id": message_id, "reply_markup": {"inline_keyboard": []}}
        try:
            self.api.call("editMessageReplyMarkup", params)
        except TelegramError as exc:
            self._log(f"чат {chat_id}: клавиатуру не убрать — {exc.detail}")

    # --- оплата ---------------------------------------------------------------------------

    def _track(self, chat: Chat) -> None:
        """После хода: ссылку — под наблюдение, потерянный ответ кассы — в поиск, чужую ссылку — в тревогу."""
        dialog, now = chat.dialog, self.clock()
        payment, mandate, expected = dialog.payment_id, dialog.mandate, dialog.expected
        if (
            payment is not None
            and dialog.link is not None
            and expected is not None
            and payment not in self.watched
        ):
            policy, offset = self.shop.policy, self.shop.utc_offset_hours
            self.watchlist.add(PaymentWatch(expected, now, policy, offset))
            self.watched[payment] = chat.id
            if mandate is not None:
                self.orders[payment] = (dialog.ref, mandate.doc)
        lost = mandate is not None and mandate.status == "confirmed" and payment is None
        if lost and chat.search_at is None and not chat.escalated:
            chat.search_at = now + FOLLOW_UP
        if payment is not None and dialog.link is None and not chat.link_alarmed:
            chat.link_alarmed = True
            why = f": {dialog.link_refused}" if dialog.link_refused else ""
            self._alarm(
                chat.id,
                f"касса создала платёж {payment}, но ссылку на него бот покупателю не отправил{why}. "
                "Проверьте кабинет ЮKassa и напишите покупателю.",
            )

    def _search(self, chat: Chat, now: datetime) -> None:
        """Платёж с потерянным ответом: ещё один поиск; нашёлся — ссылка, не нашёлся — владельцу."""
        reply = chat.dialog.follow_up()
        if reply is None:
            chat.search_at = now + FOLLOW_UP
            return
        chat.search_at = None
        self._deliver(chat, reply)
        if chat.dialog.payment_id is None:
            chat.escalated = True
            self._alarm(
                chat.id,
                "платёж с потерянным ответом кассы поиск не подтвердил; повторно ничего не отправлено. "
                "Проверьте кабинет ЮKassa и напишите покупателю.",
            )
        self._track(chat)

    def _watch(self, now: datetime) -> None:
        reads = functools.partial(read_payment, self.caller), functools.partial(read_receipts, self.caller)
        for watch, message in self.watchlist.run(now, *reads):
            chat_id = self.watched[watch.payment_id]
            autopay = watch.payment_id in self.autopaid
            if message.to == "owner" or autopay:
                self._aside(chat_id, message, autopay=autopay)
                continue
            chat = self.chats.get(chat_id)
            if chat is None:
                self._orphan(chat_id, watch.payment_id, message, now)
                continue
            if self._in_chat(chat, watch.payment_id, message, now):
                continue
            self._send(chat_id, message.text)
            if message.kind == "offer_new_link":  # нового поручения нет: нужен человек
                self._alarm(chat_id, NO_NEW_LINK)

    def _in_chat(self, chat: Chat, payment_id: str, message: Message, now: datetime) -> bool:
        """Исход оплаты внутри разговора; True — сообщение уже обработано и само не отправляется."""
        kind = message.kind
        if kind == "reminder" and chat.dialog.declined is not None:
            # «Я подумаю», «передумал»: об оплате агент не напоминает — к заказу покупатель вернётся сам.
            self._log(f"чат {chat.id}: напоминание об оплате не отправлено — покупатель отложил заказ")
            return True
        if kind in ("money_received", "paid", "mismatch", "offer_new_link"):
            self._drop_keyboard(chat)  # кнопка оплаты на симуляторе больше не нужна
        if kind == "money_received" and (shortfall := chat.dialog.money_received()) is not None:
            # Деньги пришли, а товара уже нет — покупателю и владельцу; продажи и листа заказа нет.
            self._send(chat.id, message.text)
            self._send(chat.id, shortfall.buyer)
            self._alarm(chat.id, shortfall.owner)
            return True
        if kind in ("money_received", "paid"):
            self._sheet(chat.id, payment_id, chat.dialog.order_sheet())
        if kind == "paid" and self._paid(chat, payment_id, message, now):
            return True
        if kind == "offer_new_link" and (renewed := chat.dialog.relink(offer_fact(message.text))) is not None:
            # ЮKassa закрыла ссылку: тот же заказ — новым поручением, кнопка «Подтверждаю» под ним.
            chat.sim_offered = chat.link_alarmed = False  # следующая ссылка — новая
            self._deliver(chat, renewed)
            return True
        return False

    def _orphan(self, chat_id: int, payment_id: str, message: Message, now: datetime) -> None:
        """Разговора в памяти нет — бот перезапускался или забыл давний разговор, а ссылка жила.

        Покупатель всё равно узнаёт исход оплаты, сотрудники получают лист заказа, резерв становится
        продажей, а «Оплачено» ложится в журнал: после следующего перезапуска его не повторить.
        """
        ref, doc = self.orders.get(payment_id, ("", {}))
        kind = message.kind
        if kind == "money_received" and doc:
            catalog = (
                self.shop.catalog.owner if isinstance(self.shop.catalog, Available) else self.shop.catalog
            )
            raw = doc.get("items")
            items = raw if isinstance(raw, list) else []
            goods = [(catalog[str(i["sku"])], int(i["qty"])) for i in items if str(i.get("sku")) in catalog]
            if self.ledger.stock.sell(str(doc.get("id")), goods, now):
                self._send(chat_id, message.text)
                self._alarm(
                    chat_id, f"оплачен заказ {doc.get('id')}, а товара не хватает — решите с покупателем."
                )
                return
        if kind in ("money_received", "paid") and doc:
            total = display_rub(Decimal(str(doc.get("total"))))
            head = f"Оплачен заказ {doc.get('id')} на {total} — собрать и передать:"
            self._sheet(chat_id, payment_id, order_sheet(doc, head=head))
        if kind == "paid" and ref:
            paid: dict[str, Any] = {"mandate": str(doc.get("id")), "rub": "0", "tokens": 0, "model_turns": 0}
            self.journal.append("dialog.paid", ref, {**paid, "rules_turns": 0}, now=now)
        self._send(chat_id, message.text)

    def _sheet(self, chat_id: int, payment_id: str, text: str | None) -> None:
        """Лист заказа — сотрудникам один раз на платёж; без чата сотрудников — в вывод, тревогой."""
        if text is None or payment_id in self.sheets:
            return
        self.sheets.add(payment_id)
        self.journal.append("staff.sheet", payment_id, {"payment_id": payment_id}, now=self.clock())
        if self.staff is None:
            self._log(f"чат {chat_id}: лист заказа некому отправить — в shop.yaml нет telegram.staff_chat_id")
            return
        self._send(self.staff, f"{text}\nПокупатель — чат {chat_id}: /reply {chat_id} текст")

    def _rewatch(self) -> None:
        """После перезапуска — под наблюдение платежи, исход которых покупатель ещё не узнал.

        Разговоры живут в памяти, а журнал помнит поручение с чатом покупателя, платёж по нему, сказано
        ли «Оплачено» и ушёл ли лист заказа. Без этого оплата по старой ссылке прошла бы молча, и
        покупатель, не видя «Оплачено», мог бы заплатить второй раз.
        """
        issued: dict[str, tuple[str, dict[str, Any]]] = {}
        closed: set[str] = set()
        for entry in self.journal.entries():
            mandate, doc = str(entry.payload.get("mandate", "")), entry.payload.get("doc")
            if entry.kind == "mandate.issued" and isinstance(doc, dict):
                issued[mandate] = (entry.ref, doc)
            elif entry.kind in ("dialog.paid", "payment.lapsed", "payment.renewed", "mandate.expired"):
                closed.add(mandate)
            elif entry.kind == "staff.sheet":
                self.sheets.add(entry.ref)
        for order, operations in self.ledger.operations.items():
            found = issued.get(order)
            if found is None or order in closed:
                continue
            for op in operations:
                if op.intent.kind == "payment" and op.state == "ok" and op.object_id:
                    self._watch_again(op.object_id, op.intent.sent_at, *found)

    def _watch_again(self, payment_id: str, sent_at: datetime, ref: str, doc: dict[str, Any]) -> None:
        chat_id = self._chat_of(str(doc.get("buyer", "")))
        if chat_id is None or payment_id in self.watched:
            return
        try:
            cart = cart_from_document(doc)
            arguments = {
                "amount": {"value": format_amount(cart.total), "currency": CURRENCY},
                "receipt": {
                    "items": receipt_items(cart),
                    "tax_system_code": self.shop.seller.tax_system_code,
                },
            }
            expected = Expected.of(payment_id, str(doc.get("id")), arguments, kassa=self.ledger.kassa)
        except (ReceiptError, ReconcileError, KeyError, ValueError, TypeError) as exc:
            self._log(f"платёж {payment_id}: после перезапуска не сверить с поручением — {exc}")
            return
        policy, offset = self.shop.policy, self.shop.utc_offset_hours
        self.watchlist.add(PaymentWatch(expected, sent_at, policy, offset))
        self.watched[payment_id] = chat_id
        self.orders[payment_id] = (ref, doc)
        self._log(f"чат {chat_id}: платёж {payment_id} снова под наблюдением после перезапуска")

    def _aside(self, chat_id: int, message: Message, *, autopay: bool) -> None:
        """Сообщение мимо разговора: владельцу — тревогой; по автосписанию покупателю — только чек и сбой."""
        if message.to == "owner":
            self._alarm(chat_id, message.text)
        elif autopay and message.kind in ("paid", "mismatch"):  # «Списано» постоянное поручение уже сказало
            self._send(chat_id, message.text)

    def _paid(self, chat: Chat, payment_id: str, message: Message, now: datetime) -> bool:
        """«Оплачено» в разговоре. Первая доставка постоянного поручения — ещё и запуск поручения (True)."""
        chat.dialog.mark_paid()
        if standing.of(chat.dialog.mandate) is None:
            return False
        self._send(chat.id, message.text)
        self._start_standing(chat, payment_id, now)
        return True

    # --- постоянные поручения ---------------------------------------------------------------

    def _start_standing(self, chat: Chat, payment_id: str, now: datetime) -> None:
        """Первая доставка оплачена и чек сверен: поручение начинает действовать, если карта сохранилась."""
        dialog = chat.dialog
        if dialog.mandate is None:  # pragma: no cover — «Оплачено» бывает только у разговора с поручением
            return
        payment = read_payment(self.caller, payment_id)
        text, alarm = self.book.start(dialog.mandate, payment, dialog.contact, now, dialog.address)
        if text:
            self._send(chat.id, text)
        if alarm:
            self._alarm(chat.id, alarm)

    def _standing(self, now: datetime) -> None:
        tools = standing.Tools(
            self.caller,
            self.ledger,
            self.shop,
            self._tell,
            self._alarm_buyer,
            self._watch_autopay,
            self._sheet_of_buyer,
            notice=self._notice,
        )
        self.book.tick(now, tools)

    def _chat_of(self, buyer: str) -> int | None:
        """Чат покупателя по его номеру из поручения: «tg:123» — личный чат 123."""
        for chat in self.chats.values():
            if chat.dialog.buyer == buyer:
                return chat.id
        number = buyer.removeprefix("tg:")
        return int(number) if buyer.startswith("tg:") and number.isdigit() else None

    def _tell(self, buyer: str, text: str) -> bool:
        chat_id = self._chat_of(buyer)
        return chat_id is not None and self._send(chat_id, text) is not None

    def _notice(self, buyer: str, text: str) -> bool:
        """Напоминание о списании с кнопкой «Остановить»: отказ — одним нажатием, как и согласие."""
        chat_id = self._chat_of(buyer)
        button = {"text": standing.STOP_BUTTON, "callback_data": STOP_DATA}
        return chat_id is not None and self._send(chat_id, text, {"inline_keyboard": [[button]]}) is not None

    def _sheet_of_buyer(self, buyer: str, payment_id: str, text: str) -> None:
        chat_id = self._chat_of(buyer)
        self._sheet(chat_id if chat_id is not None else 0, payment_id, text)

    def _alarm_buyer(self, buyer: str, text: str) -> None:
        chat_id = self._chat_of(buyer)
        self._alarm(chat_id if chat_id is not None else 0, text)

    def _watch_autopay(self, payment_id: str, expected: Expected, buyer: str) -> None:
        """Автосписание — под то же наблюдение до чека, что и оплата по ссылке."""
        chat_id = self._chat_of(buyer)
        if chat_id is None or payment_id in self.watched:
            return
        self.watchlist.add(PaymentWatch(expected, self.clock(), self.shop.policy, self.shop.utc_offset_hours))
        self.watched[payment_id] = chat_id
        self.autopaid.add(payment_id)

    def _revoked(self, chat: Chat) -> None:
        """«Стоп», «отвяжите карту»: разговор записал отказ — постоянные поручения покупателя остановлены."""
        if chat.dialog.autopay.charge_allowed:
            return
        self._stop_standing(chat.id, chat.dialog.buyer, chat.recent[-1] if chat.recent else "", by="buyer")

    def _has_standing(self, buyer: str) -> bool:
        return any(item.state in ("active", "paused") for item in self.book.of_buyer(buyer))

    def _stop_standing(self, chat_id: int, buyer: str, quote: str, *, by: str) -> list[str]:
        """Отказ от постоянных поручений: списаний нет, об оплаченной доставке — покупателю и сотрудникам.

        Отказаться можно в любой момент до получения (ЗоЗПП, ст. 26.1, п. 4): уже оплаченную доставку
        бот не отменяет и денег сам не возвращает — что с ней, решает покупатель, а оформляет человек.
        """
        now = self.clock()
        ahead = self.book.paid_ahead(buyer, now)
        stopped = self.book.revoked(self.journal.fingerprint("buyer", buyer), now, quote=quote, by=by)
        if not stopped:
            return stopped
        for mandate in stopped:
            self._send(
                chat_id, f"Постоянное поручение {mandate} остановлено: списаний по нему больше не будет."
            )
        for paid in ahead:
            self._send(
                chat_id,
                f"{paid[:1].upper()}{paid[1:]} уже оплачена. Привезём её в срок, если не скажете иначе; "
                "если она не нужна — напишите «верните деньги», сотрудник оформит возврат.",
            )
        who = "Сотрудник по просьбе покупателя" if by == "staff" else "Покупатель"
        tail = (
            f" Уже оплачено: {'; '.join(ahead)} — уточните, привезти или вернуть деньги "
            "(вернуть — не позднее 10 дней с требования)."
            if ahead
            else ""
        )
        self._alarm(chat_id, f"{who} остановил постоянное поручение {', '.join(stopped)}: «{quote}».{tail}")
        return stopped

    def _stop(self, rest: str, user: int) -> None:
        """«/stop 123» — покупатель отказался по телефону: списания останавливает сотрудник."""
        match = TARGET_RE.fullmatch(rest)
        if match is None:
            self._to_staff("Напишите так: /stop <номер чата>. Номер чата — в листе заказа.")
            return
        chat_id = int(match.group(1))
        stopped = self._stop_standing(chat_id, f"tg:{chat_id}", f"/stop сотрудника tg:{user}", by="staff")
        if not stopped:
            self._to_staff(f"У чата {chat_id} нет действующих постоянных поручений: списывать нечего.")

    # --- сотрудники -----------------------------------------------------------------------

    def _call_staff(self, chat: Chat, quote: str, before: Sequence[str]) -> None:
        dialog = chat.dialog
        local = self.clock().astimezone(self._zone)
        lines = [
            f"Покупатель зовёт сотрудника: чат {chat.id}, {local:%d.%m %H:%M} по времени магазина.",
            f"Слова покупателя: «{_short(quote)}»",
        ]
        if before:
            lines.append("Перед этим: " + " / ".join(f"«{_short(text)}»" for text in before))
        lines += [
            f"Разговор {dialog.ref}. {_order_state(dialog)}",
            f"Ответить: /reply {chat.id} текст. Вернуть разговор помощнику: /resume {chat.id}",
        ]
        self._log(f"чат {chat.id}: покупатель зовёт сотрудника (разговор {dialog.ref})")
        self._to_staff("\n".join(lines))

    def _alarm(self, chat_id: int, text: str) -> None:
        line = f"Чат {chat_id}: {text}"
        self._log(f"тревога — {line}")
        self._to_staff(line)

    def _to_staff(self, text: str) -> None:
        if self.staff is not None:
            self._send(self.staff, text)

    def _staff(self, message: Mapping[str, Any], user: int) -> None:
        """Чат сотрудников: только команды; переписка сотрудников между собой боту не адресована."""
        text = message.get("text")
        command = _command(text, self.username) if isinstance(text, str) else None
        if command is None:
            return
        name, rest = command
        if name == "resume":
            self._resume(rest, user)
        elif name == "reply":
            self._relay(rest)
        elif name in ("stock", "restock"):
            self._stock(user, again=name == "restock")
        elif name == "stop":
            self._stop(rest, user)
        elif name in GREET_COMMANDS:
            self._to_staff(STAFF_HELP)

    def _stock(self, user: int, *, again: bool) -> None:
        """Остатки глазами бота; `again` — «пересчитано»: продажи считаются заново от чисел каталога."""
        now, stock = self.clock(), self.ledger.stock
        tracked = [p for p in self.shop.catalog.values() if p.stock is not None]
        if again:
            stock.restock(tracked, now)
            self._log(f"сотрудник tg:{user} пересчитал остатки: продажи считаются заново от чисел каталога")
        lines = [f"«{p.title}» — {stock.left(p, now)} из {p.stock}" for p in tracked]
        head = "Остатки пересчитаны. Можно продать" if again else "Можно продать сейчас"
        tail = "Резерв держится, пока ссылка на оплату может принять деньги."
        self._to_staff(f"{head}:\n" + "\n".join(lines or ["остатков в каталоге нет"]) + f"\n{tail}")

    def _target(self, rest: str, usage: str) -> tuple[Chat, str] | None:
        match = TARGET_RE.fullmatch(rest)
        if match is None:
            self._to_staff(f"Напишите так: {usage}. Номер чата — в уведомлении о покупателе.")
            return None
        chat_id = int(match.group(1))
        chat = self.chats.get(chat_id)
        if chat is None:
            self._to_staff(f"Чата {chat_id} нет в памяти бота: разговоры живут до перезапуска процесса.")
            return None
        return chat, (match.group(2) or "").strip()

    def _resume(self, rest: str, user: int) -> None:
        found = self._target(rest, "/resume <номер чата>")
        if found is None:
            return
        chat = found[0]
        if chat.dialog.human_since is None:
            self._to_staff(f"Чат {chat.id}: помощник и так отвечает сам.")
            return
        chat.dialog.resume(f"tg:{user}")
        self._log(f"чат {chat.id}: сотрудник tg:{user} вернул разговор помощнику")
        self._to_staff(f"Чат {chat.id}: разговор снова ведёт помощник.")
        self._send(chat.id, RESUMED)

    def _relay(self, rest: str) -> None:
        found = self._target(rest, "/reply <номер чата> <текст>")
        if found is None:
            return
        chat, text = found
        if not text:
            self._to_staff("Напишите так: /reply <номер чата> <текст>.")
            return
        chat.dialog.conversation.add_note(f"Сотрудник магазина написал покупателю: «{text}»")
        sent = self._send(chat.id, STAFF_SAYS + text)
        done = "передано покупателю" if sent is not None else "не доставлено — причина в выводе бота"
        self._to_staff(f"Чат {chat.id}: {done}.")


# --- команда ------------------------------------------------------------------------------


class _StopError(Exception):
    """Бот не запускается: код выхода и что сказать."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code = code
        self.text = text


@dataclass(frozen=True)
class _Brain:
    model: Model | None
    budget: Budget | None
    daily: Decimal | None
    label: str


def _settings(directory: Path, environ: Mapping[str, str]) -> tuple[Shop, TelegramSettings]:
    try:
        shop = load_shop(directory)
    except ShopConfigError as exc:
        raise _StopError(
            2, "\n  — ".join([f"{directory}: настройку нужно исправить", *exc.problems])
        ) from None
    if shop.telegram is None:
        env = telegram_token_env_for(shop.id)
        raise _StopError(2, f"{directory}: в shop.yaml нет раздела telegram — добавьте token_env: {env}")
    if not environ.get(shop.telegram.token_env, "").strip():
        raise _StopError(
            2, f"нужен токен бота от @BotFather в переменной окружения {shop.telegram.token_env}"
        )
    return shop, shop.telegram


def _brain(llm_file: Path | None, environ: Mapping[str, str], sleep: Callable[[float], None]) -> _Brain:
    if llm_file is None:
        return _Brain(None, None, None, "правила: модель не подключена (--llm FILE)")
    try:
        section = llm_section(llm_file)
    except (OSError, yaml.YAMLError) as exc:
        raise _StopError(2, f"{llm_file}: не читается ({type(exc).__name__})") from None
    if section is None:
        raise _StopError(2, f"{llm_file}: раздела llm нет — модель не настроена")
    try:
        config = load_llm_config(section)
        client = LlmClient.from_config(config, tools=TOOLS, environ=environ, sleep=sleep)
    except LlmConfigError as exc:
        raise _StopError(2, f"модель не подключить: {exc}") from None
    label = f"модель {config.provider.name}, {config.provider.model}; без неё — правила"
    return _Brain(client, config.budget, config.daily_rub, label)


def _ledger(journal_path: Path | None, env: Mapping[str, str], clock: WallClock) -> tuple[Journal, Ledger]:
    """Журнал и шлюз денег: в памяти процесса или в файле под блокировкой, с восстановлением операций."""
    if journal_path is None:
        journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
        return journal, Ledger(journal=journal, clock=clock.now)
    try:
        journal = open_file(journal_path, env)
    except ValueError as exc:  # без ключа, с чужим ключом или журнал уже ведёт другой процесс
        raise _StopError(2, str(exc)) from None
    try:
        return journal, Ledger.restore(journal, clock.now)
    except GatewayError as exc:  # журнал сломан: деньги стоят, пока человек не разберётся
        journal.close()
        raise _StopError(1, exc.detail) from None


def _contacts_file(journal_path: Path | None) -> Path | None:
    """Контакты для чеков постоянных поручений — рядом с журналом, своим файлом: их можно стереть."""
    return None if journal_path is None else journal_path.with_name(journal_path.name + ".contacts.json")


def run_telegram_command(
    say: Callable[[str], None],
    directory: Path,
    *,
    live: bool = False,
    llm_file: Path | None = None,
    journal_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
    network: urllib.request.HTTPSHandler | None = None,
    stop: Callable[[], bool] = lambda: False,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Команда `telegram`: бот магазина до Ctrl+C. 2 — запускать нечего, 1 — отказ Telegram, кассы, журнала.

    Касса — симулятор ЮKassa, с `live` — касса магазина (`kassa_client`). Без `llm_file` отвечают
    правила. `environ`, `network`, `stop` и `sleep` подменяют тесты.
    """
    env: Mapping[str, str] = os.environ if environ is None else environ
    clock = WallClock()
    try:
        shop, settings = _settings(directory, env)
        if live and (missing := kassa_secret_missing(shop, env)) is not None:
            raise _StopError(2, missing)
        brain = _brain(llm_file, env, sleep)
        journal, ledger = _ledger(journal_path, env, clock)
    except _StopError as exc:
        say(exc.text)
        return exc.code
    simulator = None if live else McpSimulator(clock)
    client = (
        kassa_client(shop, environ=env)
        if simulator is None
        else McpClient(SimulatorTransport(simulator), sleep=lambda _: None)
    )
    limit = DailyLimit(brain.daily, shop.utc_offset_hours) if brain.daily else None
    if limit is not None:
        limit.restore(journal)
    bot = TelegramBot(
        shop,
        BotApi(settings.token_env, environ=env, network=network, sleep=sleep),
        caller=client,
        journal=journal,
        clock=clock.now,
        model=brain.model,
        budget=brain.budget,
        limit=limit,
        ledger=ledger,
        pay=simulator.pay if simulator is not None else None,
        log=say,
        sleep=sleep,
        book=standing.Book.restore(journal, standing.Contacts(_contacts_file(journal_path))),
    )
    try:
        client.connect()
        # Журнал ведёт деньги одной кассы: у симулятора — его тестовый магазин, у живой кассы — `GET /me`
        # через API. Чужая касса — отказ до первого покупателя, а не на его оплате.
        ledger.kassa = Kassa.of(shop.id, client.server_info if simulator is None else simulator.account)
        ledger.check_kassa()
        name = bot.start()
    except GatewayError as exc:
        say(exc.detail)
        journal.close()
        return 1
    except TelegramError as exc:
        say(f"Telegram не принял бота: {exc}")
        journal.close()
        return 1
    cashbox = kassa_label(shop) if simulator is None else f"симулятор ЮKassa (кнопка «{SIM_PAY}» под ссылкой)"
    say(f"Бот @{name} магазина «{shop.name}» слушает Telegram. Касса — {cashbox}. Отвечают: {brain.label}.")
    staff = f"Чат сотрудников — {settings.staff_chat_id}. " if settings.staff_chat_id is not None else ""
    kept = f"журнал — {journal_path}" if journal_path is not None else "журнал — в памяти процесса"
    say(f"{staff}Разговоры живут в памяти процесса, {kept}. Остановить — Ctrl+C.")
    try:
        bot.run(stop)
    except TelegramError as exc:
        say(f"бот остановлен: {exc}")
        return 1
    except KeyboardInterrupt:
        say("Бот остановлен: разговоры из памяти забыты.")
    finally:
        bot.close()
        journal.commit()
        journal.close()  # блокировка файла журнала снята: его может открыть следующий запуск
    return 0

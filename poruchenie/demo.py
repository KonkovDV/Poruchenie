"""Сквозной сценарий покупки через MCP ЮKassa на симуляторе сервера.

    python -m poruchenie demo
    python -m poruchenie demo --lose-answer

Покупатель выбирает букет, получает корзину и поручение, подтверждает его кнопкой. Агент создаёт
платёж с чеком через `create_payment` — через шлюз денег: намерение и отметка «отправлено» лежат
в журнале до вызова. Покупатель платит тестовой картой на странице ЮKassa, агент сам узнаёт
об оплате опросом `get_payment` (`watch.py`) и пишет «Оплачено» только после того, как `get_receipts`
вернёт зарегистрированный чек. Каждый вызов MCP и каждое событие журнала видны в выводе.

С `--lose-answer` симулятор выполняет `create_payment`, а ответ теряет — как при обрыве связи.
Агент не повторяет вызов: находит платёж поиском в `get_payments` и ведёт покупку дальше.
Симулятор повторяет поведение живого сервера: схемы из снимка `tools/list`, регистрация чека
через 23 секунды, задержка списков.
"""

from __future__ import annotations

import functools
import secrets
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from poruchenie.canonical import JsonValue
from poruchenie.checker import verify_total
from poruchenie.demo_dialog import ORDER_PHRASES, SHOWCASE_PRICES, order_script, rub
from poruchenie.dialog import CONFIRM, TOOLS, Dialog
from poruchenie.gateway import Intent, Kassa, Ledger, Sent, refusal, search_arguments, send, settle
from poruchenie.journal import Journal
from poruchenie.kassa_api import kassa_client, kassa_label
from poruchenie.links import payment_link_problem
from poruchenie.llm_sim import ScriptedModel
from poruchenie.mandate import (
    Mandate,
    Receiving,
    assert_payable,
    confirm,
    issue,
    new_mandate_id,
    record,
)
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport, WallClock
from poruchenie.money import display_rub, format_amount
from poruchenie.nlu import clarify, parse
from poruchenie.owner import alarms, build_report, funnel, funnel_lines, lapses, model_cost, render, renewals
from poruchenie.pricing import CartItem, PricedCart, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.reconcile import (
    Expected,
    payment_problems,
    payment_receipt,
    read_payment,
    read_receipts,
    summary,
)
from poruchenie.refund import RefundError, Selection, approve, order_card, refund
from poruchenie.shop import Shop, load_shop
from poruchenie.signing import SigningKey
from poruchenie.watch import PaymentWatch, Watchlist, run_once

SHOP_DIR = Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers"
BUYER = Customer(email="buyer@example.com")
BUYER_ID = "tg:100200300"
PHRASE = "букет до 3000 к утру, жена любит пионы"
ADDRESS = "ул. Садовая, д. 5"
ANSWER = f"доставка, {ADDRESS}"
CHANNEL = "telegram"
BUYER_PAYS_AFTER = timedelta(seconds=40)
WATCH_LIMIT = timedelta(minutes=5)
LIVE_WATCH_LIMIT = timedelta(minutes=15)
SEARCH_EVERY = 5  # секунд между поисками после потерянного ответа

Say = Callable[[str], None]


class DemoError(RuntimeError):
    """Сценарий сошёл с пути: вызов MCP не прошёл или суммы не сошлись."""


def _brief(args: Mapping[str, Any]) -> str:
    parts = []
    if "amount" in args:
        parts.append(f"amount={args['amount']['value']}")
    if "description" in args:
        parts.append(f"description=«{args['description']}»")
    if "receipt" in args:
        parts.append(f"receipt: {len(args['receipt']['items'])} поз.")
    for key in ("id", "payment_id"):
        if key in args:
            parts.append(f"{key}={args[key]}")
    return ", ".join(parts)


def _call(client: McpClient, say: Say, tool: str, args: Mapping[str, Any]) -> Mapping[str, Any]:
    say(f"  MCP → {tool}({_brief(args)})")
    outcome: Outcome = client.call(tool, args)
    if not outcome.ok or outcome.result is None:
        hint = outcome.instruction.for_model if outcome.instruction else ""
        raise DemoError(f"{tool}: исход {outcome.status}. {hint}")
    return outcome.result


@dataclass
class Stand:
    """Всё, что нужно сценарию: часы, сервер MCP, клиент, журнал, магазин и ключ подписи.

    По умолчанию сервер — симулятор, а часы подменные; с `live=True` — живая касса ЮKassa
    и настоящие часы, а платит человек по ссылке. С `lose_answer=True` симулятор выполнит
    `create_payment`, а ответ потеряет.
    """

    say: Say
    live: bool = False
    lose_answer: bool = False
    clock: FakeClock | WallClock = field(default_factory=FakeClock)
    journal: Journal = field(
        default_factory=lambda: Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    )
    shop: Shop = field(default_factory=lambda: load_shop(SHOP_DIR))
    key: SigningKey = field(default_factory=SigningKey.generate)
    journal_path: Path | None = None  # журнал в файле: переживает перезапуск, отпечаток — в конце

    def __post_init__(self) -> None:
        self.simulator: McpSimulator | None = None
        if self.live:
            if self.lose_answer:
                raise DemoError("потерю ответа показывает симулятор, на живой кассе её не заказать")
            self.clock = WallClock()
            self.client = kassa_client(self.shop)
        elif isinstance(self.clock, FakeClock):
            self.simulator = McpSimulator(self.clock)
            transport = SimulatorTransport(self.simulator)
            if self.lose_answer:
                transport.lose_answer("create_payment")
            self.client = McpClient(transport, sleep=lambda _: None)
        else:
            raise DemoError("симулятору нужны подменные часы FakeClock")
        # Из журнала: операции прошлых запусков, застывшие на «отправлено», получают неизвестный
        # исход, и новых денег по их заказам нет, пока их не найдёт поиск или не решит владелец.
        self.ledger = Ledger.restore(self.journal, self.clock.now)
        if self.journal_path is not None:
            known = [op for ops in self.ledger.operations.values() for op in ops]
            unclear = sum(op.state in ("unknown", "escalated") for op in known)
            self.say(
                f"Журнал {self.journal_path}: операций из прошлых запусков {len(known)}, "
                f"с неясным исходом {unclear}."
            )

    def log(self, kind: str, mandate: Mandate, payload: dict[str, JsonValue]) -> None:
        self.journal.append(kind, mandate.id, payload, now=self.clock.now())


def _cart(stand: Stand) -> tuple[PricedCart, Receiving]:
    stand.say(f"\n1. Покупатель: «{PHRASE}»")
    intent = parse(stand.shop, PHRASE, now=stand.clock.now())
    found = ", ".join(f"{line.sku} × {line.qty}" for line in intent.lines)
    budget = f"до {display_rub(intent.budget)}" if intent.budget else "не назван"
    stand.say(f"   Разбор по каталогу: {found}; бюджет {budget}; цен из реплики в расчёте нет")
    for question in clarify(stand.shop, intent):
        stand.say(f"   Агент: «{question}»")
    stand.say(f"   Покупатель: «{ANSWER}»")
    cart = price_cart(stand.shop, [CartItem(line.sku, line.qty) for line in intent.lines])
    for line in cart.lines:
        stand.say(f"   {line.title} × {line.qty} — {display_rub(line.net)}")
    if cart.delivery is not None:
        stand.say(f"   {cart.delivery.title} — {display_rub(cart.delivery.price)}")
    stand.say(f"   Итог {display_rub(cart.total)}. Сумму считает код по каталогу, а не модель.")
    when = intent.when
    receiving = Receiving(
        "delivery",
        day=when.day if when else None,
        start=when.start if when else None,
        end=when.end if when else None,
        utc_offset_hours=stand.shop.utc_offset_hours,
        address=stand.journal.fingerprint("address", ADDRESS),
    )
    return cart, receiving


def _mandate(stand: Stand, cart: PricedCart, receiving: Receiving) -> Mandate:
    stand.say("\n2. Поручение: корзина, итог, срок кнопки и получение подписаны магазином")
    mandate = issue(
        cart, buyer=BUYER_ID, channel=CHANNEL, key=stand.key, now=stand.clock.now(), receiving=receiving
    )
    stand.log("mandate.issued", mandate, record(mandate, stand.key.public_b64()))
    verdict = verify_total(mandate.doc, stand.shop)
    stand.say(f"   {mandate.id}: {mandate.total} ₽; независимый пересчёт итога — {verdict.code}")
    stand.say(
        f"   Получение: {receiving.label()}; адрес в поручении — отпечаток {str(receiving.address)[:24]}…, "
        "сам адрес в журнал не пишется"
    )
    if not verdict.ok:
        raise DemoError(verdict.detail)
    public = stand.key.public_b64()
    nonce = str(mandate.doc["nonce"])
    mandate = confirm(
        mandate, buyer=BUYER_ID, channel=CHANNEL, nonce=nonce, public_key=public, now=stand.clock.now()
    )
    assert_payable(mandate, public, now=stand.clock.now())
    stand.log("mandate.confirmed", mandate, {"by": BUYER_ID})
    stand.say("   Покупатель нажал «Подтверждаю» — поручение подтверждено.")
    return mandate


def _find(stand: Stand, sent: Sent) -> str:
    """Ответ на платёж потерян: поиск по списку, пока список может отставать; повторной отправки нет."""
    stand.say("  MCP ← ответа нет: платёж мог создаться. Повторно не отправляем — ищем по коду и сумме")
    tool, filters = search_arguments(sent.operation.intent)
    shown = ", ".join(f"{key}={value}" for key, value in filters.items())
    resolution = sent.resolution
    while resolution is not None and resolution.verdict == "wait":
        stand.say(f"  MCP → {tool}({shown}): {resolution.reason}")
        stand.clock.advance(SEARCH_EVERY)
        resolution = settle(stand.client, stand.ledger, sent.operation, now=stand.clock.now())
    if resolution is None or resolution.found is None:
        reason = resolution.reason if resolution else "поиска не было"
        raise DemoError(f"платёж поиском не найден, решает владелец: {reason}")
    stand.say(f"  MCP → {tool}({shown}): {resolution.reason} — {resolution.found}. Второго платежа нет.")
    return resolution.found


def _payment(stand: Stand, mandate: Mandate, cart: PricedCart) -> Expected:
    stand.say("\n3. Платёж с чеком через MCP ЮKassa — через шлюз денег, вызов уходит один раз")
    args = payment_arguments(mandate.id, cart, BUYER, stand.shop, description=str(mandate.doc["description"]))
    operation = stand.ledger.begin(mandate.id, Intent("payment", mandate.id, cart.total, stand.clock.now()))
    stand.say("   Намерение и отметка «отправлено» ложатся в журнал до вызова.")
    stand.say(f"  MCP → create_payment({_brief(args)})")
    sent = send(stand.client, stand.ledger, operation, args, now=stand.clock.now())
    if sent.status == "refused":
        raise DemoError(f"create_payment: {refusal(sent.outcome)}")
    if sent.status == "lost":
        payment = _call(stand.client, stand.say, "get_payment", {"id": _find(stand, sent)})
    elif sent.outcome.result is not None:
        payment = sent.outcome.result
    else:
        raise DemoError("create_payment: ответ без тела")
    payment_id = str(payment["id"])
    expected = Expected.of(payment_id, mandate.id, args, kassa=stand.ledger.kassa)
    if problems := payment_problems(expected, payment):
        stand.log("payment.mismatch", mandate, {"payment_id": payment_id, "problems": list(problems)})
        found = summary(problems)
        raise DemoError(f"платёж у кассы не такой, как в поручении, — ссылку не отправляем: {found}")
    link = payment.get("confirmation_url")
    if (why := payment_link_problem(link)) is not None:
        stand.log("payment.link_rejected", mandate, {"payment_id": payment_id, "why": why})
        raise DemoError(f"ссылку покупателю не отправляем: {why}. Владельцу — тревога, денег не списано")
    stand.say(f"  MCP ← {payment['status']}, ссылка на оплату: {link} — домен ЮKassa проверен")
    stand.say(f"   Сумма платежа = итог поручения = сумма чека = {display_rub(cart.total)}")
    return expected


class _Reader:
    """Чтения для наблюдения за оплатой; в вывод — только смена статуса и номер опроса."""

    def __init__(self, stand: Stand, expected: Expected) -> None:
        self.stand, self.expected = stand, expected
        self.calls = Counter[str]()
        self.last: dict[str, str] = {}

    def payment(self, payment_id: str) -> Mapping[str, Any] | None:
        view = read_payment(self.stand.client, payment_id)
        self._show("get_payment", f"id={payment_id}", str(None if view is None else view.get("status")))
        return view

    def receipts(self, payment_id: str) -> list[Mapping[str, Any]] | None:
        # Чек прихода, а не чек возврата: «Оплачено» — только по чеку самого платежа.
        rows = read_receipts(self.stand.client, payment_id)
        receipt = None if rows is None else payment_receipt(self.expected, rows)
        status = "ещё нет" if receipt is None else str(receipt.get("status"))
        self._show("get_receipts", f"payment_id={payment_id}", f"чек: {status}")
        return rows

    def _show(self, tool: str, argument: str, shown: str) -> None:
        self.calls[tool] += 1
        if shown != self.last.get(tool):
            self.stand.say(f"  MCP → {tool}({argument}) — опрос №{self.calls[tool]}, {shown}")
            self.last[tool] = shown


def _watch(stand: Stand, mandate: Mandate, expected: Expected) -> None:
    stand.say("\n4. Агент сам следит за оплатой: «Оплачено» — только после регистрации чека в ЮKassa")
    start = stand.clock.now()
    payment_id = expected.payment_id
    watch = PaymentWatch(expected, start, stand.shop.policy, stand.shop.utc_offset_hours)
    reader = _Reader(stand, expected)
    limit = LIVE_WATCH_LIMIT if stand.live else WATCH_LIMIT
    if stand.live:
        stand.say("   Откройте ссылку выше и заплатите тестовой картой ЮKassa — агент ждёт оплату")
    paid = stand.live
    while not watch.done and stand.clock.now() - start < limit:
        if stand.simulator is not None and not paid and stand.clock.now() - start >= BUYER_PAYS_AFTER:
            stand.simulator.pay(payment_id)
            stand.say("   Покупатель заплатил тестовой картой на странице ЮKassa")
            paid = True
        for message in run_once(watch, stand.clock.now(), reader.payment, reader.receipts):
            who = "Покупателю" if message.to == "buyer" else "Владельцу"
            stand.say(f"   {who}: «{message.text}»")
            stand.log(f"watch.{message.kind}", mandate, {"payment_id": payment_id, "to": message.to})
        stand.clock.advance(1)
    if watch.stage != "paid":
        raise DemoError(f"наблюдение закончилось на этапе {watch.stage}")
    waited = int((stand.clock.now() - start).total_seconds())
    stand.say("   Чек сверен с поручением: позиции, цены, признак расчёта и оплата в чеке совпали.")
    polls = f"get_payment — {reader.calls['get_payment']}, get_receipts — {reader.calls['get_receipts']}"
    stand.say(f"   Опросов: {polls}; от ссылки до «Оплачено» — {waited} с, без участия сотрудника магазина.")


def run_demo(
    say: Say,
    *,
    live: bool = False,
    lose_answer: bool = False,
    journal: Journal | None = None,
    journal_path: Path | None = None,
) -> int:
    """Проводит покупку от реплики покупателя до чека; 0 — всё сошлось.

    С `live=True` — на живой кассе ЮKassa: токен MCP берётся из переменной окружения
    магазина, по ссылке платит человек тестовой картой. С `lose_answer=True` симулятор теряет
    ответ на `create_payment`, и платёж находит поиск. С `journal` — журнал в файле `journal_path`.
    """
    if journal is None:
        return run_purchase(Stand(say, live=live, lose_answer=lose_answer))
    return run_purchase(
        Stand(say, live=live, lose_answer=lose_answer, journal=journal, journal_path=journal_path)
    )


def _kassa(stand: Stand) -> Kassa:
    """Касса стенда: у симулятора — его тестовый магазин, у живой кассы — ответ `GET /me` через API."""
    if stand.simulator is not None:
        account = stand.simulator.account
        return Kassa(stand.shop.id, str(account["account_id"]), account["test"] is True)
    return Kassa.of(stand.shop.id, stand.client.server_info)


def run_purchase(stand: Stand) -> int:
    """Покупка на готовом стенде: от подключения к MCP до «Оплачено» и проверки журнала."""
    report = stand.client.connect()
    pinned = "совпадает со снимком" if report.matches else "отличается от снимка"
    server = kassa_label(stand.shop) if stand.live else "симулятор сервера ЮKassa"
    stand.say(f"Магазин «{stand.shop.name}». Касса — {server}; tools/list {pinned}.")
    kassa = stand.ledger.kassa = _kassa(stand)
    stand.ledger.check_kassa()  # журнал другой кассы: денег не будет — сказать до покупки, а не на оплате
    if stand.journal_path is not None:
        stand.say(f"Журнал ведёт деньги одной кассы: {kassa.label()}; другая касса по нему денег не двинет.")
    cart, receiving = _cart(stand)
    mandate = _mandate(stand, cart, receiving)
    _watch(stand, mandate, _payment(stand, mandate, cart))
    problems = stand.journal.verify()
    entries = list(stand.journal.entries(mandate.id))
    money = " → ".join(e.kind.removeprefix("money.") for e in entries if e.kind.startswith("money."))
    state = "; ".join(problems) if problems else "целы"
    stand.say(f"\nЖурнал: {len(entries)} записей по {mandate.id}, цепочка и HMAC — {state}.")
    stand.say(f"Платёж в журнале: {money} — намерение и «отправлено» до вызова, исход — после ответа.")
    if stand.journal_path is not None:
        stand.journal.commit()
        head = stand.journal.head()
        stand.say(
            f"Отпечаток журнала: {head}. Сохраните его вне этой машины — проверка "
            f"`python -m poruchenie journal verify {stand.journal_path} --anchor {head}` "
            "заметит и удалённые последние записи."
        )
    return 1 if problems else 0


@dataclass(frozen=True)
class _Sale:
    order: str
    payment_id: str
    cart: PricedCart


class _Day:
    """День магазина на симуляторе: часы, сервер, шлюз денег и одно наблюдение за всеми оплатами."""

    def __init__(self, say: Say) -> None:
        self.say = say
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock, receipt_delay=timedelta(minutes=30))
        self.client = McpClient(SimulatorTransport(self.simulator), sleep=lambda _: None)
        self.client.connect()
        self.shop = load_shop(SHOP_DIR)
        self.start = self.clock.now()
        self.journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
        self.ledger = Ledger(journal=self.journal, clock=self.clock.now)
        self.watchlist = Watchlist()
        self.buyers: list[tuple[datetime, _Sale]] = []  # кто и когда заплатит по ссылке
        self.dialogs: dict[str, Dialog] = {}  # разговор по платежу: «Оплачено» отмечается и в нём
        self.said: Counter[str] = Counter()
        self.zone = timezone(timedelta(hours=self.shop.utc_offset_hours))

    def time(self) -> str:
        return f"{self.clock.now().astimezone(self.zone):%H:%M}"

    def order(self, sku: str, *, at: int, paid_after: int | None = None) -> _Sale:
        """Заказ подтверждён: платёж через шлюз денег, ссылка — покупателю, оплата — под наблюдением."""
        self.live_until(at)
        cart = price_cart(self.shop, [CartItem(sku, 1)])
        marker = new_mandate_id()
        operation = self.ledger.begin(marker, Intent("payment", marker, cart.total, self.clock.now()))
        args = payment_arguments(marker, cart, BUYER, self.shop)
        sent = send(self.client, self.ledger, operation, args, now=self.clock.now())
        if sent.object_id is None:
            raise DemoError(f"create_payment: исход {sent.outcome.status}")
        sale = _Sale(marker, sent.object_id, cart)
        policy, offset = self.shop.policy, self.shop.utc_offset_hours
        expected = Expected.of(sale.payment_id, marker, args, kassa=self.ledger.kassa)
        self.watchlist.add(PaymentWatch(expected, self.clock.now(), policy, offset))
        if paid_after is not None:
            self.buyers.append((self.clock.now() + timedelta(minutes=paid_after), sale))
        title = cart.lines[0].title
        self.say(f"{self.time()} Заказ {marker}: «{title}», {display_rub(cart.total)} — ссылка у покупателя.")
        return sale

    def talk(self, *, at: int, paid_after: int | None = None) -> _Sale:
        """Заказ пришёл разговором: модель собрала корзину и поручение, покупатель нажал «Подтверждаю»."""
        self.live_until(at)
        model = ScriptedModel(order_script(), tools=TOOLS, prices=SHOWCASE_PRICES)
        dialog = Dialog(
            self.shop,
            buyer=BUYER_ID,
            channel=CHANNEL,
            model=model,
            journal=self.journal,
            clock=self.clock.now,
            caller=self.client,
            ledger=self.ledger,
        )
        for text in ORDER_PHRASES:
            dialog.hear(text)
        dialog.press(CONFIRM)
        expected = dialog.expected
        if dialog.payment_id is None or dialog.mandate is None or dialog.cart is None or expected is None:
            raise DemoError("разговор не дошёл до платежа")
        sale = _Sale(dialog.mandate.id, dialog.payment_id, dialog.cart)
        policy, offset = self.shop.policy, self.shop.utc_offset_hours
        self.watchlist.add(PaymentWatch(expected, self.clock.now(), policy, offset))
        self.dialogs[sale.payment_id] = dialog
        if paid_after is not None:
            self.buyers.append((self.clock.now() + timedelta(minutes=paid_after), sale))
        title, total = sale.cart.lines[0].title, format_amount(sale.cart.total)
        self.say(
            f"{self.time()} Разговор {dialog.ref}: модель собрала корзину и поручение, покупатель нажал "
            f"«{CONFIRM}» — заказ {sale.order}: «{title}», {total} ₽, ссылка у покупателя; "
            f"модель — {rub(dialog.conversation.rub)} ₽."
        )
        return sale

    def abandon(self, *, at: int, buyer: str) -> None:
        """Покупатель собрал корзину до карточки поручения и не нажал «Подтверждаю»: денег нет."""
        self.live_until(at)
        dialog = Dialog(
            self.shop,
            buyer=buyer,
            channel=CHANNEL,
            journal=self.journal,
            clock=self.clock.now,
            caller=self.client,
            ledger=self.ledger,
        )
        for text in ORDER_PHRASES:
            dialog.hear(text)
        if dialog.mandate is None or dialog.cart is None:
            raise DemoError("разговор не дошёл до карточки поручения")
        total = format_amount(dialog.cart.total)
        self.say(
            f"{self.time()} Разговор {dialog.ref}: покупатель {buyer} собрал заказ на {total} ₽ "
            f"до карточки поручения и не нажал «{CONFIRM}»."
        )

    def live_until(self, minute: int) -> None:
        """Агент сам ведёт все открытые платежи до этой минуты дня; покупатели платят в свой срок."""
        until = self.start + timedelta(minutes=minute)
        while True:
            now = self.clock.now()
            moments = [when for when, _ in self.buyers]
            due = self.watchlist.due(now)
            if due is not None:
                moments.append(due)
            if not moments or min(moments) > until:
                break
            self.clock.advance(max((min(moments) - now).total_seconds(), 0.0))
            self._buyers_pay()
            payment = functools.partial(read_payment, self.client)
            receipts = functools.partial(read_receipts, self.client)
            for watch, message in self.watchlist.run(self.clock.now(), payment, receipts):
                self.said[message.kind] += 1
                dialog = self.dialogs.get(watch.payment_id)
                if message.kind == "paid" and dialog is not None:
                    dialog.mark_paid()
                whom = "покупателю " + watch.mandate_id if message.to == "buyer" else "владельцу"
                self.say(f"{self.time()} Агент → {whom}: «{message.text}»")
                if message.kind == "money_received" and dialog is not None:
                    shortfall = dialog.money_received()  # деньги пришли: резерв товара — в продажу
                    if shortfall is not None:
                        self.say(f"{self.time()} Агент → покупателю {watch.mandate_id}: «{shortfall.buyer}»")
                        self.say(f"{self.time()} Агент → владельцу: «{shortfall.owner}»")
            due = self.watchlist.due(self.clock.now())
            if due is not None and due <= self.clock.now():
                self.clock.advance(1)  # срок не сдвинулся — шаг часов, чтобы день шёл дальше
        self.clock.advance(max((until - self.clock.now()).total_seconds(), 0.0))

    def _buyers_pay(self) -> None:
        now = self.clock.now()
        for when, sale in [pair for pair in self.buyers if pair[0] <= now]:
            self.buyers.remove((when, sale))
            self.simulator.pay(sale.payment_id)
            self.say(f"{self.time()} Покупатель заплатил по ссылке заказа {sale.order} тестовой картой.")

    def card(self, sale: _Sale) -> None:
        card = order_card(
            self.client,
            self.ledger,
            order=sale.order,
            payment_id=sale.payment_id,
            cart=sale.cart,
            policy=self.shop.policy.refund,
            utc_offset_hours=self.shop.utc_offset_hours,
        )
        for line in card.lines():
            self.say(f"  {line}")

    def press(self, sale: _Sale, label: str, selection: Selection) -> None:
        """Владелец подтвердил возврат в карточке и нажал «Вернуть»: возврат идёт через шлюз денег."""
        try:
            approval = approve(
                self.client,
                self.ledger,
                order=sale.order,
                payment_id=sale.payment_id,
                cart=sale.cart,
                selection=selection,
                shop=self.shop,
                by=("владелец",),
                now=self.clock.now(),
            )
        except RefundError as exc:
            self.say(f"{label} — отказ: {exc.detail}")
            return
        result = refund(
            self.client,
            self.ledger,
            order=sale.order,
            payment_id=sale.payment_id,
            cart=sale.cart,
            selection=selection,
            customer=BUYER,
            shop=self.shop,
            reason="доставка не понадобилась",
            approval=approval,
            now=self.clock.now(),
        )
        self.say(
            f"{label}: {result.text}"
            if result.status in ("done", "pending")
            else f"{label} — отказ: {result.text}"
        )


def run_owner_day(say: Say) -> int:
    """День магазина на симуляторе: агент сам следит за всеми оплатами, владелец возвращает деньги
    кнопкой в карточке заказа, вечером — сводка через MCP: оплаты, чеки, ссылки, возвраты."""
    day = _Day(say)
    say(f"Симулятор: день магазина «{day.shop.name}». Агент сам следит за всеми открытыми платежами.")
    first = day.talk(at=0, paid_after=1)
    day.order("rose-25", at=30)
    day.live_until(60)
    say(f"{day.time()} Владелец открыл карточку заказа {first.order}:")
    day.card(first)
    day.press(first, "Владелец нажал «Вернуть» доставку по первому заказу", Selection(delivery=True))
    day.card(first)
    day.clock.advance(60)
    day.press(first, "Владелец нажал «Вернуть» ещё раз", Selection(delivery=True))
    day.abandon(at=100, buyer="tg:100200301")
    day.order("tulip-15", at=130)
    day.order("spring-box", at=160, paid_after=1)
    day.live_until(180)
    said = day.said
    say(
        f"Агент за день сам: «оплата получена» — {said['money_received']}, «Оплачено» — {said['paid']}, "
        f"напоминаний — {said['reminder']}, новых ссылок — {said['offer_new_link']}, "
        f"тревог владельцу — {said['receipt_late'] + said['indeterminate']}; "
        f"открытых платежей под наблюдением: {len(day.watchlist.open)}."
    )
    say("Сводка владельцу через MCP: get_payments, get_receipts и get_refunds по всем страницам.")
    since = day.start - timedelta(minutes=1)
    report = build_report(day.client, since=since, now=day.clock.now())
    path = funnel_lines(funnel(day.journal, since=since), zone=day.zone)
    cost, warned = model_cost(day.journal, since=since), alarms(day.journal, since=since)
    for line in render(
        report,
        cost,
        warned,
        path,
        renewals(day.journal, since=since),
        lapsed=lapses(day.journal, since=since),
    ):
        say(line)
    return 0

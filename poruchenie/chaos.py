"""Хаос-прогон: сотни и тысячи покупок и возвратов при сбоях сети и падениях процесса.

    python -m poruchenie chaos [--orders 1000] [--seed 7]

Между клиентом MCP и симулятором сервера ЮKassa стоит транспорт со сбоями. На каждом вызове
инструмента он с заданной вероятностью не отправляет запрос, отвечает 429 или 502 до выполнения,
отвечает 500 или теряет ответ после выполнения. Агент ведёт заказы как обычно: платёж через шлюз
денег, оплата покупателем, наблюдение до «Оплачено», возврат по кнопке владельца — бывает, двойным
нажатием, бывает, с падением процесса сразу после денежного вызова и подъёмом из журнала. Если поиск
не разрешил исход, владелец смотрит в кабинет ЮKassa и решает сам.

Остатки в каталоге маленькие, и владелец время от времени пересчитывает их заново: последний букет
бывает нужен двоим. Иногда другой покупатель подтверждает тот же товар раньше — платит сразу или
бросает ссылку, и его резерв держится до срока (`stock.py`).

В конце прогон сверяет свою картину с правдой сервера — состоянием симулятора без задержек списков:

- у заказа не больше одного платежа;
- продано не больше, чем владелец записал в остаток, а резервы из журнала совпадают с живыми;
- каждый платёж и каждый возврат на сервере принадлежит ровно одной операции журнала;
- ни одна позиция заказа не возвращена дважды, возвраты по платежу не больше платежа;
- «Оплачено» сказано только при зарегистрированном чеке;
- открытых операций не осталось, а шлюз, поднятый из журнала, совпадает с живым.

Одобрение возврата владелец даёт по карточке заказа без сбоев сети: оно читает ту же правду сервера,
что и возврат, но не тратит случайных чисел — прогон с тем же зерном повторяет сбои один в один.
Суточные потолки возвратов в прогоне сняты: тысячи заказов одного покупателя — не день магазина,
потолки проверяют тесты `tests/test_refund_approval.py`.
"""

from __future__ import annotations

import functools
import random
import re
import secrets
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from poruchenie.canonical import JsonValue
from poruchenie.gateway import OPEN_STATES, GatewayError, Intent, Ledger, Operation, send, settle
from poruchenie.journal import Journal
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import HttpRefusedError, McpClient, NotSentError, Outcome, UnknownOutcomeError
from poruchenie.mcp_schema import MONEY_TOOLS
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, PricedCart, PricingError, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.reconcile import Expected, read_payment, read_receipts
from poruchenie.refund import Approval, RefundError, RefundResult, Selection, approve, refund
from poruchenie.shop import Product, Shop, load_shop
from poruchenie.stock import COUNTED, SOLD, Stock
from poruchenie.watch import PaymentWatch, run_once

SHOP_DIR = Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers"
BUYER = Customer(email="buyer@example.com")
# Возврат подтверждают двое: в прогоне бывают заказы дороже порога второго подтверждающего.
APPROVERS = ("владелец", "управляющий")
SEARCH_EVERY = 5  # с между поисками после потерянного ответа
ATTEMPTS = 4  # столько раз агент или владелец пробуют снова, если операции точно не было
RESTOCK_EVERY = 20  # заказов между пересчётами остатков владельцем
RESTOCK_MAX = 3  # остаток позиции после пересчёта: от 1 до 3 — последний букет бывает часто
WATCH_STEPS = 5000  # предохранитель: наблюдение за одним платежом не бесконечно
MARKER = re.compile(r"M-[0-9A-F]{10}")
# Второе нажатие с тем же одобрением: деньги в пути, позиции уже вернули или одобрение потрачено.
SECOND_PRESS_REFUSALS = frozenset({"ORDER_BUSY", "ALREADY_REFUNDED", "OVER_REFUND", "APPROVAL_USED"})

Say = Callable[[str], None]


@dataclass(frozen=True)
class Faults:
    """Вероятности сбоев на одном вызове инструмента."""

    not_sent: float = 0.02  # запрос не ушёл: операции точно нет
    throttled: float = 0.03  # 429 до выполнения
    failed_before: float = 0.03  # 502: сервер вызов не выполнил, но клиент этого не знает
    failed_after: float = 0.03  # 500: сервер вызов выполнил, ответа по существу нет
    lost: float = 0.05  # сервер вызов выполнил, ответ потерян в сети


@dataclass(frozen=True)
class Mix:
    """Как ведут себя люди и процесс: оплата, возвраты, двойные нажатия, падения."""

    pay: float = 0.9  # покупатель оплатил ссылку
    refund: float = 0.4  # владелец вернул деньги по оплаченному заказу
    double_press: float = 0.3  # владелец нажал «Вернуть» дважды
    second_refund: float = 0.3  # потом вернул ещё одну позицию
    crash: float = 0.08  # процесс упал сразу после денежного вызова
    rival: float = 0.15  # другой покупатель подтвердил тот же товар раньше
    rival_pays: float = 0.5  # и заплатил; иначе его резерв держится до срока
    cut: float = 0.05  # пока покупатель платил, владелец продал товар в зале и записал меньший остаток


def without_daily_caps(shop: Shop) -> Shop:
    """Магазин без суточных потолков возвратов: прогон проверяет деньги при сбоях, а не потолки."""
    many = 10**9
    refund = replace(shop.policy.refund, daily_total=Decimal(many), daily_count=many, daily_per_buyer=many)
    return replace(shop, policy=replace(shop.policy, refund=refund))


class Crash(Exception):  # noqa: N818 — так в прогоне выглядит падение процесса
    """Процесс упал сразу после денежного вызова: ответ сервера записать не успели."""


class CrashAfterMoney:
    """Вызов, после которого процесс падает: сервер деньги провёл, а агент об этом не узнал."""

    def __init__(self, client: McpClient) -> None:
        self.client = client

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        outcome = self.client.call(tool, arguments)
        if tool in MONEY_TOOLS:
            raise Crash(tool)
        return outcome


class ChaosTransport:
    """Сбои живой сети поверх симулятора; что выполнено на самом деле, знает только симулятор."""

    def __init__(self, simulator: McpSimulator, faults: Faults, rng: random.Random) -> None:
        self.inner = SimulatorTransport(simulator)
        self.faults = faults
        self.rng = rng
        self.counts: Counter[str] = Counter()

    def set_protocol_version(self, version: str) -> None:
        self.inner.set_protocol_version(version)

    def exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        if message.get("method") != "tools/call":
            return self.inner.exchange(message)
        self.counts["calls"] += 1
        faults, roll = self.faults, self.rng.random()
        if (roll := roll - faults.not_sent) < 0:
            self.counts["not_sent"] += 1
            raise NotSentError("network", "соединение не установлено: запрос не ушёл")
        if (roll := roll - faults.throttled) < 0:
            self.counts["throttled"] += 1
            raise HttpRefusedError(429, "HTTP 429 Too Many Requests", retry_after=1.0)
        if (roll := roll - faults.failed_before) < 0:
            self.counts["failed_before"] += 1
            raise UnknownOutcomeError("http", "http_502", "HTTP 502: запрос ушёл, ответа по существу нет")
        reply = self.inner.exchange(message)
        if (roll := roll - faults.failed_after) < 0:
            self.counts["failed_after"] += 1
            raise UnknownOutcomeError("http", "http_500", "HTTP 500: запрос ушёл, ответа по существу нет")
        if roll - faults.lost < 0:
            self.counts["lost"] += 1
            raise UnknownOutcomeError("network", "connection_lost", "ответ потерян: сервер вызов выполнил")
        return reply


@dataclass
class ChaosReport:
    """Что случилось за прогон и что не сошлось с правдой сервера."""

    orders: int
    seed: int
    payments: int = 0
    said_paid: int = 0
    refunds: int = 0
    second_press_refused: int = 0
    sold_out: int = 0  # товар разобрали, пока покупатель подтверждал: платежа нет
    short: int = 0  # деньги пришли, а товара уже нет — «оплачено, выдать нельзя»
    cuts: int = 0  # владелец уменьшил остаток, пока шла оплата
    restocks: int = 0
    restarts: int = 0
    found_by_search: int = 0
    owner_decisions: int = 0
    faults: Counter[str] = field(default_factory=Counter)
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class _Order:
    marker: str
    cart: PricedCart
    payment_id: str | None = None
    arguments: dict[str, JsonValue] | None = None  # аргументы create_payment: по ним сверка платежа и чека


class _Run:
    """Один прогон: часы, сервер со сбоями, клиент, журнал на SQLite и шлюз денег."""

    def __init__(self, orders: int, seed: int, faults: Faults, mix: Mix) -> None:
        self.rng = random.Random(seed)  # noqa: S311 — сбои воспроизводимы по зерну, криптография не нужна
        self.mix = mix
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.transport = ChaosTransport(self.simulator, faults, self.rng)
        self.client = McpClient(self.transport, sleep=self.clock.advance)
        self.client.connect()
        # Карточка заказа у владельца: та же правда сервера, но без сбоев и без случайных чисел.
        self.cabinet = McpClient(SimulatorTransport(self.simulator), sleep=lambda _: None)
        self.cabinet.connect()
        self.journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
        self.ledger = Ledger(journal=self.journal, clock=self.clock.now)
        self.shop: Shop = without_daily_caps(load_shop(SHOP_DIR))
        self.skus = sorted(sku for sku, product in self.shop.catalog.items() if product.stock != 0)
        self.report = ChaosReport(orders, seed)
        self.stock_rng = random.Random(seed + 1)  # noqa: S311 — пересчёты остатков воспроизводимы по зерну
        self.done = 0

    # --- заказ ---------------------------------------------------------------------------------

    def order(self) -> None:
        if self.done % RESTOCK_EVERY == 0:
            self._restock()
        self.done += 1
        order = _Order(new_mandate_id(), self._cart())
        if self.rng.random() < self.mix.rival:
            self._rival(order.cart)
        order.payment_id = self._pay(order)
        if order.payment_id is None or self.rng.random() >= self.mix.pay:
            return
        if not self._watch(order):
            return
        if self.rng.random() < self.mix.refund:
            self._refund(order, self._selection(order.cart))
            if self.rng.random() < self.mix.second_refund:
                self._refund(order, self._selection(order.cart))

    def _cart(self) -> PricedCart:
        """Корзина из того, что покупатель видит в наличии: чужие резервы и продажи уже вычтены."""
        delivery = self.rng.random() < 0.7  # noqa: PLR2004 — семь заказов из десяти с доставкой
        shop = replace(self.shop, catalog=self.ledger.stock.view(self.shop.catalog, self.clock.now, str))
        skus = [sku for sku in self.skus if shop.catalog[sku].stock != 0]
        try:
            items = [CartItem(sku, 1) for sku in self.rng.sample(skus, k=2)]
            return price_cart(shop, items, delivery=delivery)
        except (PricingError, ValueError):
            return price_cart(shop, [CartItem(self.rng.choice(skus), 1)], delivery=delivery)

    def _goods(self, cart: PricedCart) -> list[tuple[Product, int]]:
        return [(self.shop.catalog[line.sku], line.qty) for line in cart.lines]

    def _restock(self) -> None:
        """Владелец пересчитал полки: новые числа в каталоге, продажи бота считаются от них."""
        self.report.restocks += 1
        catalog = {
            sku: replace(p, stock=self.stock_rng.randint(1, RESTOCK_MAX)) if p.stock is not None else p
            for sku, p in self.shop.catalog.items()
        }
        self.shop = replace(self.shop, catalog=catalog)
        self.ledger.stock.restock(catalog.values(), self.clock.now())

    def _rival(self, cart: PricedCart) -> None:
        """Другой покупатель подтвердил тот же товар раньше: платит сразу или бросает ссылку."""
        rival, now = new_mandate_id(), self.clock.now()
        if (
            self.ledger.stock.hold(rival, self._goods(cart), now) == ()
            and self.rng.random() < self.mix.rival_pays
        ):
            self.ledger.stock.sell(rival, self._goods(cart), now)

    def _cut(self, cart: PricedCart) -> None:
        """Пока покупатель платит, владелец продал последний экземпляр в зале и записал 0 в каталог.

        Резерв бота владельца не останавливает: деньги придут, а товара нет — «оплачено, выдать нельзя».
        """
        skus = [line.sku for line in cart.lines if self.shop.catalog[line.sku].stock]
        if not skus:
            return
        sku = self.rng.choice(skus)
        catalog = {**self.shop.catalog, sku: replace(self.shop.catalog[sku], stock=0)}
        self.shop = replace(self.shop, catalog=catalog)
        self.report.cuts += 1

    def _selection(self, cart: PricedCart) -> Selection:
        roll = self.rng.random()
        if roll < 0.3:  # noqa: PLR2004
            return Selection.whole(cart)
        if roll < 0.6 and cart.delivery is not None:  # noqa: PLR2004
            return Selection(delivery=True)
        return Selection(frozenset({self.rng.choice(cart.lines).sku}))

    def _caller(self) -> McpClient | CrashAfterMoney:
        return CrashAfterMoney(self.client) if self.rng.random() < self.mix.crash else self.client

    # --- платёж --------------------------------------------------------------------------------

    def _pay(self, order: _Order) -> str | None:
        """Платёж через шлюз: отказ — операции точно нет, можно снова; иначе поиск или владелец.

        Сначала резерв: товар разобрали — платежа нет. Платёж так и не создан — резерв снят.
        """
        if self.ledger.stock.hold(order.marker, self._goods(order.cart), self.clock.now()):
            self.report.sold_out += 1
            return None
        found = self._create(order)
        if found is None:
            self.ledger.stock.release(order.marker, "платёж не создан", self.clock.now())
        return found

    def _create(self, order: _Order) -> str | None:
        args = order.arguments = payment_arguments(order.marker, order.cart, BUYER, self.shop)
        for _ in range(ATTEMPTS):
            operation = self.ledger.begin(
                order.marker, Intent("payment", order.marker, order.cart.total, self.clock.now())
            )
            try:
                sent = send(self._caller(), self.ledger, operation, args, now=self.clock.now())
            except Crash:
                found = self._resolve(self._restart(order.marker))
            else:
                if sent.status == "created":
                    self.report.payments += 1
                    return sent.object_id
                if sent.status == "refused":
                    self.clock.advance(1)
                    continue
                found = self._resolve(operation)
            if found is not None:
                self.report.payments += 1
                return found
        return None

    # --- наблюдение за оплатой -----------------------------------------------------------------

    def _watch(self, order: _Order) -> bool:
        """Покупатель платит, агент сам следит; «Оплачено» сверяется с правдой сервера."""
        assert order.payment_id is not None and order.arguments is not None  # noqa: S101 — платёж создан
        start = self.clock.now()
        pay_at = start + timedelta(seconds=self.rng.uniform(5, 90))
        policy, offset = self.shop.policy, self.shop.utc_offset_hours
        expected = Expected.of(order.payment_id, order.marker, order.arguments)
        watch = PaymentWatch(expected, start, policy, offset)
        payment = functools.partial(read_payment, self.client)
        receipts = functools.partial(read_receipts, self.client)
        paid = False
        if self.rng.random() < self.mix.cut:
            self._cut(order.cart)
        for _ in range(WATCH_STEPS):
            if not paid and self.clock.now() >= pay_at:
                self.simulator.pay(order.payment_id)
                paid = True
            for message in run_once(watch, self.clock.now(), payment, receipts):
                if message.kind == "money_received":
                    self.ledger.stock.sell(order.marker, self._goods(order.cart), self.clock.now())
                if message.kind == "offer_new_link":
                    self.ledger.stock.release(order.marker, "ЮKassa закрыла платёж", self.clock.now())
                if message.kind == "paid":
                    self.report.said_paid += 1
                    if not self.simulator.receipt_registered(order.payment_id):
                        self.report.problems.append(f"{order.marker}: «Оплачено» без чека")
            if watch.done:
                return watch.stage == "paid"
            target = watch.next_check(self.clock.now())
            if not paid:
                target = min(target, pay_at)
            self.clock.advance(max((target - self.clock.now()).total_seconds(), 1.0))
        self.report.problems.append(f"{order.marker}: наблюдение за оплатой не закончилось")
        return False

    # --- возврат -------------------------------------------------------------------------------

    def _approve(self, order: _Order, selection: Selection) -> Approval:
        """Двое одобряют возврат по карточке заказа; не собралось — одобрения нет, возврат откажет."""
        assert order.payment_id is not None  # noqa: S101 — возврат только по созданному платежу
        try:
            return approve(
                self.cabinet,
                self.ledger,
                order=order.marker,
                payment_id=order.payment_id,
                cart=order.cart,
                selection=selection,
                shop=self.shop,
                by=APPROVERS,
                now=self.clock.now(),
            )
        except RefundError as exc:
            self.report.problems.append(f"{order.marker}: одобрение не собрано — {exc.detail}")
            return Approval(APPROVERS)

    def _press(
        self, order: _Order, selection: Selection, approval: Approval, *, crash: bool = True
    ) -> RefundResult:
        """Нажатие «Вернуть»; бывает, процесс падает сразу после денежного вызова."""
        assert order.payment_id is not None  # noqa: S101 — возврат только по созданному платежу
        caller = self._caller() if crash else self.client
        try:
            return refund(
                caller,
                self.ledger,
                order=order.marker,
                payment_id=order.payment_id,
                cart=order.cart,
                selection=selection,
                customer=BUYER,
                shop=self.shop,
                reason="хаос-прогон",
                approval=approval,
                now=self.clock.now(),
            )
        except Crash:
            operation = self._restart(order.marker)
            return RefundResult(
                "searching", operation.intent.amount, "после перезапуска", operation=operation
            )

    def _refund(self, order: _Order, selection: Selection) -> None:
        double = self.rng.random() < self.mix.double_press
        for attempt in range(ATTEMPTS):
            approval = self._approve(order, selection)  # каждая попытка — новое одобрение
            result = self._press(order, selection, approval)
            if double and attempt == 0 and result.status in ("searching", "done"):
                second = self._press(order, selection, approval, crash=False)  # то же одобрение
                if second.status == "refused" and second.code in SECOND_PRESS_REFUSALS:
                    self.report.second_press_refused += 1
                else:
                    self.report.problems.append(f"{order.marker}: второе нажатие «Вернуть» — {second.status}")
            if result.status in ("searching", "owner") and result.operation is not None:
                if self._resolve(result.operation) is not None:
                    self.report.refunds += 1
                    return
            elif result.status == "done":
                self.report.refunds += 1
                return
            elif result.code in SECOND_PRESS_REFUSALS:
                return  # позиции уже вернули или возвращать нечего: деньги не двигались
            self.clock.advance(1)

    # --- неизвестный исход ---------------------------------------------------------------------

    def _restart(self, order: str) -> Operation:
        """Процесс поднялся заново: шлюз — из журнала, операция на «отправлено» ждёт поиска."""
        self.report.restarts += 1
        self.ledger = Ledger.restore(self.journal, self.clock.now)
        operation = self.ledger.of(order)[-1]
        if operation.state != "unknown":
            self.report.problems.append(f"{operation.key}: после перезапуска {operation.state}, а не unknown")
        return operation

    def _resolve(self, operation: Operation) -> str | None:
        """Поиск, пока список может отставать; не нашли — владелец решает по кабинету ЮKassa."""
        while operation.state == "unknown":  # окно задержки списка конечно: дальше решает владелец
            self.clock.advance(SEARCH_EVERY)
            settle(self.client, self.ledger, operation, now=self.clock.now())
        if operation.state == "ok":
            self.report.found_by_search += 1
            return operation.object_id
        return self._owner(operation) if operation.state == "escalated" else None

    def _owner(self, operation: Operation) -> str | None:
        """Владелец открывает кабинет ЮKassa: это наша операция — или её не было."""
        self.report.owner_decisions += 1
        found = self._cabinet(operation)
        if len(found) > 1:
            self.report.problems.append(f"{operation.key}: в кабинете несколько операций: {', '.join(found)}")
        choice = found[0] if found else None
        self.ledger.decide(operation, choice)
        return choice

    def _cabinet(self, operation: Operation) -> list[str]:
        intent = operation.intent
        claimed = {op.object_id for ops in self.ledger.operations.values() for op in ops if op.object_id}
        if intent.kind == "payment":
            rows = self.simulator.truth_payments()
            return [
                str(row["id"])
                for row in rows
                if intent.marker in str(row.get("description", "")) and row["id"] not in claimed
            ]
        return [
            str(row["id"])
            for row in self.simulator.truth_refunds()
            if row["payment_id"] == intent.payment_id
            and Decimal(str(row["amount"]["value"])) == intent.amount
            and row["id"] not in claimed
        ]

    def verify(self) -> None:
        self.report.problems += reconcile(self.simulator, self.ledger, self.journal, self.clock)
        self.report.faults = self.transport.counts
        short = self.report.short = len(self.ledger.stock.short())
        if short != self.report.cuts:
            # Резерв держит товар до денег: нехватка бывает, только когда остаток уменьшил владелец.
            self.report.problems.append(
                f"«оплачено, выдать нельзя»: {short}, а остаток владелец уменьшал {self.report.cuts} раз"
            )


def reconcile(simulator: McpSimulator, ledger: Ledger, journal: Journal, clock: FakeClock) -> list[str]:
    """Сверка шлюза с правдой сервера; пустой список — деньги сошлись до копейки и до операции."""
    problems: list[str] = []
    payments, refunds = simulator.truth_payments(), simulator.truth_refunds()
    operations = [op for ops in ledger.operations.values() for op in ops]
    claimed = Counter(op.object_id for op in operations if op.state == "ok")
    markers = (MARKER.search(str(row.get("description"))) for row in payments)
    per_order = Counter(match.group() for match in markers if match)
    problems += [f"{marker}: платежей на сервере {n}" for marker, n in per_order.items() if n > 1]
    problems += [
        f"{row['id']} на сервере: операций в журнале {claimed[row['id']]}"
        for row in [*payments, *refunds]
        if claimed[row["id"]] != 1
    ]
    positions: dict[str, list[str]] = defaultdict(list)
    for op in operations:
        if op.intent.kind == "refund" and op.state == "ok" and op.intent.payment_id:
            positions[op.intent.payment_id] += op.intent.positions
    problems += [
        f"{payment_id}: позиция возвращена дважды: {sorted(taken)}"
        for payment_id, taken in positions.items()
        if len(taken) != len(set(taken))
    ]
    refunded: dict[str, Decimal] = defaultdict(Decimal)
    for row in refunds:
        refunded[str(row["payment_id"])] += Decimal(str(row["amount"]["value"]))
    problems += [
        f"{row['id']}: возвратов больше платежа"
        for row in payments
        if refunded[str(row["id"])] > Decimal(str(row["amount"]["value"]))
    ]
    problems += [f"{op.key}: осталась открытой ({op.state})" for op in operations if op.state in OPEN_STATES]
    restored = Ledger.restore(journal, clock.now)
    live = {op.key: (op.state, op.object_id) for op in operations}
    again = {op.key: (op.state, op.object_id) for ops in restored.operations.values() for op in ops}
    if live != again:
        problems.append("шлюз, поднятый из журнала, не совпадает с живым")
    return problems + oversold(journal) + _stock_drift(ledger.stock, restored.stock)


def oversold(journal: Journal) -> list[str]:
    """Продано больше, чем владелец записал при пересчёте: по журналу, запись за записью."""
    counted: dict[str, int] = {}
    sold: Counter[str] = Counter()
    problems: list[str] = []
    for entry in journal.entries():
        if entry.kind == COUNTED:
            counted[entry.ref], sold[entry.ref] = int(entry.payload["stock"]), 0
        elif entry.kind == SOLD:
            for sku, qty in entry.payload["items"]:
                sold[sku] += qty
                if sku not in counted or sold[sku] > counted[sku]:
                    problems.append(f"{entry.ref}: продано {sold[sku]} шт. {sku} из {counted.get(sku)}")
    return problems


def _stock_drift(live: Stock, restored: Stock) -> list[str]:
    same = live.state() == restored.state()
    return [] if same else ["резервы и продажи, поднятые из журнала, не совпадают с живыми"]


def run_chaos(orders: int, seed: int, *, faults: Faults | None = None, mix: Mix | None = None) -> ChaosReport:
    """Проводит `orders` заказов при сбоях и сверяет итог с правдой сервера."""
    run = _Run(orders, seed, faults or Faults(), mix or Mix())
    for _ in range(orders):
        try:
            run.order()
        except GatewayError as exc:
            run.report.problems.append(f"шлюз остановил деньги: {exc}")
            break
    run.verify()
    return run.report


def render(report: ChaosReport) -> list[str]:
    faults = report.faults
    total = sum(count for kind, count in faults.items() if kind != "calls")
    lines = [
        f"Хаос-прогон: {report.orders} заказов, зерно {report.seed}.",
        f"Вызовов MCP: {faults['calls']}, сбоев: {total} — запрос не ушёл {faults['not_sent']}, "
        f"429 — {faults['throttled']}, 502 до выполнения — {faults['failed_before']}, "
        f"500 после выполнения — {faults['failed_after']}, ответ потерян — {faults['lost']}.",
        f"Платежей: {report.payments}; «Оплачено» после зарегистрированного чека: {report.said_paid}.",
        f"Товар: пересчётов остатка {report.restocks}; разобрали, пока покупатель подтверждал, — "
        f"{report.sold_out}; продали в зале, пока покупатель платил, — {report.cuts}; "
        f"«оплачено, выдать нельзя» — {report.short}.",
        f"Возвратов: {report.refunds}; "
        f"второе нажатие «Вернуть» получило отказ: {report.second_press_refused}.",
        f"Падений процесса сразу после денежного вызова: {report.restarts}; неясный исход разрешил поиск: "
        f"{report.found_by_search}; решил владелец по кабинету: {report.owner_decisions}.",
    ]
    if report.ok:
        lines.append(
            "Сверка с сервером: двойных платежей 0, лишних возвратов 0, позиций, возвращённых дважды, 0, "
            "«Оплачено» без чека 0, открытых операций 0, продано сверх остатка 0; шлюз и резервы из журнала "
            "совпали с живыми."
        )
    else:
        lines.append(f"Сверка с сервером: расхождений {len(report.problems)}:")
        lines += [f"  — {problem}" for problem in report.problems[:20]]
    return lines


def run_chaos_command(say: Say, *, orders: int, seed: int) -> int:
    """Хаос-прогон из командной строки: 0 — расхождений с сервером нет."""
    report = run_chaos(orders, seed)
    for line in render(report):
        say(line)
    return 0 if report.ok else 1

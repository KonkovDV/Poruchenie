"""Резерв товара на время оплаты: последний букет не оплатят двое.

Остаток в `catalog.csv` — сколько товара у магазина по словам владельца. Бот вычитает из него
свои продажи и резервы под платежи в пути:

    доступно = остаток − продано ботом из этого остатка − резервы других покупателей

Резерв ставится по нажатию «Подтверждаю», до создания платежа. Товара не хватает — платежа нет:
покупатель узнаёт, что товар закончился, ничего не списано. Резерв держится, пока ссылка может
принять деньги: отказ кассы и отмена платежа его снимают, деньги превращают в продажу. Без снятия
резерв живёт `HOLD` — 70 минут, как ожидание отмены у наблюдения за оплатой (`watch.CANCEL_WAIT`):
неоплаченный платёж ЮKassa закрывает примерно через 62 минуты. Кнопку «Подтверждаю» без оплаты
нажать может каждый — поэтому резерв ставится только под платёж, а не под карточку.

Продажа сверяется только с проданным: товар достаётся тому, кто заплатил раньше. Деньги пришли,
а товара уже нет (владелец уменьшил остаток, резерв истёк) — заказ «оплачен, выдать нельзя»:
продажа не записывается, владелец решает, замена это или возврат. Сам бот деньги не возвращает.

Продажи считаются от последнего пересчёта: число в каталоге — сколько можно продать на момент,
когда владелец его записал. Бот замечает новое число при первом резерве или продаже и начинает
отсчёт заново (запись `stock.counted`). Завезли столько же, сколько было утром, — число не
изменилось, и владелец говорит «пересчитано» командой `/restock` в чате сотрудников. Без этого бот
скорее недопродаст, чем продаст лишнее. Позиции без остатка в каталоге (пустой `stock`) не резервируются.

С журналом каждый шаг сначала записывается и только потом действует: резервы и продажи переживают
перезапуск (`Stock.restore`). Записи `stock.*` пишет только этот модуль.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from poruchenie.canonical import JsonValue
from poruchenie.journal import Journal
from poruchenie.shop import Product

HOLD = timedelta(minutes=70)  # не короче `watch.CANCEL_WAIT`: дольше ссылка денег не примет
PREFIX = "stock."  # записи журнала о резервах и продажах
HELD, RELEASED, SOLD, SHORT = PREFIX + "held", PREFIX + "released", PREFIX + "sold", PREFIX + "short"
COUNTED = PREFIX + "counted"  # владелец назвал остаток: продажи считаются от этой записи

Goods = Iterable[tuple[Product, int]]  # позиции заказа с карточками каталога, как их записал владелец


class StockError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Short:
    """Чего не хватило: позиция, сколько нужно и сколько осталось."""

    sku: str
    title: str
    need: int
    left: int


@dataclass(frozen=True)
class Hold:
    mandate: str
    items: tuple[tuple[str, int], ...]  # артикул и количество — только позиции с остатком
    until: datetime


def _tracked(goods: Goods) -> list[tuple[Product, int, int]]:
    """Позиции с остатком в каталоге: карточка, количество, остаток владельца; повторы сложены."""
    merged: dict[str, tuple[Product, int]] = {}
    for product, qty in goods:
        if qty <= 0:
            raise StockError("BAD_QTY", f"{product.sku}: количество {qty}")
        known = merged.get(product.sku)
        merged[product.sku] = (product, qty + (known[1] if known else 0))
    return [(product, qty, product.stock) for product, qty in merged.values() if product.stock is not None]


def _count(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise _broken(f"число {raw!r}")
    return raw


def _broken(detail: str) -> StockError:
    return StockError("JOURNAL_BROKEN", f"записи резерва в журнале не читаются: {detail}")


def _pairs(raw: Any, width: int) -> list[list[Any]]:
    if not isinstance(raw, list) or not all(isinstance(row, list) and len(row) == width for row in raw):
        raise _broken(f"ожидался список строк по {width} поля")
    return raw


@dataclass
class Stock:
    """Резервы под платежи в пути и продажи бота. Один на магазин: его делят все разговоры."""

    journal: Journal | None = None
    holds: dict[str, Hold] = field(default_factory=dict)
    counted: dict[str, int] = field(default_factory=dict)  # артикул → остаток владельца при пересчёте
    sold: dict[str, int] = field(default_factory=dict)  # артикул → продано ботом после пересчёта
    settled: dict[str, tuple[Short, ...]] = field(default_factory=dict)  # поручение → нехватка; () — продано

    def held(self, sku: str, now: datetime, *, besides: str = "") -> int:
        """Сколько штук держат резервы других поручений; истёкшие не держат."""
        return sum(
            qty
            for hold in self.holds.values()
            if hold.mandate != besides and now < hold.until
            for item, qty in hold.items
            if item == sku
        )

    def _free(self, sku: str, stock: int) -> int:
        """Остаток владельца минус продажи после пересчёта; новое число — пересчёт, продаж после него нет."""
        return stock - (self.sold.get(sku, 0) if self.counted.get(sku) == stock else 0)

    def _recount(
        self, tracked: list[tuple[Product, int, int]], now: datetime, *, every: bool = False
    ) -> None:
        """Владелец назвал новое число (или `every` — пересчитал всё): отсчёт продаж — заново, в журнале."""
        for product, _, stock in tracked:
            if every or self.counted.get(product.sku) != stock:
                self._record(COUNTED, product.sku, {"stock": stock}, now)
                self.counted[product.sku], self.sold[product.sku] = stock, 0

    def restock(self, products: Iterable[Product], now: datetime) -> dict[str, int]:
        """«Пересчитано»: числа каталога снова верны с этой минуты, даже если не изменились.

        Возвращает, сколько теперь можно купить, — с учётом резервов под платежи в пути.
        """
        tracked = [(product, 1, product.stock) for product in products if product.stock is not None]
        self._recount(tracked, now, every=True)
        return {product.sku: self.left(product, now) or 0 for product, _, _ in tracked}

    def left(self, product: Product, now: datetime, *, besides: str = "") -> int | None:
        """Сколько ещё можно купить; None — остаток магазин не ведёт. `besides` — свой резерв не вычитать."""
        if product.stock is None:
            return None
        return max(0, self._free(product.sku, product.stock) - self.held(product.sku, now, besides=besides))

    def hold(self, mandate: str, goods: Goods, now: datetime) -> tuple[Short, ...]:
        """Резерв под платёж поручения. Товара не хватает — резерва нет, вернётся, чего не хватило."""
        if mandate in self.settled:
            raise StockError("SETTLED", f"по поручению {mandate} деньги уже пришли: резервировать нечего")
        tracked = _tracked(goods)
        self._recount(tracked, now)
        short = tuple(
            Short(product.sku, product.title, qty, left)
            for product, qty, stock in tracked
            if (left := max(0, self._free(product.sku, stock) - self.held(product.sku, now, besides=mandate)))
            < qty
        )
        if short or not tracked:
            return short
        hold = Hold(mandate, tuple((product.sku, qty) for product, qty, _ in tracked), now + HOLD)
        items: list[JsonValue] = [[sku, qty] for sku, qty in hold.items]
        self._record(HELD, mandate, {"items": items, "until": hold.until.isoformat()}, now)
        self.holds[mandate] = hold
        return ()

    def release(self, mandate: str, reason: str, now: datetime) -> bool:
        """Платёж по поручению точно не случится: резерв снят. False — снимать было нечего."""
        if mandate not in self.holds:
            return False
        self._record(RELEASED, mandate, {"reason": reason}, now)
        del self.holds[mandate]
        return True

    def sell(self, mandate: str, goods: Goods, now: datetime) -> tuple[Short, ...]:
        """Деньги по поручению пришли: резерв — в продажу. Товара уже нет — продажи нет, вернётся нехватка.

        Повторный вызов по тому же поручению ничего не пишет и возвращает прежний итог.
        """
        if mandate in self.settled:
            return self.settled[mandate]
        tracked = _tracked(goods)
        if not tracked:
            return ()  # остаток этих позиций магазин не ведёт: ни продажи, ни записи
        self._recount(tracked, now)
        short = tuple(
            Short(product.sku, product.title, qty, max(0, free))
            for product, qty, stock in tracked
            if (free := self._free(product.sku, stock)) < qty
        )
        if short:
            rows: list[JsonValue] = [[s.sku, s.title, s.need, s.left] for s in short]
            self._record(SHORT, mandate, {"items": rows}, now)
        else:
            sold: list[JsonValue] = [[product.sku, qty] for product, qty, _ in tracked]
            self._record(SOLD, mandate, {"items": sold}, now)
            for product, qty, _ in tracked:
                self.sold[product.sku] = self.sold.get(product.sku, 0) + qty
        self.holds.pop(mandate, None)
        self.settled[mandate] = short
        return short

    def state(self) -> tuple[object, ...]:
        """Всё, что книга знает, без журнала: живая и поднятая из журнала обязаны совпасть."""
        return self.holds, self.counted, self.sold, self.settled

    def short(self) -> dict[str, tuple[Short, ...]]:
        """Заказы «оплачено, выдать нельзя»: поручение → чего не хватило."""
        return {mandate: short for mandate, short in self.settled.items() if short}

    def _record(self, kind: str, ref: str, payload: dict[str, JsonValue], now: datetime) -> None:
        """Шаг — сначала в журнал и на диск, потом в память; без журнала — только память."""
        if self.journal is None:
            return
        self.journal.append(kind, ref, payload, now=now)
        self.journal.commit()

    @classmethod
    def restore(cls, journal: Journal) -> Stock:
        """Резервы и продажи из журнала после перезапуска; журнал проверяет тот, кто его открыл."""
        stock = cls(journal=journal)
        for entry in journal.entries():
            if entry.kind.startswith(PREFIX):
                stock._replay(entry.kind, entry.ref, entry.payload)
        return stock

    def _replay(self, kind: str, ref: str, payload: Mapping[str, Any]) -> None:
        mandate = ref
        if kind == COUNTED:
            self.counted[ref], self.sold[ref] = _count(payload.get("stock")), 0
        elif kind == HELD:
            items = tuple((str(sku), int(qty)) for sku, qty in _pairs(payload.get("items"), 2))
            until = datetime.fromisoformat(str(payload.get("until")))
            self.holds[mandate] = Hold(mandate, items, until)
        elif kind == RELEASED:
            self.holds.pop(mandate, None)
        elif kind == SOLD:
            for sku, qty in _pairs(payload.get("items"), 2):
                self.sold[str(sku)] = self.sold.get(str(sku), 0) + _count(qty)
            self.holds.pop(mandate, None)
            self.settled[mandate] = ()
        elif kind == SHORT:
            rows = _pairs(payload.get("items"), 4)
            self.holds.pop(mandate, None)
            self.settled[mandate] = tuple(Short(str(s), str(t), int(n), int(left)) for s, t, n, left in rows)
        else:
            raise _broken(f"неизвестная запись {kind}")

    def view(
        self, catalog: Mapping[str, Product], clock: Callable[[], datetime], own: Callable[[], str]
    ) -> Available:
        """Каталог глазами покупателя: у каждой позиции остаток — сколько ещё можно купить."""
        return Available(catalog, self, clock, own)


class Available(Mapping[str, Product]):
    """Каталог, в котором остаток — доступное сейчас: продажи бота и чужие резервы вычтены.

    Считается при каждом обращении, поэтому подбор, корзина и проверка поручения видят чужой резерв
    сразу. `own` называет поручение этого разговора: свой резерв у себя не вычитается.
    """

    def __init__(
        self,
        catalog: Mapping[str, Product],
        stock: Stock,
        clock: Callable[[], datetime],
        own: Callable[[], str],
    ) -> None:
        self._catalog, self._stock, self._clock, self._own = catalog, stock, clock, own

    def __getitem__(self, sku: str) -> Product:
        product = self._catalog[sku]
        left = self._stock.left(product, self._clock(), besides=self._own())
        return product if left is None or left == product.stock else replace(product, stock=left)

    def __iter__(self) -> Iterator[str]:
        return iter(self._catalog)

    def __len__(self) -> int:
        return len(self._catalog)

    @property
    def owner(self) -> Mapping[str, Product]:
        """Каталог как его записал владелец: остатки без вычетов."""
        return self._catalog

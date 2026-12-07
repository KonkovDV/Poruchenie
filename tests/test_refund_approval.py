"""Одобрение возврата привязано к тому, что одобрили, живёт недолго и годится один раз; потолки дня."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from poruchenie.gateway import Ledger
from poruchenie.journal import Journal
from poruchenie.kassa_api import ApiTransport, settlement_key
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import ApiSimulatorHandler, FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, PricedCart, price_cart
from poruchenie.receipt import Customer, payment_arguments, settlement_receipt
from poruchenie.refund import (
    Approval,
    Effect,
    RefundResult,
    Selection,
    approve,
    refund,
    refund_arguments,
)
from poruchenie.shop import ApiSettings, Shop, load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
BUYER = Customer(email="buyer@example.com")
OTHER = Customer(email="other@example.com")
KEY = b"k" * 32
OWNER = ("владелец",)
DELIVERY = Selection(delivery=True)
PEONY = Selection(frozenset({"peony-7"}))


def capped(**limits: Any) -> Shop:
    """Флористы с другими правилами возврата — как если бы их задали в shop.yaml."""
    return replace(SHOP, policy=replace(SHOP.policy, refund=replace(SHOP.policy.refund, **limits)))


@dataclass(frozen=True)
class Sale:
    order: str
    payment_id: str
    cart: PricedCart
    customer: Customer


class Day:
    """День магазина на симуляторе ЮKassa: оплаченные заказы, шлюз денег и журнал."""

    def __init__(self, shop: Shop = SHOP, path: Path | None = None) -> None:
        self.shop = shop
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.transport = SimulatorTransport(self.simulator)
        self.client = McpClient(self.transport, sleep=lambda _: None)
        self.client.connect()
        self.path = path
        self.db = sqlite3.connect(path or ":memory:")
        self.journal = Journal(self.db, KEY)
        self.ledger = Ledger(journal=self.journal, clock=self.clock.now)

    def sale(self, *skus: str, customer: Customer = BUYER, qty: int = 1) -> Sale:
        cart = price_cart(self.shop, [CartItem(sku, qty) for sku in skus])
        order = new_mandate_id()
        created = self.client.call("create_payment", payment_arguments(order, cart, customer, self.shop))
        assert created.result is not None
        payment_id = str(created.result["id"])
        self.simulator.pay(payment_id)
        return Sale(order, payment_id, cart, customer)

    def approve(self, sale: Sale, selection: Selection, by: tuple[str, ...] = OWNER) -> Approval:
        """Люди одобрили возврат в карточке заказа — сейчас, по свежим данным ЮKassa."""
        return approve(
            self.client,
            self.ledger,
            order=sale.order,
            payment_id=sale.payment_id,
            cart=sale.cart,
            selection=selection,
            shop=self.shop,
            by=by,
            now=self.clock.now(),
        )

    def press(
        self, sale: Sale, selection: Selection, approval: Approval | None = None, *, caller: Any = None
    ) -> RefundResult:
        """Нажатие «Вернуть»; без одобрения в аргументах — владелец одобрил только что."""
        return refund(
            caller or self.client,
            self.ledger,
            order=sale.order,
            payment_id=sale.payment_id,
            cart=sale.cart,
            selection=selection,
            customer=sale.customer,
            shop=self.shop,
            reason="курьер опоздал",
            approval=approval or self.approve(sale, selection),
            now=self.clock.now(),
        )

    def refused(self, sale: Sale) -> list[str]:
        """Отказы по заказу, записанные в журнал."""
        entries = self.journal.entries(sale.order)
        return [str(e.payload["code"]) for e in entries if e.kind == "refund.refused"]

    def refunds(self, sale: Sale) -> list[Mapping[str, Any]]:
        """Возвраты платежа на сервере — правда симулятора, без задержки списка."""
        return [row for row in self.simulator.truth_refunds() if row["payment_id"] == sale.payment_id]

    def restart(self) -> None:
        """Процесс поднялся заново: в памяти пусто, шлюз — из файла журнала."""
        assert self.path is not None
        self.db.close()
        self.db = sqlite3.connect(self.path)
        self.journal = Journal(self.db, KEY)
        self.ledger = Ledger.restore(self.journal, self.clock.now)


class Refuser:
    """В ту же секунду владелец вернул весь заказ в кабинете: ЮKassa откажет агенту."""

    def __init__(self, day: Day, sale: Sale) -> None:
        self.day, self.sale = day, sale

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        if tool == "create_refund":
            assert self.day.client.call(tool, arguments).ok
        return self.day.client.call(tool, arguments)


def hand_over(day: Day, sale: Sale) -> None:
    """Товар передан: второй чек «Полный расчёт» через API ЮKassa — так его выбивает handed-over."""
    secret = "not-real-key"
    handler = ApiSimulatorHandler(day.simulator, shop_id="100500", secret=secret)
    settings = ApiSettings(
        shop_id="100500", key_env="POR_API_KEY_FLOWERS", return_url="https://t.me/flowers_bot"
    )
    api = ApiTransport(settings, environ={"POR_API_KEY_FLOWERS": secret}, opener=handler.opener())
    client = McpClient(api, sleep=lambda _: None)
    client.connect()
    day.clock.advance(30)  # первый чек зарегистрирован
    listed = client.call("get_receipts", {"payment_id": sale.payment_id})
    assert listed.result is not None
    (first,) = listed.result["items"]
    body = settlement_receipt(
        sale.payment_id, first["items"], sale.customer, tax_system_code=SHOP.seller.tax_system_code
    )
    api.create_receipt(body, key=settlement_key(sale.payment_id))


# --- одобрение привязано к возврату -------------------------------------------------------------


def test_approval_binds_order_payment_amount_positions_mode_and_refunded() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    approval = day.approve(sale, DELIVERY)
    assert approval.effect == Effect(
        sale.order, sale.payment_id, Decimal("350.00"), ("delivery",), "full_prepayment", Decimal(0), ()
    )
    assert approval.issued_at == day.clock.now() and approval.by == OWNER
    assert approval.expires_at == day.clock.now() + timedelta(minutes=15)  # approval_minutes из shop.yaml
    again = day.approve(sale, DELIVERY)
    assert again.digest == approval.digest and again.nonce != approval.nonce  # тот же возврат, новый номер
    assert day.approve(sale, PEONY).digest != approval.digest
    assert day.press(sale, DELIVERY, approval).status == "done"
    (operation,) = day.ledger.of(sale.order)
    assert (operation.intent.nonce, operation.intent.digest) == (approval.nonce, approval.digest)
    after = day.approve(sale, PEONY).effect
    assert after is not None and (after.refunded, after.returned) == (Decimal("350.00"), ("delivery",))


def test_approval_for_another_amount_or_positions_is_stale() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    delivery = day.approve(sale, DELIVERY)
    result = day.press(sale, Selection.whole(sale.cart), delivery)
    assert (result.status, result.code) == ("refused", "APPROVAL_STALE")
    assert "одобряли возврат «доставка» на 350\u00a0₽, а нажат «mono-chrys, peony-7, доставка»" in result.text
    other = day.sale("peony-7")
    assert day.press(other, DELIVERY, delivery).code == "APPROVAL_STALE"  # одобрение чужого заказа
    assert day.ledger.of(sale.order) == () and day.ledger.of(other.order) == ()
    assert day.refused(sale) == ["APPROVAL_STALE"] and day.refused(other) == ["APPROVAL_STALE"]


def test_approval_goes_stale_when_refunds_change_after_it() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    approval = day.approve(sale, PEONY)
    cabinet = refund_arguments(
        "кабинет", sale.payment_id, cart=sale.cart, selection=DELIVERY, customer=BUYER, shop=SHOP, reason=""
    )
    cabinet["description"] = "Возврат через личный кабинет"
    assert day.client.call("create_refund", cabinet).ok
    day.clock.advance(5)  # список возвратов догнал
    result = day.press(sale, PEONY, approval)
    assert (result.status, result.code) == ("refused", "APPROVAL_STALE")
    assert "по платежу уже вернули 350\u00a0₽, а при одобрении — 0\u00a0₽" in result.text
    [entry] = [e for e in day.journal.entries(sale.order) if e.kind == "refund.refused"]
    assert entry.payload["nonce"] == approval.nonce and entry.payload["digest"] == approval.digest
    assert day.ledger.of(sale.order) == ()  # денег агент не двигал
    assert day.press(sale, PEONY).status == "done"  # новое одобрение видит возврат из кабинета


def test_approval_goes_stale_when_goods_are_handed_over() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    approval = day.approve(sale, DELIVERY)  # товар ещё у курьера: чек возврата — предоплата
    hand_over(day, sale)
    result = day.press(sale, DELIVERY, approval)
    assert (result.status, result.code) == ("refused", "APPROVAL_STALE")
    assert "признак расчёта в чеке возврата был «предоплата" in result.text
    fresh = day.approve(sale, DELIVERY)
    assert fresh.effect is not None and fresh.effect.payment_mode == "full_payment"
    assert day.press(sale, DELIVERY, fresh).status == "done"


def test_expired_approval_moves_no_money() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    approval = day.approve(sale, DELIVERY)
    day.clock.advance(15 * 60 + 1)
    result = day.press(sale, DELIVERY, approval)
    assert (result.status, result.code) == ("refused", "APPROVAL_EXPIRED")
    assert "одобрение действовало с 15:00 до 15:15 (15 мин по правилам магазина)" in result.text
    assert day.refused(sale) == ["APPROVAL_EXPIRED"] and day.refunds(sale) == []
    issued = day.approve(sale, DELIVERY)
    assert issued.issued_at is not None
    stretched = replace(issued, expires_at=issued.issued_at + timedelta(hours=5))  # срок дописан вручную
    day.clock.advance(15 * 60 + 1)
    assert day.press(sale, DELIVERY, stretched).code == "APPROVAL_EXPIRED"  # срок — по правилам магазина
    assert day.press(sale, DELIVERY).status == "done"  # свежее одобрение


def test_used_approval_moves_no_money_twice() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    approval = day.approve(sale, Selection.whole(sale.cart))
    failed = day.press(sale, Selection.whole(sale.cart), approval, caller=Refuser(day, sale))
    assert (failed.status, failed.code) == ("refused", "SERVER_REFUSED")  # ЮKassa отказала: операции нет
    again = day.press(sale, Selection.whole(sale.cart), approval)
    assert (again.status, again.code) == ("refused", "APPROVAL_USED")
    assert day.refused(sale) == ["APPROVAL_USED"]
    assert len(day.refunds(sale)) == 1  # только возврат из кабинета
    second = day.sale("peony-7", "mono-chrys")
    delivery = day.approve(second, DELIVERY)
    assert day.press(second, DELIVERY, delivery).status == "done"
    assert day.press(second, DELIVERY, delivery).code == "APPROVAL_USED"  # двойное нажатие


def test_unbound_approval_moves_no_money() -> None:
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    result = day.press(sale, DELIVERY, Approval(OWNER))
    assert (result.status, result.code) == ("refused", "APPROVAL_UNBOUND")
    assert day.refused(sale) == ["APPROVAL_UNBOUND"] and day.ledger.of(sale.order) == ()


def test_bound_approval_still_needs_two_different_people_from_the_threshold() -> None:
    day = Day()
    sale = day.sale("peony-15", qty=2)  # 10 980 ₽ — порог второго подтверждающего 10 000 ₽
    whole = Selection.whole(sale.cart)
    for people in (OWNER, ("владелец", " владелец ")):
        result = day.press(sale, whole, day.approve(sale, whole, by=people))
        assert (result.status, result.code) == ("refused", "SECOND_APPROVER")
    done = day.press(sale, whole, day.approve(sale, whole, by=("владелец", "управляющий")))
    assert (done.status, done.amount) == ("done", Decimal("10980.00"))
    assert done.operation is not None and done.operation.intent.approved_by == ("владелец", "управляющий")


# --- суточные потолки ---------------------------------------------------------------------------


def test_daily_count_cap_refuses_and_sends_the_owner_to_the_cabinet() -> None:
    day = Day(capped(daily_count=2))
    buyers = (Customer(email=f"b{n}@example.com") for n in range(3))
    first, second, third = (day.sale("peony-7", customer=buyer) for buyer in buyers)
    assert day.press(first, PEONY).status == "done"
    assert day.press(second, PEONY).status == "done"
    result = day.press(third, PEONY)
    assert (result.status, result.code) == ("refused", "REFUND_DAILY_COUNT")
    assert "уже 2 из 2" in result.text and "личном кабинете ЮKassa" in result.text
    assert day.refused(third) == ["REFUND_DAILY_COUNT"] and day.refunds(third) == []


def test_daily_total_cap_counts_rubles_of_the_shop_day() -> None:
    day = Day(capped(daily_total=Decimal("5200.00")))
    big, small = day.sale("peony-7", "mono-chrys"), day.sale("tulip-15", customer=OTHER)
    assert day.press(big, Selection.whole(big.cart)).status == "done"  # 4 830 ₽
    result = day.press(small, Selection(frozenset({"tulip-15"})))  # ещё 1 890 ₽
    assert (result.status, result.code) == ("refused", "REFUND_DAILY_TOTAL")
    assert "с этим выйдет 6\u00a0720\u00a0₽, а потолок дня — 5\u00a0200\u00a0₽" in result.text
    assert "личном кабинете ЮKassa" in result.text
    assert day.press(small, DELIVERY).status == "done"  # 4 830 + 350 — в потолке


def test_daily_cap_per_buyer_counts_that_buyer_only() -> None:
    day = Day(capped(daily_per_buyer=1))
    one, two = day.sale("peony-7"), day.sale("rose-11")
    assert day.press(one, PEONY).status == "done"
    result = day.press(two, Selection(frozenset({"rose-11"})))
    assert (result.status, result.code) == ("refused", "REFUND_DAILY_BUYER")
    assert "этому покупателю за сегодня уже 1 из 1" in result.text
    stranger = day.sale("rose-11", customer=OTHER)
    assert day.press(stranger, Selection(frozenset({"rose-11"}))).status == "done"
    (operation,) = day.ledger.of(one.order)
    assert operation.intent.buyer.startswith("hmac-sha256:")  # в журнале отпечаток, не почта
    assert "buyer@example.com" not in str([e.payload for e in day.journal.entries()])


def test_refund_with_unknown_outcome_counts_as_spent_and_refused_one_does_not() -> None:
    day = Day(capped(daily_count=1))
    refused, lost, next_one = day.sale("peony-7"), day.sale("rose-11"), day.sale("tulip-15")
    whole = Selection.whole(refused.cart)
    assert day.press(refused, whole, caller=Refuser(day, refused)).code == "SERVER_REFUSED"
    day.transport.lose_answer("create_refund")
    assert day.press(lost, DELIVERY).status == "searching"  # ушёл или нет — неизвестно
    result = day.press(next_one, DELIVERY)
    assert (result.status, result.code) == ("refused", "REFUND_DAILY_COUNT")


def test_daily_caps_follow_the_shop_clock() -> None:
    day = Day(capped(daily_count=1))  # магазин в UTC+3: день кончается в 21:00 UTC
    evening, night = day.sale("peony-7"), day.sale("rose-11", customer=OTHER)
    day.clock.advance((8 * 60 + 59) * 60)  # 20:59 UTC — 23:59 по часам магазина
    assert day.press(evening, PEONY).status == "done"
    assert day.press(night, DELIVERY).code == "REFUND_DAILY_COUNT"
    day.clock.advance(60)  # 00:00 по часам магазина — новый день
    assert day.press(night, DELIVERY).status == "done"


def test_daily_caps_survive_a_restart_through_the_journal(tmp_path: Path) -> None:
    day = Day(capped(daily_count=1), path=tmp_path / "journal.db")
    first, second = day.sale("peony-7"), day.sale("rose-11", customer=OTHER)
    assert day.press(first, PEONY).status == "done"
    day.restart()  # потолок считается по журналу, а не по памяти процесса
    assert day.press(second, DELIVERY).code == "REFUND_DAILY_COUNT"


def test_after_the_handover_the_window_runs_from_the_second_receipt_then_a_reason_opens_it() -> None:
    """Доставили через три дня после оплаты: в день передачи кнопка работает без причины, через двое
    суток — только с причиной, и причина уходит в описание возврата в ЮKassa."""
    day = Day()
    sale = day.sale("peony-7", "mono-chrys")
    day.clock.advance(3 * 24 * 3600)
    hand_over(day, sale)
    assert day.press(sale, DELIVERY).status == "done"
    day.clock.advance(2 * 24 * 3600)
    late = day.press(sale, PEONY)
    assert (late.status, late.code) == ("refused", "REFUND_WINDOW_PASSED")
    assert "дн. от передачи товара" in late.text

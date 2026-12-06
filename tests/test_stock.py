"""Резерв товара на время оплаты: последний букет не оплатят двое, «оплачено, выдать нельзя» — к владельцу."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from poruchenie.demo_dialog import ORDER_PHRASES
from poruchenie.dialog import CONFIRM, Dialog
from poruchenie.gateway import GatewayError, Ledger
from poruchenie.journal import Journal
from poruchenie.mcp import Caller, McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.shop import Shop, load_shop
from poruchenie.stock import HOLD, Short, Stock
from poruchenie.watch import CANCEL_WAIT, EXPIRED_FACT

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
PEONY = replace(SHOP.catalog["peony-7"], stock=1)
CARD = SHOP.catalog["card-text"]  # открытку магазин печатает сам: остатка у неё нет
NO_BUDGET = ("букет из 7 розовых пионов к утру", ORDER_PHRASES[1])


def _journal() -> Journal:
    return Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))


def _last_bouquet(stock: int = 1) -> Shop:
    peony = replace(SHOP.catalog["peony-7"], stock=stock)
    return replace(SHOP, catalog={**SHOP.catalog, "peony-7": peony})


# --- книга резервов ---------------------------------------------------------------------------


def test_the_last_bouquet_is_held_for_one_payment_only() -> None:
    stock = Stock()
    assert stock.hold("M-A", [(PEONY, 1)], NOW) == ()
    assert stock.hold("M-B", [(PEONY, 1)], NOW) == (Short("peony-7", PEONY.title, 1, 0),)
    assert stock.left(PEONY, NOW) == 0
    assert stock.left(PEONY, NOW, besides="M-A") == 1  # свой резерв у себя не вычитается


def test_a_closed_link_frees_the_bouquet() -> None:
    stock = Stock()
    stock.hold("M-A", [(PEONY, 1)], NOW)
    assert stock.release("M-A", "ЮKassa закрыла платёж без оплаты", NOW)
    assert not stock.release("M-A", "второй раз", NOW)  # снимать уже нечего
    assert stock.hold("M-B", [(PEONY, 1)], NOW) == ()


def test_an_unpaid_hold_ends_no_sooner_than_the_link_can_take_money() -> None:
    assert HOLD >= CANCEL_WAIT
    stock = Stock()
    stock.hold("M-A", [(PEONY, 1)], NOW)
    assert stock.hold("M-B", [(PEONY, 1)], NOW + HOLD - timedelta(seconds=1)) != ()
    assert stock.hold("M-B", [(PEONY, 1)], NOW + HOLD) == ()


def test_money_turns_the_hold_into_a_sale_that_outlives_the_link() -> None:
    stock = Stock()
    stock.hold("M-A", [(PEONY, 1)], NOW)
    assert stock.sell("M-A", [(PEONY, 1)], NOW) == ()
    later = NOW + 2 * HOLD
    assert stock.left(PEONY, later) == 0
    assert stock.hold("M-B", [(PEONY, 1)], later) == (Short("peony-7", PEONY.title, 1, 0),)


def test_money_after_the_goods_left_is_short_and_sells_nothing() -> None:
    stock = Stock()
    stock.hold("M-A", [(PEONY, 1)], NOW)
    late = NOW + HOLD + timedelta(minutes=1)  # резерв первого истёк, букет забрал второй
    assert stock.hold("M-B", [(PEONY, 1)], late) == ()
    assert stock.sell("M-B", [(PEONY, 1)], late) == ()
    short = stock.sell("M-A", [(PEONY, 1)], late)
    assert short == (Short("peony-7", PEONY.title, 1, 0),)
    assert stock.sold == {"peony-7": 1}
    assert stock.short() == {"M-A": short}
    assert stock.sell("M-A", [(PEONY, 1)], late) == short  # повтор возвращает тот же итог


def test_when_the_owner_cuts_the_stock_the_goods_go_to_who_paid_first() -> None:
    two = replace(PEONY, stock=2)
    stock = Stock()
    assert stock.hold("M-A", [(two, 1)], NOW) == ()
    assert stock.hold("M-B", [(two, 1)], NOW) == ()
    one = replace(PEONY, stock=1)  # владелец продал букет в зале и записал новое число
    assert stock.sell("M-B", [(one, 1)], NOW) == ()
    assert stock.sell("M-A", [(one, 1)], NOW) == (Short("peony-7", PEONY.title, 1, 0),)


def test_a_new_owner_number_starts_a_new_count() -> None:
    three, five = replace(PEONY, stock=3), replace(PEONY, stock=5)
    stock = Stock()
    stock.hold("M-A", [(three, 2)], NOW)
    stock.sell("M-A", [(three, 2)], NOW)
    assert stock.left(three, NOW) == 1
    assert stock.left(five, NOW) == 5  # завезли: новое число — новый отсчёт
    stock.hold("M-B", [(five, 1)], NOW)
    stock.sell("M-B", [(five, 1)], NOW)
    assert stock.left(five, NOW) == 4
    assert stock.left(three, NOW) == 3  # число снова другое — и отсчёт снова новый


def test_restock_says_the_same_number_is_true_again() -> None:
    journal = _journal()
    three = replace(PEONY, stock=3)
    stock = Stock(journal=journal)
    stock.hold("M-A", [(three, 2)], NOW)
    stock.sell("M-A", [(three, 2)], NOW)
    stock.hold("M-B", [(three, 1)], NOW)  # платёж в пути: резерв переживает пересчёт
    assert stock.left(three, NOW) == 0
    assert stock.restock([three, CARD], NOW) == {"peony-7": 2}  # утром снова три, один ждёт оплаты
    assert [e.kind for e in journal.entries()].count("stock.counted") == 2


def test_goods_without_stock_in_the_catalog_are_not_held() -> None:
    journal = _journal()
    stock = Stock(journal=journal)
    assert CARD.stock is None
    assert stock.hold("M-A", [(CARD, 3)], NOW) == ()
    assert stock.sell("M-A", [(CARD, 3)], NOW) == ()
    assert list(journal.entries()) == []
    assert stock.state() == Stock.restore(journal).state() == ({}, {}, {}, {})  # в памяти — только журнал


def test_repeated_positions_are_held_together() -> None:
    stock = Stock()
    two = replace(PEONY, stock=2)
    assert stock.hold("M-A", [(two, 1), (two, 2)], NOW) == (Short("peony-7", PEONY.title, 3, 2),)


def test_holds_and_sales_survive_a_restart() -> None:
    journal, clock = _journal(), FakeClock()
    ledger = Ledger(journal=journal, clock=clock.now)
    two = replace(PEONY, stock=2)
    ledger.stock.hold("M-A", [(two, 1)], NOW)
    ledger.stock.hold("M-B", [(two, 1)], NOW)
    ledger.stock.sell("M-A", [(two, 1)], NOW)
    ledger.stock.release("M-B", "касса не приняла платёж", NOW)
    ledger.stock.hold("M-C", [(two, 1)], NOW)
    ledger.stock.sell("M-E", [(CARD, 1)], NOW)  # открытка без остатка: в книге её нет
    restored = Ledger.restore(journal, clock.now).stock
    assert restored.state() == ledger.stock.state()
    assert restored.sold == {"peony-7": 1}
    assert restored.settled == {"M-A": ()}
    assert restored.hold("M-D", [(two, 1)], NOW) == (Short("peony-7", PEONY.title, 1, 0),)
    kinds = [e.kind for e in journal.entries()]
    assert kinds == [
        "stock.counted",
        "stock.held",
        "stock.held",
        "stock.sold",
        "stock.released",
        "stock.held",
    ]
    assert restored.counted == {"peony-7": 2}


def test_only_the_stock_book_writes_its_records() -> None:
    ledger = Ledger(journal=_journal(), clock=FakeClock().now)
    with pytest.raises(GatewayError) as caught:
        ledger.note("stock.sold", "M-A", {"items": [["peony-7", 1, 1]]})
    assert caught.value.code == "BAD_KIND"


def test_a_broken_stock_record_stops_the_money() -> None:
    journal, clock = _journal(), FakeClock()
    journal.append("stock.held", "M-A", {"items": "peony-7"}, now=NOW)
    journal.commit()
    with pytest.raises(GatewayError) as caught:
        Ledger.restore(journal, clock.now)
    assert caught.value.code == "JOURNAL_BROKEN"


# --- разговоры двух покупателей ----------------------------------------------------------------


class Shop2:
    """Один магазин, одна касса, один журнал — и два покупателя в разных чатах."""

    def __init__(self, shop: Shop, *, payment_ttl: timedelta | None = None) -> None:
        self.clock = FakeClock()
        self.simulator = (
            McpSimulator(self.clock)
            if payment_ttl is None
            else McpSimulator(self.clock, payment_ttl=payment_ttl)
        )
        self.client = McpClient(SimulatorTransport(self.simulator), sleep=lambda _: None)
        self.client.connect()
        self.journal = _journal()
        self.ledger = Ledger(journal=self.journal, clock=self.clock.now)
        self.shop = shop

    def buyer(
        self, chat: int, caller: Caller | None = None, phrases: tuple[str, ...] = ORDER_PHRASES
    ) -> Dialog:
        dialog = Dialog(
            self.shop,
            buyer=f"tg:{chat}",
            channel="telegram",
            journal=self.journal,
            clock=self.clock.now,
            caller=caller or self.client,
            ledger=self.ledger,
        )
        for text in phrases:
            dialog.hear(text)
        assert dialog.mandate is not None and dialog.mandate.status == "issued"
        return dialog

    def kinds(self) -> list[str]:
        return [entry.kind for entry in self.journal.entries()]


def test_two_buyers_on_the_last_bouquet_only_one_gets_a_payment() -> None:
    both = Shop2(_last_bouquet())
    first, second = both.buyer(1), both.buyer(2)  # обе карточки показаны: остаток 1 до «Подтверждаю»
    assert first.press(CONFIRM).text.startswith("Ссылка на оплату")
    late = second.press(CONFIRM)
    assert late.by == "code" and late.buttons == ()
    assert late.text.startswith(
        "Пока вы подтверждали, товар разобрали: «Букет из 7 розовых пионов» — не осталось ни одного. "
        "Платёж не создан, ничего не списано."
    )
    assert len(both.simulator.truth_payments()) == 1
    assert second.mandate is None and second.cart is None and second.payment_id is None
    assert both.kinds().count("stock.held") == 1 and "cart.sold_out" in both.kinds()
    again = second.press(CONFIRM)  # старая кнопка ничего не создаст
    assert again.text.startswith("Подтверждать пока нечего")
    assert len(both.simulator.truth_payments()) == 1


def test_the_held_bouquet_is_not_offered_to_the_next_buyer() -> None:
    both = Shop2(_last_bouquet())
    both.buyer(1).press(CONFIRM)
    third = Dialog(
        both.shop,
        buyer="tg:3",
        channel="telegram",
        clock=both.clock.now,
        caller=both.client,
        ledger=both.ledger,
    )
    assert third.shop.catalog["peony-7"].stock == 0
    reply = third.hear(ORDER_PHRASES[0])
    assert "Букет из 7 розовых пионов" not in reply.text


def test_a_sold_out_reply_offers_what_is_left_of_the_same_kind() -> None:
    both = Shop2(_last_bouquet())
    first, second = both.buyer(1, phrases=NO_BUDGET), both.buyer(2, phrases=NO_BUDGET)
    first.press(CONFIRM)
    late = second.press(CONFIRM)
    assert late.text.endswith("Из похожего в наличии: «Букет из 15 пионов» — 5\u00a0490\u00a0₽.")


def test_a_closed_link_gives_the_bouquet_to_the_next_buyer() -> None:
    both = Shop2(_last_bouquet())
    first, second = both.buyer(1), both.buyer(2)
    assert first.press(CONFIRM).text.startswith("Ссылка на оплату")
    both.clock.advance(62 * 60)  # ЮKassa закрыла неоплаченную ссылку
    renewed = first.relink(EXPIRED_FACT)
    assert renewed is not None and renewed.buttons == (CONFIRM,)
    assert "stock.released" in both.kinds()
    assert second.press(CONFIRM).text.startswith("Срок подтверждения прошёл")  # за час кнопка устарела
    assert second.press(CONFIRM).text.startswith("Ссылка на оплату")  # букет ушёл тому, кто нажал раньше
    assert first.press(CONFIRM).text.startswith("Пока вы подтверждали, товар разобрали")


def test_money_without_goods_goes_to_the_owner_and_nothing_is_refunded() -> None:
    both = Shop2(_last_bouquet(), payment_ttl=timedelta(hours=3))  # ссылка живёт дольше резерва
    first = both.buyer(1)
    first.press(CONFIRM)
    both.clock.advance((HOLD + timedelta(minutes=1)).total_seconds())  # резерв первого истёк
    second = both.buyer(2)
    second.press(CONFIRM)
    assert second.payment_id is not None and first.payment_id is not None
    both.simulator.pay(second.payment_id)
    assert second.money_received() is None
    both.simulator.pay(first.payment_id)  # первый заплатил по ссылке, которая ещё принимала деньги
    shortfall = first.money_received()
    assert shortfall is not None
    assert shortfall.buyer.startswith("Пока вы платили, товар разобрали: «Букет из 7 розовых пионов»")
    assert "предложит замену или вернёт деньги" in shortfall.buyer
    assert first.mandate is not None and first.mandate.id in shortfall.owner
    assert "бот деньги сам не возвращал" in shortfall.owner
    assert both.simulator.truth_refunds() == []
    assert both.ledger.stock.sold == {"peony-7": 1}
    assert first.money_received() is None  # второй раз не пишет и не тревожит
    first.mark_paid()
    assert both.kinds().count("stock.short") == 1 and both.kinds().count("order.unfulfillable") == 1


class RefuseFirstPayment:
    """Касса: первый платёж не принят — запрос не ушёл, операции точно нет."""

    def __init__(self, client: McpClient) -> None:
        self.client, self.refused = client, False

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        if tool == "create_payment" and not self.refused:
            self.refused = True
            return Outcome("not_sent", tool)
        return self.client.call(tool, arguments)


def test_a_refused_payment_releases_the_bouquet() -> None:
    both = Shop2(_last_bouquet())
    first, second = both.buyer(1, RefuseFirstPayment(both.client)), both.buyer(2)
    refused = first.press(CONFIRM)
    assert refused.text.startswith("Касса не приняла платёж — деньги не списаны.")
    assert "stock.released" in both.kinds()
    assert second.press(CONFIRM).text.startswith("Ссылка на оплату")

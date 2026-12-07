"""Возврат по кнопке владельца: через шлюз денег, по позициям заказа и без лишнего рубля."""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from poruchenie.gateway import GatewayError, Intent, Ledger, resolve
from poruchenie.journal import Journal
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, payment_arguments, receipt_total
from poruchenie.refund import (
    DESCRIPTION_LIMIT,
    Approval,
    RefundError,
    RefundResult,
    Selection,
    approve,
    check_policy,
    follow_up,
    order_card,
    refund,
    refund_amount,
    refund_arguments,
    refundable,
)
from poruchenie.shop import RefundPolicy, load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
BUYER = Customer(email="buyer@example.com")
DELIVERY = Decimal("350.00")
OWNER = Approval(("владелец",))


class Stand:
    """Заказ «пионы + хризантемы с доставкой» на 4 830 ₽ и платёж по нему в симуляторе сервера."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.transport = SimulatorTransport(self.simulator)
        self.client = McpClient(self.transport, sleep=lambda _: None)
        self.client.connect()
        self.cart = price_cart(SHOP, [CartItem("peony-7", 1), CartItem("mono-chrys", 1)])
        self.order = new_mandate_id()
        self.ledger = Ledger()
        created = self.client.call("create_payment", payment_arguments(self.order, self.cart, BUYER, SHOP))
        assert created.result is not None
        self.payment_id = str(created.result["id"])

    def pay(self) -> None:
        self.simulator.pay(self.payment_id)

    def press(
        self, selection: Selection, *, proposed: Decimal | None = None, caller: Any = None
    ) -> RefundResult:
        return refund(
            caller or self.client,
            self.ledger,
            order=self.order,
            payment_id=self.payment_id,
            cart=self.cart,
            selection=selection,
            customer=BUYER,
            shop=SHOP,
            reason="курьер опоздал",
            approval=self.approval(selection),
            now=self.clock.now(),
            proposed=proposed,
        )

    def approval(self, selection: Selection, late_reason: str = "") -> Approval:
        """Владелец одобрил ровно этот возврат по карточке заказа — сейчас, по свежим данным ЮKassa."""
        try:
            return approve(
                self.client,
                self.ledger,
                order=self.order,
                payment_id=self.payment_id,
                cart=self.cart,
                selection=selection,
                shop=SHOP,
                by=OWNER.by,
                now=self.clock.now(),
                late_reason=late_reason,
            )
        except RefundError:
            return OWNER  # пустой или чужой выбор не одобрить: отказ назовёт сам возврат, до вызовов

    def refunds(self) -> list[Mapping[str, Any]]:
        """Все возвраты платежа на сервере — после задержки списка."""
        self.clock.advance(5)
        listing = self.client.call("get_refunds", {"payment_id": self.payment_id})
        return list((listing.result or {}).get("items") or [])


class CabinetRace:
    """В ту же секунду владелец вернул те же деньги в кабинете: сервер откажет агенту."""

    def __init__(self, stand: Stand) -> None:
        self.stand = stand

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        if tool == "create_refund":
            assert self.stand.client.call(tool, arguments).ok  # возврат из кабинета
        return self.stand.client.call(tool, arguments)


def test_whole_order_is_refunded_once_with_a_receipt_from_its_positions() -> None:
    stand = Stand()
    stand.pay()
    result = stand.press(Selection.whole(stand.cart))
    assert (result.status, result.amount) == ("done", stand.cart.total)
    assert result.operation is not None and result.operation.state == "ok"
    rows = stand.refunds()
    assert [row["id"] for row in rows] == [result.refund_id]
    assert rows[0]["amount"]["value"] == "4830.00"


def test_partial_refund_is_counted_from_positions_and_the_rest_stays_refundable() -> None:
    stand = Stand()
    stand.pay()
    first = stand.press(Selection(frozenset({"mono-chrys"}), delivery=True))
    assert (first.status, first.amount) == ("done", Decimal("1490.00") + DELIVERY)
    stand.clock.advance(60)
    second = stand.press(Selection(frozenset({"peony-7"})))
    assert (second.status, second.amount) == ("done", Decimal("2990.00"))
    stand.clock.advance(60)
    again = stand.press(Selection.whole(stand.cart))
    assert (again.status, again.code) == ("refused", "ALREADY_REFUNDED")
    total = sum((Decimal(row["amount"]["value"]) for row in stand.refunds()), start=Decimal(0))
    assert total == stand.cart.total


def test_lost_refund_answer_is_found_by_search_and_second_press_is_refused() -> None:
    stand = Stand()
    stand.pay()
    stand.transport.lose_answer("create_refund")
    first = stand.press(Selection.whole(stand.cart))
    assert first.status == "searching"  # сервер возврат создал, ответ потерян, список ещё отстаёт
    second = stand.press(Selection.whole(stand.cart))
    assert (second.status, second.code) == ("refused", "ORDER_BUSY")
    assert first.operation is not None
    stand.clock.advance(5)
    found = follow_up(stand.client, stand.ledger, first.operation, now=stand.clock.now())
    rows = stand.refunds()
    assert (found.status, found.refund_id) == ("done", rows[0]["id"])
    assert len(rows) == 1  # второго возврата нет


def test_amount_proposed_by_the_model_or_chat_is_rejected() -> None:
    stand = Stand()
    stand.pay()
    result = stand.press(Selection.whole(stand.cart), proposed=Decimal("5000.00"))
    assert (result.status, result.code) == ("refused", "AMOUNT_MISMATCH")
    assert stand.ledger.of(stand.order) == ()
    assert stand.refunds() == []


def test_unpaid_order_is_not_refunded() -> None:
    stand = Stand()
    result = stand.press(Selection.whole(stand.cart))
    assert (result.status, result.code) == ("refused", "NOT_PAID")
    assert stand.ledger.of(stand.order) == ()


def test_refund_made_in_the_cabinet_lowers_what_is_left() -> None:
    stand = Stand()
    stand.pay()
    cabinet = refund_arguments(
        "кабинет",
        stand.payment_id,
        cart=stand.cart,
        selection=Selection(delivery=True),
        customer=BUYER,
        shop=SHOP,
        reason="",
    )
    cabinet["description"] = "Возврат через личный кабинет"  # не наш формат: позиций в нём нет
    assert stand.client.call("create_refund", cabinet).ok
    stand.clock.advance(5)
    result = stand.press(Selection.whole(stand.cart))
    assert (result.status, result.code) == ("refused", "OVER_REFUND")
    assert "4\u00a0480\u00a0₽" in result.text
    goods = stand.press(Selection(frozenset({"peony-7", "mono-chrys"})))
    assert (goods.status, goods.amount) == ("done", Decimal("4480.00"))


def test_server_refusal_frees_the_order_and_sends_nothing_twice() -> None:
    stand = Stand()
    stand.pay()
    result = stand.press(Selection.whole(stand.cart), caller=CabinetRace(stand))
    assert (result.status, result.code) == ("refused", "SERVER_REFUSED")
    assert "ЮKassa не оформила возврат" in result.text
    assert result.operation is not None and result.operation.state == "failed"
    assert not stand.ledger.busy(stand.order)
    assert len(stand.refunds()) == 1  # только возврат из кабинета


def test_empty_or_foreign_selection_is_refused_before_any_call() -> None:
    stand = Stand()
    stand.pay()
    assert stand.press(Selection()).code == "EMPTY"
    assert stand.press(Selection(frozenset({"rose-11"}))).code == "UNKNOWN_POSITION"
    assert stand.ledger.of(stand.order) == ()


def test_refund_receipt_holds_only_the_chosen_positions() -> None:
    stand = Stand()
    selection = Selection(frozenset({"mono-chrys"}), delivery=True)
    args = refund_arguments(
        stand.order,
        stand.payment_id,
        cart=stand.cart,
        selection=selection,
        customer=BUYER,
        shop=SHOP,
        reason="х" * 400,
    )
    receipt = args["receipt"]
    assert isinstance(receipt, dict) and isinstance(receipt["items"], list)
    assert len(receipt["items"]) == 2
    assert receipt_total(receipt) == refund_amount(stand.cart, selection) == Decimal("1840.00")
    assert len(str(args["description"])) == DESCRIPTION_LIMIT


def test_remainder_counts_own_refunds_in_flight_and_skips_canceled_and_failed() -> None:
    stand = Stand()
    now = stand.clock.now()
    payment = {"id": "pay-1", "amount": {"value": "4830.00"}}
    listed = [
        {"id": "r-1", "payment_id": "pay-1", "status": "succeeded", "amount": {"value": "350.00"}},
        {"id": "r-2", "payment_id": "pay-1", "status": "canceled", "amount": {"value": "1000.00"}},
        {"id": "r-x", "payment_id": "pay-2", "status": "succeeded", "amount": {"value": "999.00"}},
    ]
    ledger = Ledger()
    seen = ledger.begin("o", Intent("refund", "o", DELIVERY, now, "pay-1", ("delivery",)))
    ledger.sent(seen)
    ledger.done(seen, "r-1")  # уже в списке — второй раз не считается
    flight = ledger.begin("o", Intent("refund", "o", Decimal("1490.00"), now, "pay-1", ("mono-chrys",)))
    ledger.sent(flight)
    ledger.lost(flight)  # исход неизвестен — считается взятым
    assert refundable(payment, listed, ledger.of("o")) == Decimal("2990.00")
    ledger.apply(flight, resolve(flight.intent, (), now=now.replace(year=now.year + 1)))
    ledger.decide(flight, None)  # владелец решил: возврата не было
    assert refundable(payment, listed, ledger.of("o")) == Decimal("4480.00")


def test_only_an_escalated_operation_waits_for_the_owner_decision() -> None:
    stand = Stand()
    now = stand.clock.now()
    operation = stand.ledger.begin("o", Intent("refund", "o", DELIVERY, now, "pay-1"))
    with pytest.raises(GatewayError, match="BAD_STATE"):
        stand.ledger.decide(operation, "r-1")
    stand.ledger.sent(operation)
    stand.ledger.lost(operation)
    stand.ledger.apply(operation, resolve(operation.intent, (), now=now.replace(year=now.year + 1)))
    stand.ledger.decide(operation, "r-1")
    assert (operation.state, operation.object_id) == ("ok", "r-1")


def test_lost_payment_answer_still_creates_the_payment_on_the_server() -> None:
    stand = Stand()
    stand.transport.lose_answer("create_payment")
    marker = new_mandate_id()
    outcome = stand.client.call("create_payment", payment_arguments(marker, stand.cart, BUYER, SHOP))
    assert outcome.status == "unknown" and outcome.attempts == 1
    stand.clock.advance(5)
    listing = stand.client.call("get_payments", {})
    items = (listing.result or {}).get("items") or []
    assert sum(1 for p in items if marker in str(p.get("description", ""))) == 1


def test_order_card_shows_only_what_can_still_be_returned() -> None:
    stand = Stand()
    stand.pay()

    def card() -> tuple[Decimal, list[str]]:
        current = order_card(
            stand.client, stand.ledger, order=stand.order, payment_id=stand.payment_id, cart=stand.cart
        )
        return current.left, [title for title, _ in current.buttons()]

    left, buttons = card()
    assert left == stand.cart.total
    assert buttons[0] == "весь заказ" and len(buttons) == 4  # весь заказ, две позиции, доставка
    assert stand.press(Selection(delivery=True)).status == "done"
    left, buttons = card()
    assert left == stand.cart.total - DELIVERY
    assert "весь заказ" not in buttons and len(buttons) == 2
    assert stand.press(Selection(frozenset({"peony-7", "mono-chrys"}))).status == "done"
    left, buttons = card()
    assert (left, buttons) == (Decimal("0.00"), [])
    final = order_card(
        stand.client, stand.ledger, order=stand.order, payment_id=stand.payment_id, cart=stand.cart
    )
    assert final.lines()[-1] == "Возвращать больше нечего."


def test_order_card_needs_a_fresh_payment_read() -> None:
    stand = Stand()
    with pytest.raises(RefundError, match="PAYMENT_UNREAD"):
        order_card(stand.client, stand.ledger, order=stand.order, payment_id="missing", cart=stand.cart)


POLICY = RefundPolicy(days=1, second_approver_from=Decimal("10000.00"))
PAID = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("refunded", "amount", "people", "code"),
    [
        (Decimal(0), Decimal("12000.00"), ("владелец",), "SECOND_APPROVER"),
        (Decimal("8000.00"), Decimal("3000.00"), ("владелец",), "SECOND_APPROVER"),  # дробление не спасает
        (Decimal(0), Decimal("12000.00"), ("владелец", " владелец "), "SECOND_APPROVER"),  # один и тот же
        (Decimal(0), Decimal("100.00"), (), "NO_APPROVER"),
        (Decimal(0), Decimal("100.00"), ("", " "), "NO_APPROVER"),
    ],
)
def test_refund_needs_people_and_a_second_one_from_the_threshold(
    refunded: Decimal, amount: Decimal, people: tuple[str, ...], code: str
) -> None:
    with pytest.raises(RefundError, match=code):
        check_policy(POLICY, refunded=refunded, amount=amount, paid=PAID, approval=Approval(people), now=PAID)


def test_two_people_pass_the_threshold() -> None:
    approval = Approval(("владелец", "управляющий"))
    check_policy(
        POLICY, refunded=Decimal(0), amount=Decimal("12000.00"), paid=PAID, approval=approval, now=PAID
    )


def test_refund_window_is_the_shops_rule_and_a_reason_opens_it() -> None:
    late = PAID + timedelta(days=1, minutes=1)
    owner = Approval(("владелец",))
    with pytest.raises(RefundError, match="REFUND_WINDOW_PASSED"):
        check_policy(POLICY, refunded=Decimal(0), amount=DELIVERY, paid=PAID, approval=owner, now=late)
    with pytest.raises(RefundError, match="PAYMENT_UNREAD"):
        check_policy(POLICY, refunded=Decimal(0), amount=DELIVERY, paid=None, approval=owner, now=late)
    reasoned = Approval(("владелец",), late_reason="брак: претензия покупателя по закону")
    check_policy(POLICY, refunded=Decimal(0), amount=DELIVERY, paid=PAID, approval=reasoned, now=late)


def test_the_window_counts_from_the_handover_receipt_and_not_before_it() -> None:
    """Срок кнопки — от второго чека «Полный расчёт»: доставка через три дня после оплаты его не съедает.
    Товар не передан — срока нет: отказаться от заказа до передачи покупатель вправе в любой момент."""
    owner = Approval(("владелец",))
    handed = PAID + timedelta(days=3)
    on_the_day = handed + timedelta(hours=5)
    check_policy(
        POLICY, refunded=Decimal(0), amount=DELIVERY, paid=PAID, approval=owner, now=on_the_day, handed=handed
    )
    with pytest.raises(RefundError, match=r"дн\. от передачи товара, он прошёл"):
        check_policy(
            POLICY,
            refunded=Decimal(0),
            amount=DELIVERY,
            paid=PAID,
            approval=owner,
            now=handed + timedelta(days=1, minutes=1),
            handed=handed,
        )
    month = PAID + timedelta(days=30)
    check_policy(
        POLICY, refunded=Decimal(0), amount=DELIVERY, paid=PAID, approval=owner, now=month, handover=None
    )


def test_before_the_handover_the_button_works_without_a_reason_days_after_payment() -> None:
    stand = Stand()
    stand.pay()
    stand.clock.advance(2 * 24 * 3600)
    assert stand.press(Selection(delivery=True)).status == "done"


def test_positions_refunded_by_another_process_are_seen_in_yookassa() -> None:
    """Журнал этого процесса пуст, но описание возврата в ЮKassa помнит позиции."""
    stand = Stand()
    stand.pay()
    assert stand.press(Selection(delivery=True)).status == "done"
    stand.ledger = Ledger()  # другой процесс без общего журнала
    stand.clock.advance(5)
    again = stand.press(Selection(delivery=True))
    assert (again.status, again.code) == ("refused", "ALREADY_REFUNDED")


def _card(stand: Stand) -> list[str]:
    current = order_card(
        stand.client, stand.ledger, order=stand.order, payment_id=stand.payment_id, cart=stand.cart
    )
    return current.lines()


def test_refund_canceled_by_yookassa_is_not_done_and_frees_the_positions() -> None:
    stand = Stand()
    stand.pay()
    stand.simulator.refunds_end_as("canceled", "insufficient_funds")
    first = stand.press(Selection.whole(stand.cart))
    assert (first.status, first.code) == ("refused", "REFUND_CANCELED")
    assert "не хватило денег" in first.text and "не ушло" in first.text
    assert first.operation is not None and first.operation.state == "failed"
    assert first.refund_id is not None  # объект в кассе есть, но он не в счёт
    stand.simulator.refunds_end_as("succeeded")
    stand.clock.advance(60)
    again = stand.press(Selection.whole(stand.cart))
    assert (again.status, again.amount) == ("done", stand.cart.total)
    assert sorted(row["status"] for row in stand.refunds()) == ["canceled", "succeeded"]


def test_refund_still_in_progress_is_not_done_and_a_later_cancel_frees_it() -> None:
    stand = Stand()
    stand.pay()
    stand.simulator.refunds_end_as("pending")
    first = stand.press(Selection(frozenset({"mono-chrys"})))
    assert first.status == "pending" and "ещё проводит" in first.text
    stand.clock.advance(5)
    assert any("1\u00a0490\u00a0₽ ЮKassa ещё проводит" in line for line in _card(stand))
    stand.clock.advance(60)
    twice = stand.press(Selection(frozenset({"mono-chrys"})))
    assert twice.code == "ALREADY_REFUNDED"  # деньги в пути — второй раз не вернуть
    assert first.refund_id is not None and first.operation is not None
    stand.simulator.finish_refund(first.refund_id, "canceled", "rejected_by_timeout")
    stand.clock.advance(60)
    assert not any("ещё проводит" in line for line in _card(stand))
    assert first.operation.state == "failed"  # карточка прочитала отмену и записала её в журнал
    stand.simulator.refunds_end_as("succeeded")
    third = stand.press(Selection(frozenset({"mono-chrys"})))
    assert (third.status, third.amount) == ("done", Decimal("1490.00"))


def test_canceled_refund_survives_a_restart_as_not_counted() -> None:
    stand = Stand()
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    stand.ledger = Ledger(journal=journal, clock=stand.clock.now)
    stand.pay()
    stand.simulator.refunds_end_as("canceled", "general_decline")
    assert stand.press(Selection.whole(stand.cart)).code == "REFUND_CANCELED"
    restored = Ledger.restore(journal, stand.clock.now)
    [operation] = restored.of(stand.order)
    assert (operation.state, operation.object_id) == ("failed", stand.refunds()[0]["id"])
    assert not restored.busy(stand.order)

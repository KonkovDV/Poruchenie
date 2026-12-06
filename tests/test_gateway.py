"""Неизвестный исход денежной операции: поиск вместо повтора, решение по кандидатам, запрет новых денег."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from poruchenie.gateway import GatewayError, Intent, Ledger, resolve, search_arguments, send, settle
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import McpClient
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, PricedCart, price_cart
from poruchenie.receipt import Customer, build_receipt, payment_arguments
from poruchenie.shop import load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
BUYER = Customer(email="buyer@example.com")
DELIVERY = Decimal("350.00")


class Stand:
    def __init__(self, list_lag: timedelta | None = None) -> None:
        self.clock = FakeClock()
        self.simulator = (
            McpSimulator(self.clock) if list_lag is None else McpSimulator(self.clock, list_lag=list_lag)
        )
        self.transport = SimulatorTransport(self.simulator)
        self.client = McpClient(self.transport, sleep=lambda _: None)
        self.client.connect()
        self.cart: PricedCart = price_cart(SHOP, [CartItem("peony-7", 1)])
        self.marker = new_mandate_id()
        self.ledger = Ledger()

    def send_payment(self) -> str:
        outcome = self.client.call("create_payment", payment_arguments(self.marker, self.cart, BUYER, SHOP))
        assert outcome.result is not None
        return str(outcome.result["id"])

    def send_refund(self, payment_id: str) -> str:
        receipt = build_receipt(
            self.cart, BUYER, tax_system_code=SHOP.seller.tax_system_code, only_skus=set()
        )
        args = {
            "payment_id": payment_id,
            "amount": {"value": str(DELIVERY), "currency": "RUB"},
            "receipt": receipt,
            "description": f"Возврат по поручению {self.marker}",
        }
        outcome = self.client.call("create_refund", args)
        assert outcome.result is not None
        return str(outcome.result["id"])

    def count_payments(self) -> int:
        listing = self.client.call("get_payments", {})
        items = (listing.result or {}).get("items") or []
        return sum(1 for p in items if self.marker in str(p.get("description", "")))


def test_lost_payment_answer_is_found_not_resent() -> None:
    stand = Stand()
    operation = stand.ledger.begin(
        "order-1", Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    )
    stand.ledger.sent(operation)
    created = stand.send_payment()
    stand.ledger.lost(operation)
    early = settle(stand.client, stand.ledger, operation, now=stand.clock.now())
    assert early.verdict == "wait"
    assert operation.state == "unknown"
    stand.clock.advance(5)
    found = settle(stand.client, stand.ledger, operation, now=stand.clock.now())
    assert (found.verdict, found.found, operation.state) == ("accept", created, "ok")
    assert stand.count_payments() == 1


def test_lost_payment_is_found_at_live_list_lag() -> None:
    """Вживую новый платёж появился в списке через 19 с (docs/MCP_FACTS.md, строка 4): поиск ждёт, не шлёт."""
    stand = Stand(list_lag=timedelta(seconds=19))
    operation = stand.ledger.begin(
        "order-1", Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    )
    stand.ledger.sent(operation)
    created = stand.send_payment()
    stand.ledger.lost(operation)
    for _ in range(3):  # 15 с: списка ещё нет — ждём, второго платежа не создаём
        stand.clock.advance(5)
        assert settle(stand.client, stand.ledger, operation, now=stand.clock.now()).verdict == "wait"
    stand.clock.advance(5)  # 20 с
    found = settle(stand.client, stand.ledger, operation, now=stand.clock.now())
    assert (found.verdict, found.found, operation.state) == ("accept", created, "ok")
    assert stand.count_payments() == 1


def test_two_candidates_go_to_the_owner() -> None:
    stand = Stand()
    operation = stand.ledger.begin(
        "order-1", Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    )
    stand.ledger.sent(operation)
    stand.send_payment()
    stand.send_payment()
    stand.ledger.lost(operation)
    stand.clock.advance(5)
    result = settle(stand.client, stand.ledger, operation, now=stand.clock.now())
    assert result.verdict == "owner"
    assert len(result.candidates) == 2
    assert operation.state == "escalated"


def test_nothing_found_waits_for_the_list_then_goes_to_the_owner() -> None:
    stand = Stand()
    operation = stand.ledger.begin(
        "order-1", Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    )
    stand.ledger.sent(operation)
    stand.ledger.lost(operation)
    assert settle(stand.client, stand.ledger, operation, now=stand.clock.now()).verdict == "wait"
    stand.clock.advance(100)
    assert settle(stand.client, stand.ledger, operation, now=stand.clock.now()).verdict == "owner"
    assert stand.count_payments() == 0


def test_lost_refund_is_found_among_refunds_of_the_payment() -> None:
    stand = Stand()
    payment_id = stand.send_payment()
    stand.simulator.pay(payment_id)
    first = stand.ledger.begin(
        "order-1", Intent("refund", stand.marker, DELIVERY, stand.clock.now(), payment_id)
    )
    stand.ledger.sent(first)
    stand.ledger.done(first, stand.send_refund(payment_id))
    stand.clock.advance(60)
    second = stand.ledger.begin(
        "order-1", Intent("refund", stand.marker, DELIVERY, stand.clock.now(), payment_id)
    )
    stand.ledger.sent(second)
    created = stand.send_refund(payment_id)
    stand.ledger.lost(second)
    stand.clock.advance(5)
    result = settle(stand.client, stand.ledger, second, now=stand.clock.now())
    assert (result.verdict, result.found) == ("accept", created)


def test_unknown_invoice_goes_straight_to_the_owner() -> None:
    stand = Stand()
    intent = Intent("invoice", stand.marker, stand.cart.total, stand.clock.now())
    operation = stand.ledger.begin("order-1", intent)
    stand.ledger.sent(operation)
    stand.ledger.lost(operation)
    assert settle(stand.client, stand.ledger, operation, now=stand.clock.now()).verdict == "owner"
    with pytest.raises(GatewayError, match="NO_SEARCH"):
        search_arguments(intent)


def test_no_new_money_while_an_operation_is_open_or_unknown() -> None:
    stand = Stand()
    intent = Intent("refund", stand.marker, DELIVERY, stand.clock.now(), "pay-1")
    operation = stand.ledger.begin("order-1", intent)
    stand.ledger.sent(operation)
    with pytest.raises(GatewayError, match="ORDER_BUSY"):
        stand.ledger.begin("order-1", intent)  # второе нажатие «вернуть»
    stand.ledger.lost(operation)
    with pytest.raises(GatewayError, match="ORDER_BUSY"):
        stand.ledger.begin("order-1", intent)
    stand.ledger.apply(operation, resolve(intent, (), now=stand.clock.now() + timedelta(minutes=5)))
    assert operation.state == "escalated"
    with pytest.raises(GatewayError, match="ORDER_BUSY"):
        stand.ledger.begin("order-1", intent)  # исход всё ещё неизвестен: решает владелец, не код
    assert stand.ledger.begin("order-2", intent).state == "intent"
    stand.ledger.decide(operation, None)  # владелец проверил кабинет: возврата не было
    assert stand.ledger.begin("order-1", intent).state == "intent"


def test_an_unclear_payment_blocks_a_new_payment_of_the_same_buyer_only() -> None:
    """Пока исход платежа покупателя не ясен, второго ему не создаём: оплати он оба — списание дважды."""
    stand = Stand()
    now = stand.clock.now()

    def payment(order: str, buyer: str) -> Intent:
        return Intent("payment", order, DELIVERY, now, buyer=buyer)

    first = stand.ledger.begin("M-1", payment("M-1", "анна"))
    stand.ledger.sent(first)
    stand.ledger.lost(first)  # ответ потерян: платёж мог создаться
    with pytest.raises(GatewayError, match="BUYER_BUSY"):
        stand.ledger.begin("M-2", payment("M-2", "анна"))
    assert stand.ledger.begin("M-3", payment("M-3", "борис")).state == "intent"  # другой покупатель
    refund = Intent("refund", "M-9", DELIVERY, now, "pay-9", buyer="анна")
    assert stand.ledger.begin("M-9", refund).state == "intent"  # возврат барьер не держит
    stand.ledger.apply(first, resolve(first.intent, (), now=now + timedelta(minutes=5)))
    assert first.state == "escalated"
    with pytest.raises(GatewayError, match="BUYER_BUSY"):
        stand.ledger.begin("M-2", payment("M-2", "анна"))  # решает владелец, не код
    stand.ledger.decide(first, None)  # владелец проверил кабинет: платежа не было
    assert stand.ledger.begin("M-2", payment("M-2", "анна")).state == "intent"


def test_payment_by_one_mandate_is_created_once() -> None:
    stand = Stand()
    intent = Intent("payment", stand.marker, DELIVERY, stand.clock.now())
    operation = stand.ledger.begin(stand.marker, intent)
    stand.ledger.sent(operation)
    stand.ledger.done(operation, "pay-1")
    with pytest.raises(GatewayError, match="PAYMENT_EXISTS"):
        stand.ledger.begin(stand.marker, intent)
    refund = Intent("refund", stand.marker, DELIVERY, stand.clock.now(), "pay-1")
    assert stand.ledger.begin(stand.marker, refund).state == "intent"  # возврат по нему — можно


def test_wrong_amount_or_time_is_not_a_candidate() -> None:
    stand = Stand()
    now = stand.clock.now()
    intent = Intent("payment", stand.marker, Decimal("3850.00"), now)
    rows = [
        {
            "id": "a",
            "amount": {"value": "3850.01"},
            "description": stand.marker,
            "created_at": now.isoformat(),
        },
        {
            "id": "b",
            "amount": {"value": "3850.00"},
            "description": "другой заказ",
            "created_at": now.isoformat(),
        },
        {
            "id": "c",
            "amount": {"value": "3850.00"},
            "description": stand.marker,
            "created_at": (now - timedelta(hours=1)).isoformat(),
        },
    ]
    assert resolve(intent, rows, now=now + timedelta(minutes=5)).verdict == "owner"
    assert resolve(intent, rows, now=now + timedelta(minutes=5)).candidates == ()


def test_one_candidate_in_an_incomplete_list_is_not_proof() -> None:
    """Неполный список доказывает, что операция есть, но не что она одна: читаем снова, потом — владелец."""
    stand = Stand()
    now = stand.clock.now()
    intent = Intent("payment", stand.marker, Decimal("3850.00"), now)
    rows = [
        {
            "id": "a",
            "amount": {"value": "3850.00"},
            "description": stand.marker,
            "created_at": now.isoformat(),
        }
    ]
    early, late = now + timedelta(seconds=5), now + timedelta(minutes=5)
    assert resolve(intent, rows, now=early).verdict == "accept"  # список целиком — одна операция
    waiting = resolve(intent, rows, now=early, complete=False)
    assert (waiting.verdict, waiting.found) == ("wait", None)
    owner = resolve(intent, rows, now=late, complete=False)
    assert (owner.verdict, owner.candidates) == ("owner", ("a",)) and "не целиком" in owner.reason


def test_bad_transitions_and_intents_are_rejected() -> None:
    stand = Stand()
    operation = stand.ledger.begin(
        "order-1", Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    )
    with pytest.raises(GatewayError, match="BAD_STATE"):
        stand.ledger.done(operation, "pay-1")
    with pytest.raises(GatewayError, match="NO_PAYMENT"):
        Intent("refund", stand.marker, DELIVERY, stand.clock.now())
    with pytest.raises(GatewayError, match="NO_MARKER"):
        Intent("payment", "", DELIVERY, stand.clock.now())


def test_send_creates_once_and_a_refusal_frees_the_order() -> None:
    stand = Stand()
    args = payment_arguments(stand.marker, stand.cart, BUYER, SHOP)
    intent = Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    operation = stand.ledger.begin("order-1", intent)
    created = send(stand.client, stand.ledger, operation, args, now=stand.clock.now())
    assert (created.status, operation.state, created.resolution) == ("created", "ok", None)
    assert created.object_id == operation.object_id
    stand.clock.advance(5)
    assert stand.count_payments() == 1
    bare = {key: value for key, value in args.items() if key != "receipt"}
    second = stand.ledger.begin("order-2", intent)
    refused = send(stand.client, stand.ledger, second, bare, now=stand.clock.now())
    assert (refused.status, second.state, refused.object_id) == ("refused", "failed", None)
    assert not stand.ledger.busy("order-2")  # операции точно нет — заказ свободен
    assert stand.count_payments() == 1


def test_send_never_resends_a_lost_payment() -> None:
    stand = Stand()
    stand.transport.lose_answer("create_payment")
    args = payment_arguments(stand.marker, stand.cart, BUYER, SHOP)
    operation = stand.ledger.begin(
        "order-1", Intent("payment", stand.marker, stand.cart.total, stand.clock.now())
    )
    lost = send(stand.client, stand.ledger, operation, args, now=stand.clock.now())
    assert lost.status == "lost"
    assert lost.resolution is not None and lost.resolution.verdict == "wait"
    assert (operation.state, lost.object_id) == ("unknown", None)
    with pytest.raises(GatewayError, match="ORDER_BUSY"):
        stand.ledger.begin("order-1", lost.operation.intent)
    stand.clock.advance(5)
    found = settle(stand.client, stand.ledger, operation, now=stand.clock.now())
    assert (found.verdict, operation.state) == ("accept", "ok")
    assert stand.count_payments() == 1

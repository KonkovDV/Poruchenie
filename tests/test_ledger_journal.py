"""Журнал денежных операций: шаг лежит на диске до вызова, перезапуск не даёт второго возврата."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from poruchenie.gateway import GatewayError, Intent, Ledger, resolve
from poruchenie.journal import Journal
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import Caller, McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.refund import Approval, RefundResult, Selection, approve, follow_up, refund
from poruchenie.shop import load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
BUYER = Customer(email="buyer@example.com")
KEY = b"k" * 32
OWNER = ("владелец",)


class Crash(Exception):  # noqa: N818 — так в тесте выглядит падение процесса
    """Процесс упал сразу после денежного вызова: ответ сервера записать не успели."""


class CrashAfter:
    """Сервер вызов выполнил, а процесс упал до того, как узнал ответ."""

    def __init__(self, client: McpClient, tool: str) -> None:
        self.client, self.tool = client, tool

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        outcome = self.client.call(tool, arguments)
        if tool == self.tool:
            raise Crash(tool)
        return outcome


class Stand:
    """Оплаченный заказ на 4 830 ₽ и журнал операций в файле SQLite."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.client = McpClient(SimulatorTransport(self.simulator), sleep=lambda _: None)
        self.client.connect()
        self.cart = price_cart(SHOP, [CartItem("peony-7", 1), CartItem("mono-chrys", 1)])
        self.order = new_mandate_id()
        created = self.client.call("create_payment", payment_arguments(self.order, self.cart, BUYER, SHOP))
        assert created.result is not None
        self.payment_id = str(created.result["id"])
        self.simulator.pay(self.payment_id)
        self.db = sqlite3.connect(path)
        self.ledger = Ledger(journal=Journal(self.db, KEY), clock=self.clock.now)

    def restart(self) -> Ledger:
        """Процесс поднялся заново: в памяти пусто, остался файл журнала."""
        self.db.close()
        self.db = sqlite3.connect(self.path)
        self.ledger = Ledger.restore(Journal(self.db, KEY), self.clock.now)
        return self.ledger

    def press(self, selection: Selection, caller: Caller | None = None) -> RefundResult:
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
        )

    def approval(self, selection: Selection) -> Approval:
        """Владелец одобрил ровно этот возврат по карточке заказа — сейчас, по свежим данным ЮKassa."""
        return approve(
            self.client,
            self.ledger,
            order=self.order,
            payment_id=self.payment_id,
            cart=self.cart,
            selection=selection,
            shop=SHOP,
            by=OWNER,
            now=self.clock.now(),
        )

    def refunds(self) -> list[Mapping[str, Any]]:
        self.clock.advance(5)
        listing = self.client.call("get_refunds", {"payment_id": self.payment_id})
        return list((listing.result or {}).get("items") or [])

    def kinds(self) -> list[str]:
        """Что видно в файле журнала из другого соединения — только зафиксированные записи."""
        other = sqlite3.connect(self.path)
        try:
            return [kind for (kind,) in other.execute("SELECT kind FROM journal ORDER BY seq")]
        finally:
            other.close()


def test_intent_and_sent_are_on_disk_before_the_money_call(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    seen: list[str] = []

    class Spy:
        def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
            if tool == "create_refund":
                seen.extend(stand.kinds())
            return stand.client.call(tool, arguments)

    assert stand.press(Selection.whole(stand.cart), caller=Spy()).status == "done"
    assert seen == ["money.intent", "money.sent"]
    assert stand.kinds() == ["money.intent", "money.sent", "money.ok"]
    assert Journal(stand.db, KEY).verify() == []


def test_restart_after_sending_finds_the_refund_and_never_sends_it_twice(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    with pytest.raises(Crash):
        stand.press(Selection.whole(stand.cart), caller=CrashAfter(stand.client, "create_refund"))
    ledger = stand.restart()
    (operation,) = ledger.of(stand.order)
    assert operation.state == "unknown"  # возврат мог дойти до сервера
    assert stand.press(Selection.whole(stand.cart)).code == "ORDER_BUSY"
    stand.clock.advance(5)
    found = follow_up(stand.client, ledger, operation, now=stand.clock.now())
    rows = stand.refunds()
    assert (found.status, found.refund_id) == ("done", rows[0]["id"])
    assert len(rows) == 1
    again = stand.restart()
    assert [(op.state, op.object_id) for op in again.of(stand.order)] == [("ok", rows[0]["id"])]
    assert stand.press(Selection.whole(stand.cart)).code == "ALREADY_REFUNDED"


def test_restart_before_sending_frees_the_order(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    whole = Selection.whole(stand.cart)
    intent = Intent(
        "refund", stand.order, stand.cart.total, stand.clock.now(), stand.payment_id, whole.positions
    )
    stand.ledger.begin(stand.order, intent)  # упал до отметки «отправлено»: вызова не было
    ledger = stand.restart()
    assert [op.state for op in ledger.of(stand.order)] == ["failed"]
    assert stand.press(whole).status == "done"
    assert len(stand.refunds()) == 1


def test_owner_decision_survives_a_restart(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    now = stand.clock.now()
    operation = stand.ledger.begin(stand.order, Intent("refund", stand.order, stand.cart.total, now, "pay-1"))
    stand.ledger.sent(operation)
    stand.ledger.lost(operation)
    stand.ledger.apply(operation, resolve(operation.intent, (), now=now.replace(year=now.year + 1)))
    (escalated,) = stand.restart().of(stand.order)
    assert escalated.state == "escalated"
    stand.ledger.decide(escalated, None)
    (decided,) = stand.restart().of(stand.order)
    assert decided.state == "failed"
    last = list(Journal(stand.db, KEY).entries(stand.order))[-1]
    assert (last.kind, last.payload["by"]) == ("money.failed", "owner")


def test_tampered_journal_stops_money(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    assert stand.press(Selection(frozenset({"mono-chrys"}))).status == "done"
    stand.db.execute("UPDATE journal SET payload = replace(payload, '1490.00', '14.90')")
    stand.db.commit()
    with pytest.raises(GatewayError, match="JOURNAL_BROKEN"):
        stand.restart()


def test_step_without_intent_is_a_broken_journal(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    journal = Journal(stand.db, KEY)
    journal.append("mandate.issued", stand.order, {"total": "4830.00"}, now=stand.clock.now())
    journal.append("money.ok", stand.order, {"op": f"{stand.order}/1"}, now=stand.clock.now())
    stand.db.commit()
    with pytest.raises(GatewayError, match="без намерения"):
        stand.restart()


def test_operations_are_numbered_per_order_and_journal_needs_a_clock(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    first = stand.press(Selection(frozenset({"mono-chrys"})))
    stand.clock.advance(60)
    second = stand.press(Selection(frozenset({"peony-7"})))
    assert first.operation is not None and second.operation is not None
    assert (first.operation.key, second.operation.key) == (f"{stand.order}/1", f"{stand.order}/2")
    with pytest.raises(GatewayError, match="NO_CLOCK"):
        Ledger(journal=Journal(sqlite3.connect(":memory:"), KEY))


def test_mandate_pays_once_even_after_restart(tmp_path: Path) -> None:
    """Платёж по поручению создан, процесс перезапустился: второго платежа по нему нет."""
    stand = Stand(tmp_path / "journal.db")
    marker = new_mandate_id()
    intent = Intent("payment", marker, stand.cart.total, stand.clock.now())
    operation = stand.ledger.begin(marker, intent)
    stand.ledger.sent(operation)
    stand.ledger.done(operation, "pay-1")
    ledger = stand.restart()
    with pytest.raises(GatewayError, match="PAYMENT_EXISTS"):
        ledger.begin(marker, intent)


def test_buyer_barrier_survives_a_restart(tmp_path: Path) -> None:
    """Процесс упал после отправки платежа: после перезапуска тот же покупатель второго не получит."""
    stand = Stand(tmp_path / "journal.db")
    first, second = new_mandate_id(), new_mandate_id()
    operation = stand.ledger.begin(
        first, Intent("payment", first, stand.cart.total, stand.clock.now(), buyer="b1")
    )
    stand.ledger.sent(operation)
    ledger = stand.restart()  # «отправлено» без ответа → исход неизвестен
    assert ledger.of(first)[0].state == "unknown"
    with pytest.raises(GatewayError, match="BUYER_BUSY"):
        ledger.begin(second, Intent("payment", second, stand.cart.total, stand.clock.now(), buyer="b1"))
    assert ledger.begin(second, Intent("payment", second, stand.cart.total, stand.clock.now(), buyer="b2"))


def test_who_approved_a_refund_survives_restart(tmp_path: Path) -> None:
    stand = Stand(tmp_path / "journal.db")
    assert stand.press(Selection(delivery=True)).status == "done"
    [operation] = stand.restart().of(stand.order)
    assert operation.intent.approved_by == ("владелец",)


def test_refund_by_positions_works_after_restart(tmp_path: Path) -> None:
    """get_payment позиций не отдаёт: корзину для возврата даёт подписанное поручение из журнала."""
    from poruchenie.mandate import confirm, issue, recall, record
    from poruchenie.pricing import cart_from_document
    from poruchenie.signing import SigningKey

    stand = Stand(tmp_path / "journal.db")
    key = SigningKey.generate()
    now = stand.clock.now()
    mandate = issue(stand.cart, buyer="tg:1", channel="telegram", key=key, now=now)
    journal = stand.ledger.journal
    assert journal is not None
    journal.append("mandate.issued", mandate.id, record(mandate, key.public_b64()), now=now)
    nonce = str(mandate.doc["nonce"])
    confirmed = confirm(
        mandate, buyer="tg:1", channel="telegram", nonce=nonce, public_key=key.public_b64(), now=now
    )
    journal.append("mandate.confirmed", mandate.id, {"by": "tg:1"}, now=now)
    journal.commit()
    stand.restart()  # процесса больше нет: ни корзины, ни поручения в памяти
    assert stand.ledger.journal is not None
    recalled = recall(stand.ledger.journal, mandate.id)
    assert (recalled.doc, recalled.status) == (confirmed.doc, "confirmed")
    cart = cart_from_document(recalled.doc)
    assert cart == stand.cart
    approval = approve(  # владелец одобряет возврат по той же корзине из журнала
        stand.client,
        stand.ledger,
        order=stand.order,
        payment_id=stand.payment_id,
        cart=cart,
        selection=Selection(delivery=True),
        shop=SHOP,
        by=OWNER,
        now=stand.clock.now(),
    )
    result = refund(
        stand.client,
        stand.ledger,
        order=stand.order,
        payment_id=stand.payment_id,
        cart=cart,
        selection=Selection(delivery=True),
        customer=BUYER,
        shop=SHOP,
        reason="курьер опоздал",
        approval=approval,
        now=stand.clock.now(),
    )
    assert (result.status, result.amount) == ("done", Decimal("350.00"))


def test_tampered_mandate_in_the_journal_is_not_recalled(tmp_path: Path) -> None:
    from poruchenie.mandate import MandateError, issue, recall, record
    from poruchenie.signing import SigningKey

    stand = Stand(tmp_path / "journal.db")
    key = SigningKey.generate()
    mandate = issue(stand.cart, buyer="tg:1", channel="telegram", key=key, now=stand.clock.now())
    payload = record(mandate, key.public_b64())
    doc = dict(mandate.doc)
    doc["total"] = "1.00"  # подмена суммы внутри документа при записи
    payload["doc"] = doc
    assert stand.ledger.journal is not None
    stand.ledger.journal.append("mandate.issued", mandate.id, payload, now=stand.clock.now())
    with pytest.raises(MandateError, match="BAD_SIGNATURE"):
        recall(stand.ledger.journal, mandate.id)

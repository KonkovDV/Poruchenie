"""«Где мой заказ?»: отвечает код по свежему чтению ЮKassa и только о платеже этого покупателя."""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from poruchenie.demo_dialog import ORDER_PHRASES, order_script
from poruchenie.dialog import CONFIRM, TOOLS, Dialog
from poruchenie.journal import Journal
from poruchenie.llm import LlmClient
from poruchenie.llm_sim import Script, ScriptedModel, Use
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.reconcile import Expected
from poruchenie.shop import load_shop
from poruchenie.status import (
    STATUS_TTL,
    Fiscal,
    OrderState,
    Refund,
    asked,
    describe,
    facts,
    read_refunds,
    read_state,
)

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
MANDATE = "M-0000000001"
CART = price_cart(SHOP, [CartItem("rose-11", 3), CartItem("card-text", 1)])
ARGUMENTS: dict[str, Any] = payment_arguments(MANDATE, CART, Customer(email="buyer@example.com"), SHOP)
EXPECTED = Expected.of("pay-1", MANDATE, ARGUMENTS)
MSK = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 5, 12, 0, 30, tzinfo=UTC)
LINK = "https://yoomoney.ru/checkout/payments/v2/contract?orderId=pay-1"
FISCAL = {
    "fiscal_storage_number": "9286000100001341",
    "fiscal_document_number": "290551002",
    "fiscal_attribute": "756525002",
    "registered_at": "2026-12-05T12:00:21.000Z",
}
CHECKED = "(проверено в ЮKassa в 15:00)"


def _plain(text: str) -> str:
    return text.replace("\xa0", " ")


def _payment(**changes: Any) -> dict[str, Any]:
    """Платёж, как его отдаёт API ЮKassa боевого магазина: с признаком `test`."""
    return {
        "id": "pay-1",
        "status": "succeeded",
        "amount": {"value": "7620.00", "currency": "RUB"},
        "description": ARGUMENTS["description"],
        "created_at": "2026-12-05T11:59:00.000Z",
        "test": False,
    } | changes


def _receipt(**changes: Any) -> dict[str, Any]:
    """Чек прихода так, как его отдаёт get_receipts: количество — число с точкой."""
    items = [item | {"quantity": float(item["quantity"])} for item in ARGUMENTS["receipt"]["items"]]
    return (
        {
            "id": "rcpt-1",
            "type": "payment",
            "payment_id": "pay-1",
            "status": "succeeded",
            "items": items,
            "tax_system_code": 2,
            "settlements": [{"type": "cashless", "amount": {"value": "7620.00", "currency": "RUB"}}],
        }
        | FISCAL
        | changes
    )


def _refund(payment_id: str, value: str, status: str = "succeeded") -> dict[str, Any]:
    return {"payment_id": payment_id, "status": status, "amount": {"value": value, "currency": "RUB"}}


def _ok(tool: str, result: Mapping[str, Any]) -> Outcome:
    return Outcome("ok", tool, result)


class _Kassa:
    """Касса по готовым ответам: инструмент → исход; вызовы записаны. Без ответа — исход unknown."""

    def __init__(self, *outcomes: Outcome) -> None:
        self.outcomes = {outcome.tool: outcome for outcome in outcomes}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        self.calls.append((tool, dict(arguments)))
        return self.outcomes.get(tool, Outcome("unknown", tool))


def _paid_kassa(*refunds: dict[str, Any], receipt: dict[str, Any] | None = None) -> _Kassa:
    return _Kassa(
        _ok("get_payment", _payment()),
        _ok("get_receipts", {"items": [receipt or _receipt()]}),
        _ok("get_refunds", {"items": list(refunds)}),
    )


def _text(state: OrderState, *, link: str | None = None) -> str:
    return _plain(describe(state, zone=MSK, link=link, contact="buyer@example.com"))


# Словарь вопросов о деньгах


@pytest.mark.parametrize(
    "text",
    [
        "где мой заказ?",
        "Где же мой заказ???",
        "а возврат где?",
        "Статус заказа?",
        "какое состояние оплаты",
        "оплата прошла?",
        "деньги дошли?",
        "вы получили оплату?",
        "я оплатила",
        "Оплатил по ссылке, что дальше",
        "пришлите чек",
        "скиньте, пожалуйста, чек",
        "продублируйте мне чек",
        "чек так и не пришёл",
        "спасибо! а чек точно пришёл?",
        "не пришёл мне чек",
        "когда вернёте деньги?",
        "ГДЕ ЧЕК?!",
        "гдe мoй зaкaз?",  # латинские «е», «о», «а» среди кириллицы
    ],
)
def test_money_questions_are_recognized(text: str) -> None:
    assert asked(text)


@pytest.mark.parametrize(
    "text",
    [
        "букет до 3000 к утру, жена любит пионы",
        "доставка, ул. Садовая, д. 5, чек на anna@example.ru",
        "Спасибо, вы очень выручили!",
        "а можно добавить открытку?",
        "где вы находитесь?",
        "оплачу картой",
        "оплатить можно по СБП?",
        "чек нужен на почту",
        "заказ на завтра к 9 утра",
    ],
)
def test_other_phrases_are_not_money_questions(text: str) -> None:
    assert not asked(text)


# Чтение кассы и ответ покупателю


def test_paid_answer_carries_the_receipt_data_and_proves_the_receipt() -> None:
    kassa = _paid_kassa()
    state = read_state(kassa, EXPECTED, NOW)
    assert state.paid and not state.refunded
    assert state.fiscal == Fiscal(
        "9286000100001341", "290551002", "756525002", datetime(2026, 12, 5, 12, 0, 21, tzinfo=UTC)
    )
    assert _text(state) == (
        f"Оплачено, чек на 7 620 ₽ зарегистрирован {CHECKED}. Для проверки в приложении ФНС «Проверка "
        "чеков»: ФН 9286000100001341, ФД 290551002, ФП 756525002, 05.12.2026 15:00, приход 7 620 ₽. "
        "Сам чек ЮKassa отправила на buyer@example.com."
    )
    # Модели — тот же ответ без номеров чека: ей они не нужны, а ФН похож на номер карты.
    seen = describe(state, zone=MSK, link=None, contact="buyer@example.com", fiscal=False)
    assert _plain(seen) == (
        f"Оплачено, чек на 7 620 ₽ зарегистрирован {CHECKED}. Сам чек ЮKassa отправила на buyer@example.com."
    )
    assert facts(state) == ["receipt_succeeded"]
    assert kassa.calls == [
        ("get_payment", {"id": "pay-1"}),
        ("get_receipts", {"payment_id": "pay-1"}),
        ("get_refunds", {"payment_id": "pay-1"}),
    ]


def test_without_the_kassa_mode_no_letter_is_promised() -> None:
    """Сервер MCP признака `test` не отдаёт: «отправила на почту» в тестовом магазине было бы неправдой."""
    mcp = {key: value for key, value in _payment().items() if key != "test"}
    kassa = _Kassa(
        _ok("get_payment", mcp),
        _ok("get_receipts", {"items": [_receipt()]}),
        _ok("get_refunds", {"items": []}),
    )
    state = read_state(kassa, EXPECTED, NOW)
    assert state.paid and state.test is None
    assert _text(state).startswith(f"Оплачено, чек на 7 620 ₽ зарегистрирован {CHECKED}.")
    assert "отправила" not in _text(state)


@pytest.mark.parametrize(
    ("receipts", "shown", "said"),
    [
        (_ok("get_receipts", {"items": [_receipt(status="pending")]}), "pending", "ЮKassa оформляет чек"),
        (_ok("get_receipts", {"items": []}), "none", "ЮKassa оформляет чек"),
        (Outcome("unknown", "get_receipts"), None, "чек проверить не удалось"),
        (
            _ok("get_receipts", {"items": [_receipt(status="canceled")]}),
            "canceled",
            "чек ЮKassa не зарегистрировала",
        ),
    ],
)
def test_money_without_a_registered_receipt_is_not_paid(
    receipts: Outcome, shown: str | None, said: str
) -> None:
    state = read_state(_Kassa(_ok("get_payment", _payment()), receipts), EXPECTED, NOW)
    text = _text(state)
    assert (state.payment, state.receipt) == ("succeeded", shown)
    assert not state.paid and facts(state) == []
    assert text.startswith("Оплата 7 620 ₽ получена") and said in text
    assert "Оплачено" not in text


def test_money_held_for_capture_is_read_like_money() -> None:
    kassa = _Kassa(_ok("get_payment", _payment(status="waiting_for_capture")))
    state = read_state(kassa, EXPECTED, NOW)
    assert _text(state).startswith("Оплата 7 620 ₽ получена")
    assert [tool for tool, _ in kassa.calls] == ["get_payment", "get_receipts"]  # возвратов у удержания нет


def test_unreadable_kassa_is_not_unpaid() -> None:
    kassa = _Kassa()
    state = read_state(kassa, EXPECTED, NOW)
    text = _text(state, link=LINK)
    assert state.payment is None and not state.paid
    assert text.startswith("Сейчас не получилось проверить оплату в ЮKassa")
    assert "пока нет" not in text and LINK not in text
    assert kassa.calls == [("get_payment", {"id": "pay-1"})]


def test_pending_payment_gives_the_link_again_without_reading_receipts() -> None:
    kassa = _Kassa(_ok("get_payment", _payment(status="pending")))
    state = read_state(kassa, EXPECTED, NOW)
    assert _text(state, link=LINK) == f"Оплаты пока нет {CHECKED}. Ссылка на оплату: {LINK}"
    assert _text(state) == f"Оплаты пока нет {CHECKED}."
    assert kassa.calls == [("get_payment", {"id": "pay-1"})]


@pytest.mark.parametrize(
    ("status", "said"),
    [
        ("canceled", f"ЮKassa отменила этот платёж, деньги не списаны {CHECKED}."),
        ("на проверке", f"Статус платежа уточняет магазин {CHECKED}: владелец напишет вам здесь же."),
    ],
)
def test_other_payment_statuses_are_said_plainly(status: str, said: str) -> None:
    state = read_state(_Kassa(_ok("get_payment", _payment(status=status))), EXPECTED, NOW)
    assert _text(state, link=LINK) == said


def test_a_payment_unlike_the_mandate_is_never_called_paid() -> None:
    kassa = _Kassa(_ok("get_payment", _payment(amount={"value": "76.20", "currency": "RUB"})))
    state = read_state(kassa, EXPECTED, NOW)
    assert state.problems and not state.paid and facts(state) == []
    assert _text(state) == (
        "Магазин сверяет этот платёж с заказом — пожалуйста, пока ничего не оплачивайте повторно. "
        "Владелец магазина напишет вам здесь же."
    )
    assert [tool for tool, _ in kassa.calls] == ["get_payment"]


def test_a_receipt_unlike_the_mandate_is_never_called_paid() -> None:
    items = _receipt()["items"]
    items[0] = items[0] | {"amount": {"value": "249.00", "currency": "RUB"}}
    state = read_state(_paid_kassa(receipt=_receipt(items=items)), EXPECTED, NOW)
    assert state.receipt == "succeeded" and state.problems
    assert not state.paid and state.fiscal is None and facts(state) == []
    assert _text(state).startswith("Магазин сверяет этот платёж с заказом")


# Возвраты


def test_refunds_of_other_payments_are_dropped() -> None:
    rows = [
        _refund("pay-1", "1000.00"),
        _refund("pay-2", "7620.00"),  # чужой платёж: касса пропустила фильтр — строка отброшена
        _refund("pay-1", "500.00", "pending"),
        {"payment_id": "pay-1", "status": "succeeded", "amount": "1000.00"},
        _refund("pay-1", "много"),
        "мусор",
    ]
    kassa = _Kassa(_ok("get_refunds", {"items": rows}))
    assert read_refunds(kassa, "pay-1") == [
        Refund(Decimal("1000.00"), "succeeded"),
        Refund(Decimal("500.00"), "pending"),
    ]
    assert kassa.calls == [("get_refunds", {"payment_id": "pay-1"})]
    assert read_refunds(_Kassa(), "pay-1") is None


def test_refunds_are_told_only_when_the_kassa_shows_them() -> None:
    state = read_state(
        _paid_kassa(_refund("pay-1", "1000.00"), _refund("pay-1", "500.00", "pending")), EXPECTED, NOW
    )
    assert state.refunded and facts(state) == ["receipt_succeeded", "create_refund"]
    assert _text(state).endswith(
        "Возврат 1 000 ₽ — ЮKassa его провела, срок зачисления зависит от банка; "
        "возврат 500 ₽ — в обработке у ЮKassa."
    )
    # Пустой или нечитаемый список — не «возвратов нет»: списки ЮKassa отстают, ответ о возврате молчит.
    for kassa in (
        _paid_kassa(),
        _Kassa(_ok("get_payment", _payment()), _ok("get_receipts", {"items": [_receipt()]})),
    ):
        assert "озврат" not in _text(read_state(kassa, EXPECTED, NOW))


def test_receipt_data_must_be_digits_from_the_kassa() -> None:
    assert Fiscal.of(_receipt()) is not None
    assert Fiscal.of(_receipt(fiscal_attribute="7565x5002")) is None
    assert Fiscal.of(_receipt(fiscal_document_number=290551002)) is None
    assert Fiscal.of({"status": "succeeded"}) is None
    naive = Fiscal.of(_receipt(registered_at="2026-12-05T12:00:21"))
    assert naive is not None and naive.registered_at is None
    assert Fiscal.of(_receipt(registered_at="вчера")) == Fiscal(
        "9286000100001341", "290551002", "756525002", None
    )
    undated = read_state(_paid_kassa(receipt=_receipt(registered_at=None)), EXPECTED, NOW)
    assert "ФП 756525002, приход 7 620 ₽." in _text(undated)  # без времени регистрации — без времени
    state = read_state(_paid_kassa(receipt=_receipt(fiscal_storage_number=None)), EXPECTED, NOW)
    assert state.paid and state.fiscal is None
    assert "Проверка чеков" not in _text(state)


# В разговоре


class _Recorder:
    """Касса между разговором и симулятором: записывает, что и с каким фильтром читалось."""

    def __init__(self, inner: McpClient) -> None:
        self.inner = inner
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        self.calls.append((tool, dict(arguments)))
        return self.inner.call(tool, arguments)


class Counter:
    """Одна касса-симулятор на всех покупателей магазина.

    `test=False` — касса боевая: чек настоящий, в ответе — номера для приложения ФНС. У тестовой
    кассы ЮKassa чек — имитация, и ответ говорит об этом.
    """

    def __init__(self, *, test: bool = True) -> None:
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.simulator.account["test"] = test
        self.client = McpClient(SimulatorTransport(self.simulator), sleep=lambda _: None)
        self.client.connect()

    def buyer(self, buyer: str, script: list[Script] | None = None) -> Buyer:
        return Buyer(self, buyer, script)

    def receipt_registered(self) -> None:
        self.clock.advance(self.simulator.receipt_delay.total_seconds() + 1)


class Buyer:
    """Покупатель со своим разговором и журналом."""

    def __init__(self, counter: Counter, buyer: str, script: list[Script] | None) -> None:
        self.journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
        self.model: LlmClient | None = None if script is None else ScriptedModel(script, tools=TOOLS)
        self.dialog = Dialog(
            SHOP,
            buyer=buyer,
            channel="telegram",
            model=self.model,
            journal=self.journal,
            clock=counter.clock.now,
            caller=counter.client,
        )

    def order(self) -> str:
        for text in ORDER_PHRASES:
            self.dialog.hear(text)
        assert self.dialog.press(CONFIRM).text.startswith("Ссылка на оплату")
        assert self.dialog.payment_id is not None
        return self.dialog.payment_id

    def reads(self) -> list[Mapping[str, Any]]:
        return [entry.payload for entry in self.journal.entries() if entry.kind == "status.read"]

    def seen(self) -> str:
        """Всё, что ушло модели, одной строкой."""
        requests = self.model.requests if isinstance(self.model, ScriptedModel) else []
        return json.dumps(requests, ensure_ascii=False)


def test_each_buyer_hears_only_about_their_own_payment() -> None:
    counter = Counter(test=False)
    anna, boris = counter.buyer("tg:1"), counter.buyer("tg:2")
    anna_id, boris_id = anna.order(), boris.order()
    counter.simulator.pay(boris_id)
    counter.receipt_registered()
    anna.dialog.caller = anna_kassa = _Recorder(counter.client)
    boris.dialog.caller = boris_kassa = _Recorder(counter.client)

    to_anna, to_boris = anna.dialog.hear("где мой заказ?"), boris.dialog.hear("пришлите чек")
    assert to_anna.by == to_boris.by == "code"
    assert (
        to_anna.text.startswith("Оплаты пока нет") and f"Ссылка на оплату: {anna.dialog.link}" in to_anna.text
    )
    assert _plain(to_boris.text).startswith("Оплачено, чек на 3 340 ₽ зарегистрирован")
    assert "ФН 9286000100001341" in to_boris.text and "По поручению: доставка" in to_boris.text
    assert anna_kassa.calls == [("get_payment", {"id": anna_id})]
    assert boris_kassa.calls == [
        ("get_payment", {"id": boris_id}),
        ("get_receipts", {"payment_id": boris_id}),
        ("get_refunds", {"payment_id": boris_id}),
    ]
    assert "receipt_succeeded" in boris.dialog.facts and "receipt_succeeded" not in anna.dialog.facts


def test_a_test_kassa_receipt_is_called_an_imitation_with_no_numbers_for_the_tax_service() -> None:
    """Тестовый магазин ЮKassa чек только имитирует: в ОФД и ФНС он не уходит, письма покупателю нет.
    Номера для приложения ФНС и «чек отправлен на почту» были бы неправдой — ответ говорит как есть."""
    counter = Counter()
    anna = counter.buyer("tg:1")
    payment_id = anna.order()
    link = anna.dialog.turns[-1].text
    assert "Касса тестовая" in link and "письма на anna@example.ru не будет" in link
    counter.simulator.pay(payment_id)
    counter.receipt_registered()
    told = _plain(anna.dialog.hear("пришлите чек").text)
    assert told.startswith("Оплачено 3 340 ₽ в тестовой кассе ЮKassa")
    assert "в ОФД и ФНС он не уходит" in told and "«Проверка чеков»" not in told and "ФН " not in told


class _WithoutMode(_Recorder):
    """Касса, как сервер MCP: платёж без признака `test` — режим кассы неизвестен."""

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        outcome = super().call(tool, arguments)
        if outcome.result is None or "test" not in outcome.result:
            return outcome
        return replace(outcome, result={k: v for k, v in outcome.result.items() if k != "test"})


def test_without_the_kassa_mode_the_link_names_the_contact_and_promises_no_letter() -> None:
    counter = Counter()
    anna = counter.buyer("tg:1")
    anna.dialog.caller = _WithoutMode(counter.client)
    payment_id = anna.order()
    link = anna.dialog.turns[-1].text
    assert anna.dialog.test is None
    assert "Контакт для чека — anna@example.ru." in link
    assert "Касса тестовая" not in link and "чек придёт" not in link
    counter.simulator.pay(payment_id)
    counter.receipt_registered()
    told = _plain(anna.dialog.hear("пришлите чек").text)
    assert told.startswith("Оплачено, чек на 3 340 ₽ зарегистрирован") and "отправила" not in told


def test_the_read_is_journaled_without_personal_data() -> None:
    anna = Counter().buyer("tg:1")
    payment_id = anna.order()
    anna.dialog.hear("где мой заказ?")
    assert anna.reads() == [{"payment_id": payment_id, "payment": "pending", "receipt": None, "problems": []}]
    entry = json.dumps(
        [e.payload for e in anna.journal.entries() if e.kind == "status.read"], ensure_ascii=False
    )
    assert "anna@example.ru" not in entry and "Садовая" not in entry


def test_repeated_questions_share_one_read_until_it_ages() -> None:
    counter = Counter()
    anna = counter.buyer("tg:1")
    anna.order()
    first = anna.dialog.hear("где мой заказ?")
    counter.clock.advance(STATUS_TTL.total_seconds() - 1)
    assert anna.dialog.hear("оплата прошла?").text == first.text and len(anna.reads()) == 1
    counter.clock.advance(1)
    anna.dialog.hear("оплата прошла?")
    assert len(anna.reads()) == 2


def test_before_a_payment_the_question_goes_the_usual_way() -> None:
    anna = Counter().buyer("tg:1")
    reply = anna.dialog.hear("где мой заказ?")
    assert reply.by == "rules" and anna.reads() == []


def test_a_question_with_a_change_is_left_to_the_usual_turn() -> None:
    anna = Counter().buyer("tg:1")
    anna.order()
    reply = anna.dialog.hear("я ещё не оплатила, добавьте открытку")
    assert reply.by == "rules" and anna.reads() == []


def test_model_tool_gives_the_fresh_read_after_payment_and_the_dialog_before() -> None:
    counter = Counter()
    early = counter.buyer("tg:1", [Use("order_status"), "Заказа пока нет — подберу букет."])
    assert early.dialog.hear("а как там мой заказ").by == "model"
    assert "поручения пока нет" in early.seen() and "Свежее чтение" not in early.seen()
    assert early.reads() == []

    anna = counter.buyer("tg:2", [*order_script(), Use("order_status"), "Проверила: оплаты пока нет."])
    anna.order()
    assert anna.dialog.hear("я ещё не оплатила, добавьте открытку").by == "model"
    assert "Свежее чтение ЮKassa по платежу покупателя" in anna.seen()
    assert f"Оплаты пока нет {CHECKED}" in _plain(anna.seen())
    assert len(anna.reads()) == 1


def test_the_model_sees_answers_without_receipt_numbers_or_contacts() -> None:
    counter = Counter(test=False)
    anna = counter.buyer("tg:1", [*order_script(), Use("order_status"), "Пожалуйста!"])
    payment_id = anna.order()
    counter.simulator.pay(payment_id)
    counter.receipt_registered()
    told = anna.dialog.hear("пришлите чек")
    assert told.by == "code" and "ФН 9286000100001341" in told.text and "anna@example.ru" in told.text
    assert anna.dialog.hear("Спасибо, вы очень выручили!").by == "model"
    seen = _plain(anna.seen())
    assert "Оплачено, чек на 3 340 ₽ зарегистрирован" in seen  # ответ кода — справкой
    assert "Свежее чтение ЮKassa по платежу покупателя" in seen  # и результат инструмента
    assert "9286000100001341" not in seen and "[КАРТА]" not in seen and "ФП " not in seen
    assert "anna@example.ru" not in seen and "[ПОЧТА]" in seen

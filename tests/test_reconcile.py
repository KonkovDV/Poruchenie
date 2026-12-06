"""Сверка платежа и чека ЮKassa с поручением: что ушло в create_payment, то и должно быть у кассы."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from poruchenie.gateway import Kassa
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, PricedCart, PricedLine, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.reconcile import (
    MAX_SHOWN,
    SHOWN_CHARS,
    Expected,
    ReconcileError,
    payment_problems,
    payment_receipt,
    read_payment,
    read_receipts,
    receipt_problems,
    summary,
)
from poruchenie.shop import load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
MANDATE = "M-0000000001"
CART = price_cart(SHOP, [CartItem("rose-11", 3), CartItem("card-text", 1)])
ARGUMENTS: dict[str, Any] = payment_arguments(MANDATE, CART, Customer(email="buyer@example.com"), SHOP)
KASSA = Kassa("flowers", "100500", True)


def _expected(**kwargs: Any) -> Expected:
    return Expected.of("pay-1", MANDATE, ARGUMENTS, **kwargs)


def _payment(**changes: Any) -> dict[str, Any]:
    return {
        "id": "pay-1",
        "status": "pending",
        "amount": {"value": "7620.00", "currency": "RUB"},
        "description": ARGUMENTS["description"],
    } | changes


def _items() -> list[dict[str, Any]]:
    """Позиции так, как их отдаёт get_receipts: количество — число с точкой."""
    return [item | {"quantity": float(item["quantity"])} for item in ARGUMENTS["receipt"]["items"]]


def _receipt(**changes: Any) -> dict[str, Any]:
    return {
        "id": "rcpt-1",
        "type": "payment",
        "payment_id": "pay-1",
        "status": "succeeded",
        "items": _items(),
        "tax_system_code": 2,
        "settlements": [{"type": "cashless", "amount": {"value": "7620.00", "currency": "RUB"}}],
    } | changes


def _with_line(index: int, **changes: Any) -> dict[str, Any]:
    items = _items()
    items[index] = items[index] | changes
    return _receipt(items=items)


def _plain(problems: list[str]) -> list[str]:
    return [problem.replace("\xa0", " ") for problem in problems]


# Ориентир сверки


def test_expected_is_built_from_the_payment_arguments() -> None:
    expected = _expected(kassa=KASSA)
    assert (expected.payment_id, expected.mandate_id) == ("pay-1", MANDATE)
    assert expected.amount == CART.total
    assert [(line.description, line.quantity, line.payment_mode) for line in expected.lines] == [
        ("11 красных роз", Decimal(3), "full_prepayment"),
        ("Открытка с вашим текстом", Decimal(1), "full_prepayment"),
    ]
    assert sum(line.total for line in expected.lines) == expected.amount
    assert expected.tax_system_code == SHOP.seller.tax_system_code
    assert expected.kassa == KASSA


@pytest.mark.parametrize(
    ("payment_id", "mandate_id", "arguments", "reason"),
    [
        ("", MANDATE, ARGUMENTS, "номер платежа"),
        ("pay-1", "", ARGUMENTS, "код поручения"),
        ("pay-1", MANDATE, ARGUMENTS | {"amount": {"value": "7620.00", "currency": "USD"}}, "в рублях"),
        ("pay-1", MANDATE, ARGUMENTS | {"amount": "7620"}, "в рублях"),
        ("pay-1", MANDATE, {k: v for k, v in ARGUMENTS.items() if k != "receipt"}, "читаемыми позициями"),
        ("pay-1", MANDATE, ARGUMENTS | {"receipt": {"items": [{"description": "?"}]}}, "читаемыми позициями"),
        ("pay-1", MANDATE, ARGUMENTS | {"amount": {"value": "7619.99", "currency": "RUB"}}, "не равна"),
    ],
)
def test_expected_refuses_arguments_the_code_never_builds(
    payment_id: str, mandate_id: str, arguments: Mapping[str, Any], reason: str
) -> None:
    with pytest.raises(ReconcileError, match=reason):
        Expected.of(payment_id, mandate_id, arguments)


def test_boolean_tax_system_is_not_a_tax_system() -> None:
    arguments = ARGUMENTS | {"receipt": ARGUMENTS["receipt"] | {"tax_system_code": True}}
    assert Expected.of("pay-1", MANDATE, arguments).tax_system_code is None


# Платёж


def test_matching_payment_has_no_problems() -> None:
    assert payment_problems(_expected(), _payment()) == []
    assert (
        payment_problems(_expected(kassa=KASSA), _payment(recipient={"account_id": "100500"}, test=True))
        == []
    )


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({"id": "pay-2"}, "номер платежа pay-2 вместо pay-1"),
        ({"id": "pay\n-2"}, "номер платежа без понятного номера вместо pay-1"),
        ({"amount": {"value": "762.00", "currency": "RUB"}}, "сумма платежа 762 ₽ вместо 7 620 ₽"),
        ({"amount": {"value": "7620.00", "currency": "USD"}}, "сумма платежа 7620.00 USD вместо 7 620 ₽"),
        ({"amount": {"value": "7620.00"}}, "сумма платежа 7620.00 без валюты вместо 7 620 ₽"),
        ({"amount": {"value": "много", "currency": "RUB"}}, "сумма платежа не читается"),
        ({"amount": {"value": True, "currency": "RUB"}}, "сумма платежа не читается"),
        ({"amount": {"value": "NaN", "currency": "RUB"}}, "сумма платежа не читается"),
        ({"description": None}, f"в описании платежа нет кода поручения {MANDATE}"),
        (
            {"description": "Поручение M-0000000002: 11 красных роз"},
            f"в описании платежа нет кода поручения {MANDATE}",
        ),
    ],
)
def test_payment_differences_are_named(change: dict[str, Any], problem: str) -> None:
    assert _plain(payment_problems(_expected(), _payment(**change))) == [problem]


def test_payment_of_another_kassa_or_mode_is_caught_when_the_kassa_is_known() -> None:
    foreign = _payment(recipient={"account_id": "777"}, test=True)
    assert payment_problems(_expected(kassa=KASSA), foreign) == [
        "платёж магазина 777, а журнал ведёт кассу 100500"
    ]
    live = _payment(recipient={"account_id": "100500"}, test=False)
    assert payment_problems(_expected(kassa=KASSA), live) == ["платёж боевой, а касса тестовая"]
    sandbox = _payment(test=True)
    assert payment_problems(_expected(kassa=Kassa("flowers", "100500", False)), sandbox) == [
        "платёж тестовый, а касса боевая"
    ]


def test_without_a_known_kassa_only_the_order_is_checked() -> None:
    foreign = _payment(recipient={"account_id": "777"}, test=False)
    assert payment_problems(_expected(), foreign) == []
    assert payment_problems(_expected(kassa=Kassa("flowers")), foreign) == []


# Чек


def test_registered_receipt_with_float_quantities_matches() -> None:
    assert receipt_problems(_expected(), _receipt()) == []


def test_payment_mode_and_subject_are_checked_only_when_the_kassa_sends_them() -> None:
    """В схеме get_receipts у позиции обязательны название, количество, цена и ставка НДС."""
    bare = [
        {k: v for k, v in item.items() if k not in ("payment_mode", "payment_subject")} for item in _items()
    ]
    assert receipt_problems(_expected(), _receipt(items=bare)) == []
    stranger = bare[1] | {"description": "Ваза стеклянная"}
    assert _plain(receipt_problems(_expected(), _receipt(items=[bare[0], stranger]))) == [
        "позицию чека не прочитать"
    ]


def test_receipt_fields_the_kassa_did_not_send_are_not_checked() -> None:
    bare = {k: v for k, v in _receipt().items() if k not in ("tax_system_code", "settlements")}
    assert receipt_problems(_expected(), bare) == []


@pytest.mark.parametrize(
    ("receipt", "problems"),
    [
        (_receipt(type="refund"), ["вид чека «refund» вместо прихода"]),
        (_receipt(payment_id="pay-2"), ["чек по платежу pay-2, а не pay-1"]),
        (
            _with_line(0, amount={"value": "249.00", "currency": "RUB"}),
            [
                "позиция «11 красных роз»: цена 249 ₽ вместо 2 490 ₽",
                "сумма позиций чека 897 ₽ вместо 7 620 ₽",
            ],
        ),
        (
            _with_line(0, quantity=2.0),
            ["позиция «11 красных роз»: количество 2 вместо 3", "сумма позиций чека 5 130 ₽ вместо 7 620 ₽"],
        ),
        (_with_line(1, vat_code=6), ["позиция «Открытка с вашим текстом»: ставка НДС 6 вместо 1"]),
        (
            _with_line(0, payment_mode="full_payment"),
            ["позиция «11 красных роз»: признак расчёта полный расчёт вместо предоплата 100%"],
        ),
        (
            _with_line(0, payment_mode="barter"),
            ["позиция «11 красных роз»: признак расчёта «barter» вместо предоплата 100%"],
        ),
        (
            _with_line(1, payment_subject="excise"),
            ["позиция «Открытка с вашим текстом»: предмет расчёта «excise» вместо «service»"],
        ),
        (_receipt(tax_system_code=1), ["система налогообложения 1 вместо 2"]),
        (_receipt(items=[]), ["в чеке нет позиций"]),
        (_receipt(items=[*_items(), {"description": "?"}]), ["позицию чека не прочитать"]),
    ],
)
def test_receipt_differences_are_named(receipt: dict[str, Any], problems: list[str]) -> None:
    assert _plain(receipt_problems(_expected(), receipt)) == problems


def test_missing_and_extra_lines_are_named() -> None:
    card, roses = _items()[1], _items()[0]
    missing = _plain(receipt_problems(_expected(), _receipt(items=[roses])))
    assert missing == [
        "в чеке нет позиции «Открытка с вашим текстом»",
        "сумма позиций чека 7 470 ₽ вместо 7 620 ₽",
    ]
    swapped = card | {"description": "Ваза стеклянная"}
    extra = _plain(receipt_problems(_expected(), _receipt(items=[roses, swapped])))
    assert extra == [
        "в чеке нет позиции «Открытка с вашим текстом»",
        "в чеке лишняя позиция «Ваза стеклянная»",
    ]


def test_split_lines_with_the_same_name_are_matched_as_a_multiset() -> None:
    """Скидка не делится на количество — позиция в чеке делится на две с одним названием."""
    line = PricedLine(
        "vase-glass",
        "Стеклянная ваза",
        Decimal("100.00"),
        3,
        Decimal("300.00"),
        Decimal("0.01"),
        "commodity",
        1,
    )
    cart = PricedCart(
        "flowers", "pickup", (line,), None, None, Decimal("300.00"), Decimal("0.01"), Decimal("299.99")
    )
    arguments: dict[str, Any] = payment_arguments(MANDATE, cart, Customer(email="buyer@example.com"), SHOP)
    expected = Expected.of("pay-1", MANDATE, arguments)
    sent = [item | {"quantity": float(item["quantity"])} for item in arguments["receipt"]["items"]]
    paid = [{"type": "cashless", "amount": arguments["amount"]}]
    assert [line.quantity for line in expected.lines] == [1, 2]
    assert receipt_problems(expected, _receipt(items=sent[::-1], settlements=paid)) == []
    swapped = [sent[0] | {"quantity": 2.0}, sent[1] | {"quantity": 1.0}]
    assert _plain(receipt_problems(expected, _receipt(items=swapped, settlements=paid))) == [
        "позиция «Стеклянная ваза»: количество 2 вместо 1",
        "позиция «Стеклянная ваза»: количество 1 вместо 2",
        "сумма позиций чека 299,98 ₽ вместо 299,99 ₽",
    ]


@pytest.mark.parametrize(
    ("settlements", "problem"),
    [
        (
            [{"type": "prepayment", "amount": {"value": "7620.00", "currency": "RUB"}}],
            "оплата в чеке — prepayment, а не безналичная (cashless)",
        ),
        (
            [{"type": "cashless", "amount": {"value": "7000.00", "currency": "RUB"}}],
            "оплата в чеке 7 000 ₽ вместо 7 620 ₽",
        ),
        (
            [{"type": "cashless", "amount": {"value": "7620.00", "currency": "USD"}}],
            "оплата в чеке (settlements) не читается",
        ),
        ([], "оплата в чеке (settlements) не читается"),
        ("cashless", "оплата в чеке (settlements) не читается"),
    ],
)
def test_receipt_payment_must_be_cashless_for_the_full_sum(settlements: object, problem: str) -> None:
    assert _plain(receipt_problems(_expected(), _receipt(settlements=settlements))) == [problem]


def test_strings_from_the_kassa_reach_the_owner_clean_and_short() -> None:
    hostile = "Ваза\u200b\u202e стеклянная\x1b[31m " + "очень " * 20
    extra = [*_items(), _items()[1] | {"description": hostile}]
    found = receipt_problems(_expected(), _receipt(items=extra))[0]
    shown = found.removeprefix("в чеке лишняя позиция «").removesuffix("»")
    assert shown.startswith("Ваза стеклянная[31m очень")
    assert len(shown) == SHOWN_CHARS and shown.endswith("…")
    assert all(ch.isprintable() for ch in found)
    assert receipt_problems(_expected(), _receipt(type="\u200b"))[0] == "вид чека «пусто» вместо прихода"


# Выбор чека и сводка


def test_payment_receipt_prefers_the_matching_payment_receipt() -> None:
    refund = _receipt(id="rcpt-r", type="refund")
    settled = _with_line(0, payment_mode="full_payment") | {"id": "rcpt-2"}
    chosen = payment_receipt(_expected(), [refund, settled, _receipt()])
    assert chosen is not None and chosen["id"] == "rcpt-1"


def test_payment_receipt_falls_back_to_the_first_payment_receipt_or_none() -> None:
    wrong = _with_line(0, vat_code=6) | {"id": "rcpt-9"}
    chosen = payment_receipt(_expected(), [_receipt(type="refund"), wrong])
    assert chosen is not None and chosen["id"] == "rcpt-9"
    assert payment_receipt(_expected(), [_receipt(type="refund")]) is None
    assert payment_receipt(_expected(), []) is None


def test_summary_shows_the_first_problems_and_counts_the_rest() -> None:
    problems = [f"расхождение {n}" for n in range(1, MAX_SHOWN + 3)]
    assert summary(problems[:2]) == "расхождение 1; расхождение 2"
    assert summary(problems) == "; ".join(problems[:MAX_SHOWN]) + "; и ещё 2"


# Чтение у кассы


class _Caller:
    def __init__(self, outcome: Outcome) -> None:
        self.outcome = outcome
        self.calls: list[tuple[str, Mapping[str, Any]]] = []

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        self.calls.append((tool, dict(arguments)))
        return self.outcome


def test_reads_go_through_the_right_tools_and_failures_are_none() -> None:
    caller = _Caller(Outcome("ok", "get_payment", {"id": "pay-1", "status": "pending"}))
    assert read_payment(caller, "pay-1") == {"id": "pay-1", "status": "pending"}
    assert caller.calls == [("get_payment", {"id": "pay-1"})]
    assert read_payment(_Caller(Outcome("ok", "get_payment", {"id": "pay-1"})), "pay-1") is None
    assert read_payment(_Caller(Outcome("unknown", "get_payment")), "pay-1") is None

    rows = {"items": [_receipt(), "мусор", 7]}
    caller = _Caller(Outcome("ok", "get_receipts", rows))
    assert read_receipts(caller, "pay-1") == [_receipt()]
    assert caller.calls == [("get_receipts", {"payment_id": "pay-1"})]
    assert read_receipts(_Caller(Outcome("ok", "get_receipts", {"items": None})), "pay-1") == []
    assert read_receipts(_Caller(Outcome("refused", "get_receipts")), "pay-1") is None


def test_simulated_kassa_answers_reconcile_with_the_mandate() -> None:
    """Сквозь сервер MCP: создать платёж, оплатить, дождаться чека — сверка чиста."""
    clock = FakeClock()
    simulator = McpSimulator(clock)
    client = McpClient(SimulatorTransport(simulator), sleep=lambda _: None)
    client.connect()
    created = client.call("create_payment", ARGUMENTS)
    assert created.ok and created.result is not None
    payment_id = str(created.result["id"])
    expected = Expected.of(payment_id, MANDATE, ARGUMENTS)
    payment = read_payment(client, payment_id)
    assert payment is not None and payment_problems(expected, payment) == []
    simulator.pay(payment_id)
    clock.advance(simulator.receipt_delay.total_seconds() + 1)
    receipts = read_receipts(client, payment_id)
    assert receipts is not None
    receipt = payment_receipt(expected, receipts)
    assert receipt is not None and receipt["status"] == "succeeded"
    assert receipt_problems(expected, receipt) == []

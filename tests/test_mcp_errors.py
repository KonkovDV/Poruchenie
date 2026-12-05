from collections.abc import Callable
from typing import Any, get_args

import pytest

from poruchenie.mcp_errors import (
    BUYER_TEMPLATES,
    LIVE_RULES,
    Category,
    ToolError,
    instruct,
    instruct_result,
    parse_tool_error,
)
from poruchenie.mcp_schema import MONEY_TOOLS
from poruchenie.mcp_sim import FakeClock, McpSimulator

RUB = "RUB"


def receipt(value: str) -> dict[str, Any]:
    return {
        "customer": {"email": "buyer@example.com"},
        "items": [
            {
                "description": "Тестовый букет",
                "quantity": 1,
                "amount": {"value": value, "currency": RUB},
                "vat_code": 1,
                "payment_mode": "full_payment",
                "payment_subject": "commodity",
                "measure": "piece",
            }
        ],
        "tax_system_code": 2,
        "internet": True,
    }


def raw(sim: McpSimulator, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Вызов мимо клиента: часть этих ошибок клиент не выпустил бы из своей проверки."""
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    reply = sim.handle(message)
    assert reply is not None
    result: dict[str, Any] = reply["result"]
    return result


def texts(result: dict[str, Any]) -> list[str]:
    assert result["isError"] is True
    return [part["text"] for part in result["content"]]


def payment(sim: McpSimulator, value: str = "10.00", *, paid: bool = True, save: str = "none") -> str:
    created = raw(
        sim,
        "create_payment",
        {"amount": {"value": value, "currency": RUB}, "receipt": receipt(value), "save_payment_method": save},
    )
    payment_id: str = created["structuredContent"]["id"]
    if paid:
        sim.pay(payment_id)
    return payment_id


def refund(
    sim: McpSimulator, payment_id: str, value: str, receipt_value: str | None = None
) -> dict[str, Any]:
    arguments = {
        "payment_id": payment_id,
        "amount": {"value": value, "currency": RUB},
        "receipt": receipt(receipt_value or value),
    }
    return raw(sim, "create_refund", arguments)


def pay_call(value: str, currency: str = RUB, **extra: Any) -> Callable[[McpSimulator], list[str]]:
    def situation(sim: McpSimulator) -> list[str]:
        arguments = {"amount": {"value": value, "currency": currency}, "receipt": receipt("10.00"), **extra}
        return texts(raw(sim, "create_payment", arguments))

    return situation


def fully_refunded(sim: McpSimulator) -> list[str]:
    paid = payment(sim)
    assert refund(sim, paid, "10.00")["isError"] is False
    return texts(refund(sim, paid, "1.00"))


def over_remaining(sim: McpSimulator) -> list[str]:
    paid = payment(sim, "11.00")
    assert refund(sim, paid, "3.00")["isError"] is False
    return texts(refund(sim, paid, "9.00"))


Situation = Callable[[McpSimulator], list[str]]

# Ошибки из журнала живого прогона 05.12: что сделали, инструмент, content ответа,
# ожидаемые действие и шаблон, как воспроизвести на симуляторе.
LIVE_ERRORS: list[tuple[str, str, list[str], tuple[str, str | None], Situation]] = [
    (
        "платёж без чека (V4, N5)",
        "create_payment",
        ["invalid_request", "Receipt is missing or illegal", "receipt"],
        ("hand_over", "handed_over"),
        lambda sim: texts(raw(sim, "create_payment", {"amount": {"value": "1.00", "currency": RUB}})),
    ),
    (
        "чек не на сумму платежа (N1)",
        "create_payment",
        [
            "invalid_request",
            "Invalid parameter's value (for example, the value is illegal or its format is incorrect). "
            "Send the value in accordance with the documentation.",
            "receipt.items.amount",
        ],
        ("hand_over", "handed_over"),
        lambda sim: texts(
            raw(
                sim,
                "create_payment",
                {"amount": {"value": "10.00", "currency": RUB}, "receipt": receipt("9.00")},
            )
        ),
    ),
    (
        "сумма 10,00 (N3)",
        "create_payment",
        [
            "invalid_request",
            "Error in the payment amount. Specify the amount in correct format. For example, 100.00",
            "amount.value",
        ],
        ("hand_over", "handed_over"),
        pay_call("10,00"),
    ),
    (
        "сумма 0.00 (N9)",
        "create_payment",
        [
            "invalid_request",
            "Error in the payment amount. Specify the amount in correct format. For example, 100.00",
            "amount.value",
        ],
        ("hand_over", "handed_over"),
        pay_call("0.00"),
    ),
    (
        "доллары (N10)",
        "create_payment",
        [
            "invalid_request",
            "Incorrect currency of payment. The value of the amount.currency parameter doesn't "
            "correspond with the settings of your store. Specify another currency value in the request "
            "or contact the YooMoney manager to change the settings",
            "amount.currency",
        ],
        ("hand_over", "handed_over"),
        pay_call("10.00", "USD"),
    ),
    (
        "описание длиннее 128 (N4)",
        "create_payment",
        [
            "Tool (create_payment) input validation failed: Validation failed: "
            "JSON schema validation errors: [/description: must be at most 128 characters long]"
        ],
        ("hand_over", "handed_over"),
        pay_call("10.00", description="Я" * 129),
    ),
    (
        "автоплатёж по несохранённой карте (N6)",
        "create_payment",
        [
            "invalid_request",
            "This payment_method is not saved. Specify it with the saved=true value",
            "payment_method_id",
        ],
        ("tell_buyer", "autopay_card_missing"),
        lambda sim: pay_call("10.00", payment_method_id=payment(sim))(sim),
    ),
    (
        "возврат неоплаченного платежа (R0)",
        "create_refund",
        [
            "invalid_request",
            "You can't make a refund since the payment from customer hasn't been received yet. "
            "Wait until the payment status changes to succeeded and repeat your request for making "
            "the refund. If you are making a two-stage payment, wait until the payment status changes "
            "to waiting_for_capture and cancel the payment",
            "payment_id",
        ],
        ("tell_buyer", "refund_not_paid"),
        lambda sim: texts(refund(sim, payment(sim, paid=False), "1.00")),
    ),
    (
        "возврат полностью возвращённого (R3)",
        "create_refund",
        ["invalid_request", "Payment is already completely refunded. You can not return it.", "amount.value"],
        ("tell_buyer", "already_refunded"),
        fully_refunded,
    ),
    (
        "чек возврата не на сумму возврата (N7)",
        "create_refund",
        [
            "invalid_request",
            "An error occurred during the creation of receipt: no reason provided. Check if the "
            "receipt details you have specified are correct and try sending the request again",
            "receipt",
        ],
        ("hand_over", "handed_over"),
        lambda sim: texts(refund(sim, payment(sim, "7.00"), "1.00", receipt_value="2.00")),
    ),
    (
        "чужой или несуществующий платёж (N8)",
        "get_payment",
        [
            "not_found",
            "Incorrect payment_id. Payment doesn't exist or access denied. Specify the payment ID created in "
            "your store.",
            "payment_id",
        ],
        ("retry", None),
        lambda sim: texts(raw(sim, "get_payment", {"id": "00000000-000f-5000-9000-000000000000"})),
    ),
]


@pytest.mark.parametrize(
    ("name", "tool", "content", "expected", "situation"),
    LIVE_ERRORS,
    ids=[case[0] for case in LIVE_ERRORS],
)
def test_each_live_error_gives_its_instruction(
    name: str, tool: str, content: list[str], expected: tuple[str, str | None], situation: Situation
) -> None:
    instruction = instruct(tool, "refused", parse_tool_error(content))
    assert (instruction.action, instruction.template) == expected, name
    assert instruction.for_model
    assert (instruction.buyer_text is None) == (expected[1] is None)


@pytest.mark.parametrize(
    ("name", "tool", "content", "expected", "situation"),
    LIVE_ERRORS,
    ids=[case[0] for case in LIVE_ERRORS],
)
def test_simulator_answers_with_the_live_texts(
    name: str, tool: str, content: list[str], expected: tuple[str, str | None], situation: Situation
) -> None:
    assert situation(McpSimulator(FakeClock())) == content, name


def test_refund_over_remaining_is_handed_over() -> None:
    # Вживую записаны только код и поле: «invalid_request», «amount.value» при остатке 8 ₽ из 11 ₽.
    content = over_remaining(McpSimulator(FakeClock()))
    assert (content[0], content[2]) == ("invalid_request", "amount.value")
    instruction = instruct("create_refund", "refused", parse_tool_error(content))
    assert (instruction.action, instruction.template) == ("hand_over", "handed_over")
    assert "get_refunds" in instruction.for_model


def test_two_error_forms_are_parsed() -> None:
    yookassa = parse_tool_error(["invalid_request", "Receipt is missing or illegal", "receipt"])
    assert (yookassa.category, yookassa.code, yookassa.field) == ("yookassa", "invalid_request", "receipt")
    schema = parse_tool_error(
        ["Tool (get_refunds) input validation failed: [/limit: must have a maximum value of 100]"]
    )
    assert (schema.category, schema.field) == ("schema", "limit")
    other = parse_tool_error(["что-то пошло не так"])
    assert other.category == "protocol"


def test_unknown_outcome_read_retries_money_waits_for_search() -> None:
    lost = ToolError("http", "http_502", "HTTP 502")
    assert instruct("get_payment", "unknown", lost).action == "retry"
    money = instruct("create_payment", "unknown", lost)
    assert (money.action, money.template) == ("hand_over", "operation_checking")
    assert "get_payments" in money.for_model
    assert "90 с" in money.for_model


def test_schema_error_on_a_read_asks_to_fix_arguments() -> None:
    error = parse_tool_error(
        ["Tool (get_refunds) input validation failed: [/limit: must have a maximum value of 100]"]
    )
    instruction = instruct("get_refunds", "refused", error)
    assert instruction.action == "retry"
    assert "limit" in instruction.for_model


def test_money_tools_never_get_retry() -> None:
    for tool in MONEY_TOOLS:
        for status in ("refused", "unknown", "not_sent"):
            for category in get_args(Category):
                instruction = instruct(tool, status, ToolError(category, "code", "текст", "field"))
                assert instruction.action != "retry", (tool, status, category)
                assert instruction.template in BUYER_TEMPLATES


def test_every_rule_points_to_a_real_template() -> None:
    for rule in LIVE_RULES:
        template = rule.instruction.template
        assert template is None or template in BUYER_TEMPLATES
        assert (rule.instruction.action == "retry") == (template is None)
        assert rule.tool not in MONEY_TOOLS or rule.instruction.action != "retry"


def test_declined_autopay_is_told_to_the_buyer() -> None:
    autopay = {"payment_method_id": "00000000-000f-5001-9000-00000000c0de"}
    instruction = instruct_result("create_payment", autopay, {"status": "canceled"})
    assert instruction is not None
    assert (instruction.action, instruction.template) == ("tell_buyer", "autopay_declined")
    assert instruct_result("create_payment", autopay, {"status": "succeeded"}) is None
    assert instruct_result("create_payment", {}, {"status": "pending"}) is None

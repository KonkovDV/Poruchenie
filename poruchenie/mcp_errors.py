"""Ошибки MCP ЮKassa как инструкции для модели: повторить, передать человеку или сказать покупателю.

Живой сервер MCP ЮKassa отвечает ошибками двух видов. Ошибка ЮKassa — три текста в `content`: код,
описание и поле (`invalid_request`, «Receipt is missing or illegal», `receipt`). Ошибка схемы MCP —
одна строка «Tool (create_payment) input validation failed: …». Решение принимается по коду и полю,
а не по догадке модели.

Действий три. «Исправить и повторить» — только для чтения. Денежные инструменты (`create_payment`,
`create_refund`, `create_invoice`) автоматически не повторяются никогда: ключа идемпотентности
на сервере нет, и 05.12 два одинаковых `create_refund` дали два возврата. Покупатель получает
текст из шаблона, а не пересказ модели: так обещание о деньгах не появится в чате случайно.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal

from poruchenie.mcp_schema import MONEY_TOOLS

Action = Literal["retry", "hand_over", "tell_buyer"]
Status = Literal["ok", "refused", "unknown", "not_sent"]
Category = Literal[
    "yookassa",  # ошибка ЮKassa: код, описание, поле
    "schema",  # сервер не принял аргументы по своей схеме
    "local_schema",  # наша проверка по живой схеме до отправки
    "rpc",  # ошибка JSON-RPC
    "auth",  # HTTP 401 и 403: токен не принят
    "rate_limit",  # HTTP 429
    "http",  # прочие ответы HTTP
    "network",  # соединение, таймаут
    "protocol",  # ответ не по протоколу
    "disabled",  # инструмент выключен сверкой tools/list или стоп-краном
    "config",  # нет токена в окружении
]

BUYER_TEMPLATES: Final[Mapping[str, str]] = {
    "handed_over": "Не получилось завершить это автоматически. Я передал вопрос сотруднику магазина — "
    "он ответит здесь же.",
    "service_unavailable": "Оплата в чате сейчас недоступна. Я передал вопрос сотруднику магазина — "
    "он ответит здесь же.",
    "try_later": "Платёжный сервис сейчас не ответил, операция не выполнена. Попробуйте ещё раз "
    "через пару минут.",
    "operation_checking": "Проверяю в ЮKassa, как прошла операция. Пожалуйста, ничего не повторяйте — "
    "я напишу здесь же.",
    "refund_not_paid": "Оплата по этому заказу ещё не поступила, поэтому вернуть деньги пока нельзя.",
    "already_refunded": "Деньги по этому заказу уже возвращены полностью.",
    "autopay_card_missing": "Автоплатёж не прошёл: сохранённая карта недоступна. Оплатить можно по новой "
    "ссылке на странице ЮKassa.",
    "autopay_declined": "Автоплатёж не прошёл: банк отклонил списание. Сам я его повторять не буду — "
    "оплатить можно по новой ссылке другой картой или кошельком.",
}


@dataclass(frozen=True)
class ToolError:
    """Почему вызов не дал результата: категория, код, текст и поле аргументов, если известно."""

    category: Category
    code: str
    message: str
    field: str | None = None
    retry_after: float | None = None


@dataclass(frozen=True)
class Instruction:
    """Что делать дальше: действие, указание модели и шаблон ответа покупателю."""

    action: Action
    for_model: str
    template: str | None = None

    @property
    def buyer_text(self) -> str | None:
        return None if self.template is None else BUYER_TEMPLATES[self.template]


_YOOKASSA_CODE = re.compile(r"^[a-z][a-z_]*$")
_SCHEMA_ERROR = re.compile(r"^Tool \((?P<tool>[^)]*)\) input validation failed")
_SCHEMA_FIELD = re.compile(r"\[/(?P<field>[^:\]\s]+)")


def parse_tool_error(texts: Sequence[str]) -> ToolError:
    """Разбор `content` ответа с `isError: true` в одну из двух живых форм ошибок."""
    if len(texts) == 3 and _YOOKASSA_CODE.match(texts[0]):  # noqa: PLR2004 — код, описание, поле
        return ToolError("yookassa", texts[0], texts[1], texts[2] or None)
    joined = " ".join(texts).strip() or "сервер вернул ошибку без текста"
    if _SCHEMA_ERROR.match(joined):
        field = _SCHEMA_FIELD.search(joined)
        return ToolError(
            "schema", "input_validation", joined, field["field"].replace("/", ".") if field else None
        )
    return ToolError("protocol", "unrecognized_error", joined)


@dataclass(frozen=True)
class _Rule:
    tool: str
    code: str
    field: str
    marker: str  # подстрока описания, если по коду и полю случаи не различить
    instruction: Instruction


_HAND_OVER = "Операцию с деньгами не повторяйте. Передайте разговор сотруднику магазина: "

# Каждая ошибка живого прогона 05.12 (журнал вызовов и разбор) — со своей инструкцией.
LIVE_RULES: Final[tuple[_Rule, ...]] = (
    _Rule(
        "create_payment",
        "invalid_request",
        "receipt",
        "",
        Instruction(
            "hand_over",
            _HAND_OVER + "чек не передан или повреждён, а без чека касса платёж не примет.",
            "handed_over",
        ),
    ),
    _Rule(
        "create_payment",
        "invalid_request",
        "receipt.items.amount",
        "",
        Instruction("hand_over", _HAND_OVER + "сумма позиций чека не равна сумме платежа.", "handed_over"),
    ),
    _Rule(
        "create_payment",
        "invalid_request",
        "amount.value",
        "",
        Instruction(
            "hand_over",
            _HAND_OVER + "сумма не в формате 1234.50 или не больше нуля; её считает код, а не модель.",
            "handed_over",
        ),
    ),
    _Rule(
        "create_payment",
        "invalid_request",
        "amount.currency",
        "",
        Instruction("hand_over", _HAND_OVER + "магазин принимает только рубли (RUB).", "handed_over"),
    ),
    _Rule(
        "create_payment",
        "invalid_request",
        "payment_method_id",
        "",
        Instruction(
            "tell_buyer",
            "Сохранённого способа оплаты нет. Автоплатёж не повторяйте и id не подбирайте; "
            "скажите покупателю по шаблону, новую ссылку выпустит код после его подтверждения.",
            "autopay_card_missing",
        ),
    ),
    _Rule(
        "create_refund",
        "invalid_request",
        "payment_id",
        "",
        Instruction(
            "tell_buyer",
            "Платёж ещё не оплачен, возвращать нечего. Возврат не повторяйте; скажите покупателю по шаблону.",
            "refund_not_paid",
        ),
    ),
    _Rule(
        "create_refund",
        "invalid_request",
        "amount.value",
        "completely refunded",
        Instruction(
            "tell_buyer",
            "Платёж уже возвращён полностью. Новый возврат не создавайте; скажите покупателю по шаблону.",
            "already_refunded",
        ),
    ),
    _Rule(
        "create_refund",
        "invalid_request",
        "amount.value",
        "",
        Instruction(
            "hand_over",
            _HAND_OVER + "сумма возврата больше остатка платежа; остаток сверяется по get_refunds.",
            "handed_over",
        ),
    ),
    _Rule(
        "create_refund",
        "invalid_request",
        "receipt",
        "",
        Instruction(
            "hand_over",
            _HAND_OVER + "чек возврата не принят: сумма позиций должна равняться сумме возврата.",
            "handed_over",
        ),
    ),
    _Rule(
        "get_payment",
        "not_found",
        "payment_id",
        "",
        Instruction(
            "retry",
            "Платежа с таким id в магазине нет. Возьмите id из заказа или из ответа create_payment "
            "и повторите; не подставляйте придуманный id.",
        ),
    ),
)

_RETRY_LATER = Instruction("retry", "Сервер не ответил. Повторите то же чтение через 2–3 секунды.")
_UNKNOWN_MONEY = Instruction(
    "hand_over",
    "Исход операции с деньгами неизвестен: она могла пройти. Не повторяйте её. Код сам ищет операцию "
    "по коду поручения в get_payments или get_refunds и ждёт отставания списка до 90 с; "
    "если не нашёл — решает человек.",
    "operation_checking",
)
_SERVICE_DOWN = Instruction(
    "hand_over",
    "Инструмент MCP недоступен: токен не принят, инструмент изменился или выключен. "
    "Ничего не повторяйте, передайте разговор сотруднику магазина.",
    "service_unavailable",
)
_MONEY_NOT_DONE = Instruction(
    "tell_buyer",
    "Операция с деньгами не выполнена: сервер её не принял к обработке. Сами не повторяйте; "
    "покупатель может нажать кнопку ещё раз позже.",
    "try_later",
)


def _generic(tool: str, status: Status, error: ToolError) -> Instruction:
    money = tool in MONEY_TOOLS
    if status == "unknown":
        return _UNKNOWN_MONEY if money else _RETRY_LATER
    if error.category in ("auth", "disabled", "config", "rpc", "http"):
        return _SERVICE_DOWN
    if error.category in ("rate_limit", "network"):
        return _MONEY_NOT_DONE if money else _RETRY_LATER
    if money:
        return Instruction(
            "hand_over", _HAND_OVER + f"сервер отклонил аргументы ({error.message}).", "handed_over"
        )
    return Instruction("retry", f"Исправьте аргументы {tool} и повторите: {error.message}")


def instruct(tool: str, status: Status, error: ToolError) -> Instruction:
    """Инструкция по ошибке вызова. Денежному инструменту «повторить» не выдаётся никогда."""
    for rule in LIVE_RULES:
        if (
            (rule.tool, rule.code, rule.field) == (tool, error.code, error.field)
            and error.category == "yookassa"
            and rule.marker in error.message
        ):
            return rule.instruction
    instruction = _generic(tool, status, error)
    if tool in MONEY_TOOLS and instruction.action == "retry":
        return Instruction("hand_over", _HAND_OVER + error.message, "handed_over")
    return instruction


def instruct_result(tool: str, arguments: Mapping[str, Any], result: Mapping[str, Any]) -> Instruction | None:
    """Успешный ответ, о котором всё же надо сказать: отказ автоплатежа виден сразу как `canceled`."""
    if tool == "create_payment" and arguments.get("payment_method_id") and result.get("status") == "canceled":
        return Instruction(
            "tell_buyer",
            "Автоплатёж отклонён банком, причины в MCP нет. Не повторяйте его; скажите покупателю "
            "по шаблону и сообщите владельцу.",
            "autopay_declined",
        )
    return None

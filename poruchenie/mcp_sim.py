"""Симулятор сервера MCP ЮKassa: девять инструментов по живому снимку `tools/list` тестового сервера.

Шлюз, циклы и оценка проверяются без сети и без тестового магазина, но на том поведении, которое
сервер показал вживую 05.12.2026:

- платёж `pending`, пока тест не оплатит его крючком `pay`; отказ банка оставляет его `pending`;
  неоплаченный платёж отменяется через `payment_ttl` (вживую около 62 минут);
- чек регистрируется через `receipt_delay` (вживую 20–25 с), списки отстают на `list_lag` (3 с; вживую 19 с);
- через MCP защиты от дублей нет: два одинаковых `create_refund` дают два возврата; через фасад API
  (`rest`, `ApiSimulatorHandler`) повтор с тем же ключом идемпотентности отдаёт первую операцию;
- сохранённый способ оплаты — это id первого платежа, автоплатёж по нему проходит сразу;
- чек обязателен, сумма его позиций равна сумме платежа или возврата;
- страницы — по `cursor`, ответ отдаёт `next_cursor`.

Аргументы проверяются по живой схеме строго: лишний ключ — ошибка схемы. Живой сервер лишний ключ
молча игнорирует (так `next_cursor` превращается в первую страницу), поэтому строгий симулятор ловит
то, что живой спрячет. `strict=False` повторяет живое поведение.
"""

from __future__ import annotations

import base64
import copy
import email.message
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from typing import Any, Final, Literal, Protocol

from poruchenie.mcp import NotSentError, UnknownOutcomeError
from poruchenie.mcp_schema import load_snapshot, validate_arguments
from poruchenie.money import CURRENCY, KOPECK, format_amount

SUPPORTED_VERSIONS: Final = ("2025-11-25", "2025-06-18")
PAYMENT_TTL: Final = timedelta(minutes=62)
RECEIPT_DELAY: Final = timedelta(seconds=23)
# Вживую список отстал на 19 с (docs/MCP_FACTS.md, строка 4). По умолчанию у симулятора 3 с, чтобы
# тесты не крутили часы ради каждой записи; живые 19 с проверяет
# tests/test_gateway.py::test_lost_payment_is_found_at_live_list_lag.
LIST_LAG: Final = timedelta(seconds=3)
DEFAULT_LIMIT: Final = 10
_AMOUNT: Final = re.compile(r"^\d{1,12}(\.\d{1,2})?$")

ApiError = tuple[str, str, str]  # код, описание, поле — три текста в content, как у живого сервера

# Дословно из журнала живого прогона 05.12.
NO_RECEIPT: Final[ApiError] = ("invalid_request", "Receipt is missing or illegal", "receipt")
BAD_AMOUNT: Final[ApiError] = (
    "invalid_request",
    "Error in the payment amount. Specify the amount in correct format. For example, 100.00",
    "amount.value",
)
BAD_CURRENCY: Final[ApiError] = (
    "invalid_request",
    "Incorrect currency of payment. The value of the amount.currency parameter doesn't correspond with the "
    "settings of your store. Specify another currency value in the request or contact the YooMoney manager "
    "to change the settings",
    "amount.currency",
)
BAD_RECEIPT_SUM: Final[ApiError] = (
    "invalid_request",
    "Invalid parameter's value (for example, the value is illegal or its format is incorrect). "
    "Send the value in accordance with the documentation.",
    "receipt.items.amount",
)
BAD_REFUND_RECEIPT: Final[ApiError] = (
    "invalid_request",
    "An error occurred during the creation of receipt: no reason provided. Check if the receipt details "
    "you have specified are correct and try sending the request again",
    "receipt",
)
METHOD_NOT_SAVED: Final[ApiError] = (
    "invalid_request",
    "This payment_method is not saved. Specify it with the saved=true value",
    "payment_method_id",
)
REFUND_NOT_PAID: Final[ApiError] = (
    "invalid_request",
    "You can't make a refund since the payment from customer hasn't been received yet. Wait until the "
    "payment status changes to succeeded and repeat your request for making the refund. If you are making "
    "a two-stage payment, wait until the payment status changes to waiting_for_capture "
    "and cancel the payment",
    "payment_id",
)
FULLY_REFUNDED: Final[ApiError] = (
    "invalid_request",
    "Payment is already completely refunded. You can not return it.",
    "amount.value",
)
PAYMENT_NOT_FOUND: Final[ApiError] = (
    "not_found",
    "Incorrect payment_id. Payment doesn't exist or access denied. "
    "Specify the payment ID created in your store.",
    "payment_id",
)
# Ниже текстов в журнале нет: у возврата сверх остатка вживую записаны только код и поле.
OVER_REFUND: Final[ApiError] = (
    "invalid_request",
    "Refund amount exceeds the amount available for refund",
    "amount.value",
)
REFUND_NOT_FOUND: Final[ApiError] = ("not_found", "Incorrect refund_id. Refund doesn't exist.", "refund_id")
INVOICE_NOT_FOUND: Final[ApiError] = (
    "not_found",
    "Incorrect invoice_id. Invoice doesn't exist.",
    "invoice_id",
)
BAD_CURSOR: Final[ApiError] = ("invalid_request", "Incorrect cursor value", "cursor")
# Ошибки фасада API: коды и поля — по документации API ЮKassa, тексты вживую не сверены.
NO_IDEMPOTENCE_KEY: Final[ApiError] = (
    "invalid_request",
    "Idempotence-Key header is missing",
    "Idempotence-Key",
)
IDEMPOTENCE_DUPLICATE: Final[ApiError] = ("invalid_request", "Idempotence key duplicated", "Idempotence-Key")
BAD_REQUEST: Final[ApiError] = ("invalid_request", "Request is not valid JSON or has wrong types", "")
# Второй чек (`POST /v3/receipts`): тексты не сняты с живого сервера, коды и поля — по документации API.
RECEIPT_NO_PAYMENT: Final[ApiError] = (
    "invalid_request",
    "Payment with this id not found or not succeeded",
    "payment_id",
)
RECEIPT_BAD_SETTLEMENTS: Final[ApiError] = (
    "invalid_request",
    "The sum of settlements doesn't match the sum of items",
    "settlements",
)
NO_SUCH_PATH: Final[ApiError] = ("not_found", "Resource not found", "")
ACCOUNT: Final[Mapping[str, Any]] = {
    "account_id": "100500",
    "test": True,
    "fiscalization": {"enabled": True, "provider": "atol"},
    "fiscalization_enabled": True,
    "status": "enabled",
}
REST_ONE: Final[Mapping[str, str]] = {
    "payments": "get_payment",
    "refunds": "get_refund",
    "invoices": "get_invoice",
}
REST_MANY: Final[Mapping[tuple[str, str], str]] = {
    ("POST", "payments"): "create_payment",
    ("GET", "payments"): "get_payments",
    ("POST", "refunds"): "create_refund",
    ("GET", "refunds"): "get_refunds",
    ("POST", "invoices"): "create_invoice",
    ("GET", "receipts"): "get_receipts",
}
REST_LISTS: Final = frozenset({"get_payments", "get_refunds", "get_receipts"})

Args = dict[str, Any]
View = dict[str, Any]


class Clock(Protocol):
    def now(self) -> datetime: ...


@dataclass
class FakeClock:
    """Часы симулятора: время двигает тест."""

    moment: datetime = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> None:
        self.moment += timedelta(seconds=seconds)


class WallClock:
    """Настоящие часы для живой кассы: `advance` ждёт по-настоящему."""

    def now(self) -> datetime:
        return datetime.now(UTC)

    def advance(self, seconds: float) -> None:
        time.sleep(seconds)


class SimulatorError(ValueError):
    """Крючок теста вызван не к месту: платёж уже оплачен, отменён или не существует."""


class _Refused(Exception):  # noqa: N818 — внутренний сигнал ошибки ЮKassa, наружу уходит текстами
    def __init__(self, error: ApiError) -> None:
        self.error = error
        super().__init__(error[1])


@dataclass
class _Payment:
    id: str
    amount: Decimal
    created: datetime
    receipt: Mapping[str, Any]
    description: str | None = None
    save: str | None = None
    method_id: str | None = None
    method_type: str | None = None
    invoice_id: str | None = None
    status: str = "pending"
    declines: int = 0


@dataclass
class _Refund:
    id: str
    payment_id: str
    amount: Decimal
    created: datetime
    description: str | None = None
    status: str = "succeeded"
    reason: str | None = None  # cancellation_details.reason отменённого возврата
    receipt: Mapping[str, Any] | None = None  # чек возврата ждёт, пока возврат не пройдёт


@dataclass
class _Receipt:
    id: str
    kind: str
    payment_id: str
    refund_id: str | None
    data: Mapping[str, Any]
    created: datetime


@dataclass
class _Invoice:
    id: str
    amount: Decimal
    created: datetime
    expires: datetime
    receipt: Mapping[str, Any]
    description: str | None = None
    paid_by: str | None = None
    status: str = "pending"


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _money(amount: Decimal) -> View:
    return {"value": format_amount(amount), "currency": CURRENCY}


def _rpc_result(request_id: object, result: Mapping[str, Any]) -> View:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: object, code: int, message: str) -> View:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _texts(texts: Iterable[str], *, error: bool) -> View:
    return {"content": [{"type": "text", "text": text} for text in texts], "isError": error}


def _rest_error(error: ApiError) -> View:
    code, description, parameter = error
    view: View = {"type": "error", "code": code, "description": description}
    if parameter:
        view["parameter"] = parameter
    return view


def _rest_item(tool: str, item: View) -> View:
    """Запись в полях сервера MCP → запись API: ссылка в `confirmation`, способ — в `payment_method`."""
    view = dict(item)
    if tool in ("create_payment", "get_payment", "get_payments"):
        url = view.pop("confirmation_url", None)
        if url is not None:
            view["confirmation"] = {"type": "redirect", "confirmation_url": url}
        method_id = view.pop("payment_method_id", None)
        if method_id is not None:
            view["payment_method"] = {"type": "bank_card", "id": method_id, "saved": True}
        view["paid"] = view["status"] == "succeeded"
    elif tool in ("create_invoice", "get_invoice"):
        url = view.pop("url", None)
        if url is not None:
            view["delivery_method"] = {"type": "self", "url": url}
    return view


def _rest_result(tool: str, data: View) -> View:
    if tool not in REST_LISTS:
        return _rest_item(tool, data)
    page: View = {"type": "list", "items": [_rest_item(tool, item) for item in data["items"]]}
    if "next_cursor" in data:
        page["next_cursor"] = data["next_cursor"]
    return page


def _rest_body_args(tool: str, body: Mapping[str, Any]) -> Args:
    """Тело запроса API → аргументы инструмента; поля API без пары у инструмента отбрасываются."""
    if tool == "create_refund":
        return dict(body)
    if tool == "create_invoice":
        data = body.get("payment_data") or {}
        args: Args = {
            "amount": data.get("amount"),
            "cart": body.get("cart"),
            "expires_at": body.get("expires_at"),
        }
        args.update({key: data[key] for key in ("receipt", "description") if key in data})
        if "description" in body:
            args["description"] = body["description"]
        recipient = data.get("recipient") or {}
    else:
        skip = ("capture", "confirmation", "recipient", "save_payment_method")
        args = {key: value for key, value in body.items() if key not in skip}
        save = body.get("save_payment_method")
        if isinstance(save, bool):
            args["save_payment_method"] = "required" if save else "none"
        recipient = body.get("recipient") or {}
    if recipient.get("gateway_id") is not None:
        args["gateway_id"] = recipient["gateway_id"]
    return args


def _in_range(moment: datetime, args: Args) -> bool:
    low, high = args.get("created_at_gte"), args.get("created_at_lte")
    return (low is None or moment >= datetime.fromisoformat(low)) and (
        high is None or moment <= datetime.fromisoformat(high)
    )


class McpSimulator:
    """Сервер MCP ЮKassa в том же процессе: JSON-RPC на входе, ответы и ошибки — как у живого."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        tools: Sequence[Mapping[str, Any]] | None = None,
        versions: tuple[str, ...] = SUPPORTED_VERSIONS,
        payment_ttl: timedelta = PAYMENT_TTL,
        receipt_delay: timedelta = RECEIPT_DELAY,
        list_lag: timedelta = LIST_LAG,
        strict: bool = True,
        structured: bool = True,
    ) -> None:
        self.clock: Clock = clock or FakeClock()
        self.tools: list[dict[str, Any]] = [
            copy.deepcopy(dict(tool)) for tool in (load_snapshot() if tools is None else tools)
        ]
        self.versions = versions
        self.payment_ttl = payment_ttl
        self.receipt_delay = receipt_delay
        self.list_lag = list_lag
        self.strict = strict
        self.structured = structured
        # Сбой страниц: ignore — курсор не понят, снова первая страница; stuck — next_cursor не двигается.
        self.cursor_fault: Literal["none", "ignore", "stuck"] = "none"
        self.calls: list[tuple[str, Args]] = []
        self._payments: dict[str, _Payment] = {}
        self._refunds: dict[str, _Refund] = {}
        self._receipts: dict[str, _Receipt] = {}
        self._invoices: dict[str, _Invoice] = {}
        self._methods: dict[str, bool] = {}  # сохранённый способ оплаты → банк отклоняет автоплатёж
        self._refund_ending: tuple[str, str | None] = ("succeeded", None)  # чем касса кончает возвраты
        self._keys: dict[str, tuple[str, Any, tuple[int, View]]] = {}  # ключ идемпотентности → ответ API
        self._api_tools = {str(tool["name"]): tool for tool in load_snapshot()}
        self.account: View = copy.deepcopy(dict(ACCOUNT))
        self._seq = 0
        self._handlers: dict[str, Callable[[Args], View]] = {
            "create_payment": self._create_payment,
            "get_payment": self._get_payment,
            "get_payments": self._get_payments,
            "create_invoice": self._create_invoice,
            "get_invoice": self._get_invoice,
            "create_refund": self._create_refund,
            "get_refund": self._get_refund,
            "get_refunds": self._get_refunds,
            "get_receipts": self._get_receipts,
        }

    # --- протокол -------------------------------------------------------------------------------

    def handle(self, message: Mapping[str, Any]) -> View | None:
        """Один запрос JSON-RPC; на уведомление ответа нет."""
        if "id" not in message:
            return None
        request_id, method = message["id"], message.get("method")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if message.get("jsonrpc") != "2.0" or not isinstance(method, str):
            return _rpc_error(request_id, -32600, "Invalid Request")
        if method == "tools/call":
            return self._tools_call(request_id, params)
        simple: dict[str, Callable[[Args], View]] = {
            "initialize": self._initialize,
            "ping": lambda _: {},
            "tools/list": lambda _: {"tools": copy.deepcopy(self.tools)},
        }
        handler = simple.get(method)
        if handler is None:
            return _rpc_error(request_id, -32601, f"Method not found: {method}")
        return _rpc_result(request_id, handler(params))

    def _initialize(self, params: Args) -> View:
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in self.versions else self.versions[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "yookassa-mcp-simulator", "version": "2026-12-05"},
        }

    def _tools_call(self, request_id: object, params: Args) -> View:
        name, args = params.get("name"), params.get("arguments", {})
        self.calls.append((str(name), copy.deepcopy(args) if isinstance(args, dict) else {}))
        tool = next((t for t in self.tools if t.get("name") == name), None)
        if tool is None or name not in self._handlers:
            return _rpc_error(request_id, -32602, f"Unknown tool: {name}")
        issues = validate_arguments(tool.get("inputSchema", {}), args, strict=self.strict)
        if issues:
            listed = ", ".join(issue.server_text() for issue in issues)
            text = (
                f"Tool ({name}) input validation failed: "
                f"Validation failed: JSON schema validation errors: [{listed}]"
            )
            return _rpc_result(request_id, _texts([text], error=True))
        self._settle()
        try:
            data = self._handlers[str(name)](args)
        except _Refused as refused:
            return _rpc_result(request_id, _texts(refused.error, error=True))
        result = _texts([json.dumps(data, ensure_ascii=False, separators=(",", ":"))], error=False)
        if self.structured:
            result["structuredContent"] = data
        return _rpc_result(request_id, result)

    # --- фасад API ЮKassa (REST v3) --------------------------------------------------------------

    def rest(
        self,
        method: str,
        path: str,
        query: Mapping[str, str],
        body: Mapping[str, Any] | None,
        key: str | None,
    ) -> tuple[int, View]:
        """Запрос к API ЮKassa: те же платежи, возвраты и чеки, коды HTTP и ключ идемпотентности.

        POST без ключа — отказ. Повтор с тем же ключом и тем же телом отдаёт первый ответ и ничего
        не проводит; тот же ключ с другим телом — отказ.
        """
        if method != "POST":
            return self._rest_once(method, path, query, body)
        if not key:
            return HTTPStatus.BAD_REQUEST, _rest_error(NO_IDEMPOTENCE_KEY)
        seen = self._keys.get(key)
        if seen is not None:
            first_path, first_body, reply = seen
            if (first_path, first_body) != (path, body):
                return HTTPStatus.BAD_REQUEST, _rest_error(IDEMPOTENCE_DUPLICATE)
            return reply[0], copy.deepcopy(reply[1])
        if path.strip("/") == "receipts":  # второй чек: у сервера MCP такого инструмента нет
            reply = self._post_receipt(body or {})
        else:
            reply = self._rest_once(method, path, query, body)
        self._keys[key] = (path, copy.deepcopy(body), copy.deepcopy(reply))
        return reply

    def _rest_route(
        self, method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None
    ) -> tuple[str, Args] | None:
        parts = [urllib.parse.unquote(part) for part in path.strip("/").split("/")]
        if method == "GET" and len(parts) == 2 and parts[0] in REST_ONE:  # noqa: PLR2004 — коллекция и id
            return REST_ONE[parts[0]], {"id": parts[1]}
        tool = REST_MANY.get((method, parts[0])) if len(parts) == 1 else None
        if tool is None:
            return None
        if method == "POST":
            return tool, _rest_body_args(tool, body or {})
        args: Args = {name.replace("created_at.", "created_at_"): value for name, value in query.items()}
        if "limit" in args:
            args["limit"] = int(args["limit"])
        return tool, args

    def _rest_once(
        self, method: str, path: str, query: Mapping[str, str], body: Mapping[str, Any] | None
    ) -> tuple[int, View]:
        if method == "GET" and path.strip("/") == "me":
            return HTTPStatus.OK, copy.deepcopy(self.account)
        try:
            routed = self._rest_route(method, path, query, body)
        except (ValueError, TypeError, AttributeError):
            return HTTPStatus.BAD_REQUEST, _rest_error(BAD_REQUEST)
        if routed is None:
            return HTTPStatus.NOT_FOUND, _rest_error(NO_SUCH_PATH)
        tool, args = routed
        self.calls.append((tool, copy.deepcopy(args)))
        issues = validate_arguments(self._api_tools[tool].get("inputSchema", {}), args, strict=self.strict)
        if issues:
            field = issues[0].path.strip("/").replace("/", ".")
            return HTTPStatus.BAD_REQUEST, _rest_error(("invalid_request", issues[0].server_text(), field))
        self._settle()
        try:
            data = self._handlers[tool](args)
        except _Refused as refused:
            status = HTTPStatus.NOT_FOUND if refused.error[0] == "not_found" else HTTPStatus.BAD_REQUEST
            return status, _rest_error(refused.error)
        return HTTPStatus.OK, _rest_result(tool, data)

    def _post_receipt(self, body: Mapping[str, Any]) -> tuple[int, View]:
        """Второй чек по успешному платежу: позиции и зачёт предоплаты дают одну сумму, не больше платежа."""
        self._settle()
        payment = self._payments.get(str(body.get("payment_id")))
        if payment is None or payment.status != "succeeded" or body.get("type") != "payment":
            return HTTPStatus.BAD_REQUEST, _rest_error(RECEIPT_NO_PAYMENT)
        settlements = body.get("settlements")
        try:
            items_total = self._receipt_total(body)
            paid = sum((Decimal(str(row["amount"]["value"])) for row in settlements or []), start=Decimal(0))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            return HTTPStatus.BAD_REQUEST, _rest_error(BAD_REQUEST)
        if body.get("send") is not True or not body.get("customer") or not settlements:
            return HTTPStatus.BAD_REQUEST, _rest_error(BAD_REQUEST)
        if items_total != paid or paid > payment.amount:
            return HTTPStatus.BAD_REQUEST, _rest_error(RECEIPT_BAD_SETTLEMENTS)
        self._add_receipt("payment", payment.id, None, body)
        receipt = next(reversed(self._receipts.values()))
        return HTTPStatus.OK, self._receipt_view(receipt)

    # --- крючки тестов: что делают покупатель и банк ---------------------------------------------

    def pay(self, payment_id: str, *, save_method: bool = False, method_type: str = "bank_card") -> None:
        """Покупатель оплатил на странице ЮKassa; `save_method` — галочка «сохранить» при `optional`."""
        payment = self._pending(payment_id)
        self._succeed(payment, method_type)
        if payment.save == "required" or (payment.save == "optional" and save_method):
            self._methods[payment.id] = False
            payment.method_id = payment.id

    def decline(self, payment_id: str) -> None:
        """Банк отказал: покупатель видит «Не сработало», а платёж остаётся `pending` и причины не отдаёт."""
        self._pending(payment_id).declines += 1

    def decline_autopay(self, payment_method_id: str) -> None:
        """Банк отклоняет автоплатежи по этому способу: `create_payment` сразу вернёт `canceled`."""
        if payment_method_id not in self._methods:
            raise SimulatorError(f"способ оплаты {payment_method_id} не сохранён")
        self._methods[payment_method_id] = True

    def refunds_end_as(self, status: str, reason: str | None = None) -> None:
        """Чем кончатся следующие возвраты: `pending` — касса ещё проводит, `canceled` — отменила."""
        if status not in ("succeeded", "pending", "canceled"):
            raise SimulatorError(f"у возврата нет статуса {status}")
        self._refund_ending = (status, reason)

    def finish_refund(self, refund_id: str, status: str, reason: str | None = None) -> None:
        """Возврат в `pending` доходит до конца: `succeeded` — с чеком возврата, `canceled` — без денег."""
        refund = self._refunds.get(refund_id)
        if refund is None or refund.status != "pending" or status not in ("succeeded", "canceled"):
            raise SimulatorError(f"возврат {refund_id} не ждёт исхода {status}")
        refund.status, refund.reason = status, reason
        if status == "succeeded" and refund.receipt is not None:
            self._add_receipt("refund", refund.payment_id, refund.id, refund.receipt)

    def open_invoice(self, invoice_id: str) -> str:
        """«К оплате» на странице счёта: каждое нажатие создаёт новый платёж без description."""
        self._settle()
        invoice = self._invoices.get(invoice_id)
        if invoice is None or invoice.status != "pending":
            raise SimulatorError(f"счёт {invoice_id} не ждёт оплаты")
        payment = _Payment(
            self._new_id("", "000f-5001-9000"), invoice.amount, self.clock.now(), invoice.receipt
        )
        payment.invoice_id = invoice.id
        self._payments[payment.id] = payment
        return payment.id

    # --- правда сервера: для сверки в тестах и хаос-прогоне, без задержки списков и страниц ------

    def truth_payments(self) -> list[View]:
        """Все платежи, как их видит кабинет ЮKassa."""
        self._settle()
        return [self._payment_view(payment) for payment in self._payments.values()]

    def truth_refunds(self) -> list[View]:
        """Все возвраты, как их видит кабинет ЮKassa."""
        return [self._refund_view(refund) for refund in self._refunds.values()]

    def receipt_registered(self, payment_id: str) -> bool:
        """Чек прихода по платежу зарегистрирован к текущему моменту."""
        now = self.clock.now()
        return any(
            receipt.kind == "payment"
            and receipt.payment_id == payment_id
            and now >= receipt.created + self.receipt_delay
            for receipt in self._receipts.values()
        )

    def _pending(self, payment_id: str) -> _Payment:
        self._settle()
        payment = self._payments.get(payment_id)
        if payment is None or payment.status != "pending":
            raise SimulatorError(f"платёж {payment_id} не ждёт оплаты")
        return payment

    # --- состояние ------------------------------------------------------------------------------

    def _new_id(self, prefix: str, middle: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq:08x}-{middle}-{self._seq:012x}"

    def _settle(self) -> None:
        """Что случилось само по часам: неоплаченные платежи и просроченные счета отменены."""
        now = self.clock.now()
        for payment in self._payments.values():
            if payment.status == "pending" and now >= payment.created + self.payment_ttl:
                payment.status = "canceled"
        for invoice in self._invoices.values():
            if invoice.status == "pending" and now >= invoice.expires:
                invoice.status = "canceled"

    def _succeed(self, payment: _Payment, method_type: str = "bank_card") -> None:
        payment.status, payment.method_type = "succeeded", method_type
        self._add_receipt("payment", payment.id, None, payment.receipt)
        invoice = self._invoices.get(payment.invoice_id or "")
        if invoice is not None:
            invoice.status, invoice.paid_by = "succeeded", payment.id

    def _add_receipt(
        self, kind: str, payment_id: str, refund_id: str | None, data: Mapping[str, Any]
    ) -> None:
        receipt_id = self._new_id("ra-", "0002-0050-0b45")
        self._receipts[receipt_id] = _Receipt(receipt_id, kind, payment_id, refund_id, data, self.clock.now())

    @staticmethod
    def _amount(amount: Mapping[str, Any]) -> Decimal:
        """Сумма как у живого сервера: «10» принимает и приводит к «10.00», «10,00», «0.00» и USD — нет."""
        value = amount.get("value")
        if not isinstance(value, str) or not _AMOUNT.match(value) or Decimal(value) <= 0:
            raise _Refused(BAD_AMOUNT)
        if amount.get("currency") != CURRENCY:
            raise _Refused(BAD_CURRENCY)
        return Decimal(value).quantize(KOPECK)

    @staticmethod
    def _receipt_total(receipt: Mapping[str, Any]) -> Decimal | None:
        total = Decimal(0)
        for item in receipt.get("items", []):
            try:
                total += Decimal(str(item["amount"]["value"])) * Decimal(str(item["quantity"]))
            except (KeyError, TypeError, InvalidOperation):
                return None
        return total

    def _visible(self, created: datetime) -> bool:
        """Списки отстают: запись видна через `list_lag` после создания."""
        return created <= self.clock.now() - self.list_lag

    def _page(self, rows: list[tuple[datetime, View]], args: Args) -> View:
        """Страница по `cursor`: курсор — id первой записи следующей страницы, как у живого сервера."""
        rows.sort(key=lambda row: (row[0], row[1]["id"]), reverse=True)
        views = [view for _, view in rows]
        ids = [view["id"] for view in views]
        cursor, limit = args.get("cursor"), args.get("limit", DEFAULT_LIMIT)
        start = 0
        if cursor is not None and self.cursor_fault != "ignore":
            if cursor not in ids:
                raise _Refused(BAD_CURSOR)
            start = ids.index(cursor)
        page: View = {"items": views[start : start + limit]}
        if start + limit < len(views):
            page["next_cursor"] = cursor if self.cursor_fault == "stuck" and cursor else ids[start + limit]
        return page

    # --- представления --------------------------------------------------------------------------

    def _payment_view(self, payment: _Payment) -> View:
        view: View = {
            "id": payment.id,
            "status": payment.status,
            "amount": _money(payment.amount),
            "test": self.account.get("test") is True,  # как у ЮKassa: признак тестового магазина в платеже
        }
        if payment.status == "pending":
            view["confirmation_url"] = (
                f"https://yoomoney.ru/checkout/payments/v2/contract?orderId={payment.id}"
            )
        if payment.description is not None:
            view["description"] = payment.description
        if payment.method_id is not None:
            view["payment_method_id"] = payment.method_id
        view["created_at"] = _iso(payment.created)
        return view

    def _refund_view(self, refund: _Refund) -> View:
        view: View = {
            "id": refund.id,
            "payment_id": refund.payment_id,
            "status": refund.status,
            "amount": _money(refund.amount),
            "created_at": _iso(refund.created),
        }
        if refund.description is not None:
            view["description"] = refund.description
        if refund.status == "canceled":
            view["cancellation_details"] = {
                "party": "yoo_money",
                "reason": refund.reason or "general_decline",
            }
        return view

    def _receipt_view(self, receipt: _Receipt) -> View:
        registered = receipt.created + self.receipt_delay
        done = self.clock.now() >= registered
        view: View = {"id": receipt.id, "type": receipt.kind, "payment_id": receipt.payment_id}
        if receipt.refund_id is not None:
            view["refund_id"] = receipt.refund_id
        view["status"] = "succeeded" if done else "pending"
        if done:
            number = int(receipt.id[3:11], 16)
            view["fiscal_document_number"] = str(290551000 + number)
            view["fiscal_storage_number"] = "9286000100001341"
            view["fiscal_attribute"] = str(756525000 + number)
            view["registered_at"] = _iso(registered.replace(microsecond=0))
        # Живой сервер отдаёт количество числом с точкой: 1.0.
        view["items"] = [
            {**item, "quantity": float(item["quantity"])} for item in receipt.data.get("items", [])
        ]
        if "tax_system_code" in receipt.data:
            view["tax_system_code"] = receipt.data["tax_system_code"]
        if "settlements" in receipt.data:
            view["settlements"] = copy.deepcopy(receipt.data["settlements"])
        elif receipt.kind == "payment" and (total := self._receipt_total(receipt.data)) is not None:
            # У любого чека API есть settlements: у чека при оплате — оплата картой, а не зачёт аванса.
            view["settlements"] = [{"type": "cashless", "amount": _money(total)}]
        return view

    def _invoice_view(self, invoice: _Invoice) -> View:
        view: View = {"id": invoice.id, "status": invoice.status, "amount": _money(invoice.amount)}
        if invoice.status == "pending":
            view["url"] = f"https://yookassa.ru/my/i/{invoice.id[3:15]}/a"
            view["expires_at"] = _iso(invoice.expires)
        if invoice.description is not None:
            view["description"] = invoice.description
        if invoice.paid_by is not None:
            view["payment_details"] = {
                "id": invoice.paid_by,
                "status": self._payments[invoice.paid_by].status,
            }
        return view

    # --- инструменты ----------------------------------------------------------------------------

    def _create_payment(self, args: Args) -> View:
        amount = self._amount(args["amount"])
        receipt = args.get("receipt")
        if receipt is None:
            raise _Refused(NO_RECEIPT)
        if self._receipt_total(receipt) != amount:
            raise _Refused(BAD_RECEIPT_SUM)
        method_id = args.get("payment_method_id")
        if method_id is not None and method_id not in self._methods:
            raise _Refused(METHOD_NOT_SAVED)
        payment = _Payment(self._new_id("", "000f-5001-9000"), amount, self.clock.now(), receipt)
        payment.description, payment.save = args.get("description"), args.get("save_payment_method")
        self._payments[payment.id] = payment
        if method_id is not None:  # автоплатёж — сразу, без страницы оплаты
            payment.method_id = method_id
            if self._methods[method_id]:
                payment.status = "canceled"
            else:
                self._succeed(payment)
        return self._payment_view(payment)

    def _get_payment(self, args: Args) -> View:
        payment = self._payments.get(args["id"])
        if payment is None:
            raise _Refused(PAYMENT_NOT_FOUND)
        return self._payment_view(payment)

    def _get_payments(self, args: Args) -> View:
        rows = [
            (payment.created, self._payment_view(payment))
            for payment in self._payments.values()
            if self._visible(payment.created)
            and _in_range(payment.created, args)
            and args.get("status") in (None, payment.status)
            and args.get("payment_method") in (None, payment.method_type)
        ]
        return self._page(rows, args)

    def _create_refund(self, args: Args) -> View:
        payment = self._payments.get(args["payment_id"])
        if payment is None:
            raise _Refused(PAYMENT_NOT_FOUND)
        if payment.status != "succeeded":
            raise _Refused(REFUND_NOT_PAID)
        amount = self._amount(args["amount"])
        receipt = args.get("receipt")
        if receipt is None:
            raise _Refused(NO_RECEIPT)
        refunded = sum(
            (
                r.amount
                for r in self._refunds.values()
                if r.payment_id == payment.id and r.status != "canceled"
            ),
            Decimal(0),
        )
        if refunded >= payment.amount:
            raise _Refused(FULLY_REFUNDED)
        if amount > payment.amount - refunded:
            raise _Refused(OVER_REFUND)
        if self._receipt_total(receipt) != amount:
            raise _Refused(BAD_REFUND_RECEIPT)
        # Через MCP ключа идемпотентности нет: каждый вызов — новый возврат, как 05.12 вживую.
        refund = _Refund(self._new_id("", "0015-5001-9000"), payment.id, amount, self.clock.now())
        refund.description = args.get("description")
        refund.status, refund.reason = self._refund_ending
        self._refunds[refund.id] = refund
        if refund.status == "succeeded":  # чек возврата — только по прошедшему возврату
            self._add_receipt("refund", payment.id, refund.id, receipt)
        elif refund.status == "pending":
            refund.receipt = receipt
        return self._refund_view(refund)

    def _get_refund(self, args: Args) -> View:
        refund = self._refunds.get(args["id"])
        if refund is None:
            raise _Refused(REFUND_NOT_FOUND)
        return self._refund_view(refund)

    def _get_refunds(self, args: Args) -> View:
        rows = [
            (refund.created, self._refund_view(refund))
            for refund in self._refunds.values()
            if self._visible(refund.created)
            and _in_range(refund.created, args)
            and args.get("payment_id") in (None, refund.payment_id)
            and args.get("status") in (None, refund.status)
        ]
        return self._page(rows, args)

    def _get_receipts(self, args: Args) -> View:
        rows = [
            (receipt.created, self._receipt_view(receipt))
            for receipt in self._receipts.values()
            if _in_range(receipt.created, args)
            and args.get("payment_id") in (None, receipt.payment_id)
            and args.get("refund_id") in (None, receipt.refund_id)
        ]
        return self._page([row for row in rows if args.get("status") in (None, row[1]["status"])], args)

    def _create_invoice(self, args: Args) -> View:
        amount = self._amount(args["amount"])
        receipt = args.get("receipt")
        if receipt is None:
            raise _Refused(NO_RECEIPT)
        if self._receipt_total(receipt) != amount:
            raise _Refused(BAD_RECEIPT_SUM)
        now = self.clock.now()
        invoice = _Invoice(
            self._new_id("in-", "0000-0050-4ae0"),
            amount,
            now,
            datetime.fromisoformat(args["expires_at"]),
            receipt,
            args.get("description"),
        )
        self._invoices[invoice.id] = invoice
        return self._invoice_view(invoice)

    def _get_invoice(self, args: Args) -> View:
        invoice = self._invoices.get(args["id"])
        if invoice is None:
            raise _Refused(INVOICE_NOT_FOUND)
        return self._invoice_view(invoice)


class SimulatorTransport:
    """Транспорт без сети: сообщение проходит через JSON туда и обратно, как по проводу.

    Крючок `lose_answer` повторяет самый опасный сбой живой сети: сервер выполнил вызов,
    а ответ до клиента не дошёл.
    """

    def __init__(self, simulator: McpSimulator) -> None:
        self.simulator = simulator
        self.protocol_version: str | None = None
        self._lose: dict[str, int] = {}

    def set_protocol_version(self, version: str) -> None:
        self.protocol_version = version

    def lose_answer(self, tool: str, times: int = 1) -> None:
        """Следующие `times` вызовов `tool` сервер выполнит, а ответы на них потеряются."""
        self._lose[tool] = self._lose.get(tool, 0) + times

    def exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        try:
            wire = json.dumps(message, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise NotSentError("local_schema", f"сообщение не сводится к JSON: {exc}") from exc
        reply = self.simulator.handle(json.loads(wire))
        params = message.get("params")
        called = message.get("method") == "tools/call" and isinstance(params, dict)
        tool = params.get("name") if called and isinstance(params, dict) else None
        if isinstance(tool, str) and self._lose.get(tool, 0) > 0:
            self._lose[tool] -= 1
            raise UnknownOutcomeError("network", "connection_lost", "ответ потерян: сервер вызов выполнил")
        return None if reply is None else dict(json.loads(json.dumps(reply, ensure_ascii=False)))


@dataclass(frozen=True)
class ApiCall:
    """Запрос к фасаду API, как его увидела бы ЮKassa."""

    method: str
    path: str
    key: str | None
    body: Any


class _Reply(urllib.response.addinfourl):
    msg = "OK"


def _http_reply(request: urllib.request.Request, status: int, data: Mapping[str, Any]) -> _Reply:
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    headers = email.message.Message()
    headers["Content-Type"] = "application/json"
    if status >= HTTPStatus.BAD_REQUEST:
        raise urllib.error.HTTPError(
            request.full_url, status, HTTPStatus(status).phrase, headers, io.BytesIO(raw)
        )
    return _Reply(io.BytesIO(raw), headers, request.full_url, code=status)


class ApiSimulatorHandler(urllib.request.BaseHandler):
    """API ЮKassa симулятора для urllib: запрос уходит в `McpSimulator.rest`, ответ приходит как по сети.

    Крючки сбоев: `lose_answer` — касса операцию провела, а ответ потерян; `fail_next` — следующие ответы
    с кодами 202, 429 или 5xx, касса запрос не провела; `refuse_connection` — запрос не ушёл.
    """

    def __init__(self, simulator: McpSimulator, *, shop_id: str, secret: str) -> None:
        self.simulator = simulator
        self.requests: list[ApiCall] = []
        self._login = "Basic " + base64.b64encode(f"{shop_id}:{secret}".encode()).decode("ascii")
        self._lose = 0
        self._fail: list[int] = []
        self._refuse = 0

    def opener(self) -> urllib.request.OpenerDirector:
        """Открыватель без сети и без прокси: только этот обработчик."""
        director = urllib.request.OpenerDirector()
        director.add_handler(self)
        return director

    def lose_answer(self, times: int = 1) -> None:
        self._lose += times

    def fail_next(self, *statuses: int) -> None:
        self._fail.extend(statuses)

    def refuse_connection(self, times: int = 1) -> None:
        self._refuse += times

    def https_open(self, request: urllib.request.Request) -> _Reply:
        return self._open(request)

    def http_open(self, request: urllib.request.Request) -> _Reply:
        return self._open(request)

    def _open(self, request: urllib.request.Request) -> _Reply:
        if self._refuse > 0:
            self._refuse -= 1
            raise urllib.error.URLError(ConnectionRefusedError("соединение отклонено"))
        parts = urllib.parse.urlsplit(request.full_url)
        path = parts.path.removeprefix("/v3/")
        raw = request.data
        body = json.loads(raw) if isinstance(raw, bytes) and raw else None
        key = request.get_header("Idempotence-key")
        method = request.get_method()
        self.requests.append(ApiCall(method, f"{path}?{parts.query}" if parts.query else path, key, body))
        if request.get_header("Authorization") != self._login:
            error = ("invalid_credentials", "Login or password is incorrect", "Authorization")
            return _http_reply(request, HTTPStatus.UNAUTHORIZED, _rest_error(error))
        if self._fail:
            status = self._fail.pop(0)
            reply = (
                {"type": "processing", "retry_after": 1800}
                if status == HTTPStatus.ACCEPTED
                else _rest_error((HTTPStatus(status).phrase.lower().replace(" ", "_"), "Try again later", ""))
            )
            return _http_reply(request, status, reply)
        status, data = self.simulator.rest(method, path, dict(urllib.parse.parse_qsl(parts.query)), body, key)
        if self._lose > 0 and method == "POST":
            self._lose -= 1
            raise TimeoutError("ответ потерян: касса запрос выполнила")
        return _http_reply(request, status, data)

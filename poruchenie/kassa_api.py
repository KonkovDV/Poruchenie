"""API ЮKassa (REST v3) под видом тех же девяти инструментов, с ключом идемпотентности.

Боевой сервер MCP ЮKassa (https://mcp.yookassa.ru) 05.12.2026 отдал семь инструментов: в нём нет
`create_refund` и `get_receipts`, а `create_payment` и `create_invoice` не принимают чек 54-ФЗ. Поэтому
на боевом пути платёж с чеком, возврат и чеки идут через API ЮKassa.

Транспорт отвечает клиенту так же, как сервер MCP. `tools/list` отдаёт закреплённый снимок, `tools/call`
превращается в запрос к API, а ответ приходит в тех же полях: `confirmation_url`, `payment_method_id`,
`url` счёта. Шлюз, журнал, сверка и правила не меняются. Добавляется ключ идемпотентности у денежного
запроса: получив тот же ключ ещё раз, ЮKassa не проводит операцию второй раз, а отдаёт первую. Поэтому
неизвестный исход разрешается повтором с тем же ключом.

Второй чек «Полный расчёт» после передачи товара (`POST /v3/receipts`) инструментом не является ни
у сервера MCP, ни в снимке, поэтому у транспорта для него отдельный метод `create_receipt`.

Секретный ключ берётся только из переменной окружения из `api.key_env` и уходит только на
https://api.yookassa.ru (локальный адрес допустим для тестов).
"""

from __future__ import annotations

import base64
import copy
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any, Final, Literal

from poruchenie import __version__
from poruchenie import mcp as mcp_module
from poruchenie.mcp import (
    DEFAULT_TIMEOUT,
    LOOPBACK,
    MAX_RESPONSE_BYTES,
    PROTOCOL_VERSIONS,
    HttpRefusedError,
    McpClient,
    NotSentError,
    UnknownOutcomeError,
)
from poruchenie.mcp_schema import MONEY_TOOLS, load_snapshot
from poruchenie.receipt import YOO_RECEIPTS_MAX_ITEMS, email_only
from poruchenie.shop import API_HOST, ApiSettings, Shop

Method = Literal["GET", "POST"]

# Инструмент → метод и путь API. Аргументы инструментов повторяют поля API ЮKassa.
API_PATHS: Final[Mapping[str, tuple[Method, str]]] = {
    "create_payment": ("POST", "payments"),
    "get_payment": ("GET", "payments/{id}"),
    "get_payments": ("GET", "payments"),
    "create_invoice": ("POST", "invoices"),
    "get_invoice": ("GET", "invoices/{id}"),
    "create_refund": ("POST", "refunds"),
    "get_refund": ("GET", "refunds/{id}"),
    "get_refunds": ("GET", "refunds"),
    "get_receipts": ("GET", "receipts"),
}
QUERY_NAMES: Final[Mapping[str, str]] = {
    "created_at_gte": "created_at.gte",
    "created_at_lte": "created_at.lte",
}
PAYMENT_TOOLS: Final = frozenset({"create_payment", "get_payment", "get_payments"})
INVOICE_TOOLS: Final = frozenset({"create_invoice", "get_invoice"})
MAX_ERROR_BYTES: Final = 64 * 1024
SETTLEMENT_KEY_PREFIX: Final = "poruchenie-settlement-"  # + номер платежа: второй чек по платежу один


class ReceiptRefusedError(Exception):
    """ЮKassa отказала во втором чеке: чека нет, причина — в коде, тексте и поле ЮKassa."""

    def __init__(self, code: str, description: str, parameter: str) -> None:
        self.code, self.description, self.parameter = code, description, parameter
        super().__init__(f"{code}: {description} ({parameter})" if parameter else f"{code}: {description}")


def settlement_key(payment_id: str) -> str:
    """Ключ идемпотентности второго чека: повтор по тому же платежу не выбивает чек дважды."""
    return SETTLEMENT_KEY_PREFIX + payment_id


@dataclass(frozen=True)
class ApiRequest:
    method: Method
    path: str
    query: tuple[tuple[str, str], ...] = ()
    body: Mapping[str, Any] | None = None


def _query_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _payment_body(arguments: Mapping[str, Any], return_url: str) -> dict[str, Any]:
    """Платёж: одна стадия, страница оплаты ЮKassa и возврат покупателя по `return_url`.

    `save_payment_method`: `required` — сохранить способ оплаты, `none` — не сохранять, `optional` —
    параметр не передаётся, и покупатель решает сам на странице оплаты.
    """
    body = {
        key: value for key, value in arguments.items() if key not in ("save_payment_method", "gateway_id")
    }
    body["capture"] = True  # как у сервера MCP: деньги списываются сразу, без второй стадии
    if "payment_method_id" not in arguments:  # автоплатёж идёт без страницы оплаты
        body["confirmation"] = {"type": "redirect", "return_url": return_url}
    save = arguments.get("save_payment_method")
    if save in ("required", "none"):
        body["save_payment_method"] = save == "required"
    if (gateway := arguments.get("gateway_id")) is not None:
        body["recipient"] = {"gateway_id": gateway}
    return body


def _invoice_body(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Счёт: данные будущего платежа — в `payment_data`, корзина — в `cart`, ссылку выдаёт ЮKassa."""
    payment: dict[str, Any] = {"amount": arguments["amount"], "capture": True}
    for key in ("receipt", "description"):
        if key in arguments:
            payment[key] = arguments[key]
    if (gateway := arguments.get("gateway_id")) is not None:
        payment["recipient"] = {"gateway_id": gateway}
    body: dict[str, Any] = {
        "payment_data": payment,
        "cart": arguments["cart"],
        "delivery_method_data": {"type": "self"},
        "expires_at": arguments["expires_at"],
    }
    if "description" in arguments:
        body["description"] = arguments["description"]
    return body


def api_request(tool: str, arguments: Mapping[str, Any], *, return_url: str) -> ApiRequest:
    """Вызов инструмента → запрос к API: метод, путь, параметры списка и тело."""
    method, path = API_PATHS[tool]
    if "{id}" in path:
        return ApiRequest(method, path.replace("{id}", urllib.parse.quote(str(arguments["id"]), safe="")))
    if method == "GET":
        query = sorted((QUERY_NAMES.get(key, key), _query_value(value)) for key, value in arguments.items())
        return ApiRequest(method, path, tuple(query))
    if tool == "create_payment":
        return ApiRequest(method, path, body=_payment_body(arguments, return_url))
    if tool == "create_invoice":
        return ApiRequest(method, path, body=_invoice_body(arguments))
    return ApiRequest(method, path, body=dict(arguments))  # create_refund: поля те же


def _object_view(tool: str, item: Mapping[str, Any]) -> dict[str, Any]:
    view = dict(item)
    if tool in PAYMENT_TOOLS:
        confirmation = item.get("confirmation")
        url = confirmation.get("confirmation_url") if isinstance(confirmation, dict) else None
        if isinstance(url, str):
            view["confirmation_url"] = url
        method = item.get("payment_method")
        if isinstance(method, dict) and method.get("saved") is True and isinstance(method.get("id"), str):
            view["payment_method_id"] = method["id"]
    elif tool in INVOICE_TOOLS:
        delivery = item.get("delivery_method")
        url = delivery.get("url") if isinstance(delivery, dict) else None
        if isinstance(url, str):
            view["url"] = url
    return view


def tool_view(tool: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Ответ API → данные в полях сервера MCP: всё, что пришло, и поля, которые читает код."""
    if data.get("type") != "list":
        return _object_view(tool, data)
    items = data.get("items")
    page: dict[str, Any] = {
        "items": [_object_view(tool, item) for item in items or [] if isinstance(item, dict)]
    }
    cursor = data.get("next_cursor")
    if isinstance(cursor, str) and cursor:
        page["next_cursor"] = cursor
    return page


def _check_api_url(url: str) -> bool:
    """Куда можно отдать секретный ключ; True — локальный адрес теста, прокси ему не нужен."""
    parts = urllib.parse.urlsplit(url)
    no_login = parts.username is None and parts.password is None and "@" not in parts.netloc
    if parts.scheme in ("http", "https") and parts.hostname in LOOPBACK and no_login:
        return True
    try:
        port = parts.port
    except ValueError:
        port = -1
    exact = (
        parts.scheme == "https"
        and parts.hostname == API_HOST
        and parts.netloc == API_HOST
        and port is None
        and parts.path.rstrip("/") == "/v3"
        and not parts.query
        and not parts.fragment
    )
    if not exact:
        raise ValueError(f"секретный ключ API ЮKassa уходит только на https://{API_HOST}/v3")
    return False


def _error_text(raw: bytes) -> str:
    return " ".join(raw.decode("utf-8", "replace").split())[:300]


def _api_error(exc: urllib.error.HTTPError) -> dict[str, Any]:
    """Ответ 4xx с ошибкой ЮKassa → её поля; 5xx — исход неизвестен; прочее — отказ HTTP."""
    with exc:
        try:
            raw = exc.read(MAX_ERROR_BYTES)
        except OSError:
            raw = b""
    if exc.code >= HTTPStatus.INTERNAL_SERVER_ERROR:
        raise UnknownOutcomeError(
            "http", f"http_{exc.code}", f"HTTP {exc.code}: запрос ушёл, ответа по существу нет"
        )
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    special = exc.code in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS)
    if special or not (isinstance(body, dict) and body.get("type") == "error" and body.get("code")):
        retry_after = mcp_module.retry_after(exc.headers.get("Retry-After"))
        raise HttpRefusedError(exc.code, f"HTTP {exc.code} {_error_text(raw)}".strip(), retry_after)
    return body


def _read_body(response: http.client.HTTPResponse) -> dict[str, Any]:
    try:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("ответ больше 4 МиБ")
        body = json.loads(raw)
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise UnknownOutcomeError("protocol", "bad_response", f"ответ не прочитан: {exc}") from exc
    if not isinstance(body, dict):
        raise UnknownOutcomeError("protocol", "bad_response", "ответ API — не объект JSON")
    return body


def _rpc(request_id: object, result: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": dict(result)}


def _rpc_error(request_id: object, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _new_key() -> str:
    return f"poruchenie-{uuid.uuid4().hex}"


def receipts_off(account: Mapping[str, Any]) -> str | None:
    """Почему магазин не отправляет чеки через ЮKassa; `None` — отправляет.

    Ответ `GET /me`: объект `fiscalization.enabled`, а `fiscalization_enabled` устарел и может пропасть.
    Нет ни того, ни другого — ЮKassa чеки магазина не отправляет: молчание за «включено» не считаем.
    """
    settings = account.get("fiscalization")
    if isinstance(settings, Mapping):
        if settings.get("enabled") is True:
            return None
        return "в магазине ЮKassa выключена отправка чеков (fiscalization.enabled: false)"
    if account.get("fiscalization_enabled") is True:
        return None
    if account.get("fiscalization_enabled") is False:
        return "в магазине ЮKassa не настроена отправка чеков (fiscalization_enabled: false)"
    return "ЮKassa не сообщила, что магазин отправляет чеки (в ответе GET /me нет fiscalization)"


def provider_problem(account: Mapping[str, Any], receipt: object) -> str | None:
    """Чек, который «Чеки от ЮKassa» не примут: без почты покупателя или больше 80 позиций."""
    if not email_only(account) or not isinstance(receipt, Mapping):
        return None
    customer = receipt.get("customer")
    if not (isinstance(customer, Mapping) and customer.get("email")):
        return "«Чеки от ЮKassa» отправляются только на почту: попросите у покупателя почту, телефона мало"
    items = receipt.get("items")
    if isinstance(items, list) and len(items) > YOO_RECEIPTS_MAX_ITEMS:
        return f"в чеке «Чеков от ЮKassa» не больше {YOO_RECEIPTS_MAX_ITEMS} позиций, а в заказе {len(items)}"
    return None


# ЮKassa отвечает за 30 с, а если не успевает, сама присылает HTTP 500. Тайм-аут короче превратил бы
# медленный, но готовый ответ в неясный исход, поиск по списку и вопрос владельцу.
API_TIMEOUT: Final = 35.0


class ApiTransport:
    """API ЮKassa как сервер MCP с девятью инструментами снимка; POST — с ключом идемпотентности."""

    def __init__(
        self,
        settings: ApiSettings,
        *,
        environ: Mapping[str, str] | None = None,
        timeout: float = API_TIMEOUT,
        opener: urllib.request.OpenerDirector | None = None,
        new_key: Callable[[], str] = _new_key,
    ) -> None:
        local = _check_api_url(settings.url)
        self.settings = settings
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._timeout = timeout
        self._new_key = new_key
        if opener is None:
            handlers: list[urllib.request.BaseHandler] = [mcp_module.NoRedirect()]
            if local:  # к своей машине — напрямую, мимо прокси из окружения
                handlers.append(urllib.request.ProxyHandler({}))
            opener = urllib.request.build_opener(*handlers)
        self._opener = opener
        self._tools = load_snapshot()
        self.protocol_version: str | None = None
        self.account: Mapping[str, Any] = {}

    def set_protocol_version(self, version: str) -> None:
        self.protocol_version = version

    def exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        return self.exchange_keyed(message, None)

    def exchange_keyed(self, message: Mapping[str, Any], key: str | None) -> dict[str, Any] | None:
        """Сообщение JSON-RPC → запрос к API; `key` — ключ идемпотентности денежного запроса."""
        if "id" not in message:
            return None
        request_id, method = message["id"], message.get("method")
        raw_params = message.get("params")
        params: Mapping[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        if method == "initialize":
            return _rpc(request_id, self._initialize(params))
        if method == "tools/list":
            return _rpc(request_id, {"tools": copy.deepcopy(self._tools)})
        if method != "tools/call":
            return _rpc_error(request_id, -32601, f"Method not found: {method}")
        name, arguments = params.get("name"), params.get("arguments")
        if not isinstance(name, str) or name not in API_PATHS or not isinstance(arguments, dict):
            return _rpc_error(request_id, -32602, f"Unknown tool: {name}")
        return _rpc(request_id, self._tool_result(name, arguments, key))

    def _tool_result(self, tool: str, arguments: Mapping[str, Any], key: str | None) -> dict[str, Any]:
        """Ответ API в форме результата инструмента: данные или три текста ошибки, как у сервера MCP."""
        if tool in MONEY_TOOLS:
            if (off := receipts_off(self.account)) is not None:
                raise NotSentError("config", f"{off}: без чека 54-ФЗ деньги не двигаем, чтения работают")
            if (problem := provider_problem(self.account, arguments.get("receipt"))) is not None:
                raise NotSentError("config", problem)
        status, data = self._send(api_request(tool, arguments, return_url=self.settings.return_url), key)
        if status != HTTPStatus.OK:
            texts = [
                str(data.get("code", "")),
                str(data.get("description", "")),
                str(data.get("parameter") or ""),
            ]
            return {"content": [{"type": "text", "text": text} for text in texts], "isError": True}
        view = tool_view(tool, data)
        text = json.dumps(view, ensure_ascii=False, separators=(",", ":"))
        return {"content": [{"type": "text", "text": text}], "structuredContent": view, "isError": False}

    def create_receipt(self, body: Mapping[str, Any], *, key: str) -> dict[str, Any]:
        """Второй чек: `POST /v3/receipts` с ключом идемпотентности; ответ — объект чека ЮKassa.

        Отказ ЮKassa — `ReceiptRefusedError` (чека нет). Исход неизвестен — `UnknownOutcomeError`:
        повторите с тем же ключом, ЮKassa отдаст первый ответ и второй чек не выбьет.
        """
        if (off := receipts_off(self.account)) is not None:
            raise NotSentError("config", off)
        if (problem := provider_problem(self.account, body)) is not None:
            raise NotSentError("config", problem)
        status, data = self._send(ApiRequest("POST", "receipts", body=body), key)
        if status != HTTPStatus.OK:
            raise ReceiptRefusedError(
                str(data.get("code", "")), str(data.get("description", "")), str(data.get("parameter") or "")
            )
        return dict(data)

    def _initialize(self, params: Mapping[str, Any]) -> dict[str, Any]:
        """Проверка ключа запросом `GET /me`: неверный ключ виден сразу, а не на первом платеже."""
        status, account = self._send(ApiRequest("GET", "me"), None)
        if status != HTTPStatus.OK:
            raise HttpRefusedError(
                status, f"HTTP {status} {account.get('code')}: {account.get('description')}"
            )
        self.account = {
            key: copy.deepcopy(account[key])
            for key in ("account_id", "test", "fiscalization", "fiscalization_enabled")
            if key in account
        }
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "yookassa-api-v3", "version": "v3", **self.account},
        }

    def _send(self, request: ApiRequest, key: str | None) -> tuple[int, Mapping[str, Any]]:
        secret = self._environ.get(self.settings.key_env, "").strip()
        if not secret or any(ch in secret for ch in "\r\n"):
            raise NotSentError(
                "config",
                f"нет секретного ключа API ЮKassa: задайте переменную окружения {self.settings.key_env}",
            )
        login = base64.b64encode(f"{self.settings.shop_id}:{secret}".encode()).decode("ascii")
        headers = {
            "Authorization": f"Basic {login}",
            "Accept": "application/json",
            "User-Agent": f"poruchenie/{__version__}",
        }
        data: bytes | None = None
        if request.method == "POST":
            try:
                data = json.dumps(request.body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise NotSentError("local_schema", f"тело запроса не сводится к JSON: {exc}") from exc
            headers["Content-Type"] = "application/json"
            headers["Idempotence-Key"] = key or self._new_key()
        url = f"{self.settings.url.rstrip('/')}/{request.path}"
        if request.query:
            url += "?" + urllib.parse.urlencode(request.query)
        http_request = urllib.request.Request(url, data=data, headers=headers, method=request.method)  # noqa: S310 — адрес проверен в _check_api_url
        try:
            response = self._opener.open(http_request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            return exc.code, _api_error(exc)
        except urllib.error.URLError as exc:  # соединение, TLS, отправка: до кассы запрос не дошёл
            raise NotSentError("network", f"соединение не установлено: {exc.reason}") from exc
        except (OSError, http.client.HTTPException) as exc:  # запрос ушёл, ответ потерян
            raise UnknownOutcomeError(
                "network", "connection_lost", f"ответ не получен: {type(exc).__name__}"
            ) from exc
        with response:
            if response.status == HTTPStatus.ACCEPTED:
                raise UnknownOutcomeError(
                    "http", "http_202", "ЮKassa ещё обрабатывает запрос: исход неизвестен"
                )
            if response.status != HTTPStatus.OK:
                raise UnknownOutcomeError(
                    "http", f"http_{response.status}", f"HTTP {response.status} вместо 200"
                )
            return HTTPStatus.OK, _read_body(response)


def kassa_client(
    shop: Shop, *, environ: Mapping[str, str] | None = None, timeout: float | None = None
) -> McpClient:
    """Клиент кассы магазина: через API ЮKassa, если в `shop.yaml` есть раздел `api`, иначе через MCP."""
    if shop.api is not None:
        wait = API_TIMEOUT if timeout is None else timeout
        return McpClient(ApiTransport(shop.api, environ=environ, timeout=wait))
    wait = DEFAULT_TIMEOUT if timeout is None else timeout
    return McpClient(
        mcp_module.HttpTransport(shop.mcp.url, shop.mcp.token_env, environ=environ, timeout=wait)
    )


def kassa_secret_env(shop: Shop) -> str:
    """Переменная окружения с секретом кассы: ключ API или токен MCP."""
    return shop.api.key_env if shop.api is not None else shop.mcp.token_env


def kassa_secret_missing(shop: Shop, environ: Mapping[str, str] | None = None) -> str | None:
    """Что сказать, если секрета кассы нет в окружении; None — секрет задан."""
    env = os.environ if environ is None else environ
    if shop.api is not None:
        name = shop.api.key_env
        return None if env.get(name) else f"нужен секретный ключ API ЮKassa в переменной окружения {name}"
    name = shop.mcp.token_env
    return None if env.get(name) else f"нужен токен MCP в переменной окружения {name}"


def kassa_label(shop: Shop) -> str:
    """Как назвать кассу в сводках: API с номером магазина или адрес сервера MCP."""
    return f"API ЮKassa, магазин {shop.api.shop_id}" if shop.api is not None else shop.mcp.url

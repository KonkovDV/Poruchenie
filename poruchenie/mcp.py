"""Клиент MCP ЮKassa: Streamable HTTP, JSON-RPC 2.0 и четыре исхода каждого вызова.

Клиент говорит с сервером MCP ЮKassa так, как его проверили вживую 05.12.2026: протокол 2025-11-25,
а если сервер ответит 2025-06-18 — эта версия; ответ в `application/json` или в потоке SSE; сессий
нет. Токен берётся только из переменной окружения, имя которой задано в `shop.yaml`.

У каждого вызова ровно один исход: `ok` — результат; `refused` — сервер отказал, ошибка с категорией;
`unknown` — запрос ушёл, а ответа нет (таймаут, обрыв, 5xx), операция могла пройти; `not_sent` —
запрос не ушёл. Чтение при сбое повторяется с растущей паузой. Денежный вызов через сервер MCP не
повторяется никогда: защиты от дублей там нет. Через API ЮKassa денежный запрос несёт ключ
идемпотентности, и повтор с тем же ключом операцию второй раз не проводит (`kassa_api.py`). Перед
отправкой аргументы сверяются с живой схемой, а при старте и по запросу живой `tools/list` сверяется
с закреплённым снимком.
"""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from http import HTTPStatus
from typing import IO, Any, Final, Literal, Protocol, override, runtime_checkable

from poruchenie import __version__
from poruchenie.mcp_errors import (
    Category,
    Instruction,
    Status,
    ToolError,
    instruct,
    instruct_result,
    parse_tool_error,
)
from poruchenie.mcp_schema import (
    MONEY_TOOLS,
    SCENARIOS,
    ToolsReport,
    check_call,
    compare_tools,
    load_snapshot,
)
from poruchenie.shop import MCP_HOST, McpSettings, mcp_url_problem

PROTOCOL_VERSIONS: Final = ("2025-11-25", "2025-06-18")  # первая — та, что клиент просит
DEFAULT_TIMEOUT: Final = 20.0  # с: первый вызов после 20 минут простоя шёл 8,4 с
READ_RETRY_PAUSES: Final = (1.0, 3.0)  # с: чтение при 5xx и 429 повторяем с растущей паузой
MAX_RETRY_AFTER: Final = 30.0
MAX_RESPONSE_BYTES: Final = 4 * 1024 * 1024
MAX_TOOL_PAGES: Final = 10
LIST_TOOLS: Final = frozenset({"get_payments", "get_refunds", "get_receipts"})
JSONRPC_INTERNAL_ERROR: Final = -32603
LOOPBACK: Final = frozenset({"127.0.0.1", "localhost", "::1"})


class NotSentError(Exception):
    """Запрос не ушёл на сервер: операции точно не было."""

    def __init__(self, category: Category, detail: str) -> None:
        self.category: Category = category
        super().__init__(detail)


class UnknownOutcomeError(Exception):
    """Запрос ушёл, а годного ответа нет: операция могла пройти."""

    def __init__(self, category: Category, code: str, detail: str) -> None:
        self.category: Category = category
        self.code = code
        super().__init__(detail)


class HttpRefusedError(Exception):
    """Сервер ответил кодом HTTP, который значит «не выполнено»: 3xx или 4xx."""

    def __init__(self, status: int, detail: str, retry_after: float | None = None) -> None:
        self.status = status
        self.retry_after = retry_after
        super().__init__(detail)


class McpConnectError(RuntimeError):
    """Подключиться не вышло; текст — что проверить владельцу магазина."""


class Transport(Protocol):
    """Доставка сообщений JSON-RPC: HTTP к серверу или вызов симулятора в том же процессе."""

    def exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Ответ на запрос; для уведомления — None. Ошибки — тремя исключениями выше."""
        ...

    def set_protocol_version(self, version: str) -> None: ...


@runtime_checkable
class KeyedTransport(Protocol):
    """Транспорт с ключом идемпотентности: повтор денежного запроса с тем же ключом касса не проводит."""

    def exchange_keyed(self, message: Mapping[str, Any], key: str | None) -> dict[str, Any] | None: ...


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """POST за редиректом не идёт: urllib превратил бы его в GET без тела."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> None:
        return None


def _check_url(url: str) -> bool:
    """Куда можно отдать токен; True — адрес локальный (стенд, тесты) и прокси ему не нужен.

    Наружу — только https и ровно хост ЮKassa (`shop.mcp_url_problem`): токен — доступ к деньгам
    магазина, и адрес вида `https://mcp.yookassa.ru.evil.example` его получить не должен.
    """
    parts = urllib.parse.urlsplit(url)
    no_login = parts.username is None and parts.password is None and "@" not in parts.netloc
    if parts.scheme in ("http", "https") and parts.hostname in LOOPBACK and no_login:
        return True
    if parts.scheme != "https":
        raise ValueError(
            "MCP — только по https (http допустим лишь для 127.0.0.1): токен не идёт открытым текстом"
        )
    if (why := mcp_url_problem(url)) is not None:
        raise ValueError(f"токен MCP уходит только на https://{MCP_HOST}: {why}")
    return False


def retry_after(value: str | None) -> float | None:
    try:
        return None if value is None else min(max(float(value), 0.0), MAX_RETRY_AFTER)
    except ValueError:
        return None


def _status_error(exc: urllib.error.HTTPError) -> Exception:
    with exc:
        try:
            body = exc.read(2048).decode("utf-8", "replace")
        except OSError:
            body = ""
    if exc.code >= HTTPStatus.INTERNAL_SERVER_ERROR:
        return UnknownOutcomeError(
            "http", f"http_{exc.code}", f"HTTP {exc.code}: запрос ушёл, ответа по существу нет"
        )
    detail = " ".join(body.split())[:300]
    return HttpRefusedError(
        exc.code, f"HTTP {exc.code} {detail}".strip(), retry_after(exc.headers.get("Retry-After"))
    )


def _read_sse(stream: http.client.HTTPResponse, request_id: object) -> Any:
    """Поток SSE: событие кончается пустой строкой, строки `data:` склеиваются через перевод строки."""
    data: list[str] = []
    size = 0
    while raw := stream.readline(MAX_RESPONSE_BYTES):
        size += len(raw)
        if size > MAX_RESPONSE_BYTES:
            raise ValueError("поток SSE больше 4 МиБ")
        line = raw.decode("utf-8").rstrip("\r\n")
        if line:
            field, _, value = line.partition(":")
            if field == "data":
                data.append(value.removeprefix(" "))
            continue
        if data:
            message = json.loads("\n".join(data))
            data = []
            if (
                isinstance(message, dict)
                and message.get("id") == request_id
                and message.keys() & {"result", "error"}
            ):
                return message
    raise UnknownOutcomeError("network", "connection_lost", "поток SSE закрылся без ответа на запрос")


def _read_reply(response: http.client.HTTPResponse, request_id: object) -> dict[str, Any]:
    content_type = response.headers.get_content_type()
    try:
        if content_type == "text/event-stream":
            reply = _read_sse(response, request_id)
        elif content_type == "application/json":
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("ответ больше 4 МиБ")
            reply = json.loads(raw)
        else:
            raise ValueError(f"Content-Type {content_type} вместо application/json или text/event-stream")
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise UnknownOutcomeError("protocol", "bad_response", f"ответ не прочитан: {exc}") from exc
    if not isinstance(reply, dict):
        raise UnknownOutcomeError("protocol", "bad_response", "ответ JSON-RPC — не объект")
    return reply


class HttpTransport:
    """Streamable HTTP: каждый запрос — POST; ответ — JSON или поток SSE; сессия — если сервер её дал."""

    def __init__(
        self,
        url: str,
        token_env: str,
        *,
        environ: Mapping[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        local = _check_url(url)
        self._url = url
        self._token_env = token_env
        self._environ: Mapping[str, str] = os.environ if environ is None else environ
        self._timeout = timeout
        self._protocol: str | None = None
        self._session: str | None = None
        handlers: list[urllib.request.BaseHandler] = [NoRedirect()]
        if local:  # к своей машине — напрямую, мимо прокси из окружения
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)

    def set_protocol_version(self, version: str) -> None:
        self._protocol = version

    def _headers(self, token: str) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token}",
            "User-Agent": f"poruchenie/{__version__}",
        }
        if self._protocol:
            headers["MCP-Protocol-Version"] = self._protocol
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        return headers

    def exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        token = self._environ.get(self._token_env, "").strip()
        if not token or any(ch in token for ch in "\r\n"):
            raise NotSentError("config", f"нет токена MCP: задайте переменную окружения {self._token_env}")
        try:
            body = json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise NotSentError("local_schema", f"сообщение не сводится к JSON: {exc}") from exc
        request = urllib.request.Request(self._url, data=body, headers=self._headers(token), method="POST")  # noqa: S310 — схема проверена в _check_url
        try:
            response = self._opener.open(request, timeout=self._timeout)
        except urllib.error.HTTPError as exc:
            raise _status_error(exc) from None
        except urllib.error.URLError as exc:  # соединение, TLS, отправка: до сервера запрос не дошёл
            raise NotSentError("network", f"соединение не установлено: {exc.reason}") from exc
        except (OSError, http.client.HTTPException) as exc:  # запрос ушёл, ответ потерян
            raise UnknownOutcomeError(
                "network", "connection_lost", f"ответ не получен: {type(exc).__name__}"
            ) from exc
        with response:
            if session := response.headers.get("Mcp-Session-Id"):
                self._session = session
            return None if "id" not in message else _read_reply(response, message["id"])


@dataclass(frozen=True)
class Outcome:
    """Исход вызова: `ok`, `refused`, `unknown` или `not_sent`; у неудачи — ошибка и инструкция."""

    status: Status
    tool: str
    result: Mapping[str, Any] | None = None
    error: ToolError | None = None
    instruction: Instruction | None = None
    attempts: int = 1

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _fail(status: Status, tool: str, error: ToolError) -> Outcome:
    return Outcome(status, tool, error=error, instruction=instruct(tool, status, error))


def _transient(outcome: Outcome) -> bool:
    """Сбой, который чтение может переждать: сервер не ответил, перегружен или недоступен."""
    category = outcome.error.category if outcome.error else None
    return outcome.status == "unknown" or category in ("rate_limit", "network")


def _structured(result: Mapping[str, Any], texts: Sequence[str]) -> Mapping[str, Any] | None:
    """Данные ответа: `structuredContent`, а если его нет — JSON из первого текста."""
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    try:
        parsed = json.loads(texts[0]) if texts else None
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _http_refusal(exc: HttpRefusedError) -> ToolError:
    if exc.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        return ToolError("auth", f"http_{exc.status}", f"{exc}: проверьте токен или ключ кассы магазина")
    if exc.status == HTTPStatus.TOO_MANY_REQUESTS:
        return ToolError("rate_limit", "http_429", str(exc), retry_after=exc.retry_after)
    return ToolError("http", f"http_{exc.status}", str(exc))


class McpClient:
    """Клиент MCP одного магазина: подключение, сверка инструментов и вызовы с четырьмя исходами."""

    def __init__(
        self,
        transport: Transport,
        *,
        pinned: Sequence[Mapping[str, Any]] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._pinned: list[Mapping[str, Any]] = list(load_snapshot() if pinned is None else pinned)
        self._sleep = sleep
        self._live: dict[str, Mapping[str, Any]] = {}
        self._report: ToolsReport | None = None
        self._money_stop: tuple[str, ...] = ()
        self._next_id = 0
        self.protocol_version: str | None = None
        self.server_info: Mapping[str, Any] = {}
        self.confirmed_by: str | None = None

    @classmethod
    def for_shop(
        cls, mcp: McpSettings, *, environ: Mapping[str, str] | None = None, timeout: float = DEFAULT_TIMEOUT
    ) -> McpClient:
        """Клиент по настройкам магазина: адрес из `shop.yaml`, токен — из переменной `mcp.token_env`."""
        return cls(HttpTransport(mcp.url, mcp.token_env, environ=environ, timeout=timeout))

    @property
    def report(self) -> ToolsReport | None:
        return self._report

    @property
    def idempotent(self) -> bool:
        """Денежный запрос уходит с ключом идемпотентности: так работает API ЮKassa, а сервер MCP — нет."""
        return isinstance(self._transport, KeyedTransport)

    @property
    def money_stopped(self) -> tuple[str, ...]:
        """Денежные инструменты, из-за которых оплаты стоят до подтверждения человеком; пусто — не стоят."""
        return self._money_stop

    def _exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        try:
            return self._transport.exchange(message)
        except (NotSentError, UnknownOutcomeError, HttpRefusedError) as exc:
            raise McpConnectError(f"{message['method']}: {exc}") from exc

    def _request(self, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
        self._next_id += 1
        reply = self._exchange({"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params})
        if reply is None or reply.get("id") != self._next_id:
            raise McpConnectError(f"{method}: ответ не на этот запрос")
        if "error" in reply:
            raise McpConnectError(f"{method}: ошибка JSON-RPC {reply['error']}")
        result = reply.get("result")
        if not isinstance(result, dict):
            raise McpConnectError(f"{method}: в ответе нет result")
        return result

    def connect(self) -> ToolsReport:
        """`initialize` (2025-11-25, при ответе сервера — 2025-06-18), уведомление и сверка `tools/list`."""
        result = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSIONS[0],
                "capabilities": {},
                "clientInfo": {"name": "poruchenie", "version": __version__},
            },
        )
        version = result.get("protocolVersion")
        if version not in PROTOCOL_VERSIONS:
            raise McpConnectError(
                f"сервер предлагает протокол {version!r}, клиент знает {', '.join(PROTOCOL_VERSIONS)}"
            )
        capabilities = result.get("capabilities")
        if not isinstance(capabilities, dict) or "tools" not in capabilities:
            raise McpConnectError("сервер не объявил инструменты (capabilities.tools)")
        info = result.get("serverInfo")
        self.server_info = info if isinstance(info, dict) else {}
        self.protocol_version = str(version)
        self._transport.set_protocol_version(self.protocol_version)
        self._exchange({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self.check_tools()

    def check_tools(self) -> ToolsReport:
        """Живой `tools/list` против снимка. Изменился денежный инструмент — оплаты стоят до человека."""
        tools: list[Mapping[str, Any]] = []
        cursor: str | None = None
        for _ in range(MAX_TOOL_PAGES):
            result = self._request("tools/list", {} if cursor is None else {"cursor": cursor})
            page = result.get("tools")
            if not isinstance(page, list) or not all(isinstance(tool, dict) for tool in page):
                raise McpConnectError("tools/list: в ответе нет списка инструментов")
            tools.extend(page)
            next_cursor = result.get("nextCursor")
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                break
            cursor = next_cursor
        self._live = {str(tool.get("name")): tool for tool in tools}
        self._report = compare_tools(self._pinned, tools)
        self._money_stop = tuple(sorted(set(self._money_stop) | set(self._report.money_tools_touched)))
        return self._report

    def confirm_tools(self, confirmed_by: str) -> ToolsReport:
        """Человек проверил новый набор: он становится закреплённым, стоп по деньгам снимается."""
        if not confirmed_by.strip():
            raise ValueError("новый набор инструментов подтверждает человек: укажите, кто")
        if self._report is None:
            raise McpConnectError("сначала connect(): подтверждать нечего")
        self._pinned = list(self._live.values())
        self._money_stop = ()
        self.confirmed_by = confirmed_by
        self._report = compare_tools(self._pinned, self._pinned)
        return self._report

    def scenario_enabled(self, name: str) -> bool:
        """Сценарий доступен: все его инструменты живы и не менялись, а деньги не на стопе."""
        if self._report is None or name not in SCENARIOS or name in self._report.disabled_scenarios:
            return False
        return not (self._money_stop and SCENARIOS[name] & MONEY_TOOLS)

    def _blocked(self, tool: str) -> ToolError | None:
        if self._report is None:
            return ToolError("disabled", "not_connected", "клиент MCP не подключён: сначала connect()")
        pinned = {str(item.get("name")) for item in self._pinned}
        if tool not in self._live or tool not in pinned:
            return ToolError(
                "disabled", "tool_missing", f"инструмента {tool} нет в проверенном наборе сервера"
            )
        if tool in self._report.changed:
            return ToolError(
                "disabled", "tool_changed", f"{tool} отличается от снимка: нужна проверка человеком"
            )
        if tool in MONEY_TOOLS and self._money_stop:
            return ToolError(
                "disabled", "money_stopped", f"оплаты на стопе: изменились {', '.join(self._money_stop)}"
            )
        return None

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        """Вызов инструмента. Чтение при сбое повторяется с паузой; деньги — одна отправка, без повторов."""
        return self._call(tool, arguments, None)

    def call_keyed(self, tool: str, arguments: Mapping[str, Any], key: str) -> Outcome:
        """Денежный вызов с ключом идемпотентности операции.

        Если транспорт ключ несёт (API ЮKassa), сбой пережидается повтором с тем же ключом: касса вернёт
        первую операцию, а не проведёт вторую. Без ключа (сервер MCP) — одна отправка, как у `call`.
        """
        return self._call(tool, arguments, key if self.idempotent else None)

    def _call(self, tool: str, arguments: Mapping[str, Any], key: str | None) -> Outcome:
        blocked = self._blocked(tool)
        if blocked is not None:
            return _fail("not_sent", tool, blocked)
        schema = self._live[tool].get("inputSchema")
        issues = check_call(tool, schema, arguments) if isinstance(schema, Mapping) else []
        if issues or not isinstance(schema, Mapping):
            detail = "; ".join(issue.explain() for issue in issues) or "у инструмента нет inputSchema"
            field = issues[0].path.strip("/").replace("/", ".") if issues else None
            return _fail("not_sent", tool, ToolError("local_schema", "arguments", detail, field or None))
        outcome = self._call_once(tool, arguments, key)
        pauses = READ_RETRY_PAUSES if tool not in MONEY_TOOLS or key is not None else ()
        for attempt, pause in enumerate(pauses, start=2):
            if not _transient(outcome):
                break
            hint = outcome.error.retry_after if outcome.error else None
            self._sleep(max(pause, hint or 0.0))
            outcome = replace(self._call_once(tool, arguments, key), attempts=attempt)
        return outcome

    def _call_once(self, tool: str, arguments: Mapping[str, Any], key: str | None = None) -> Outcome:
        self._next_id += 1
        request_id = self._next_id
        message = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": tool, "arguments": dict(arguments)},
        }
        try:
            if key is not None and isinstance(self._transport, KeyedTransport):
                reply = self._transport.exchange_keyed(message, key)
            else:
                reply = self._transport.exchange(message)
        except NotSentError as exc:
            return _fail("not_sent", tool, ToolError(exc.category, "not_sent", str(exc)))
        except UnknownOutcomeError as exc:
            return _fail("unknown", tool, ToolError(exc.category, exc.code, str(exc)))
        except HttpRefusedError as exc:
            return _fail("refused", tool, _http_refusal(exc))
        if reply is None or reply.get("id") != request_id:
            return _fail("unknown", tool, ToolError("protocol", "bad_response", "ответ не на этот запрос"))
        return self._read_result(tool, arguments, reply)

    @staticmethod
    def _read_result(tool: str, arguments: Mapping[str, Any], reply: Mapping[str, Any]) -> Outcome:
        error = reply.get("error")
        if error is not None:
            code = error.get("code") if isinstance(error, dict) else None
            text = str(error.get("message", "")) if isinstance(error, dict) else str(error)
            status: Status = "unknown" if code == JSONRPC_INTERNAL_ERROR else "refused"
            return _fail(status, tool, ToolError("rpc", str(code), text))
        result = reply.get("result")
        if not isinstance(result, dict):
            return _fail("unknown", tool, ToolError("protocol", "bad_response", "в ответе нет result"))
        content = result.get("content")
        texts = [
            str(part.get("text", ""))
            for part in (content if isinstance(content, list) else [])
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        if result.get("isError") is True:
            return _fail("refused", tool, parse_tool_error(texts))
        data = _structured(result, texts)
        if data is None:
            return _fail("unknown", tool, ToolError("protocol", "no_data", "в ответе нет данных"))
        return Outcome("ok", tool, result=data, instruction=instruct_result(tool, arguments, data))


class Caller(Protocol):
    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome: ...


@runtime_checkable
class KeyedCaller(Protocol):
    """Касса, которой шлюз передаёт ключ идемпотентности денежной операции."""

    def call_keyed(self, tool: str, arguments: Mapping[str, Any], key: str) -> Outcome: ...


Stop = Literal["end", "cursor_repeat", "first_id_repeat", "page_cap", "error"]


@dataclass(frozen=True)
class Listing:
    """Все страницы списка: записи без повторов по id, число страниц и почему чтение остановлено."""

    items: tuple[Mapping[str, Any], ...]
    pages: int
    complete: bool  # False — список прочитан не целиком: сверка по нему неполная
    stop: Stop
    failure: Outcome | None = None


def fetch_all(
    caller: Caller,
    tool: str,
    filters: Mapping[str, Any] | None = None,
    *,
    limit: int = 100,
    max_pages: int = 20,
) -> Listing:
    """Страницы `get_payments`, `get_refunds` или `get_receipts`: `cursor` = `next_cursor` прошлого ответа.

    Остановка: `next_cursor` нет — список кончился; курсор повторился или вернулась та же первая
    запись (так сервер ведёт себя, если не понял курсор) — чтение остановлено, список неполный.
    """
    if tool not in LIST_TOOLS:
        raise ValueError(f"{tool} — не список с cursor")
    rows: dict[str, Mapping[str, Any]] = {}
    used: set[str] = set()
    first_ids: set[str] = set()
    cursor: str | None = None
    for page in range(1, max_pages + 1):
        arguments = {**(filters or {}), "limit": limit} | ({"cursor": cursor} if cursor else {})
        outcome = caller.call(tool, arguments)
        if outcome.result is None:
            return Listing(tuple(rows.values()), page - 1, False, "error", outcome)
        items = [item for item in outcome.result.get("items") or [] if isinstance(item, dict)]
        if items and str(items[0].get("id")) in first_ids:
            return Listing(tuple(rows.values()), page, False, "first_id_repeat")
        first_ids.update(str(item.get("id")) for item in items[:1])
        for item in items:
            rows.setdefault(str(item.get("id")), item)
        next_cursor = outcome.result.get("next_cursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            return Listing(tuple(rows.values()), page, True, "end")
        if next_cursor in used:
            return Listing(tuple(rows.values()), page, False, "cursor_repeat")
        used.add(next_cursor)
        cursor = next_cursor
    return Listing(tuple(rows.values()), max_pages, False, "page_cap")

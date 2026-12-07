"""Модель ведёт разговор, но не видит персональных данных и не двигает деньги.

Клиент OpenAI-совместимого API chat/completions с инструментами (function calling) для
cloud.ru Foundation Models, Yandex AI Studio и любого совместимого сервера, например
локального. Ключ живёт только в переменной окружения; в конфигурации — её имя.

Перед отправкой карты, телефоны, почта и адреса заменяются метками (`poruchenie.pii`), а
аргументы вызовов раскрываются только в полях, которые инструмент разрешил явно. У разговора
бюджет в токенах и рублях: исчерпан — модель больше не зовём, разговор ведут правила или
человек. Повтор с паузой — только на 429 и 5xx: на остальные 4xx повтор ответа не изменит.

Денежных инструментов у модели нет: create_payment, create_refund и create_invoice клиент
не регистрирует. Их вызывает только шлюз по подтверждённому поручению.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, Decimal
from email.message import Message as HttpHeaders
from http import HTTPStatus
from typing import IO, Any, Literal, TypeGuard, override
from urllib.parse import urlsplit

from poruchenie.money import KOPECK, ZERO, MoneyError, format_amount, parse_amount
from poruchenie.pii import Kind, PiiVault
from poruchenie.shop import ENV_NAME_RE

# Адреса и модели по умолчанию на живом API не проверены — уточнить при подключении.
CLOUDRU_URL = "https://foundation-models.api.cloud.ru/v1"
CLOUDRU_MODEL = "Qwen/Qwen3-235B-A22B-Instruct-2507"
YANDEX_URL = "https://llm.api.cloud.yandex.net/v1"
YANDEX_MODEL = "yandexgpt/latest"  # полный адрес модели — gpt://<каталог>/yandexgpt/latest
LOCAL_URL = "http://127.0.0.1:8000/v1"
# Ключ известного провайдера уходит только на его хост: подменённый base_url его не получит.
PINNED_HOSTS = {"cloud.ru": "foundation-models.api.cloud.ru", "yandex": "llm.api.cloud.yandex.net"}

MONEY_TOOLS = ("create_payment", "create_refund", "create_invoice")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FOLDER_RE = re.compile(r"^[a-z0-9]{3,50}$")
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})
SECRET_FIELDS = frozenset({"key", "api_key", "token", "secret"})
# Поле `provider` запроса OpenRouter: к каким провайдерам он вправе отправить реплики. Без отказа от
# сбора данных (`data_collection: deny`) и без нулевого хранения (`zdr`) реплики могут остаться у провайдера.
ROUTING_FIELDS = frozenset({"data_collection", "zdr", "only", "ignore", "order", "allow_fallbacks"})
PRIVATE_ROUTING: Mapping[str, Any] = {"data_collection": "deny", "zdr": True}
ROUTED_HOSTS = frozenset({"openrouter.ai"})
AUTH_SCHEMES = ("Bearer", "Api-Key")
TIMEOUT_S = 20.0
ATTEMPTS = 3
BACKOFF_S = 0.5
MAX_PAUSE_S = 10.0
MAX_RESPONSE_BYTES = 1 << 20
BYTES_PER_TOKEN = 4  # оценка с запасом, если провайдер не прислал usage
PER_MILLION = Decimal(1_000_000)

Status = Literal["ok", "refused", "unknown"]
Handover = Literal["rules", "human"]
Role = Literal["system", "user", "assistant", "tool"]


class LlmConfigError(ValueError):
    """Настройки модели не годятся: адрес, имя переменной с ключом, цены или бюджет."""


class MoneyToolError(ValueError):
    """Модели пытаются дать денежный инструмент. Платёж, возврат и счёт создаёт только шлюз."""


def is_money_tool(name: str) -> bool:
    """create_payment, CreatePayment, yookassa__create_refund — всё это денежные инструменты."""
    squashed = re.sub(r"[^a-z]", "", name.lower())
    return any(tool.replace("_", "") in squashed for tool in MONEY_TOOLS)


@dataclass(frozen=True)
class Prices:
    """Цена миллиона токенов в рублях по тарифу провайдера; берётся из конфигурации."""

    input_per_1m: Decimal = ZERO
    output_per_1m: Decimal = ZERO

    def cost(self, prompt: int, completion: int) -> Decimal:
        return (self.input_per_1m * prompt + self.output_per_1m * completion) / PER_MILLION


FREE = Prices()


@dataclass(frozen=True)
class Provider:
    """Куда ходить и с чем: адрес API, модель, имя переменной окружения с ключом, цены."""

    name: str
    base_url: str
    model: str
    key_env: str | None  # None — локальная модель без ключа
    prices: Prices = FREE
    auth: str = "Bearer"
    headers: Mapping[str, str] = field(default_factory=dict)  # открытые заголовки, без ключей
    routing: Mapping[str, Any] = field(default_factory=dict)  # поле `provider` запроса — для OpenRouter

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        local = parts.hostname in LOOPBACK
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise LlmConfigError(f"{self.name}: адрес API — https; http — только для модели на этой машине")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise LlmConfigError(
                f"{self.name}: в адресе API не должно быть логина — так маскируют чужой хост"
            )
        pinned = PINNED_HOSTS.get(self.name)
        if pinned is not None and not local and parts.hostname != pinned:
            raise LlmConfigError(f"{self.name}: ключ уходит только на {pinned}, а не на {parts.hostname}")
        if self.key_env is None and not local:
            raise LlmConfigError(f"{self.name}: внешнему API нужен ключ — укажите имя переменной в key_env")
        if self.key_env is not None and not ENV_NAME_RE.match(self.key_env):
            raise LlmConfigError(f"{self.name}: key_env — имя переменной окружения, например POR_LLM_KEY")
        if self.auth not in AUTH_SCHEMES:
            raise LlmConfigError(f"{self.name}: auth — Bearer или Api-Key")
        if any(name.lower() in {"authorization", "api-key", "x-api-key"} for name in self.headers):
            raise LlmConfigError(f"{self.name}: ключ в заголовках конфигурации хранить нельзя")
        if not self.model.strip():
            raise LlmConfigError(f"{self.name}: не указана модель")
        self._check_routing(parts.hostname)

    def _check_routing(self, host: str | None) -> None:
        """OpenRouter сам выбирает провайдера: без запрета хранения реплики могли бы там остаться."""
        unknown = sorted(set(self.routing) - ROUTING_FIELDS)
        if unknown:
            raise LlmConfigError(f"{self.name}: routing.{unknown[0]} — неизвестное поле маршрутизации")
        if host in ROUTED_HOSTS and any(self.routing.get(k) != v for k, v in PRIVATE_ROUTING.items()):
            raise LlmConfigError(
                f"{self.name}: для {host} нужен routing: {{data_collection: deny, zdr: true}} — "
                "иначе реплики покупателей может хранить провайдер модели"
            )


def cloudru(
    *,
    model: str = CLOUDRU_MODEL,
    base_url: str = CLOUDRU_URL,
    key_env: str = "POR_LLM_KEY_CLOUDRU",
    prices: Prices = FREE,
) -> Provider:
    """cloud.ru Foundation Models: OpenAI-совместимый API, ключ в заголовке Bearer."""
    return Provider("cloud.ru", base_url, model, key_env, prices)


def yandex(
    folder: str,
    *,
    model: str = YANDEX_MODEL,
    base_url: str = YANDEX_URL,
    key_env: str = "POR_LLM_KEY_YANDEX",
    auth: str = "Bearer",
    prices: Prices = FREE,
) -> Provider:
    """Yandex AI Studio: OpenAI-совместимый API, модель — URI gpt://<каталог>/<модель>.

    Каталог уходит и в заголовке OpenAI-Project, как в примерах Yandex для SDK OpenAI;
    схему ключа (Bearer или Api-Key) уточнить при подключении.
    """
    if not FOLDER_RE.match(folder):
        raise LlmConfigError("yandex: folder — идентификатор каталога Yandex Cloud, например b1g…")
    uri = model if model.startswith("gpt://") else f"gpt://{folder}/{model}"
    return Provider("yandex", base_url, uri, key_env, prices, auth, {"OpenAI-Project": folder})


def openai_compatible(
    model: str,
    *,
    base_url: str = LOCAL_URL,
    key_env: str | None = None,
    prices: Prices = FREE,
    routing: Mapping[str, Any] | None = None,
) -> Provider:
    """Любой OpenAI-совместимый сервер, например vLLM или llama.cpp на этой же машине, или OpenRouter."""
    return Provider("openai", base_url, model, key_env, prices, routing=dict(routing or {}))


@dataclass(frozen=True)
class Budget:
    """Бюджет одного разговора. Исчерпан — модель больше не зовём: дальше правила или человек."""

    tokens: int = 30_000
    rub: Decimal = Decimal("5.00")
    reply_tokens: int = 1024  # потолок одного ответа модели
    on_exhausted: Handover = "rules"


@dataclass(frozen=True)
class LlmConfig:
    provider: Provider
    budget: Budget = field(default_factory=Budget)
    timeout_s: float = TIMEOUT_S
    attempts: int = ATTEMPTS
    daily_rub: Decimal | None = None  # дневной лимит магазина на модель; исчерпан — разговоры ведут правила


def _bounded(raw: object, where: str, lo: int, hi: int) -> int:
    try:
        value = int(str(raw))
    except ValueError:
        raise LlmConfigError(f"llm.{where}: нужно целое число от {lo} до {hi}, а не «{raw}»") from None
    if not lo <= value <= hi:
        raise LlmConfigError(f"llm.{where}: нужно число от {lo} до {hi}, а не {value}")
    return value


def _rub(raw: object, where: str, *, allow_zero: bool) -> Decimal:
    try:
        return parse_amount(str(raw), allow_zero=allow_zero)
    except MoneyError as exc:
        raise LlmConfigError(f"llm.{where}: {exc}; пишите рубли с точкой, например 0.40") from exc


def load_llm_config(data: Mapping[str, Any]) -> LlmConfig:
    """Раздел llm конфигурации. Ключа в нём нет и быть не может — только имя переменной.

    provider: cloudru | yandex | openai; model, base_url, key_env — по желанию; folder и auth —
    для Yandex; routing — поле `provider` для OpenRouter (обязательно {data_collection: deny, zdr: true});
    price_per_1m: {input, output} — рубли за миллион токенов;
    budget: {tokens, rub, reply_tokens, on_exhausted: rules | human}; timeout_s; attempts;
    daily_rub — дневной лимит магазина в рублях.
    """
    leaked = sorted(SECRET_FIELDS & set(data))
    if leaked:
        raise LlmConfigError(f"llm.{leaked[0]}: ключ в файле хранить нельзя, только имя переменной в key_env")
    prices_raw = data.get("price_per_1m") or {}
    prices = Prices(
        _rub(prices_raw.get("input", "0"), "price_per_1m.input", allow_zero=True),
        _rub(prices_raw.get("output", "0"), "price_per_1m.output", allow_zero=True),
    )
    options: dict[str, Any] = {
        name: str(data[name]) for name in ("model", "base_url", "key_env") if name in data
    }
    kind = data.get("provider", "cloudru")
    if kind == "cloudru":
        provider = cloudru(prices=prices, **options)
    elif kind == "yandex":
        provider = yandex(
            str(data.get("folder", "")), auth=str(data.get("auth", "Bearer")), prices=prices, **options
        )
    elif kind == "openai" and "model" in options:
        routing = data.get("routing") or {}
        if not isinstance(routing, Mapping):
            raise LlmConfigError("llm.routing: словарь, например {data_collection: deny, zdr: true}")
        provider = openai_compatible(options.pop("model"), prices=prices, routing=routing, **options)
    else:
        raise LlmConfigError("llm.provider: cloudru, yandex или openai (для openai нужна model)")
    budget_raw = data.get("budget") or {}
    on_exhausted = budget_raw.get("on_exhausted", "rules")
    if on_exhausted not in ("rules", "human"):
        raise LlmConfigError("llm.budget.on_exhausted: rules — правила, human — человек")
    budget = Budget(
        tokens=_bounded(budget_raw.get("tokens", 30_000), "budget.tokens", 1_000, 10_000_000),
        rub=_rub(budget_raw.get("rub", "5.00"), "budget.rub", allow_zero=False),
        reply_tokens=_bounded(budget_raw.get("reply_tokens", 1024), "budget.reply_tokens", 16, 32_000),
        on_exhausted="human" if on_exhausted == "human" else "rules",
    )
    return LlmConfig(
        provider,
        budget,
        timeout_s=float(_bounded(data.get("timeout_s", 20), "timeout_s", 1, 120)),
        attempts=_bounded(data.get("attempts", ATTEMPTS), "attempts", 1, 5),
        daily_rub=None
        if data.get("daily_rub") in (None, "")
        else _rub(data["daily_rub"], "daily_rub", allow_zero=False),
    )


@dataclass(frozen=True)
class Tool:
    """Инструмент для модели: имя, описание и JSON Schema аргументов.

    `reveal` — поля, в которых код раскроет метку ПДн указанного вида, например
    {"email": "email"} у инструмента контакта для чека. В остальных полях метки остаются метками.
    """

    name: str
    description: str
    parameters: dict[str, Any]
    reveal: Mapping[str, Kind] = field(default_factory=dict)

    def wire(self) -> dict[str, Any]:
        function = {"name": self.name, "description": self.description, "parameters": self.parameters}
        return {"type": "function", "function": function}


@dataclass(frozen=True)
class ToolCall:
    """Вызов инструмента моделью. `error` — не исполнять, а ответить модели этой ошибкой."""

    id: str
    name: str
    arguments: dict[str, Any]  # в Outcome.calls разрешённые поля раскрыты, в истории — метки
    raw: str  # аргументы как их прислала модель, с метками: для истории и журнала
    error: str | None = None


@dataclass(frozen=True)
class Message:
    role: Role
    content: str | None
    tool_calls: tuple[ToolCall, ...] = ()
    tool_call_id: str | None = None

    def wire(self, vault: PiiVault) -> dict[str, Any]:
        """Сообщение для API. Маскируем и здесь: в модель не уходит ничего немаскированного."""
        out: dict[str, Any] = {
            "role": self.role,
            "content": None if self.content is None else vault.mask(self.content),
        }
        if self.tool_calls:
            out["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": vault.mask(c.raw)}}
                for c in self.tool_calls
            ]
        if self.tool_call_id is not None:
            out["tool_call_id"] = self.tool_call_id
        return out


@dataclass(frozen=True)
class Usage:
    prompt: int = 0
    completion: int = 0
    rub: Decimal = ZERO  # без округления: доли копейки складываются за разговор
    estimated: bool = False  # провайдер не прислал usage — оценка с запасом по размеру


NO_USAGE = Usage()


@dataclass(frozen=True)
class Outcome:
    """Исход хода модели.

    ok — модель ответила текстом или вызовами инструментов, ответ добавлен в историю.
    refused — отказ, повтор не поможет: 4xx, фильтр провайдера, исчерпан бюджет.
    unknown — ответа нет: таймаут, обрыв связи, 5xx или 429 после повторов.
    Не ok — ход ведут правила или человек (`handover`). `text` — с метками; показать
    покупателю его собственные данные можно через `Conversation.vault.unmask`.
    """

    status: Status
    code: str
    detail: str = ""
    text: str | None = None
    calls: tuple[ToolCall, ...] = ()
    usage: Usage = NO_USAGE
    handover: Handover | None = None
    model: str = ""  # какую модель назвал сервер в ответе: провайдер может подменить заказанную

    @property
    def ok(self) -> bool:
        return self.status == "ok"


CODE_REPLY = "Ответ кода покупателю (написал код, не вы; это факт разговора, не опровергайте его):"


class Conversation:
    """Разговор с одним покупателем: история с метками вместо ПДн, хранилище меток, расход."""

    def __init__(self, system: str, budget: Budget) -> None:
        self.budget = budget
        self.vault = PiiVault()
        self.tokens = 0
        self.rub = ZERO
        self.messages: list[Message] = [Message("system", self.vault.mask(system))]

    def add_user(self, text: str) -> None:
        self.messages.append(Message("user", self.vault.mask(text, buyer=True)))

    def add_assistant(self, text: str) -> None:
        """Ответ, который дали правила, а не модель: модель должна видеть его в истории."""
        self.messages.append(Message("assistant", self.vault.mask(text)))

    def add_tool_result(self, call_id: str, content: str) -> None:
        self.messages.append(Message("tool", self.vault.mask(content), tool_call_id=call_id))

    def add_note(self, text: str) -> None:
        """Справка кода: роль system. Покупатель её не пишет и подделать не может."""
        self.messages.append(Message("system", self.vault.mask(text)))

    def revise_answer(self, text: str) -> None:
        """Последний ответ модели — таким, каким его увидел покупатель после проверок."""
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            if message.role == "assistant" and not message.tool_calls:
                self.messages[index] = replace(message, content=self.vault.mask(text))
                return

    def add_code_reply(self, text: str) -> None:
        """Ответ покупателю от кода (правила, словарь отказа, кнопка) — справкой, не от имени модели.

        Реплика `assistant` выглядит для модели как её собственная: в живом прогоне модель «поправила»
        ответ кода про отвязанную карту и пообещала покупателю обратное.
        """
        self.add_note(f"{CODE_REPLY} {text}")

    def settle(self, start: int, answer: str | None, drop: Callable[[Message], bool]) -> None:
        """История хода — как её увидел покупатель: черновики и служебные пометки (`drop`) снимаются,
        вызовы инструментов остаются — они были. `answer` — показанный ответ модели; None — ход ведёт код.
        """
        self.messages[start:] = [
            # Текст рядом с вызовами покупатель не видел: остаются только сами вызовы.
            replace(m, content=None) if m.role == "assistant" and m.content else m
            for m in self.messages[start:]
            if not (m.role == "assistant" and not m.tool_calls) and not drop(m)
        ]
        if answer is not None:
            self.messages.append(Message("assistant", self.vault.mask(answer)))

    def exhausted(self) -> bool:
        return self.tokens >= self.budget.tokens or self.rub >= self.budget.rub


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Перенаправления не выполняем: иначе urllib унесёт заголовок с ключом на чужой адрес."""

    @override
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HttpHeaders,
        newurl: str,
    ) -> urllib.request.Request | None:
        return None


class LlmClient:
    """Клиент одного провайдера, общий для всех разговоров; состояние разговора — в Conversation."""

    def __init__(
        self,
        provider: Provider,
        *,
        tools: Iterable[Tool] = (),
        timeout_s: float = TIMEOUT_S,
        attempts: int = ATTEMPTS,
        temperature: float = 0.2,
        environ: Mapping[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        env = os.environ if environ is None else environ
        self._key = env.get(provider.key_env, "").strip() if provider.key_env else ""
        if provider.key_env and not self._key:
            raise LlmConfigError(f"{provider.name}: ключа нет в переменной окружения {provider.key_env}")
        # Иначе http.client откажется слать заголовок и напечатает ключ в тексте исключения.
        if not (self._key.isascii() and self._key.isprintable() and " " not in self._key):
            raise LlmConfigError(f"{provider.name}: в ключе из {provider.key_env} недопустимые символы")
        self.provider = provider
        self.timeout_s = timeout_s
        self.attempts = max(1, attempts)
        self.temperature = temperature
        self._sleep = sleep
        self._tools: dict[str, Tool] = {}
        self._url = provider.base_url.rstrip("/") + "/chat/completions"
        handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
        if urlsplit(provider.base_url).hostname in LOOPBACK:
            handlers.append(urllib.request.ProxyHandler({}))  # своя машина — мимо прокси из окружения
        self._opener = urllib.request.build_opener(*handlers)
        for tool in tools:
            self.register(tool)

    @classmethod
    def from_config(
        cls,
        config: LlmConfig,
        *,
        tools: Iterable[Tool] = (),
        environ: Mapping[str, str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> LlmClient:
        return cls(
            config.provider,
            tools=tools,
            timeout_s=config.timeout_s,
            attempts=config.attempts,
            environ=environ,
            sleep=sleep,
        )

    def register(self, tool: Tool) -> None:
        """Даёт модели инструмент. Денежный — отказ: деньги двигает только шлюз по поручению."""
        if is_money_tool(tool.name):
            raise MoneyToolError(f"{tool.name}: платёж, возврат и счёт создаёт шлюз по поручению")
        if not TOOL_NAME_RE.match(tool.name) or tool.name in self._tools:
            raise ValueError(f"инструмент {tool.name!r}: латиница, цифры, _ и -, без повторов")
        properties = tool.parameters.get("properties", {})
        wrong = sorted(name for name, kind in tool.reveal.items() if name not in properties or kind == "card")
        if wrong:
            raise ValueError(f"{tool.name}: раскрыть можно только описанные поля и не номер карты: {wrong}")
        self._tools[tool.name] = tool

    def complete(self, conversation: Conversation) -> Outcome:
        """Один ход модели по истории разговора."""
        if conversation.exhausted():
            spent = f"{conversation.tokens} токенов, {_display(conversation.rub)} ₽"
            return Outcome(
                "refused",
                "BUDGET",
                f"бюджет разговора исчерпан: {spent}",
                handover=conversation.budget.on_exhausted,
            )
        body = self._body(conversation)
        answer = self._post(body)
        if isinstance(answer, Outcome):
            return answer
        return self._accept(conversation, body, answer)

    def _body(self, conversation: Conversation) -> bytes:
        budget = conversation.budget
        payload: dict[str, Any] = {
            "model": self.provider.model,
            "messages": [message.wire(conversation.vault) for message in conversation.messages],
            "max_tokens": min(budget.reply_tokens, budget.tokens - conversation.tokens),
            "temperature": self.temperature,
        }
        if self._tools:
            payload["tools"] = [tool.wire() for tool in self._tools.values()]
        if self.provider.routing:
            payload["provider"] = dict(self.provider.routing)
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def _post(self, body: bytes) -> bytes | Outcome:
        """POST с повтором на 429 и 5xx. Таймаут и обрыв не повторяем: ход ведут правила."""
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            **self.provider.headers,
        }
        if self._key:
            headers["Authorization"] = f"{self.provider.auth} {self._key}"
        request = urllib.request.Request(self._url, data=body, headers=headers, method="POST")  # noqa: S310 — схема проверена в Provider
        attempt = 1
        while True:
            try:
                with self._opener.open(request, timeout=self.timeout_s) as response:
                    data: bytes = response.read(MAX_RESPONSE_BYTES + 1)
            except urllib.error.HTTPError as exc:
                detail = _error_text(exc)
                transient = (
                    exc.code == HTTPStatus.TOO_MANY_REQUESTS or exc.code >= HTTPStatus.INTERNAL_SERVER_ERROR
                )
                if transient and attempt < self.attempts:
                    self._sleep(_pause(attempt, exc.headers.get("Retry-After")))
                    attempt += 1
                    continue
                return _failure("unknown" if transient else "refused", f"HTTP_{exc.code}", detail)
            except TimeoutError:
                return _failure("unknown", "TIMEOUT", f"нет ответа за {self.timeout_s:g} с")
            except urllib.error.URLError as exc:
                code = "TIMEOUT" if isinstance(exc.reason, TimeoutError) else "NETWORK"
                return _failure("unknown", code, f"нет связи с {self.provider.name}: {exc.reason}")
            except (OSError, http.client.HTTPException) as exc:
                return _failure("unknown", "NETWORK", f"связь оборвалась: {exc.__class__.__name__}")
            if len(data) > MAX_RESPONSE_BYTES:
                return _failure("unknown", "BAD_RESPONSE", "ответ модели больше 1 МБ")
            return data

    def _accept(self, conversation: Conversation, body: bytes, data: bytes) -> Outcome:
        try:
            reply = json.loads(data, parse_float=Decimal, parse_constant=_no_constant)
            choice = reply["choices"][0]
            message = choice["message"]
            content = message.get("content")
            if content is not None and not isinstance(content, str):
                raise TypeError("content")
            calls = [
                self._call(index, item, conversation.vault)
                for index, item in enumerate(message.get("tool_calls") or ())
            ]
            usage = _usage(reply.get("usage"), body, data, self.provider.prices)
        except (ValueError, LookupError, TypeError, AttributeError) as exc:
            return _failure("unknown", "BAD_RESPONSE", f"ответ не по формату chat/completions: {exc!r}")
        conversation.tokens += usage.prompt + usage.completion
        conversation.rub += usage.rub
        if choice.get("finish_reason") == "content_filter":
            return _failure("refused", "CONTENT_FILTER", "ответ остановил фильтр провайдера", usage)
        if choice.get("finish_reason") == "length":  # фраза оборвана, вызов инструмента может быть неполным
            return _failure("refused", "CUT_OFF", "ответ обрезан лимитом токенов", usage)
        conversation.messages.append(Message("assistant", content, tuple(masked for masked, _ in calls)))
        served = str(reply.get("model") or "")[:120]
        revealed = tuple(call for _, call in calls)
        return Outcome("ok", "OK", text=content, calls=revealed, usage=usage, model=served)

    def _call(self, index: int, item: Mapping[str, Any], vault: PiiVault) -> tuple[ToolCall, ToolCall]:
        """Вызов инструмента: в историю — с метками, как прислала модель; коду — с раскрытыми полями."""
        function = item["function"]
        name = str(function["name"])
        raw_arguments = function.get("arguments") or "{}"
        raw = (
            raw_arguments
            if isinstance(raw_arguments, str)
            else json.dumps(raw_arguments, ensure_ascii=False, default=str)
        )
        tool = self._tools.get(name)
        arguments = _object(raw)
        error = None
        if tool is None:
            error = "деньги двигает только шлюз" if is_money_tool(name) else f"инструмента {name} нет"
        elif arguments is None:
            error = "аргументы — не JSON-объект"
        masked = ToolCall(str(item.get("id") or f"call_{index}"), name, arguments or {}, raw, error)
        if tool is None or arguments is None:
            return masked, masked
        revealed = {
            key: vault.unmask(value, (tool.reveal[key],))
            if key in tool.reveal and isinstance(value, str)
            else value
            for key, value in arguments.items()
        }
        return masked, replace(masked, arguments=revealed)


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} в ответе модели")


def _object(raw: str) -> dict[str, Any] | None:
    try:
        value = json.loads(raw, parse_float=Decimal, parse_constant=_no_constant)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _count(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _usage(raw: Any, body: bytes, data: bytes, prices: Prices) -> Usage:
    """Расход по usage из ответа; без него — оценка с запасом по размеру запроса и ответа."""
    prompt = raw.get("prompt_tokens") if isinstance(raw, Mapping) else None
    completion = raw.get("completion_tokens") if isinstance(raw, Mapping) else None
    if _count(prompt) and _count(completion):
        return Usage(prompt, completion, prices.cost(prompt, completion))
    prompt, completion = len(body) // BYTES_PER_TOKEN + 1, len(data) // BYTES_PER_TOKEN + 1
    return Usage(prompt, completion, prices.cost(prompt, completion), estimated=True)


def _pause(attempt: int, retry_after: str | None) -> float:
    """Пауза перед повтором: Retry-After провайдера, иначе 0,5 с, 1 с, 2 с… — не больше 10 с."""
    if retry_after is not None and re.fullmatch(r"[0-9]{1,4}", retry_after.strip()):
        return min(float(retry_after), MAX_PAUSE_S)
    return min(BACKOFF_S * (1 << (attempt - 1)), MAX_PAUSE_S)


def _error_text(exc: urllib.error.HTTPError) -> str:
    try:
        text = exc.read(400).decode("utf-8", "replace")
    except (OSError, http.client.HTTPException):
        text = ""
    finally:
        exc.close()
    excerpt = " ".join(text.split())[:200]
    return f"HTTP {exc.code}: {excerpt}" if excerpt else f"HTTP {exc.code}"


def _failure(status: Status, code: str, detail: str, usage: Usage = NO_USAGE) -> Outcome:
    """Модель не ответила: этот ход ведут правила."""
    return Outcome(status, code, detail, usage=usage, handover="rules")


def _display(rub: Decimal) -> str:
    """Расход для журнала и владельца: копейки вверх, чтобы не занижать."""
    return format_amount(rub.quantize(KOPECK, rounding=ROUND_CEILING))

import json
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from poruchenie.llm import (
    Budget,
    Conversation,
    LlmClient,
    LlmConfigError,
    MoneyToolError,
    Prices,
    Tool,
    cloudru,
    load_llm_config,
    openai_compatible,
    yandex,
)

KEY_ENV = "POR_LLM_KEY_TEST"
CONTACT = Tool(
    "set_receipt_contact",
    "Сохранить почту или телефон покупателя для чека",
    {
        "type": "object",
        "properties": {"email": {"type": "string"}, "phone": {"type": "string"}, "note": {"type": "string"}},
    },
    reveal={"email": "email", "phone": "phone"},
)
SEARCH = Tool(
    "search_catalog",
    "Найти товары в каталоге",
    {"type": "object", "properties": {"query": {"type": "string"}}},
)


@dataclass
class Reply:
    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    delay: float = 0.0


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request: object, client_address: object) -> None:
        """Клиент ушёл по таймауту — запись в закрытое соединение здесь не ошибка теста."""


class FakeProvider:
    """OpenAI-совместимый сервер на 127.0.0.1: отвечает заготовками по очереди и всё записывает."""

    def __init__(self) -> None:
        self.replies: list[Reply] = []
        self.requests: list[tuple[str, dict[str, str], Any]] = []
        self.release = threading.Event()
        self.server = QuietServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length))
                headers = {name.lower(): value for name, value in self.headers.items()}
                fake.requests.append((self.path, headers, body))
                reply = fake.replies.pop(0) if fake.replies else Reply(500, {"error": "заготовки кончились"})
                if reply.delay:
                    fake.release.wait(reply.delay)
                data = json.dumps(reply.body, ensure_ascii=False).encode("utf-8")
                self.send_response(reply.status)
                for name, value in reply.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # сюда пришёл бы клиент, если бы пошёл за перенаправлением
                fake.requests.append((self.path, {}, None))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:
                """Без вывода в консоль."""

        return Handler

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake() -> Iterator[FakeProvider]:
    server = FakeProvider()
    yield server
    server.close()


def completion(
    content: str | None = None,
    calls: tuple[tuple[str, str, Any], ...] = (),
    usage: tuple[int, int] = (120, 30),
    finish: str = "stop",
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if calls:
        message["tool_calls"] = [
            {
                "id": call_id,
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False),
                },
            }
            for call_id, name, args in calls
        ]
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)},
    }


def make_client(fake: FakeProvider, *, prices: Prices | None = None, **options: Any) -> LlmClient:
    provider = openai_compatible("test-model", base_url=fake.url, key_env=KEY_ENV, prices=prices or Prices())
    return LlmClient(provider, environ={KEY_ENV: "k-test"}, **options)


def conversation(budget: Budget | None = None) -> Conversation:
    conv = Conversation("Ты продавец цветочного магазина.", budget or Budget())
    conv.add_user("Нужен букет пионов")
    return conv


def test_tool_call_round_trip_keeps_pii_local(fake: FakeProvider) -> None:
    fake.replies += [
        Reply(
            body=completion(
                calls=(
                    (
                        "call_1",
                        "set_receipt_contact",
                        {"email": "[ПОЧТА]", "phone": "[ТЕЛЕФОН]", "note": "[АДРЕС]"},
                    ),
                )
            )
        ),
        Reply(body=completion("Чек придёт на [ПОЧТА]. Пионы оформляю.")),
    ]
    llm = make_client(fake, tools=[CONTACT, SEARCH])
    conv = Conversation("Ты продавец цветочного магазина.", Budget())
    conv.add_user(
        "Пионы на ул. Ленина, д. 5, кв. 12. Чек на ivan@example.com, тел. +7 999 000-00-01, "
        "карта 4111 1111 1111 1111"
    )

    first = llm.complete(conv)
    assert (first.status, first.code) == ("ok", "OK")
    (call,) = first.calls
    assert call.error is None
    # Раскрыты только разрешённые поля; адрес в поле note остался меткой.
    assert call.arguments == {"email": "ivan@example.com", "phone": "79990000001", "note": "[АДРЕС]"}
    conv.add_tool_result(call.id, f"контакт для чека сохранён: {call.arguments['email']}")

    second = llm.complete(conv)
    assert second.text == "Чек придёт на [ПОЧТА]. Пионы оформляю."
    assert conv.vault.unmask(second.text, ("email",)) == "Чек придёт на ivan@example.com. Пионы оформляю."
    assert conv.tokens == 2 * 150

    sent = json.dumps([body for _, _, body in fake.requests], ensure_ascii=False)
    for value in ("ivan@example.com", "999 000-00-01", "79990000001", "4111", "Ленина"):
        assert value not in sent
    path, headers, body = fake.requests[0]
    assert path == "/v1/chat/completions"
    assert headers["authorization"] == "Bearer k-test"
    assert body["model"] == "test-model"
    assert [tool["function"]["name"] for tool in body["tools"]] == ["set_receipt_contact", "search_catalog"]
    assert body["messages"][1]["content"] == (
        "Пионы на [АДРЕС]. Чек на [ПОЧТА], тел. [ТЕЛЕФОН], карта [КАРТА]"
    )
    history = fake.requests[1][2]["messages"]
    assert history[2]["tool_calls"][0]["function"]["name"] == "set_receipt_contact"
    assert history[3] == {
        "role": "tool",
        "content": "контакт для чека сохранён: [ПОЧТА]",
        "tool_call_id": "call_1",
    }
    # В истории разговора — вызов с метками, а не с настоящей почтой.
    assert conv.messages[2].tool_calls[0].arguments["email"] == "[ПОЧТА]"


def test_model_gets_errors_instead_of_unknown_or_money_tools(fake: FakeProvider) -> None:
    fake.replies.append(
        Reply(
            body=completion(
                calls=(
                    ("c1", "create_payment", {"amount": {"value": "1.00", "currency": "RUB"}}),
                    ("c2", "search_catalog", "{не json"),
                    ("c3", "drop_table", {}),
                    ("c4", "search_catalog", {"query": "пионы"}),
                )
            )
        )
    )
    outcome = make_client(fake, tools=[SEARCH]).complete(conversation())
    assert outcome.ok
    assert [call.error for call in outcome.calls] == [
        "деньги двигает только шлюз",
        "аргументы — не JSON-объект",
        "инструмента drop_table нет",
        None,
    ]
    assert outcome.calls[3].arguments == {"query": "пионы"}


def test_token_budget_stops_the_model_and_hands_over(fake: FakeProvider) -> None:
    fake.replies.append(Reply(body=completion("Вот три букета", usage=(900, 200))))
    llm = make_client(fake)
    conv = conversation(Budget(tokens=1000, rub=Decimal("5.00"), on_exhausted="human"))
    assert llm.complete(conv).ok
    assert fake.requests[0][2]["max_tokens"] == 1000  # потолок ответа не больше остатка бюджета
    conv.add_user("А подешевле?")
    outcome = llm.complete(conv)
    assert (outcome.status, outcome.code, outcome.handover) == ("refused", "BUDGET", "human")
    assert len(fake.requests) == 1  # модель больше не звали


def test_ruble_budget_uses_prices_per_million_tokens(fake: FakeProvider) -> None:
    fake.replies += [Reply(body=completion("раз", usage=(1000, 500))) for _ in range(2)]
    llm = make_client(fake, prices=Prices(Decimal("400.00"), Decimal("800.00")))
    conv = conversation(Budget(tokens=1_000_000, rub=Decimal("1.00")))
    first = llm.complete(conv)
    assert first.usage.rub == Decimal("0.8")  # (1000 × 400 + 500 × 800) / 1 000 000
    assert llm.complete(conv).ok
    outcome = llm.complete(conv)
    assert (outcome.code, outcome.handover) == ("BUDGET", "rules")
    assert "1.60 ₽" in outcome.detail
    assert conv.rub == Decimal("1.6")
    assert len(fake.requests) == 2


def test_timeout_is_unknown_and_not_retried(fake: FakeProvider) -> None:
    fake.replies += [Reply(body=completion("поздно"), delay=5), Reply(body=completion("второй раз"))]
    sleeps: list[float] = []
    conv = conversation()
    outcome = make_client(fake, timeout_s=0.3, sleep=sleeps.append).complete(conv)
    assert (outcome.status, outcome.code, outcome.handover) == ("unknown", "TIMEOUT", "rules")
    assert len(fake.requests) == 1
    assert sleeps == []
    assert len(conv.messages) == 2  # история не изменилась


def test_429_then_success_is_retried_after_pause(fake: FakeProvider) -> None:
    fake.replies += [
        Reply(429, {"error": {"message": "rate limit"}}, {"Retry-After": "2"}),
        Reply(body=completion("Готово")),
    ]
    sleeps: list[float] = []
    outcome = make_client(fake, sleep=sleeps.append).complete(conversation())
    assert outcome.ok
    assert outcome.text == "Готово"
    assert len(fake.requests) == 2
    assert sleeps == [2.0]


def test_5xx_is_retried_with_growing_pause_then_unknown(fake: FakeProvider) -> None:
    fake.replies += [Reply(502, {"error": "bad gateway"}), Reply(503, {}), Reply(500, {})]
    sleeps: list[float] = []
    outcome = make_client(fake, sleep=sleeps.append).complete(conversation())
    assert (outcome.status, outcome.code) == ("unknown", "HTTP_500")
    assert len(fake.requests) == 3
    assert sleeps == [0.5, 1.0]


@pytest.mark.parametrize("status", [400, 401, 404, 422])
def test_4xx_is_refused_without_retry(fake: FakeProvider, status: int) -> None:
    fake.replies += [
        Reply(status, {"error": {"message": "плохой запрос"}}),
        Reply(body=completion("не дойдёт")),
    ]
    sleeps: list[float] = []
    outcome = make_client(fake, sleep=sleeps.append).complete(conversation())
    assert (outcome.status, outcome.code, outcome.handover) == ("refused", f"HTTP_{status}", "rules")
    assert "плохой запрос" in outcome.detail
    assert len(fake.requests) == 1
    assert sleeps == []


def test_redirect_is_not_followed_so_the_key_stays_here(fake: FakeProvider) -> None:
    fake.replies.append(Reply(302, {}, {"Location": fake.url + "/elsewhere"}))
    outcome = make_client(fake).complete(conversation())
    assert (outcome.status, outcome.code) == ("refused", "HTTP_302")
    assert len(fake.requests) == 1


def test_content_filter_is_refused_but_counted(fake: FakeProvider) -> None:
    fake.replies.append(Reply(body=completion("…", finish="content_filter")))
    conv = conversation()
    outcome = make_client(fake).complete(conv)
    assert (outcome.status, outcome.code) == ("refused", "CONTENT_FILTER")
    assert conv.tokens == 150
    assert len(conv.messages) == 2


def test_answer_cut_off_by_the_token_limit_never_reaches_the_buyer(fake: FakeProvider) -> None:
    """Ответ, обрезанный лимитом, — полфразы: «доставка — 3…». Его не показывают, ход ведут правила."""
    fake.replies.append(Reply(body=completion("Букет стоит 2 990 ₽, доставка — 3", finish="length")))
    conv = conversation()
    outcome = make_client(fake).complete(conv)
    assert (outcome.status, outcome.code, outcome.handover) == ("refused", "CUT_OFF", "rules")
    assert outcome.text is None
    assert conv.tokens == 150
    assert len(conv.messages) == 2


@pytest.mark.parametrize("body", [{"choices": []}, {"choices": [{"message": {"content": 5}}]}, "не json"])
def test_malformed_answer_is_unknown(fake: FakeProvider, body: Any) -> None:
    fake.replies.append(Reply(body=body))
    outcome = make_client(fake).complete(conversation())
    assert (outcome.status, outcome.code) == ("unknown", "BAD_RESPONSE")


def test_missing_usage_is_estimated_not_free(fake: FakeProvider) -> None:
    body = completion("ответ")
    del body["usage"]
    fake.replies.append(Reply(body=body))
    conv = conversation()
    outcome = make_client(fake).complete(conv)
    assert outcome.usage.estimated
    assert conv.tokens > 0


def test_connection_refused_is_unknown() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    llm = LlmClient(openai_compatible("test-model", base_url=f"http://127.0.0.1:{port}/v1"))
    outcome = llm.complete(conversation())
    assert (outcome.status, outcome.code, outcome.handover) == ("unknown", "NETWORK", "rules")


@pytest.mark.parametrize(
    "name", ["create_payment", "create_refund", "create_invoice", "CreatePayment", "yookassa__create_refund"]
)
def test_money_tool_cannot_be_registered(name: str) -> None:
    llm = LlmClient(openai_compatible("test-model"))
    with pytest.raises(MoneyToolError, match="шлюз"):
        llm.register(Tool(name, "Создать платёж", {"type": "object", "properties": {}}))
    with pytest.raises(MoneyToolError):
        LlmClient(openai_compatible("test-model"), tools=[SEARCH, Tool(name, "", {})])


def test_read_tools_register_but_reveal_is_checked() -> None:
    llm = LlmClient(openai_compatible("test-model"))
    llm.register(Tool("get_payment", "Статус своего платежа", {"type": "object", "properties": {}}))
    with pytest.raises(ValueError, match="phone"):
        llm.register(Tool("note", "", {"type": "object", "properties": {}}, reveal={"phone": "phone"}))
    with pytest.raises(ValueError, match="get_payment"):
        llm.register(Tool("get_payment", "", {}))


def test_presets_default_urls_and_key_by_env_name() -> None:
    cloud = cloudru()
    assert (cloud.base_url, cloud.key_env) == (
        "https://foundation-models.api.cloud.ru/v1",
        "POR_LLM_KEY_CLOUDRU",
    )
    ya = yandex("b1gexample")
    assert (ya.base_url, ya.key_env) == ("https://llm.api.cloud.yandex.net/v1", "POR_LLM_KEY_YANDEX")
    assert ya.model == "gpt://b1gexample/yandexgpt/latest"
    assert ya.headers == {"OpenAI-Project": "b1gexample"}
    local = openai_compatible("qwen3")
    assert local.key_env is None
    assert local.base_url.startswith("http://127.0.0.1")


def test_missing_or_broken_key_fails_fast_without_echoing_it() -> None:
    with pytest.raises(LlmConfigError, match="POR_LLM_KEY_CLOUDRU"):
        LlmClient(cloudru(), environ={})
    with pytest.raises(LlmConfigError, match="недопустимые символы") as err:
        LlmClient(cloudru(), environ={"POR_LLM_KEY_CLOUDRU": "k-te st"})
    assert "k-te st" not in str(err.value)
    LlmClient(
        cloudru(), environ={"POR_LLM_KEY_CLOUDRU": "k-test\n"}
    )  # перевод строки из файла .env — не ошибка


def test_config_reads_prices_and_budget() -> None:
    config = load_llm_config(
        {
            "provider": "yandex",
            "folder": "b1gexample",
            "key_env": "POR_LLM_KEY_YA",
            "price_per_1m": {"input": "400.00", "output": "400.00"},
            "budget": {"tokens": 20000, "rub": "3.50", "on_exhausted": "human"},
            "timeout_s": 15,
            "daily_rub": "250.00",
        }
    )
    assert config.provider.model == "gpt://b1gexample/yandexgpt/latest"
    assert config.provider.key_env == "POR_LLM_KEY_YA"
    assert config.provider.prices == Prices(Decimal("400.00"), Decimal("400.00"))
    assert config.budget == Budget(20000, Decimal("3.50"), 1024, "human")
    assert config.timeout_s == 15
    assert config.daily_rub == Decimal("250.00")
    assert load_llm_config({}).daily_rub is None
    client = LlmClient.from_config(config, environ={"POR_LLM_KEY_YA": "k-test"})
    assert client.provider.name == "yandex"


@pytest.mark.parametrize(
    ("data", "where"),
    [
        ({"provider": "cloudru", "api_key": "k-test"}, "ключ в файле хранить нельзя"),
        ({"provider": "cloudru", "base_url": "http://llm.example.com/v1"}, "https"),
        ({"provider": "cloudru", "key_env": "my key"}, "key_env"),
        ({"provider": "yandex", "folder": ""}, "folder"),
        ({"provider": "openai"}, "model"),
        ({"provider": "openai", "model": "m", "base_url": "https://llm.example.com/v1"}, "key_env"),
        ({"provider": "gigachat"}, "provider"),
        ({"budget": {"rub": "0"}}, "budget.rub"),
        ({"budget": {"tokens": "много"}}, "budget.tokens"),
        ({"budget": {"on_exhausted": "nobody"}}, "on_exhausted"),
        ({"price_per_1m": {"input": "0.001"}}, "price_per_1m.input"),
        ({"daily_rub": "0"}, "daily_rub"),
        (
            {
                "provider": "openai",
                "model": "m",
                "key_env": KEY_ENV,
                "base_url": "https://openrouter.ai/api/v1",
            },
            "data_collection: deny, zdr: true",
        ),
        (
            {
                "provider": "openai",
                "model": "m",
                "key_env": KEY_ENV,
                "base_url": "https://openrouter.ai/api/v1",
            }
            | {"routing": {"data_collection": "deny"}},
            "data_collection: deny, zdr: true",
        ),
        ({"provider": "openai", "model": "m", "routing": {"sort": "price"}}, "routing.sort"),
        ({"provider": "openai", "model": "m", "routing": "deny"}, "llm.routing"),
    ],
)
def test_bad_config_names_the_field(data: dict[str, Any], where: str) -> None:
    with pytest.raises(LlmConfigError, match=where):
        load_llm_config(data)


@pytest.mark.parametrize(
    "data",
    [
        {"provider": "cloudru", "base_url": "https://evil.example/v1"},
        {"provider": "cloudru", "base_url": "https://foundation-models.api.cloud.ru.evil.example/v1"},
        {
            "provider": "yandex",
            "folder": "b1gabc",
            "base_url": "https://llm.api.cloud.yandex.net@evil.example/v1",
        },
        {
            "provider": "openai",
            "model": "m",
            "key_env": "POR_LLM_KEY",
            "base_url": "https://u:p@llm.example.com/v1",
        },
    ],
)
def test_known_provider_key_goes_only_to_its_host(data: dict[str, str]) -> None:
    with pytest.raises(LlmConfigError):
        load_llm_config(data)


def test_openrouter_goes_only_to_providers_that_keep_nothing(fake: FakeProvider) -> None:
    """Маршрут OpenRouter уходит в каждом запросе: провайдер без нулевого хранения реплик не получит."""
    config = load_llm_config(
        {"provider": "openai", "model": "m", "base_url": "https://openrouter.ai/api/v1", "key_env": KEY_ENV}
        | {"routing": {"data_collection": "deny", "zdr": True}}
    )
    assert config.provider.routing == {"data_collection": "deny", "zdr": True}
    routed = replace(config.provider, base_url=fake.url)
    fake.replies.append(Reply(body=completion("Здравствуйте!")))
    LlmClient(routed, environ={KEY_ENV: "k-test"}).complete(conversation())
    assert fake.requests[0][2]["provider"] == {"data_collection": "deny", "zdr": True}

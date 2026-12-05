"""Боевой путь через API ЮKassa: те же инструменты и правила шлюза плюс ключ идемпотентности."""

import re
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from poruchenie.gateway import Intent, Ledger, Operation, idempotence_key, send
from poruchenie.kassa_api import (
    ApiTransport,
    api_request,
    kassa_client,
    kassa_label,
    kassa_secret_env,
    tool_view,
)
from poruchenie.mcp import HttpTransport, McpClient, McpConnectError, Outcome, fetch_all
from poruchenie.mcp_schema import PRODUCTION_HINT, PRODUCTION_SNAPSHOT_PATH, load_snapshot
from poruchenie.mcp_sim import ApiSimulatorHandler, FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, build_receipt, payment_arguments
from poruchenie.shop import ApiSettings, ShopConfigError, load_shop

SHOP_DIR = Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers"
SHOP = load_shop(SHOP_DIR)
SECRET = "not-real-key"
SETTINGS = ApiSettings(shop_id="100500", key_env="POR_API_KEY_FLOWERS", return_url="https://t.me/flowers_bot")
BUYER = Customer(email="buyer@example.com")
CART = price_cart(SHOP, [CartItem("peony-7", 1)])
PAYMENT = payment_arguments("M-1A2B3C4D5E", CART, BUYER, SHOP)


class Kassa:
    def __init__(self, secret: str = SECRET, environ: dict[str, str] | None = None) -> None:
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.handler = ApiSimulatorHandler(self.simulator, shop_id="100500", secret=SECRET)
        env = {"POR_API_KEY_FLOWERS": secret} if environ is None else environ
        self.transport = ApiTransport(SETTINGS, environ=env, opener=self.handler.opener())
        self.client = McpClient(self.transport, sleep=lambda _: None)

    def paid_payment(self) -> str:
        outcome = self.client.call("create_payment", PAYMENT)
        assert outcome.ok and outcome.result is not None
        payment_id = str(outcome.result["id"])
        self.simulator.pay(payment_id)
        self.clock.advance(30)  # чек зарегистрирован, список догнал
        return payment_id

    def refund_arguments(self, payment_id: str) -> dict[str, Any]:
        receipt = build_receipt(CART, BUYER, tax_system_code=SHOP.seller.tax_system_code)
        return {
            "payment_id": payment_id,
            "amount": {"value": format(CART.total, "f"), "currency": "RUB"},
            "receipt": receipt,
            "description": "Возврат по поручению M-1A2B3C4D5E (весь заказ)",
        }


@pytest.fixture
def kassa() -> Kassa:
    stand = Kassa()
    stand.client.connect()
    return stand


def test_connect_checks_the_key_and_serves_the_pinned_tools(kassa: Kassa) -> None:
    assert kassa.client.report is not None and kassa.client.report.matches
    assert kassa.client.idempotent and kassa.client.money_stopped == ()
    assert kassa.handler.requests[0].path == "me"
    assert kassa.transport.account == {"account_id": "100500", "test": True, "fiscalization_enabled": True}
    assert kassa.client.server_info["name"] == "yookassa-api-v3"


def test_wrong_or_missing_key_stops_at_connect() -> None:
    with pytest.raises(McpConnectError, match="HTTP 401") as wrong:
        Kassa(secret="other").client.connect()
    assert "other" not in str(wrong.value) and SECRET not in str(wrong.value)
    with pytest.raises(McpConnectError, match="POR_API_KEY_FLOWERS"):
        Kassa(environ={}).client.connect()


def test_payment_has_receipt_one_stage_and_return_to_the_chat(kassa: Kassa) -> None:
    outcome = kassa.client.call("create_payment", PAYMENT)
    assert outcome.ok and outcome.result is not None
    assert str(outcome.result["confirmation_url"]).startswith("https://yoomoney.ru/checkout/")
    request = kassa.handler.requests[-1]
    assert (request.method, request.path) == ("POST", "payments")
    assert request.body["capture"] is True
    assert request.body["confirmation"] == {"type": "redirect", "return_url": "https://t.me/flowers_bot"}
    assert request.body["receipt"] == PAYMENT["receipt"]
    assert re.fullmatch(r"poruchenie-[0-9a-f]{32}", str(request.key))  # без ключа шлюза — случайный


def test_receipts_and_refunds_go_where_the_production_mcp_server_has_none(kassa: Kassa) -> None:
    payment_id = kassa.paid_payment()
    receipts = kassa.client.call("get_receipts", {"payment_id": payment_id})
    assert receipts.result is not None
    assert [r["status"] for r in receipts.result["items"]] == ["succeeded"]
    refund = kassa.client.call("create_refund", kassa.refund_arguments(payment_id))
    assert refund.ok and refund.result is not None and refund.result["payment_id"] == payment_id
    kassa.clock.advance(10)
    refunds = kassa.client.call("get_refunds", {"payment_id": payment_id})
    assert refunds.result is not None and [r["id"] for r in refunds.result["items"]] == [refund.result["id"]]


def test_lists_use_api_names_and_page_by_cursor(kassa: Kassa) -> None:
    start = kassa.clock.now()
    for _ in range(3):
        assert kassa.client.call("create_payment", PAYMENT).ok
        kassa.clock.advance(1)
    kassa.clock.advance(10)
    listing = fetch_all(kassa.client, "get_payments", {"created_at_gte": start.isoformat()}, limit=2)
    assert (len(listing.items), listing.pages, listing.complete) == (3, 2, True)
    paths = [r.path for r in kassa.handler.requests if r.path.startswith("payments?")]
    assert all("created_at.gte=" in path and "limit=2" in path for path in paths)
    assert "cursor=" in paths[1]


def test_same_key_returns_the_first_refund_and_moves_money_once(kassa: Kassa) -> None:
    payment_id = kassa.paid_payment()
    arguments = kassa.refund_arguments(payment_id)
    first = kassa.client.call_keyed("create_refund", arguments, "poruchenie-refund-1")
    again = kassa.client.call_keyed("create_refund", arguments, "poruchenie-refund-1")
    assert first.ok and again.ok and first.result is not None and again.result is not None
    assert again.result["id"] == first.result["id"]
    assert len(kassa.simulator.truth_refunds()) == 1


def test_lost_answer_is_settled_by_a_retry_with_the_same_key(kassa: Kassa) -> None:
    kassa.handler.lose_answer()
    outcome = kassa.client.call_keyed("create_payment", PAYMENT, "poruchenie-pay-1")
    assert outcome.ok and outcome.attempts == 2
    keys = [r.key for r in kassa.handler.requests if r.method == "POST"]
    assert keys == ["poruchenie-pay-1", "poruchenie-pay-1"]
    assert len(kassa.simulator.truth_payments()) == 1


def test_without_a_key_money_is_never_resent(kassa: Kassa) -> None:
    kassa.handler.lose_answer()
    outcome = kassa.client.call("create_payment", PAYMENT)
    assert (outcome.status, outcome.attempts) == ("unknown", 1)
    assert len(kassa.simulator.truth_payments()) == 1  # прошёл ровно один, и его найдёт сверка


@pytest.mark.parametrize(
    ("status", "outcome", "category"),
    [
        (500, "unknown", "http"),
        (503, "unknown", "http"),
        (202, "unknown", "http"),
        (429, "refused", "rate_limit"),
    ],
)
def test_http_codes_give_the_four_outcomes(kassa: Kassa, status: int, outcome: str, category: str) -> None:
    kassa.handler.fail_next(status)
    result = kassa.client.call("create_payment", PAYMENT)
    assert (result.status, result.error.category if result.error else None) == (outcome, category)
    assert kassa.simulator.truth_payments() == []  # касса такой запрос не провела


def test_reads_wait_out_failures_and_keyed_money_too(kassa: Kassa) -> None:
    kassa.handler.fail_next(500, 429)
    read = kassa.client.call("get_payments", {})
    assert read.ok and read.attempts == 3
    kassa.handler.fail_next(202)
    money = kassa.client.call_keyed("create_payment", PAYMENT, "poruchenie-pay-2")
    assert money.ok and money.attempts == 2
    assert len(kassa.simulator.truth_payments()) == 1


def test_connection_refused_is_not_sent(kassa: Kassa) -> None:
    kassa.handler.refuse_connection()
    outcome = kassa.client.call("create_payment", PAYMENT)
    assert outcome.status == "not_sent" and outcome.error is not None and outcome.error.category == "network"


def test_yookassa_errors_keep_code_and_field(kassa: Kassa) -> None:
    created = kassa.client.call("create_payment", PAYMENT)
    assert created.result is not None
    refund = kassa.client.call("create_refund", kassa.refund_arguments(str(created.result["id"])))
    assert refund.status == "refused" and refund.error is not None
    assert (refund.error.category, refund.error.code, refund.error.field) == (
        "yookassa",
        "invalid_request",
        "payment_id",
    )
    assert refund.instruction is not None and refund.instruction.template == "refund_not_paid"
    missing = kassa.client.call("get_payment", {"id": "00000000-000f-5001-9000-0000000000ff"})
    assert missing.error is not None and missing.error.code == "not_found"


def test_gateway_sends_one_key_per_operation() -> None:
    stand = Kassa()
    stand.client.connect()
    ledger = Ledger()
    now = stand.clock.now()
    operation = ledger.begin("order-1", Intent("payment", "M-1A2B3C4D5E", CART.total, now))
    stand.handler.lose_answer()
    sent = send(stand.client, ledger, operation, PAYMENT, now=now)
    assert sent.status == "created" and operation.state == "ok"
    keys = {r.key for r in stand.handler.requests if r.method == "POST"}
    assert keys == {idempotence_key(operation)}
    assert len(stand.simulator.truth_payments()) == 1


def test_idempotence_key_is_stable_per_operation() -> None:
    intent = Intent("payment", "M-1A2B3C4D5E", Decimal("10.00"), FakeClock().now())
    first = idempotence_key(Operation("order-1", intent, key="order-1/1"))
    assert first == idempotence_key(Operation("order-1", intent, key="order-1/1"))
    assert first != idempotence_key(Operation("order-1", intent, key="order-1/2"))
    assert re.fullmatch(r"poruchenie-[0-9a-f]{40}", first) and len(first) <= 64


class _Plain:
    """Касса без ключей: шлюз зовёт обычный `call`."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def call(self, tool: str, arguments: dict[str, Any]) -> Outcome:
        self.calls.append(tool)
        return Outcome("ok", tool, {"id": "pay-1"})


def test_gateway_without_keys_calls_once() -> None:
    plain, ledger = _Plain(), Ledger()
    now = FakeClock().now()
    operation = ledger.begin("order-1", Intent("payment", "M-1A2B3C4D5E", CART.total, now))
    assert send(plain, ledger, operation, PAYMENT, now=now).status == "created"
    assert plain.calls == ["create_payment"]


@pytest.mark.parametrize(
    "url",
    [
        "https://api.yookassa.ru.evil.example/v3",
        "https://api.yookassa.ru@evil.example/v3",
        "http://api.yookassa.ru/v3",
        "https://api.yookassa.ru:8443/v3",
        "https://api.yookassa.ru/v3?to=evil",
        "https://api.yookassa.ru/v2",
        "https://mcp.yookassa.ru/v3",
    ],
)
def test_secret_goes_only_to_the_yookassa_api(url: str) -> None:
    settings = ApiSettings(
        shop_id="100500", key_env="POR_API_KEY_FLOWERS", return_url="https://t.me/x", url=url
    )
    with pytest.raises(ValueError, match=r"api\.yookassa\.ru"):
        ApiTransport(settings, environ={"POR_API_KEY_FLOWERS": SECRET})


def test_api_paths_quote_ids_and_rename_dates() -> None:
    assert api_request("get_payment", {"id": "../me"}, return_url="https://t.me/x").path == "payments/..%2Fme"
    listing = api_request(
        "get_receipts",
        {"payment_id": "p-1", "created_at_gte": "2026-12-05T10:00:00.000Z", "limit": 100},
        return_url="https://t.me/x",
    )
    assert listing.query == (
        ("created_at.gte", "2026-12-05T10:00:00.000Z"),
        ("limit", "100"),
        ("payment_id", "p-1"),
    )
    autopay = api_request(
        "create_payment", {**PAYMENT, "payment_method_id": "pm-1"}, return_url="https://t.me/x"
    ).body
    assert autopay is not None and "confirmation" not in autopay  # автоплатёж — без страницы оплаты
    saved = api_request(
        "create_payment", {**PAYMENT, "save_payment_method": "required"}, return_url="https://t.me/x"
    ).body
    assert saved is not None and saved["save_payment_method"] is True


def test_invoice_body_and_views_keep_the_fields_the_code_reads() -> None:
    invoice = api_request(
        "create_invoice",
        {
            "amount": {"value": "10.00", "currency": "RUB"},
            "cart": [{"description": "Пионы", "price": {"value": "10.00", "currency": "RUB"}, "quantity": 1}],
            "expires_at": "2026-12-06T09:00:00.000Z",
            "receipt": PAYMENT["receipt"],
            "description": "Счёт по поручению M-1A2B3C4D5E",
        },
        return_url="https://t.me/x",
    ).body
    assert invoice is not None
    assert invoice["payment_data"]["receipt"] == PAYMENT["receipt"]
    assert invoice["delivery_method_data"] == {"type": "self"}
    view = tool_view("get_invoice", {"id": "in-1", "delivery_method": {"type": "self", "url": "https://x/i"}})
    assert view["url"] == "https://x/i"
    unsaved = tool_view("get_payment", {"id": "p", "payment_method": {"id": "pm", "saved": False}})
    assert "payment_method_id" not in unsaved
    page = tool_view("get_payments", {"type": "list", "items": [{"id": "p"}], "next_cursor": "c"})
    assert page == {"items": [{"id": "p"}], "next_cursor": "c"}


def shop_with(tmp_path: Path, api: str) -> Path:
    target = tmp_path / "flowers"
    shutil.copytree(SHOP_DIR, target)
    with (target / "shop.yaml").open("a", encoding="utf-8") as config:
        config.write(api)
    return target


def test_shop_yaml_api_section_selects_the_api(tmp_path: Path) -> None:
    directory = shop_with(
        tmp_path,
        "\napi:\n  shop_id: '1234567'\n  key_env: POR_API_KEY_FLOWERS\n  return_url: https://t.me/flowers_bot\n",
    )
    shop = load_shop(directory)
    assert shop.api == ApiSettings("1234567", "POR_API_KEY_FLOWERS", "https://t.me/flowers_bot")
    assert kassa_secret_env(shop) == "POR_API_KEY_FLOWERS"
    assert kassa_label(shop) == "API ЮKassa, магазин 1234567"
    client = kassa_client(shop, environ={})
    assert client.idempotent
    plain = kassa_client(SHOP, environ={})
    assert not plain.idempotent and kassa_secret_env(SHOP) == "POR_MCP_TOKEN_FLOWERS"


def test_shop_yaml_api_section_is_checked(tmp_path: Path) -> None:
    directory = shop_with(
        tmp_path,
        "\napi:\n  shop_id: shop\n  key_env: POR_API_KEY_BAKERY\n  return_url: http://t.me/x\n"
        "  secret_key: live_123\n  url: https://evil.example/v3\n",
    )
    with pytest.raises(ShopConfigError) as error:
        load_shop(directory)
    text = "\n".join(error.value.problems)
    for field in ("api.shop_id", "api.key_env", "api.return_url", "api.secret_key", "api.url"):
        assert field in text
    assert "live_123" not in text


def test_live_mcp_path_is_unchanged_without_an_api_section() -> None:
    assert SHOP.api is None
    client = kassa_client(SHOP, environ={"POR_MCP_TOKEN_FLOWERS": "x"})
    assert isinstance(client._transport, HttpTransport)


def test_shop_without_receipts_moves_no_money() -> None:
    """Живая сверка 05.12: у тестового магазина API `fiscalization_enabled: false` — деньги стоят."""
    stand = Kassa()
    stand.simulator.account["fiscalization_enabled"] = False
    stand.client.connect()
    outcome = stand.client.call_keyed("create_payment", PAYMENT, "poruchenie-pay-3")
    assert outcome.status == "not_sent" and outcome.error is not None
    assert outcome.error.category == "config" and "fiscalization_enabled" in outcome.error.message
    assert stand.client.call("get_payments", {}).ok
    assert [r.method for r in stand.handler.requests] == ["GET", "GET"]  # /me и список, POST не ушёл


def test_production_mcp_server_stops_money_and_names_the_way_out() -> None:
    simulator = McpSimulator(FakeClock(), tools=load_snapshot(PRODUCTION_SNAPSHOT_PATH))
    client = McpClient(SimulatorTransport(simulator), sleep=lambda _: None)
    report = client.connect()
    assert report.production_server
    assert client.money_stopped == ("create_invoice", "create_payment", "create_refund")
    outcome = client.call("create_payment", PAYMENT)
    assert outcome.status == "not_sent" and outcome.error is not None and outcome.error.category == "disabled"
    assert simulator.truth_payments() == []
    assert "API ЮKassa" in PRODUCTION_HINT and "54-ФЗ" in PRODUCTION_HINT

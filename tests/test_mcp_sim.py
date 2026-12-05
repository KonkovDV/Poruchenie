from datetime import timedelta
from typing import Any

import pytest

from poruchenie.mcp import McpClient, Outcome, fetch_all
from poruchenie.mcp_schema import ALL_TOOLS, PRODUCTION_TOOLS, load_snapshot
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorError, SimulatorTransport

RUB = "RUB"


def receipt(value: str, qty: int = 1) -> dict[str, Any]:
    return {
        "customer": {"email": "buyer@example.com"},
        "items": [
            {
                "description": "Пионы, 7 шт.",
                "quantity": qty,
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


class Stand:
    """Симулятор, его часы и подключённый клиент без пауз между повторами."""

    def __init__(self, **options: Any) -> None:
        self.clock = FakeClock()
        self.sim = McpSimulator(self.clock, **options)
        self.client = McpClient(SimulatorTransport(self.sim), sleep=lambda _: None)
        self.client.connect()

    def ok(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        outcome = self.client.call(tool, arguments)
        assert outcome.ok, outcome
        assert outcome.result is not None
        return dict(outcome.result)

    def pay_link(self, value: str = "10.00", **extra: Any) -> str:
        created = self.ok(
            "create_payment",
            {"amount": {"value": value, "currency": RUB}, "receipt": receipt(value), **extra},
        )
        assert created["status"] == "pending"
        assert created["confirmation_url"].startswith("https://yoomoney.ru/checkout/")
        return str(created["id"])

    def status(self, payment_id: str) -> str:
        return str(self.ok("get_payment", {"id": payment_id})["status"])

    def refund(self, payment_id: str, value: str) -> Outcome:
        arguments = {
            "payment_id": payment_id,
            "amount": {"value": value, "currency": RUB},
            "receipt": receipt(value),
        }
        return self.client.call("create_refund", arguments)


@pytest.fixture
def stand() -> Stand:
    return Stand()


def test_nine_tools_answer_through_the_client(stand: Stand) -> None:
    assert [tool["name"] for tool in stand.sim.tools] == list(ALL_TOOLS)
    assert stand.client.report is not None
    assert stand.client.report.matches
    assert stand.client.protocol_version == "2025-11-25"
    paid = stand.pay_link(save_payment_method="required")
    stand.sim.pay(paid)
    invoice = stand.ok(
        "create_invoice",
        {
            "amount": {"value": "10.00", "currency": RUB},
            "cart": [{"description": "Пионы", "price": {"value": "10.00", "currency": RUB}, "quantity": 1}],
            "expires_at": "2026-12-06T12:00:00Z",
            "receipt": receipt("10.00"),
        },
    )
    refund = stand.refund(paid, "1.00")
    assert refund.result is not None
    stand.clock.advance(5)
    answers = {
        "get_payment": stand.ok("get_payment", {"id": paid}),
        "get_payments": stand.ok("get_payments", {"limit": 10}),
        "get_invoice": stand.ok("get_invoice", {"id": invoice["id"]}),
        "get_refund": stand.ok("get_refund", {"id": refund.result["id"]}),
        "get_refunds": stand.ok("get_refunds", {"payment_id": paid}),
        "get_receipts": stand.ok("get_receipts", {"payment_id": paid}),
    }
    assert answers["get_payment"]["payment_method_id"] == paid
    assert len(answers["get_receipts"]["items"]) == 2  # приход и возврат по этому платежу
    assert {name for name, _ in stand.sim.calls} == set(ALL_TOOLS)


def test_production_simulator_has_seven_tools() -> None:
    production = [tool for tool in load_snapshot() if tool["name"] in PRODUCTION_TOOLS]
    stand = Stand(tools=production)
    assert len(stand.sim.tools) == 7
    assert stand.client.report is not None
    assert stand.client.report.missing == ("create_refund", "get_receipts")
    assert not stand.client.scenario_enabled("refund")
    assert stand.client.money_stopped == ("create_refund",)


def test_payment_stays_pending_until_paid_and_after_a_bank_decline(stand: Stand) -> None:
    payment = stand.pay_link()
    stand.clock.advance(600)
    stand.sim.decline(payment)
    assert stand.status(payment) == "pending"
    stand.clock.advance(39 * 60 - 600)
    stand.sim.pay(payment)  # та же ссылка оплачивается другой картой и через 39 минут
    assert stand.status(payment) == "succeeded"


def test_unpaid_payment_is_canceled_after_about_62_minutes(stand: Stand) -> None:
    payment = stand.pay_link()
    stand.clock.advance(61.9 * 60)
    assert stand.status(payment) == "pending"
    stand.clock.advance(0.2 * 60)
    assert stand.status(payment) == "canceled"
    assert "confirmation_url" not in stand.ok("get_payment", {"id": payment})
    with pytest.raises(SimulatorError):
        stand.sim.pay(payment)


def test_receipt_is_registered_after_the_delay(stand: Stand) -> None:
    payment = stand.pay_link()
    assert stand.ok("get_receipts", {"payment_id": payment})["items"] == []
    stand.sim.pay(payment)
    first = stand.ok("get_receipts", {"payment_id": payment})["items"][0]
    assert first["status"] == "pending"
    assert "fiscal_document_number" not in first
    stand.clock.advance(22)
    assert stand.ok("get_receipts", {"payment_id": payment})["items"][0]["status"] == "pending"
    stand.clock.advance(1)
    done = stand.ok("get_receipts", {"payment_id": payment, "status": "succeeded"})["items"][0]
    assert done["fiscal_document_number"]
    assert done["items"][0]["quantity"] == 1.0  # живой сервер отдаёт количество числом с точкой


def test_lists_lag_about_three_seconds(stand: Stand) -> None:
    payment = stand.pay_link()
    assert stand.ok("get_payments", {})["items"] == []
    stand.clock.advance(3)
    assert [item["id"] for item in stand.ok("get_payments", {})["items"]] == [payment]


def test_two_create_refund_calls_make_two_refunds(stand: Stand) -> None:
    payment = stand.pay_link()
    stand.sim.pay(payment)
    first, second = stand.refund(payment, "3.00"), stand.refund(payment, "3.00")
    assert first.ok and second.ok
    assert first.result is not None and second.result is not None
    assert first.result["id"] != second.result["id"]
    stand.clock.advance(3)
    listed = stand.ok("get_refunds", {"payment_id": payment})["items"]
    assert [item["amount"]["value"] for item in listed] == ["3.00", "3.00"]
    assert stand.refund(payment, "5.00").status == "refused"  # остаток 4 ₽


def test_invoice_payment_is_linked_only_through_payment_details(stand: Stand) -> None:
    invoice = stand.ok(
        "create_invoice",
        {
            "amount": {"value": "15.00", "currency": RUB},
            "description": "Поручение M-1A2B3C4D5E: счёт",
            "cart": [{"description": "Букет", "price": {"value": "15.00", "currency": RUB}, "quantity": 1}],
            "expires_at": "2026-12-06T12:00:00Z",
            "receipt": receipt("15.00"),
        },
    )
    assert invoice["status"] == "pending"
    assert invoice["url"].startswith("https://yookassa.ru/my/i/")
    clicks = [stand.sim.open_invoice(invoice["id"]) for _ in range(3)]
    stand.sim.pay(clicks[1])
    stand.clock.advance(3)
    paid = stand.ok("get_invoice", {"id": invoice["id"]})
    assert paid["status"] == "succeeded"
    assert paid["payment_details"] == {"id": clicks[1], "status": "succeeded"}
    listed = stand.ok("get_payments", {"limit": 10})["items"]
    assert len(listed) == 3
    assert all("description" not in item for item in listed)


def test_saved_card_autopay_and_its_decline(stand: Stand) -> None:
    first = stand.pay_link(save_payment_method="required")
    stand.sim.pay(first)
    autopay = stand.ok(
        "create_payment",
        {
            "amount": {"value": "50.00", "currency": RUB},
            "receipt": receipt("50.00"),
            "payment_method_id": first,
        },
    )
    assert autopay["status"] == "succeeded"
    assert autopay["payment_method_id"] == first
    stand.sim.decline_autopay(first)
    declined = stand.client.call(
        "create_payment",
        {
            "amount": {"value": "7.00", "currency": RUB},
            "receipt": receipt("7.00"),
            "payment_method_id": first,
        },
    )
    assert declined.ok
    assert declined.result is not None
    assert declined.result["status"] == "canceled"
    assert declined.instruction is not None
    assert declined.instruction.template == "autopay_declined"


def test_optional_save_needs_the_buyers_tick(stand: Stand) -> None:
    unticked, ticked = (
        stand.pay_link(save_payment_method="optional"),
        stand.pay_link(save_payment_method="optional"),
    )
    stand.sim.pay(unticked)
    stand.sim.pay(ticked, save_method=True)
    attempt = stand.client.call(
        "create_payment",
        {
            "amount": {"value": "1.00", "currency": RUB},
            "receipt": receipt("1.00"),
            "payment_method_id": unticked,
        },
    )
    assert attempt.status == "refused"
    assert attempt.instruction is not None
    assert attempt.instruction.template == "autopay_card_missing"
    assert "payment_method_id" in stand.ok("get_payment", {"id": ticked})


def test_receipt_sum_counts_quantity(stand: Stand) -> None:
    created = stand.ok(
        "create_payment", {"amount": {"value": "20.00", "currency": RUB}, "receipt": receipt("10.00", qty=2)}
    )
    assert created["amount"]["value"] == "20.00"


def test_strict_simulator_refuses_unknown_keys_and_live_mode_ignores_them() -> None:
    message = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tools/call",
        "params": {"name": "get_payments", "arguments": {"limit": 2, "next_cursor": "abc"}},
    }
    strict = McpSimulator(FakeClock()).handle(message)
    assert strict is not None
    assert strict["result"]["isError"] is True
    assert "/next_cursor" in strict["result"]["content"][0]["text"]
    lenient = McpSimulator(FakeClock(), strict=False).handle(message)
    assert lenient is not None
    assert lenient["result"]["structuredContent"] == {"items": []}


def test_client_reads_text_when_there_is_no_structured_content() -> None:
    stand = Stand(structured=False)
    payment = stand.pay_link()
    assert stand.status(payment) == "pending"


def fill(stand: Stand, count: int) -> None:
    for i in range(count):
        stand.pay_link(f"{i + 1}.00")
    stand.clock.advance(5)


def test_fetch_all_reads_every_page_by_cursor(stand: Stand) -> None:
    fill(stand, 25)
    listing = fetch_all(stand.client, "get_payments", limit=10)
    assert (listing.pages, listing.complete, listing.stop) == (3, True, "end")
    assert len({item["id"] for item in listing.items}) == len(listing.items) == 25
    sent = [arguments for name, arguments in stand.sim.calls if name == "get_payments"]
    assert "cursor" not in sent[0]
    assert all("next_cursor" not in arguments for arguments in sent)


def test_fetch_all_stops_when_the_first_id_repeats(stand: Stand) -> None:
    fill(stand, 25)
    stand.sim.cursor_fault = "ignore"  # как живой сервер с непонятым курсором: снова первая страница
    listing = fetch_all(stand.client, "get_payments", limit=10)
    assert (listing.pages, listing.complete, listing.stop) == (2, False, "first_id_repeat")
    assert len(listing.items) == 10


def test_fetch_all_stops_when_the_cursor_repeats(stand: Stand) -> None:
    fill(stand, 25)
    stand.sim.cursor_fault = "stuck"
    listing = fetch_all(stand.client, "get_payments", limit=10)
    assert (listing.pages, listing.complete, listing.stop) == (2, False, "cursor_repeat")
    assert len(listing.items) == 20


def test_fetch_all_reports_truncation_at_the_page_cap(stand: Stand) -> None:
    fill(stand, 25)
    listing = fetch_all(stand.client, "get_payments", limit=5, max_pages=3)
    assert (listing.pages, listing.complete, listing.stop) == (3, False, "page_cap")
    assert len(listing.items) == 15


def test_fetch_all_stops_on_a_failed_page(stand: Stand) -> None:
    listing = fetch_all(stand.client, "get_refunds", {"payment_id": "short"})
    assert (listing.pages, listing.complete, listing.stop) == (0, False, "error")
    assert listing.failure is not None
    assert listing.failure.status == "not_sent"
    with pytest.raises(ValueError, match="cursor"):
        fetch_all(stand.client, "get_payment")


def test_refund_list_pages_by_cursor(stand: Stand) -> None:
    payment = stand.pay_link("30.00")
    stand.sim.pay(payment)
    for _ in range(12):
        assert stand.refund(payment, "1.00").ok
    stand.clock.advance(timedelta(seconds=3).total_seconds())
    listing = fetch_all(stand.client, "get_refunds", {"payment_id": payment}, limit=5)
    assert (listing.pages, listing.complete, len(listing.items)) == (3, True, 12)

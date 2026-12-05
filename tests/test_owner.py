from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from poruchenie.__main__ import main
from poruchenie.demo import run_owner_day
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.owner import ModelCost, ReadOnly, build_report, render


def test_owner_day_finds_every_case() -> None:
    lines: list[str] = []
    assert run_owner_day(lines.append) == 0
    text = "\n".join(lines)
    assert "Оплачено заказов: 2 на 6980.00 ₽; возвращено 350.00 ₽." in text
    assert "Разговор D-" in text and "модель собрала корзину и поручение" in text
    assert "на оплаченный заказ (разговоров: 1, ответов модели: 2)." in text
    assert "«Вернуть» доставку по первому заказу: Возврат 350.00 ₽ оформлен с чеком возврата." in text
    assert "«Вернуть» ещё раз — отказ: эти позиции уже возвращены: доставка" in text
    assert "чек не зарегистрирован" in text
    assert "ссылка не оплачена 50 мин" in text
    assert "ссылка истекла без оплаты" in text


def test_agent_watches_every_payment_and_owner_refunds_from_the_card() -> None:
    lines: list[str] = []
    run_owner_day(lines.append)
    text = "\n".join(lines)
    assert "Агент → покупателю" in text and "«Оплачено. Чек ЮKassa" in text
    assert "Агент → владельцу" in text and "чек ЮKassa через 5 мин всё ещё не зарегистрирован" in text
    assert "«Напоминаю об оплате" in text
    assert "оплачено 3340.00 ₽, возвращено 0.00 ₽, можно вернуть 3340.00 ₽." in text
    assert "оплачено 3340.00 ₽, возвращено 350.00 ₽, можно вернуть 2990.00 ₽." in text
    assert "[Вернуть: Букет из 7 розовых пионов — 2990.00 ₽]" in text
    assert (
        "Агент за день сам: «оплата получена» — 2, «Оплачено» — 1, напоминаний — 2, новых ссылок — 1, "
        "тревог владельцу — 2" in text
    )


def test_empty_day_needs_no_action() -> None:
    clock = FakeClock()
    client = McpClient(SimulatorTransport(McpSimulator(clock)), sleep=lambda _: None)
    client.connect()
    report = build_report(client, since=clock.now() - timedelta(hours=1), now=clock.now())
    assert render(report)[-1].startswith("Действий не требуется")
    assert report.incomplete == ()


def test_report_command() -> None:
    assert main(["owner-report"]) == 0


class _Lists:
    """Сервер со списками, где одна запись испорчена: сумма — мусор, время — без часового пояса."""

    def __init__(self, rows: dict[str, list[dict[str, object]]]) -> None:
        self.rows = rows

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        return Outcome("ok", tool, {"items": self.rows.get(tool, [])})


def test_new_link_is_promised_only_for_the_agents_own_payments() -> None:
    """Живая сводка 05.12: списки отдают весь магазин — и пробы, и платежи без описания."""
    now = datetime(2026, 12, 5, 21, 0, tzinfo=UTC)

    def canceled(number: int, description: str | None) -> dict[str, object]:
        row: dict[str, object] = {
            "id": f"pay-{number}",
            "status": "canceled",
            "amount": {"value": "500.00", "currency": "RUB"},
            "created_at": "2026-12-05T18:00:00Z",
        }
        return row if description is None else {**row, "description": description}

    rows: dict[str, list[dict[str, object]]] = {
        "get_payments": [
            canceled(1, "Поручение M-7E16D7941E: Букет из 7 розовых пионов"),
            canceled(2, "Поручение TEST-R3-1011 D: дубль"),
            canceled(3, None),
        ]
    }
    lines = render(build_report(_Lists(rows), since=now - timedelta(days=1), now=now))
    mine = [line for line in lines if "агент предложит новую" in line]
    assert len(mine) == 1 and "M-7E16D7941E" in mine[0]
    assert sum("платёж не агента, новую ссылку он не предложит" in line for line in lines) == 2


def test_turnover_not_from_the_agent_is_named_apart() -> None:
    now = datetime(2026, 12, 5, 21, 0, tzinfo=UTC)

    def paid(number: int, value: str, description: str) -> dict[str, object]:
        return {
            "id": f"pay-{number}",
            "status": "succeeded",
            "amount": {"value": value, "currency": "RUB"},
            "created_at": "2026-12-05T20:00:00Z",
            "description": description,
        }

    rows: dict[str, list[dict[str, object]]] = {
        "get_payments": [
            paid(1, "3340.00", "Поручение M-3B701FA907, доставка 06.12 до 09:00: Букет из 7 розовых пионов"),
            paid(2, "17.00", "Проба: платёж с чеком"),
        ],
        "get_receipts": [
            {"payment_id": "pay-1", "status": "succeeded", "type": "payment"},
            {"payment_id": "pay-2", "status": "succeeded", "type": "payment"},
        ],
    }
    report = build_report(_Lists(rows), since=now - timedelta(days=1), now=now)
    lines = render(report, ModelCost(Decimal("0.17"), answers=4, dialogs=1))
    assert lines[0] == "Оплачено заказов: 2 на 3357.00 ₽; возвращено 0.00 ₽."
    assert lines[1].startswith("Из них не по поручениям агента: 1 на 17.00 ₽")
    assert "0.17 ₽ на оплаченный заказ" in lines[2]  # расход модели делится только на заказы агента


def test_a_broken_row_is_named_and_does_not_break_the_report() -> None:
    now = datetime(2026, 12, 5, 21, 0, tzinfo=UTC)
    good = {
        "id": "pay-1",
        "status": "succeeded",
        "amount": {"value": "3340.00", "currency": "RUB"},
        "created_at": "2026-12-05T20:00:00Z",
    }
    rows: dict[str, list[dict[str, object]]] = {
        "get_payments": [
            good,
            {**good, "id": "pay-2", "amount": {"value": "три тысячи"}},
            {**good, "id": "pay-3", "created_at": "2026-12-05T20:00:00"},
        ],
        "get_receipts": [{"payment_id": "pay-1", "status": "succeeded", "type": "payment"}],
    }
    report = build_report(_Lists(rows), since=now - timedelta(days=1), now=now)
    assert report.paid_total == Decimal("3340.00")
    assert report.unreadable == ("get_payments pay-2", "get_payments pay-3")
    text = "\n".join(render(report))
    assert "запись get_payments pay-2 без суммы или времени" in text


def test_report_reads_lists_only() -> None:
    guarded = ReadOnly(_Lists({}))
    assert guarded.call("get_payments", {}).ok
    for tool in ("create_payment", "create_refund", "create_invoice", "get_payment"):
        with pytest.raises(PermissionError, match=tool):
            guarded.call(tool, {})


def test_live_report_needs_a_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("POR_MCP_TOKEN_FLOWERS", raising=False)
    assert main(["owner-report", "--live"]) == 2
    assert "POR_MCP_TOKEN_FLOWERS" in capsys.readouterr().out


def test_live_report_runs_on_a_server_that_answers_like_the_shop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Вместо сети — симулятор сервера ЮKassa: команда та же, вызовы только чтения.
    simulator = McpSimulator(FakeClock())
    calls: list[str] = []

    class Spy(SimulatorTransport):
        def exchange(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
            if message.get("method") == "tools/call":
                calls.append(str((message.get("params") or {}).get("name")))
            return super().exchange(message)

    def transport(url: str, token_env: str, **_: object) -> Spy:
        assert url == "https://mcp.yookassa.ru"
        assert token_env == "POR_MCP_TOKEN_FLOWERS"
        return Spy(simulator)

    monkeypatch.setenv("POR_MCP_TOKEN_FLOWERS", "test-token-not-real")
    monkeypatch.setattr("poruchenie.mcp.HttpTransport", transport)
    assert main(["owner-report", "--live", "--since", "6"]) == 0
    out = capsys.readouterr().out
    assert "Сводка «" in out and "за 6 ч" in out
    assert set(calls) <= {"get_payments", "get_receipts", "get_refunds"}
    assert "test-token-not-real" not in out

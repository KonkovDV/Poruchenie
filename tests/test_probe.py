"""Проба MCP на симуляторе: все девять инструментов, отказы как у живого сервера, отчёт без секретов."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from poruchenie.__main__ import main
from poruchenie.mcp import McpClient
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.probe import ProbeReport, render_markdown, run_probe
from poruchenie.shop import load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
TOOLS = {
    "create_payment",
    "get_payment",
    "get_payments",
    "create_invoice",
    "get_invoice",
    "create_refund",
    "get_refund",
    "get_refunds",
    "get_receipts",
}
NO_TOKEN = 2
OBJECT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}")


def _probe() -> ProbeReport:
    clock = FakeClock()
    client = McpClient(SimulatorTransport(McpSimulator(clock)), sleep=lambda _: None)
    return run_probe(client, SHOP, server="симулятор", now=clock.now, wait=clock.advance)


def test_probe_covers_all_nine_tools_as_expected() -> None:
    report = _probe()
    assert {f.tool for f in report.facts} - {"tools/list"} == TOOLS
    assert report.ok, [f for f in report.facts if not f.expected]


def test_probe_sees_refusals_the_code_relies_on() -> None:
    seen = {f.check: f.seen for f in _probe().facts}
    assert seen["платёж без чека"].startswith("refused")
    assert seen["возврат неоплаченного платежа"].startswith("refused")
    assert "через 3 с" in seen["задержка списка платежей"]


def test_report_has_no_object_ids_or_payment_links() -> None:
    text = render_markdown(_probe())
    assert not OBJECT_ID.search(text.replace("2f000000-000f-5000", ""))
    assert "confirmation_url" not in text.split("| `get_payment` |")[0]
    assert "https://" not in text


def test_cli_probe_writes_markdown(tmp_path: Path) -> None:
    target = tmp_path / "facts.md"
    assert main(["probe", "--write", str(target)]) == 0
    assert target.read_text(encoding="utf-8").startswith("# Факты сервера MCP ЮKassa")


def test_cli_live_probe_needs_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SHOP.mcp.token_env, raising=False)
    assert main(["probe", "--live"]) == NO_TOKEN


def test_unreachable_server_gives_a_message_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from poruchenie.mcp import McpClient, McpConnectError

    def refuse(self: McpClient) -> None:
        raise McpConnectError("initialize: соединение не установлено")

    monkeypatch.setenv(SHOP.mcp.token_env, "dummy")
    monkeypatch.setattr(McpClient, "connect", refuse)
    assert main(["probe", "--live"]) == 1
    assert "сервер MCP недоступен" in capsys.readouterr().out

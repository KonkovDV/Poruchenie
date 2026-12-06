"""Хаос-прогон: сбои сети и падения процесса не дают ни лишнего платежа, ни лишнего возврата."""

from __future__ import annotations

import secrets
import sqlite3

import pytest

from poruchenie.__main__ import main
from poruchenie.chaos import SHOP_DIR, Faults, Mix, oversold, reconcile, render, run_chaos
from poruchenie.gateway import Intent, Ledger, send
from poruchenie.journal import Journal
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import McpClient
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.shop import load_shop

BUYER = Customer(email="buyer@example.com")


@pytest.mark.parametrize("seed", [11, 12])
def test_chaos_leaves_no_extra_money(seed: int) -> None:
    report = run_chaos(150, seed)
    assert report.problems == []
    assert report.payments + report.sold_out == 150  # товар разобрали — платежа нет, остальные оплатили
    # Прогон прошёл через все трудные пути, а не только по счастливому.
    assert min(report.faults[kind] for kind in ("not_sent", "throttled", "failed_before", "lost")) > 0
    assert report.restarts > 0
    assert report.found_by_search > 0
    assert report.owner_decisions > 0
    assert report.second_press_refused > 0
    assert report.refunds > 0
    assert report.said_paid > 0
    assert min(report.restocks, report.sold_out, report.cuts) > 0
    assert report.short == report.cuts  # нехватка — только когда остаток уменьшил владелец


def test_without_faults_nobody_searches_or_decides() -> None:
    calm = Faults(not_sent=0, throttled=0, failed_before=0, failed_after=0, lost=0)
    report = run_chaos(40, 3, faults=calm, mix=Mix(crash=0))
    assert report.problems == []
    assert (report.found_by_search, report.owner_decisions, report.restarts) == (0, 0, 0)
    assert render(report)[-1].startswith("Сверка с сервером: двойных платежей 0")


def test_reconcile_catches_a_resent_payment() -> None:
    clock = FakeClock()
    simulator = McpSimulator(clock)
    client = McpClient(SimulatorTransport(simulator), sleep=lambda _: None)
    client.connect()
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    ledger = Ledger(journal=journal, clock=clock.now)
    shop = load_shop(SHOP_DIR)
    cart = price_cart(shop, [CartItem("peony-7", 1)])
    marker = new_mandate_id()
    args = payment_arguments(marker, cart, BUYER, shop)
    operation = ledger.begin(marker, Intent("payment", marker, cart.total, clock.now()))
    assert send(client, ledger, operation, args, now=clock.now()).status == "created"
    assert reconcile(simulator, ledger, journal, clock) == []
    client.call("create_payment", args)  # так поступил бы агент, который повторяет вызов после сбоя
    problems = reconcile(simulator, ledger, journal, clock)
    assert f"{marker}: платежей на сервере 2" in problems
    assert any("операций в журнале 0" in problem for problem in problems)


def test_reconcile_catches_a_sale_beyond_the_count() -> None:
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    now = FakeClock().now()
    journal.append("stock.counted", "peony-7", {"stock": 1}, now=now)
    journal.append("stock.sold", "M-A", {"items": [["peony-7", 1]]}, now=now)
    journal.append("stock.sold", "M-B", {"items": [["peony-7", 1]]}, now=now)
    journal.commit()
    assert oversold(journal) == ["M-B: продано 2 шт. peony-7 из 1"]


def test_chaos_command() -> None:
    assert main(["chaos", "--orders", "20", "--seed", "1"]) == 0

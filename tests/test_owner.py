import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from poruchenie.__main__ import _journal_view, main
from poruchenie.demo import run_owner_day
from poruchenie.demo_dialog import ORDER_PHRASES
from poruchenie.dialog import CONFIRM, Dialog
from poruchenie.gateway import Ledger
from poruchenie.journal import KEY_ENV, Journal, open_file
from poruchenie.mcp import McpClient, Outcome
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.owner import ModelCost, ReadOnly, build_report, funnel, funnel_lines, render, renewals
from poruchenie.shop import load_shop
from poruchenie.watch import EXPIRED_FACT


def test_owner_day_finds_every_case() -> None:
    lines: list[str] = []
    assert run_owner_day(lines.append) == 0
    text = "\n".join(lines)
    assert "Оплачено заказов: 2 на 6\u00a0980\u00a0₽; возвращено 350\u00a0₽." in text
    assert "Разговор D-" in text and "модель собрала корзину и поручение" in text
    assert "на оплаченный заказ (разговоров: 2, ответов модели: 2)." in text
    assert "«Вернуть» доставку по первому заказу: Возврат 350\u00a0₽ оформлен с чеком возврата." in text
    assert "«Вернуть» ещё раз — отказ: эти позиции уже возвращены: доставка" in text
    assert "чек не зарегистрирован" in text
    assert "ссылка не оплачена 50 мин" in text
    assert "ссылка истекла без оплаты" in text
    assert "Путь заказов: разговоров 2 → карточка 2 → «Подтверждаю» 1 → «Оплачено» 1" in text
    assert "Касса в тестовом режиме: деньги в этой сводке не настоящие." in text  # симулятор — тестовая касса
    assert "Где застряли деньги: карточка без «Подтверждаю» — 1 на 3\u00a0340\u00a0₽." in text
    assert (
        "  — tg:100200301, 05.12 16:40: Букет из 7 розовых пионов × 1, 3\u00a0340\u00a0₽ — карточка не"
        in text
    )


def test_agent_watches_every_payment_and_owner_refunds_from_the_card() -> None:
    lines: list[str] = []
    run_owner_day(lines.append)
    text = "\n".join(lines)
    # Симулятор — тестовая касса: чек ЮKassa там имитация, и «Оплачено» так и говорит.
    assert "Агент → покупателю" in text and "«Оплачено в тестовой кассе ЮKassa" in text
    assert "Агент → владельцу" in text and "чек ЮKassa через 5 мин всё ещё не зарегистрирован" in text
    assert "«Напоминаю об оплате" in text
    assert "оплачено 3\u00a0340\u00a0₽, возвращено 0\u00a0₽, можно вернуть 3\u00a0340\u00a0₽." in text
    assert "оплачено 3\u00a0340\u00a0₽, возвращено 350\u00a0₽, можно вернуть 2\u00a0990\u00a0₽." in text
    assert "[Вернуть: Букет из 7 розовых пионов — 2\u00a0990\u00a0₽]" in text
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
    assert lines[0] == "Оплачено заказов: 2 на 3\u00a0357\u00a0₽; возвращено 0\u00a0₽."
    assert lines[1].startswith("Из них не по поручениям агента: 1 на 17\u00a0₽")
    assert "0,17\u00a0₽ на оплаченный заказ" in lines[2]  # расход модели делится только на заказы агента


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


SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
MSK = timezone(timedelta(hours=3))


class _Shop:
    """Разговоры покупателей на симуляторе кассы с общим журналом и шлюзом денег, как в боте."""

    def __init__(self, journal: Journal | None = None) -> None:
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.client = McpClient(SimulatorTransport(self.simulator), sleep=lambda _: None)
        self.client.connect()
        self.journal = journal or Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
        self.ledger = Ledger(journal=self.journal, clock=self.clock.now)
        self.start = self.clock.now()

    def dialog(self, buyer: str, *texts: str, confirm: bool = False) -> Dialog:
        self.clock.advance(60)
        dialog = Dialog(
            SHOP,
            buyer=buyer,
            channel="telegram",
            journal=self.journal,
            clock=self.clock.now,
            caller=self.client,
            ledger=self.ledger,
        )
        for text in texts:
            dialog.hear(text)
        if confirm:
            dialog.press(CONFIRM)
        return dialog


def test_path_of_orders_and_stuck_money_come_from_the_journal() -> None:
    """Сколько разговоров дошло до карточки, «Подтверждаю» и «Оплачено», и где застряли деньги."""
    shop = _Shop()
    shop.dialog("tg:1", *ORDER_PHRASES, confirm=True).mark_paid()  # оплачено без сотрудника
    abandoned = shop.dialog("tg:2", *ORDER_PHRASES)  # карточка без «Подтверждаю»
    unpaid = shop.dialog("tg:3", *ORDER_PHRASES, confirm=True)  # ссылка не оплачена
    helped = shop.dialog("tg:4", *ORDER_PHRASES, confirm=True)
    helped.hear("позовите человека")
    helped.mark_paid()  # оплачено, но с сотрудником
    shop.dialog("tg:5", "здравствуйте")  # до карточки не дошёл
    found = funnel(shop.journal, since=shop.start)
    assert (found.dialogs, found.carded, found.confirmed, found.paid, found.unattended) == (5, 4, 3, 2, 1)
    assert [(s.ref, s.buyer, s.stage) for s in found.stuck] == [
        (abandoned.ref, "tg:2", "card"),
        (unpaid.ref, "tg:3", "confirmed"),
    ]
    lines = funnel_lines(found, zone=MSK)
    assert lines[:3] == [
        "Путь заказов: разговоров 5 → карточка 4 → «Подтверждаю» 3 → «Оплачено» 2; без сотрудника "
        "оплачено 1 из 2.",
        "Где застряли деньги: карточка без «Подтверждаю» — 1 на 3\u00a0340\u00a0₽; "
        "подтверждено, оплаты нет — 1 на 3\u00a0340\u00a0₽.",
        "Кому написать сегодня:",
    ]
    assert lines[3].startswith("  — tg:2, 05.12 ") and lines[3].endswith(f"(разговор {abandoned.ref})")
    assert "Букет из 7 розовых пионов × 1, 3\u00a0340\u00a0₽ — карточка не подтверждена" in lines[3]
    assert "подтверждено, оплаты нет — ссылка не оплачена или платёж проверяется" in lines[4]
    assert funnel(shop.journal, since=shop.clock.now() + timedelta(minutes=1)).dialogs == 0
    assert funnel_lines(funnel(shop.journal, since=shop.clock.now() + timedelta(minutes=1)), zone=MSK) == []


def test_a_link_the_agent_renewed_is_not_an_alarm() -> None:
    """Ссылка истекла, а агент сам выдал новую: отмена — не тревога. Оплачено по новой — так и сказано;
    не оплачено — заказ в «кому написать сегодня», а не в «Нужно внимание». Без журнала — все три тревоги."""
    shop = _Shop()
    again = shop.dialog("tg:1", *ORDER_PHRASES, confirm=True)
    waits = shop.dialog("tg:2", *ORDER_PHRASES, confirm=True)
    shop.dialog("tg:3", *ORDER_PHRASES, confirm=True)  # новой ссылки агент не выдал: сотрудник, сбой
    shop.clock.advance(62 * 60)  # ЮKassa закрыла неоплаченные ссылки
    for dialog in (again, waits):
        assert dialog.relink(EXPIRED_FACT) is not None
        assert dialog.press(CONFIRM).text.startswith("Ссылка на оплату")
    assert again.payment_id is not None
    shop.simulator.pay(again.payment_id)
    shop.clock.advance(60)
    again.mark_paid()
    renewed = renewals(shop.journal, since=shop.start)
    assert sorted(renewed.values()) == [False, True]
    report = build_report(shop.client, since=shop.start, now=shop.clock.now())
    assert len(report.links_expired) == 3
    path = funnel_lines(funnel(shop.journal, since=shop.start), zone=MSK)
    lines = render(report, path=path, renewed=renewed)
    assert "Ссылки истекли, агент сам выдал новые: 2; оплачено по новым — 1." in lines
    assert sum("ссылка истекла без оплаты" in line for line in lines) == 1  # та, что без новой ссылки
    assert any(line.startswith("  — tg:2, ") and "подтверждено, оплаты нет" in line for line in lines)
    assert sum("ссылка истекла без оплаты" in line for line in render(report)) == 3


def test_only_a_verified_journal_lifts_an_alarm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key = secrets.token_hex(32)
    monkeypatch.setenv(KEY_ENV, key)
    path = tmp_path / "journal.db"
    journal = open_file(path, {KEY_ENV: key})
    now = datetime.now(UTC)
    journal.append("payment.renewed", "D-1", {"payment_id": "pay-old", "mandate": "M-1"}, now=now)
    journal.append("dialog.paid", "D-1", {"mandate": "M-2"}, now=now)
    journal.commit()
    journal.close()
    since = now - timedelta(hours=1)
    assert _journal_view(path, since=since, zone=MSK).renewed == {"pay-old": True}
    db = sqlite3.connect(path)  # правка в обход журнала: цепочка и HMAC больше не сходятся
    db.execute("UPDATE journal SET payload = replace(payload, 'pay-old', 'pay-new')")
    db.commit()
    db.close()
    view = _journal_view(path, since=since, zone=MSK)
    assert view.renewed == {} and "не сходится" in view.warnings[0]


def test_who_to_write_today_is_five_largest_first() -> None:
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    start = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    for n, total in enumerate((1200, 9900, 500, 3340, 7000, 2500, 9900)):
        ref, at = f"D-{n}", start + timedelta(minutes=n)
        journal.append("dialog.turn", ref, {"by": "rules"}, now=at)
        doc = {"buyer": f"tg:{n}", "total": f"{total}.00", "items": [{"title": "Букет", "qty": 1}]}
        journal.append("mandate.issued", ref, {"mandate": f"M-{n}", "doc": doc}, now=at)
    lines = funnel_lines(funnel(journal, since=start), zone=MSK)
    shown = [line for line in lines if line.startswith("  — ")]
    assert [line.split(",")[0].removeprefix("  — ") for line in shown] == [
        "tg:1",
        "tg:6",
        "tg:4",
        "tg:3",
        "tg:5",
    ]
    assert "карточка без «Подтверждаю» — 7 на 34\u00a0340\u00a0₽" in lines[1]


def test_live_report_reads_the_bot_journal_without_taking_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """`owner-report --live --journal`: журнал бота только читается — путь заказов и расход модели."""
    simulator = McpSimulator(FakeClock())

    def transport(url: str, token_env: str, **_: object) -> SimulatorTransport:
        return SimulatorTransport(simulator)

    monkeypatch.setenv("POR_MCP_TOKEN_FLOWERS", "test-token-not-real")
    monkeypatch.setattr("poruchenie.mcp.HttpTransport", transport)
    key = secrets.token_hex(32)
    monkeypatch.setenv(KEY_ENV, key)
    path = tmp_path / "journal.db"
    journal = open_file(path, {KEY_ENV: key})
    now = datetime.now(UTC)
    doc = {"buyer": "tg:7", "total": "3340.00", "items": [{"title": "Букет из 7 розовых пионов", "qty": 1}]}
    journal.append("dialog.turn", "D-1", {"by": "rules", "rub": "0"}, now=now)
    journal.append("mandate.issued", "D-1", {"mandate": "M-1", "doc": doc}, now=now)
    journal.commit()
    journal.close()

    assert main(["owner-report", "--live", "--since", "6", "--journal", str(path)]) == 0
    out = capsys.readouterr().out
    assert "Путь заказов: разговоров 1 → карточка 1 → «Подтверждаю» 0 → «Оплачено» 0" in out
    assert "  — tg:7, " in out and "Модель стоила 0\u00a0₽ — оплаченных заказов нет" in out

    db = sqlite3.connect(path)  # правка в обход журнала: цепочка и HMAC больше не сходятся
    db.execute("UPDATE journal SET payload = replace(payload, '3340.00', '1.00')")
    db.commit()
    db.close()
    assert main(["owner-report", "--live", "--since", "6", "--journal", str(path)]) == 0
    out = capsys.readouterr().out
    assert "журнал journal.db не сходится" in out and "Путь заказов" not in out


def test_mixed_test_and_live_payments_are_named() -> None:
    """Тестовые и боевые платежи в одной сводке — признак, что подключена не та касса."""
    now = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
    empty: tuple[dict[str, Any], ...] = ()
    report = build_report(_Empty(), since=now - timedelta(hours=1), now=now)
    assert report.modes == frozenset() and not any("режиме" in line for line in render(report))
    mixed = replace(report, modes=frozenset({True, False}), paid=empty)
    assert "В списках и тестовые, и боевые платежи — проверьте, какая касса подключена." in render(mixed)


class _Empty:
    """Касса без платежей за период."""

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        return Outcome("ok", tool, {"items": []})


def test_a_prepaid_order_without_the_second_receipt_is_a_reminder_after_two_days() -> None:
    """Первый чек — «Предоплата 100 %», второго за двое суток нет: владелец видит команду handed-over."""
    now = datetime(2026, 12, 7, 21, 0, tzinfo=UTC)

    def paid(number: int, created: str) -> dict[str, object]:
        return {
            "id": f"pay-{number}",
            "status": "succeeded",
            "amount": {"value": "3340.00", "currency": "RUB"},
            "created_at": created,
            "description": f"Поручение M-00000000{number}0: Букет из 7 розовых пионов",
        }

    prepaid = {"items": [{"payment_mode": "full_prepayment"}], "status": "succeeded", "type": "payment"}
    settled = {"settlements": [{"type": "prepayment"}], "status": "succeeded", "type": "payment"}
    rows: dict[str, list[dict[str, object]]] = {
        "get_payments": [
            paid(1, "2026-12-05T08:00:00Z"),
            paid(2, "2026-12-05T09:00:00Z"),
            paid(3, "2026-12-07T08:00:00Z"),
        ],
        "get_receipts": [
            {**prepaid, "payment_id": "pay-1"},  # двое суток без второго чека — напоминание
            {**prepaid, "payment_id": "pay-2"},
            {**settled, "payment_id": "pay-2"},  # второй чек выбит — тишина
            {**prepaid, "payment_id": "pay-3"},  # оплачен сегодня — рано
        ],
    }
    report = build_report(_Lists(rows), since=now - timedelta(days=3), now=now)
    assert [p["id"] for p in report.unsettled] == ["pay-1"]
    line = next(line for line in render(report) if "Полный расчёт" in line)
    assert "pay-1 на 3 340 ₽ оплачен 61 ч назад" in line and "handed-over --payment-id pay-1" in line

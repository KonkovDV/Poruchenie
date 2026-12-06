"""Журнал в файле ведёт один процесс, а деньги по журналу двигает одна касса — та, к которой он привязан."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from poruchenie.__main__ import main
from poruchenie.gateway import BOUND, BOUND_REF, GatewayError, Intent, Kassa, Ledger, Sent, send
from poruchenie.journal import JournalLockError, open_file
from poruchenie.kassa_api import ApiTransport
from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import McpClient
from poruchenie.mcp_sim import ApiSimulatorHandler, FakeClock, McpSimulator
from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.refund import Selection, approve, order_card, refund
from poruchenie.shop import ApiSettings, load_shop

ROOT = Path(__file__).resolve().parents[1]
SHOP = load_shop(ROOT / "data" / "shops" / "flowers")
KEY = "ab" * 32
ENV = {"POR_JOURNAL_KEY": KEY}
BUYER = Customer(email="buyer@example.com")
SECRET = "not-real-key"
SETTINGS = ApiSettings(shop_id="100500", key_env="POR_API_KEY_FLOWERS", return_url="https://t.me/flowers_bot")
TEST_KASSA = Kassa("flowers", "100500", True)


class Api:
    """Касса через API ЮKassa на симуляторе: номер кассы и режим — из ответа `GET /me`."""

    def __init__(self, *, account_id: str = "100500", test: bool = True) -> None:
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.simulator.account.update({"account_id": account_id, "test": test})
        handler = ApiSimulatorHandler(self.simulator, shop_id="100500", secret=SECRET)
        transport = ApiTransport(SETTINGS, environ={"POR_API_KEY_FLOWERS": SECRET}, opener=handler.opener())
        self.client = McpClient(transport, sleep=lambda _: None)
        self.connect()

    def connect(self) -> Kassa:
        """Подключение заново — как новый запуск процесса с тем ключом API, что сейчас в окружении."""
        self.client.connect()
        self.kassa = Kassa.of(SHOP.id, self.client.server_info)
        return self.kassa

    def pay(self, ledger: Ledger) -> Sent:
        """Платёж через шлюз денег: деньги двигает только `Ledger.begin` и `send`."""
        cart = price_cart(SHOP, [CartItem("peony-7", 1), CartItem("mono-chrys", 1)])
        marker = new_mandate_id()
        operation = ledger.begin(marker, Intent("payment", marker, cart.total, self.clock.now()))
        return send(
            self.client, ledger, operation, payment_arguments(marker, cart, BUYER, SHOP), now=self.clock.now()
        )


def money(path: Path) -> list[str]:
    """Денежные записи файла журнала — из отдельного соединения, только зафиксированные."""
    db = sqlite3.connect(path)
    try:
        return [
            kind
            for (kind,) in db.execute("SELECT kind FROM journal ORDER BY seq")
            if kind.startswith("money.")
        ]
    finally:
        db.close()


# --- один процесс на файл журнала ---------------------------------------------------------------


def test_second_open_of_a_journal_file_is_refused_until_the_first_closes(tmp_path: Path) -> None:
    path = tmp_path / "journal.db"
    first = open_file(path, ENV)
    with pytest.raises(JournalLockError, match=f"уже ведёт другой процесс \\(процесс {os.getpid()}\\)"):
        open_file(path, ENV)
    first.close()
    assert not first.exclusive
    second = open_file(path, ENV)  # блокировку сняло закрытие
    assert second.exclusive
    second.close()
    assert (tmp_path / "journal.db.lock").is_file()  # файл блокировки остаётся: так и задумано


def test_second_process_gets_a_clear_refusal_and_moves_no_money(tmp_path: Path) -> None:
    path = tmp_path / "journal.db"
    holder = open_file(path, ENV)
    try:
        done = subprocess.run(  # noqa: S603 — фиксированные аргументы
            [sys.executable, "-m", "poruchenie", "demo", "--journal", str(path)],
            cwd=ROOT,
            env={**os.environ, "POR_JOURNAL_KEY": KEY},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        holder.close()
    assert done.returncode == 2, done.stdout + done.stderr
    assert f"журнал {path} уже ведёт другой процесс (процесс {os.getpid()})" in done.stdout
    assert "Платёж с чеком" not in done.stdout and money(path) == []


def test_demo_releases_the_journal_for_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POR_JOURNAL_KEY", KEY)
    path = tmp_path / "journal.db"
    assert main(["demo", "--journal", str(path)]) == 0
    assert main(["demo", "--journal", str(path)]) == 0  # тот же файл, та же касса, блокировка снята
    out = capsys.readouterr().out
    assert "Журнал ведёт деньги одной кассы: магазин flowers, касса 100500, тестовый режим" in out
    assert money(path).count("money.ok") == 2


def test_verify_reads_a_journal_another_process_holds_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "journal.db"
    holder = open_file(path, ENV)
    holder.append("test.note", "x", {"n": 1})
    holder.commit()
    monkeypatch.setenv("POR_JOURNAL_KEY", KEY)
    assert main(["journal", "verify", str(path)]) == 0  # проверка не берёт блокировку
    assert "цепочка и HMAC целы, последняя запись 1:" in capsys.readouterr().out
    reader = open_file(path, ENV, lock=False)
    assert not reader.exclusive
    with pytest.raises(sqlite3.OperationalError, match="readonly"):  # без блокировки журнал не пишет
        reader.append("test.note", "x", {"n": 2})
    reader.close()
    holder.close()
    assert main(["journal", "verify", str(tmp_path / "other.db")]) == 2


def test_without_fcntl_a_file_journal_is_not_opened_for_money(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(JournalLockError, match="на Windows нет fcntl"):
        open_file(tmp_path / "journal.db", ENV)
    assert not (tmp_path / "journal.db").exists()


# --- журнал привязан к магазину и режиму кассы ---------------------------------------------------


def test_first_money_binds_the_journal_to_the_shop_account_and_mode(tmp_path: Path) -> None:
    api = Api()
    assert api.kassa == TEST_KASSA  # номер и режим — из GET /me
    journal = open_file(tmp_path / "journal.db", ENV)
    ledger = Ledger.restore(journal, api.clock.now, kassa=api.kassa)
    assert ledger.bound() is None
    assert api.pay(ledger).status == "created"
    first, second = list(journal.entries())[:2]
    assert (first.kind, first.ref, first.payload) == (BOUND, BOUND_REF, TEST_KASSA.record())
    assert second.kind == "money.intent"  # привязка легла в журнал раньше первого намерения
    assert api.pay(ledger).status == "created"
    assert [e.kind for e in journal.entries()].count(BOUND) == 1
    journal.close()


@pytest.mark.parametrize(
    ("bound", "now", "why"),
    [
        (TEST_KASSA, Kassa("flowers", "100500", False), "тестовый журнал не двигает боевые деньги"),
        (Kassa("flowers", "100500", False), TEST_KASSA, "боевой журнал не двигает тестовые деньги"),
        (TEST_KASSA, Kassa("flowers", "200600", True), "журнал ведёт деньги одной кассы"),
        (TEST_KASSA, Kassa("bakery", "100500", True), "журнал ведёт деньги одной кассы"),
        (TEST_KASSA, Kassa("flowers"), "журнал ведёт деньги одной кассы"),  # MCP номера кассы не сообщает
    ],
)
def test_journal_of_one_kassa_moves_no_money_of_another(
    tmp_path: Path, bound: Kassa, now: Kassa, why: str
) -> None:
    path = tmp_path / "journal.db"
    clock = FakeClock()
    marker = new_mandate_id()
    journal = open_file(path, ENV)
    Ledger.restore(journal, clock.now, kassa=bound).begin(
        marker, Intent("payment", marker, SHOP.delivery.price, clock.now())
    )
    journal.close()
    journal = open_file(path, ENV)  # следующий запуск — с другой кассой
    ledger = Ledger.restore(journal, clock.now, kassa=now)
    with pytest.raises(GatewayError, match="KASSA_MISMATCH") as stop:
        ledger.check_kassa()
    assert why in stop.value.detail and "чтения работают" in stop.value.detail
    other = new_mandate_id()
    with pytest.raises(GatewayError, match="KASSA_MISMATCH"):
        ledger.begin(other, Intent("payment", other, SHOP.delivery.price, clock.now()))
    assert ledger.of(other) == ()
    journal.close()


def test_live_key_on_a_test_journal_stops_money_but_reads_work(tmp_path: Path) -> None:
    api = Api(test=True)
    journal = open_file(tmp_path / "journal.db", ENV)
    ledger = Ledger.restore(journal, api.clock.now, kassa=api.kassa)
    paid = api.pay(ledger)
    assert paid.object_id is not None
    api.simulator.pay(paid.object_id)
    api.clock.advance(30)
    payments = len(api.simulator.truth_payments())
    api.simulator.account["test"] = False  # в окружении теперь ключ боевого магазина
    ledger.kassa = api.connect()
    with pytest.raises(GatewayError, match="тестовый журнал не двигает боевые деньги"):
        api.pay(ledger)
    order, cart = paid.operation.order, price_cart(SHOP, [CartItem("peony-7", 1), CartItem("mono-chrys", 1)])
    whole = Selection.whole(cart)
    card = order_card(api.client, ledger, order=order, payment_id=paid.object_id, cart=cart)
    assert card.left == cart.total  # чтения идут: карточка заказа собирается
    approval = approve(
        api.client,
        ledger,
        order=order,
        payment_id=paid.object_id,
        cart=cart,
        selection=whole,
        shop=SHOP,
        by=("владелец",),
        now=api.clock.now(),
    )
    result = refund(
        api.client,
        ledger,
        order=order,
        payment_id=paid.object_id,
        cart=cart,
        selection=whole,
        customer=BUYER,
        shop=SHOP,
        reason="проверка",
        approval=approval,
        now=api.clock.now(),
    )
    assert (result.status, result.code) == ("refused", "KASSA_MISMATCH")
    assert len(api.simulator.truth_payments()) == payments and api.simulator.truth_refunds() == []
    journal.close()


def test_file_journal_without_a_named_kassa_moves_no_money(tmp_path: Path) -> None:
    clock = FakeClock()
    journal = open_file(tmp_path / "journal.db", ENV)
    ledger = Ledger.restore(journal, clock.now)
    marker = new_mandate_id()
    with pytest.raises(GatewayError, match="NO_KASSA"):
        ledger.begin(marker, Intent("payment", marker, SHOP.delivery.price, clock.now()))
    assert list(journal.entries()) == []
    journal.close()


def test_demo_with_a_journal_of_another_kassa_stops_before_the_purchase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("POR_JOURNAL_KEY", KEY)
    path = tmp_path / "journal.db"
    journal = open_file(path, ENV)
    journal.append(BOUND, BOUND_REF, Kassa("flowers", "777", False).record())  # журнал боевой кассы
    journal.commit()
    journal.close()
    assert main(["demo", "--journal", str(path)]) == 1
    out = capsys.readouterr().out
    assert "боевой журнал не двигает тестовые деньги" in out and "Покупатель:" not in out
    assert money(path) == []

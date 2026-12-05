"""Проба сервера MCP ЮKassa: как сервер ведёт себя на самом деле — по вызовам всех девяти инструментов.

    python -m poruchenie probe                                    симулятор сервера ЮKassa, без сети
    python -m poruchenie probe --live --write docs/MCP_FACTS.md   живой сервер из shop.yaml, токен в окружении

Проба создаёт один платёж с чеком и один счёт на самую дешёвую позицию каталога, читает их обратно,
меряет, через сколько секунд платёж появляется в списке, и проверяет отказы: платёж без чека, возврат
неоплаченного платежа, чтение несуществующих объектов. Деньги не списываются: платёж и счёт остаются
неоплаченными, и сервер сам отменяет их. В отчёт не попадают токен, идентификаторы объектов кассы
и ссылки на оплату — только факты и правила кода, которые на них опираются.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from poruchenie.mandate import new_mandate_id
from poruchenie.mcp import McpClient, Outcome, fetch_all
from poruchenie.mcp_schema import PRODUCTION_HINT, ToolsReport
from poruchenie.money import format_amount
from poruchenie.pricing import CartItem, PricedCart, price_cart
from poruchenie.receipt import Customer, build_receipt, payment_arguments
from poruchenie.shop import Shop

PROBE_BUYER = Customer(email="buyer@example.com")
MISSING_ID = "2f000000-000f-5000-9000-000000000000"  # в форме id ЮKassa, но такого объекта нет
LIST_WAIT = timedelta(seconds=30)
INVOICE_TTL = timedelta(hours=1)
TEXT_LIMIT = 180

Now = Callable[[], datetime]
Wait = Callable[[float], None]


@dataclass(frozen=True)
class Fact:
    """Одна проверка: инструмент, что проверяли, что ответил сервер и какое правило кода на это опирается."""

    tool: str
    check: str
    seen: str
    rule: str
    expected: bool


@dataclass(frozen=True)
class ProbeReport:
    server: str
    at: datetime
    digest: str
    facts: tuple[Fact, ...]

    @property
    def ok(self) -> bool:
        return all(f.expected for f in self.facts)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _said(outcome: Outcome) -> str:
    """Ответ сервера одной строкой: код и текст ошибки или «принято»."""
    if outcome.ok:
        return "принято"
    error = outcome.error
    if error is None:
        return f"исход {outcome.status}"
    field = f" (поле {error.field})" if error.field else ""
    text = f"{outcome.status}: {error.code}{field} — {error.message}"
    return text if len(text) <= TEXT_LIMIT else text[: TEXT_LIMIT - 1] + "…"


def _link(result: Mapping[str, Any]) -> bool:
    confirmation = result.get("confirmation")
    nested = confirmation.get("confirmation_url") if isinstance(confirmation, Mapping) else None
    return bool(result.get("confirmation_url") or nested)


def _amount(result: Mapping[str, Any]) -> Decimal | None:
    amount = result.get("amount")
    return Decimal(str(amount.get("value"))) if isinstance(amount, Mapping) else None


def _items(outcome: Outcome) -> list[Mapping[str, Any]]:
    items = (outcome.result or {}).get("items")
    return [i for i in items if isinstance(i, Mapping)] if isinstance(items, list) else []


def _cheapest_cart(shop: Shop) -> PricedCart:
    in_stock = [p for p in shop.catalog.values() if p.stock is None or p.stock > 0]
    product = min(in_stock, key=lambda p: (p.price, p.sku))
    return price_cart(shop, [CartItem(product.sku, 1)])


def _tools_fact(report: ToolsReport) -> Fact:
    if report.matches:
        digest = (report.live_digest or "")[:12]
        seen = f"набор инструментов совпадает со снимком в репозитории, sha256 {digest}…"
    else:
        missing, changed, added = list(report.missing), list(report.changed), list(report.added)
        seen = f"расхождение: нет {missing}, изменены {changed}, новые {added}"
        if report.production_server:
            seen += f"; {PRODUCTION_HINT}"
    return Fact(
        "tools/list",
        "initialize и список инструментов",
        seen,
        "снимок закреплён хешем; при расхождении зависимые сценарии выключаются (mcp.McpClient.connect)",
        report.matches,
    )


@dataclass
class Probe:
    """Пробные вызовы через клиент MCP; `now` и `wait` — часы и пауза: настоящие или симулятора."""

    client: McpClient
    shop: Shop
    now: Now
    wait: Wait

    def __post_init__(self) -> None:
        self.cart = _cheapest_cart(self.shop)
        self.total = format_amount(self.cart.total)
        self.facts: list[Fact] = []

    def note(self, tool: str, check: str, seen: str, rule: str, *, expected: bool) -> None:
        self.facts.append(Fact(tool, check, seen, rule, expected))

    def create_payment(self) -> str | None:
        args = payment_arguments(new_mandate_id(), self.cart, PROBE_BUYER, self.shop)
        outcome = self.client.call("create_payment", args)
        result = outcome.result or {}
        same = _amount(result) == self.cart.total
        good = outcome.ok and result.get("status") == "pending" and _link(result) and same
        seen = (
            f"статус {result.get('status')}, ссылка на оплату {'есть' if _link(result) else 'нет'}, "
            f"сумма {'совпала' if same else 'не совпала'} с итогом корзины {self.total} ₽"
            if outcome.ok
            else _said(outcome)
        )
        rule = "сумму и чек собирает код по каталогу; модель на сумму не влияет (receipt.payment_arguments)"
        self.note("create_payment", "платёж с чеком на итог корзины", seen, rule, expected=good)
        return str(result["id"]) if outcome.ok and "id" in result else None

    def read_payment(self, payment_id: str) -> None:
        outcome = self.client.call("get_payment", {"id": payment_id})
        result = outcome.result or {}
        fields = ", ".join(sorted(result)) if outcome.ok else _said(outcome)
        refunded = "refunded_amount" in result
        seen = f"статус {result.get('status')}; поля: {fields}" if outcome.ok else fields
        rule = (
            "«Оплачено» — только после чека succeeded, статус платежа — лишь первый шаг (watch.PaymentWatch)"
            if refunded
            else "поля refunded_amount нет: остаток к возврату считает код по get_refunds"
        )
        good = outcome.ok and result.get("status") == "pending"
        self.note("get_payment", "чтение созданного платежа", seen, rule, expected=good)

    def list_lag(self, payment_id: str, since: datetime) -> None:
        started = self.now()
        window = {"created_at_gte": _iso(since)}
        while True:
            listing = fetch_all(self.client, "get_payments", window)
            waited = self.now() - started
            if any(str(p.get("id")) == payment_id for p in listing.items):
                seen = f"новый платёж появился в списке через {waited.total_seconds():.0f} с"
                found = True
                break
            if waited >= LIST_WAIT:
                seen, found = f"за {LIST_WAIT.seconds} с платёж в списке не появился", False
                break
            self.wait(1.0)
        rule = "после потерянного ответа — поиск в списке с окном на задержку, повторной отправки денег нет"
        self.note("get_payments", "задержка списка платежей", seen, rule, expected=found)

    def receipts_before_payment(self, payment_id: str) -> None:
        outcome = self.client.call("get_receipts", {"payment_id": payment_id})
        count = len(_items(outcome))
        seen = f"чеков по неоплаченному платежу: {count}" if outcome.ok else _said(outcome)
        rule = "чек ЮKassa регистрирует после оплаты; покупатель видит «Оплачено» только после него"
        self.note("get_receipts", "чек до оплаты", seen, rule, expected=outcome.ok and count == 0)

    def payment_without_receipt(self) -> None:
        args = {"amount": {"value": self.total, "currency": "RUB"}, "description": "Проба: платёж без чека"}
        outcome = self.client.call("create_payment", args)
        rule = "каждый платёж уходит с чеком из той же корзины (receipt.build_receipt)"
        seen = _said(outcome)
        refused = outcome.status == "refused"
        self.note("create_payment", "платёж без чека", seen, rule, expected=refused)

    def refund_unpaid(self, payment_id: str) -> None:
        args = {"payment_id": payment_id, "amount": {"value": self.total, "currency": "RUB"}}
        outcome = self.client.call("create_refund", args)
        rule = "денежные вызовы не повторяются сами; отказ сервера — инструкция модели (mcp_errors.instruct)"
        seen = _said(outcome)
        self.note(
            "create_refund", "возврат неоплаченного платежа", seen, rule, expected=outcome.status == "refused"
        )

    def refunds_of_payment(self, payment_id: str) -> None:
        outcome = self.client.call("get_refunds", {"payment_id": payment_id})
        count = len(_items(outcome))
        seen = f"возвратов по платежу: {count}" if outcome.ok else _said(outcome)
        rule = "остаток к возврату = платёж − возвраты по get_refunds; сверх остатка код не вернёт"
        self.note("get_refunds", "возвраты по платежу", seen, rule, expected=outcome.ok and count == 0)

    def missing_objects(self) -> None:
        for tool in ("get_payment", "get_refund"):
            outcome = self.client.call(tool, {"id": MISSING_ID})
            rule = "«не найдено» — ответ, а не сбой: повторять нечего, агент говорит покупателю как есть"
            seen = _said(outcome)
            self.note(
                tool, "чтение несуществующего объекта", seen, rule, expected=outcome.status == "refused"
            )

    def invoice(self) -> None:
        receipt = build_receipt(self.cart, PROBE_BUYER, tax_system_code=self.shop.seller.tax_system_code)
        args = {
            "amount": {"value": self.total, "currency": "RUB"},
            "cart": [
                {
                    "description": f"Заказ на {self.total} ₽",
                    "price": {"value": self.total, "currency": "RUB"},
                    "quantity": 1,
                }
            ],
            "expires_at": _iso(self.now() + INVOICE_TTL),
            "receipt": receipt,
            "description": "Проба: счёт",
        }
        created = self.client.call("create_invoice", args)
        result = created.result or {}
        seen = f"статус {result.get('status')}" if created.ok else _said(created)
        rule = "списка счетов нет: неизвестный исход счёта сразу уходит владельцу, повтора нет"
        good = created.ok and result.get("status") == "pending"
        self.note("create_invoice", "счёт с чеком и сроком", seen, rule, expected=good)
        if not created.ok or "id" not in result:
            return
        read = self.client.call("get_invoice", {"id": str(result["id"])})
        status = (read.result or {}).get("status")
        seen = f"статус {status}" if read.ok else _said(read)
        rule = "счёт читаем по id из своего журнала"
        good = read.ok and status == "pending"
        self.note("get_invoice", "чтение созданного счёта", seen, rule, expected=good)


def run_probe(client: McpClient, shop: Shop, *, server: str, now: Now, wait: Wait) -> ProbeReport:
    """Подключается, проходит все девять инструментов и возвращает факты; ничего не оплачивает."""
    report = client.connect()
    probe = Probe(client, shop, now, wait)
    probe.facts.append(_tools_fact(report))
    since = now() - timedelta(minutes=1)
    payment_id = probe.create_payment()
    if payment_id is not None:
        probe.read_payment(payment_id)
        probe.list_lag(payment_id, since)
        probe.receipts_before_payment(payment_id)
        probe.refund_unpaid(payment_id)
        probe.refunds_of_payment(payment_id)
    probe.payment_without_receipt()
    probe.missing_objects()
    probe.invoice()
    digest = report.live_digest or ""
    return ProbeReport(server=server, at=now(), digest=digest, facts=tuple(probe.facts))


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: ProbeReport, *, utc_offset_hours: int = 3) -> str:
    """Отчёт для docs/MCP_FACTS.md: дата, сервер, таблица фактов и правил кода."""
    local = report.at.astimezone(UTC) + timedelta(hours=utc_offset_hours)
    verdict = "все проверки прошли так, как рассчитан код" if report.ok else "есть расхождения, см. «нет»"
    lines = [
        "# Факты сервера MCP ЮKassa",
        "",
        f"Проба {local:%d.%m.%Y %H:%M} МСК, сервер: {report.server}. "
        f"Набор инструментов: sha256 `{report.digest[:16]}…`. Итог: {verdict}.",
        "",
        "Проба создаёт один платёж с чеком и один счёт, читает их и проверяет отказы. Деньги не списываются.",
        "В отчёт не попадают токен, идентификаторы объектов кассы и ссылки на оплату.",
        "Повторить: `python -m poruchenie probe --live --write docs/MCP_FACTS.md`.",
        "",
        "| # | Инструмент | Проверка | Что ответил сервер | Правило кода | Как ожидали |",
        "|---|---|---|---|---|---|",
    ]
    for number, fact in enumerate(report.facts, start=1):
        mark = "да" if fact.expected else "нет"
        cells = (f"`{fact.tool}`", _cell(fact.check), _cell(fact.seen), _cell(fact.rule), mark)
        lines.append(f"| {number} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"

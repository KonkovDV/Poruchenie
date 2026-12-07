"""Командная строка «Поручения».

    python -m poruchenie check-shop data/shops/flowers    проверить магазин перед первым покупателем
    python -m poruchenie demo [--live | --lose-answer]    покупка через MCP ЮKassa, симулятор или магазин
                              [--journal FILE]           журнал в файле (ключ — в POR_JOURNAL_KEY)
    python -m poruchenie journal verify FILE [--anchor N:HASH]   проверка журнала и его отпечатка
    python -m poruchenie owner-report [--live] [--since H]  сводка владельцу: оплаты, чеки, возвраты;
                                                          --live — тестовый магазин, только чтение списков
    python -m poruchenie probe [--live] [--write FILE]    проба всех девяти инструментов MCP ЮKassa
    python -m poruchenie chaos [--orders N] [--seed S]    хаос-прогон: сбои сети и падения процесса
    python -m poruchenie dialog [--model | --llm FILE] [--html FILE] [--live] [--chat]
                                                          разговор с агентом: модель, правила, чек;
                                                          --chat — покупатель пишет сам
    python -m poruchenie handed-over --shop DIR --payment-id ID --email E | --phone P
                                                          товар передан: второй чек «Полный расчёт»
    python -m poruchenie telegram --shop DIR [--live] [--llm FILE] [--journal FILE]
                                                          бот магазина в Telegram (docs/TELEGRAM.md)

Проверка читает каталог и правила, сверяет их с потолками платформы и собирает пробный
заказ: корзину, чек и аргументы платежа — без обращения к ЮKassa. Токен MCP и токен бота
Telegram не выводятся, только имена переменных окружения и есть ли они.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from poruchenie.money import display_rub
from poruchenie.pricing import CartItem, PricingError, price_cart
from poruchenie.receipt import Customer, ReceiptError, payment_arguments, receipt_total
from poruchenie.shop import PLATFORM, Shop, ShopConfigError, load_shop

if TYPE_CHECKING:
    from poruchenie.mcp import McpClient
    from poruchenie.owner import ModelCost

DEMO_SHOP = Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers"
# Демо-магазин и снимок tools/list лежат в data/ репозитория, а не в колесе пакета.
NEEDS_DATA = frozenset({"demo", "dialog", "chaos", "owner-report", "probe", "stand", "telegram"})
NO_DATA = (
    "нет каталога data/ рядом с пакетом: demo, dialog, chaos, owner-report, probe, stand и telegram "
    "запускаются из клона репозитория (pip install -e .). Свой магазин проверяет check-shop ПАПКА."
)
MAX_REPORT_HOURS = 24 * 31  # сводка за период до месяца
TRIAL_MANDATE = "M-0000000000"
SHOWN_UNKNOWN = 5  # позиций без состава, названных в check-shop поимённо
TRIAL_BUYER = Customer(email="buyer@example.com")


def _say(text: str) -> None:
    sys.stdout.write(text + "\n")


def _trial_order(shop: Shop) -> list[str]:
    """Пробный заказ из самой дешёвой позиции в наличии: корзина → чек → аргументы платежа."""
    in_stock = [p for p in shop.catalog.values() if p.stock is None or p.stock > 0]
    if not in_stock:
        return ["пробный заказ: в каталоге нет позиций в наличии"]
    product = min(in_stock, key=lambda p: (p.price, p.sku))
    try:
        cart = price_cart(shop, [CartItem(product.sku, 1)])
        args = payment_arguments(TRIAL_MANDATE, cart, TRIAL_BUYER, shop)
    except (PricingError, ReceiptError) as exc:
        return [f"пробный заказ не собрался: {exc}"]
    receipt = args["receipt"]
    items = receipt.get("items") if isinstance(receipt, dict) else None
    if not isinstance(receipt, dict) or not isinstance(items, list):
        return ["пробный заказ: чек не собрался"]
    total = receipt_total(receipt)
    return [
        f"пробный заказ: «{product.title}», итог {display_rub(cart.total)}, "
        f"в чеке {len(items)} поз. на {display_rub(total)} — сходится",
    ]


def _model_line(shop: Shop) -> str | None:
    """Строка о модели магазина; None — раздел llm задан с ошибкой (её текст уже напечатан)."""
    from poruchenie.llm import LlmConfigError, load_llm_config  # noqa: PLC0415 — грузится по команде

    if not shop.llm:
        return "модель: раздел llm не задан — разговор ведут правила"
    try:
        config = load_llm_config(shop.llm)
    except LlmConfigError as exc:
        _say(f"{shop.id}: настройку модели нужно исправить")
        _say(f"  — {exc}")
        return None
    provider, budget = config.provider, config.budget
    key = "задан" if provider.key_env and os.environ.get(provider.key_env) else "не задан"
    daily = f"{display_rub(config.daily_rub)}" if config.daily_rub else "нет"
    return (
        f"модель: {provider.name}, {provider.model}; ключ в переменной {provider.key_env} — {key}; "
        f"на разговор {budget.tokens} токенов и {display_rub(budget.rub)}, дневной лимит {daily}"
    )


def _telegram_line(shop: Shop) -> str:
    """Строка о боте Telegram: переменная с токеном (без значения) и чат сотрудников."""
    from poruchenie.telegram import token_state  # noqa: PLC0415 — бот грузится только по команде

    settings = shop.telegram
    if settings is None:
        return "Telegram: раздела telegram нет — бота у магазина нет"
    staff = (
        f"чат сотрудников {settings.staff_chat_id}"
        if settings.staff_chat_id is not None
        else "чат сотрудников не задан (staff_chat_id): «позовите человека» и тревоги оплаты в Telegram "
        "никто не увидит"
    )
    token = token_state(settings.token_env, os.environ)
    return f"Telegram: токен бота в переменной {settings.token_env} — {token}; {staff}"


def _composition_line(shop: Shop) -> str:
    """Состав позиций: по нему бот сверяет «без лилий»; где он не указан, такое «без» не обещает."""
    unknown = [p.title for p in shop.catalog.values() if p.composition is None]
    if not unknown:
        return f"состав: указан у всех {len(shop.catalog)} поз. — «без лилий» бот сверяет с ним"
    shown = ", ".join(f"«{title}»" for title in unknown[:SHOWN_UNKNOWN])
    more = f" и ещё {len(unknown) - SHOWN_UNKNOWN}" if len(unknown) > SHOWN_UNKNOWN else ""
    return (
        f"состав: не указан у {len(unknown)} из {len(shop.catalog)} поз. ({shown}{more}) — когда покупатель "
        "исключает что-то из состава («без лилий»), их бот не предлагает (столбец composition в каталоге)"
    )


def check_shop(directory: Path) -> int:
    """Печатает отчёт о магазине; 0 — можно принимать покупателей, 1 — есть что исправить."""
    try:
        shop = load_shop(directory)
    except ShopConfigError as exc:
        _say(f"{directory}: настройку нужно исправить")
        for problem in exc.problems:
            _say(f"  — {problem}")
        return 1
    model = _model_line(shop)
    if model is None:
        return 1
    policy = shop.policy
    token = "задана" if os.environ.get(shop.mcp.token_env) else "не задана"
    _say(f"«{shop.name}» ({shop.id}): настройка в порядке")
    _say(f"  каталог: {len(shop.catalog)} поз.; доставка {display_rub(shop.delivery.price)}")
    _say(f"  {_composition_line(shop)}")
    _say(
        f"  потолки: до {policy.max_qty_per_item} шт. позиции (платформа {PLATFORM.max_qty_per_item}), "
        f"заказ до {display_rub(policy.max_order_total)} "
        f"(платформа {display_rub(PLATFORM.max_order_total)})"
    )
    promos = [f"{p.code}{' (один раз на покупателя)' if p.once else ''}" for p in policy.promos.values()]
    _say(f"  промокоды: {', '.join(sorted(promos)) or 'нет'}")
    _say(f"  тихие часы: {policy.quiet_start:%H:%M}–{policy.quiet_end:%H:%M}")
    refund = policy.refund
    _say(
        f"  возврат: кнопка «Вернуть» — {refund.days} дн. от передачи товара (второй чек), до передачи — "
        "без срока; "
        f"с {display_rub(refund.second_approver_from)} по заказу — двое; "
        f"одобрение — {refund.approval_minutes} мин и на один возврат"
    )
    _say(
        f"  потолки возвратов агента за день: {refund.daily_count} шт. "
        f"и {display_rub(refund.daily_total)} на магазин, {refund.daily_per_buyer} шт. на покупателя "
        f"(платформа {PLATFORM.max_daily_refunds} шт., {display_rub(PLATFORM.max_daily_refund_total)}, "
        f"{PLATFORM.max_daily_refunds_per_buyer} шт.); сверх — только в кабинете ЮKassa"
    )
    _say(f"  MCP ЮKassa: {shop.mcp.url}; токен в переменной {shop.mcp.token_env} — {token}")
    if shop.api is None:
        _say("  API ЮKassa: не подключён (раздел api); на боевом сервере MCP нет чеков и возвратов")
    else:
        key = "задан" if os.environ.get(shop.api.key_env) else "не задан"
        _say(
            f"  API ЮKassa: магазин {shop.api.shop_id}, ключ в переменной {shop.api.key_env} — {key}; "
            "платежи, чеки и возвраты идут через API"
        )
    gateway = shop.mcp.gateway_id or "не задан — платежи идут без субаккаунта"
    _say(f"  субаккаунт (gateway_id): {gateway}")
    _say(f"  {_telegram_line(shop)}")
    _say(f"  продавец на карточке заказа: {shop.seller.requisites()}")
    if missing := shop.seller.missing():
        _say(
            f"  ВНИМАНИЕ: в seller не заданы {', '.join(missing)} — покупатель должен видеть реквизиты "
            "продавца и условия возврата до оплаты (ст. 26.1 ЗоЗПП), а политику ПДн — до сбора данных"
        )
    if zeros := shop.seller.placeholders():
        _say(
            f"  ВНИМАНИЕ: {', '.join(zeros)} из одних нулей — заглушка демо-магазина; настоящему магазину "
            "нужны свои реквизиты из выписки ЕГРЮЛ или ЕГРИП"
        )
    _say(f"  приветствие: «{shop.greeting}»" if shop.greeting else "  приветствие: нет")
    rules = len(shop.jargon.rules)
    _say(
        f"  словарь покупателя (jargon): правил — {rules}; слова покупателей переводятся в слова каталога"
        if rules
        else "  словарь покупателя (jargon): нет — «розочки» и «хризы» разбор не узнает"
    )
    _say(f"  {model}")
    for line in _trial_order(shop):
        _say(f"  {line}")
    return 0


def run_probe_command(directory: Path, *, live: bool, write: Path | None) -> int:
    """Проба MCP: симулятор без сети или живой сервер MCP ЮKassa; токен — только из окружения."""
    from poruchenie.kassa_api import kassa_client, kassa_label, kassa_secret_missing  # noqa: PLC0415 — сеть
    from poruchenie.mcp import McpClient  # noqa: PLC0415
    from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport  # noqa: PLC0415
    from poruchenie.probe import render_markdown, run_probe  # noqa: PLC0415

    shop = load_shop(directory)
    if live:
        if (missing := kassa_secret_missing(shop)) is not None:
            _say(missing)
            return 2
        client = kassa_client(shop)
        report = run_probe(
            client, shop, server=kassa_label(shop), now=lambda: datetime.now(UTC), wait=time.sleep
        )
    else:
        clock = FakeClock()
        simulated = McpClient(SimulatorTransport(McpSimulator(clock)), sleep=lambda _: None)
        server = "симулятор сервера MCP ЮKassa"
        report = run_probe(simulated, shop, server=server, now=clock.now, wait=clock.advance)
    text = render_markdown(report, utc_offset_hours=shop.utc_offset_hours)
    if write is not None:
        write.parent.mkdir(parents=True, exist_ok=True)
        write.write_text(text, encoding="utf-8")
        _say(f"отчёт записан: {write}")
    else:
        _say(text.rstrip("\n"))
    return 0 if report.ok else 1


def run_owner_live(directory: Path, *, hours: float, journal: Path | None = None) -> int:
    """Сводка по магазину за `hours` часов: только чтения, ничего не создаёт и не меняет.

    С `journal` — ещё и журнал бота (`telegram --journal`): расход модели, тревоги и путь заказов.
    Файл открывается только на чтение и без блокировки, бот может работать дальше.
    """
    from poruchenie.kassa_api import kassa_client, kassa_label, kassa_secret_missing  # noqa: PLC0415 — сеть
    from poruchenie.mcp_schema import PRODUCTION_HINT  # noqa: PLC0415
    from poruchenie.owner import ReadOnly, build_report, render  # noqa: PLC0415

    shop = load_shop(directory)
    if (missing := kassa_secret_missing(shop)) is not None:
        _say(missing)
        return 2
    if not 0 < hours <= MAX_REPORT_HOURS:
        _say(f"--since: от 0 до {MAX_REPORT_HOURS} часов")
        return 2
    client = kassa_client(shop)
    tools = client.connect()
    pinned = "совпадает со снимком" if tools.matches else "отличается от снимка"
    now = datetime.now(UTC)
    since = now - timedelta(hours=hours)
    report = build_report(ReadOnly(client), since=since, now=now)
    _say(f"Сводка «{shop.name}» за {hours:g} ч, касса {kassa_label(shop)}; tools/list {pinned}.")
    if tools.production_server:
        _say(f"Внимание: {PRODUCTION_HINT}.")
    zone = timezone(timedelta(hours=shop.utc_offset_hours))
    view = _journal_view(journal, since=since, zone=zone) if journal else _JournalView()
    for line in render(report, view.model, view.warnings, view.path, view.renewed, lapsed=view.lapsed):
        _say(line)
    return 1 if report.incomplete else 0


@dataclass(frozen=True)
class _JournalView:
    """Что сводка берёт из журнала бота; без журнала или с непроверенным — ничего, кроме предупреждения."""

    model: ModelCost | None = None
    warnings: tuple[str, ...] = ()
    path: tuple[str, ...] = ()
    renewed: Mapping[str, bool] = field(default_factory=dict)  # снимает тревогу — только по проверенному
    lapsed: Mapping[str, str] = field(default_factory=dict)  # тоже: ссылки, закрытые после отказа


def _journal_view(path: Path, *, since: datetime, zone: timezone) -> _JournalView:
    """Журнал бота для сводки: только чтение и только после проверки цепочки и HMAC."""
    from poruchenie.journal import open_file  # noqa: PLC0415
    from poruchenie.owner import (  # noqa: PLC0415
        alarms,
        funnel,
        funnel_lines,
        lapses,
        model_cost,
        renewals,
    )

    try:
        journal = open_file(path, os.environ, lock=False)
    except ValueError as exc:
        return _JournalView(warnings=(f"журнал не прочитан, расхода модели и пути заказов нет: {exc}",))
    try:
        if problems := journal.verify():
            note = f"журнал {path.name} не сходится ({len(problems)}): по нему не считаю — `journal verify`"
            return _JournalView(warnings=(note,))
        return _JournalView(
            model=model_cost(journal, since=since),
            warnings=tuple(alarms(journal, since=since)),
            path=tuple(funnel_lines(funnel(journal, since=since), zone=zone)),
            renewed=renewals(journal, since=since),
            lapsed=lapses(journal, since=since),
        )
    finally:
        journal.close()


class _StopError(Exception):
    """Команда закончена без отправки: код выхода и что сказать владельцу."""

    def __init__(self, code: int, text: str) -> None:
        super().__init__(text)
        self.code, self.text = code, text


def _prepaid_items(client: McpClient, payment_id: str) -> list[dict[str, Any]]:
    """Позиции зарегистрированного первого чека с предоплатой.

    Второй чек уже выбит или ждёт регистрации — `_StopError(0)`. Он отменён, по платежу был возврат или
    чеки прочитаны не целиком — `_StopError(1)`: такой чек выбивает человек, а не команда.
    """
    from poruchenie.mcp import fetch_all  # noqa: PLC0415 — сеть грузится только по команде
    from poruchenie.receipt import PAYMENT_MODE, closes_prepayment  # noqa: PLC0415

    listing = fetch_all(client, "get_receipts", {"payment_id": payment_id})
    if not listing.complete:
        raise _StopError(1, "чеки по платежу прочитаны не целиком — повторите позже, чек не отправлен")
    receipts = [r for r in listing.items if r.get("type") == "payment"]
    closing = [r for r in receipts if closes_prepayment(r)]
    if any(r.get("status") != "canceled" for r in closing):
        raise _StopError(0, f"второй чек по платежу {payment_id} уже есть — ничего не отправлено")
    if closing:
        raise _StopError(
            1,
            "второй чек по платежу ЮKassa отменила: повтор с тем же ключом его не выбьет. "
            "Выбейте чек в кабинете ЮKassa или в своей кассе",
        )
    refunds = fetch_all(client, "get_refunds", {"payment_id": payment_id})
    if not refunds.complete:
        raise _StopError(1, "возвраты по платежу прочитаны не целиком — повторите позже, чек не отправлен")
    if any(r.get("status") != "canceled" for r in refunds.items):
        raise _StopError(
            1,
            "по платежу был возврат: второй чек — только на оставшиеся позиции. "
            "Выбейте его в кабинете ЮKassa, команда такой чек не собирает",
        )
    later = PAYMENT_MODE["later"]
    for receipt in receipts:
        items = receipt.get("items")
        if not isinstance(items, list) or receipt.get("status") != "succeeded":
            continue
        if any(i.get("payment_mode") == later for i in items):
            return items
    raise _StopError(
        1, "зарегистрированного чека с предоплатой по платежу нет: второй чек не нужен или ещё рано"
    )


def handed_over(directory: Path, payment_id: str, customer: Customer) -> int:
    """Товар передан покупателю: второй чек «Полный расчёт» с зачётом предоплаты через API ЮKassa.

    Позиции берутся из первого чека платежа (`get_receipts`), а не из памяти: что пробили, то и
    закрываем. Второй чек уже есть — ничего не отправляется. Ключ идемпотентности привязан к платежу.
    """
    from poruchenie.kassa_api import (  # noqa: PLC0415 — сеть грузится только по команде
        ApiTransport,
        ReceiptRefusedError,
        settlement_key,
    )
    from poruchenie.mcp import HttpRefusedError, McpClient, NotSentError, UnknownOutcomeError  # noqa: PLC0415
    from poruchenie.receipt import settlement_receipt  # noqa: PLC0415

    shop = load_shop(directory)
    try:
        if shop.api is None:
            raise _StopError(
                2,
                "второй чек выбивается через API ЮKassa: у сервера MCP такого инструмента нет. "
                "Добавьте раздел api в shop.yaml или выбейте чек в кабинете ЮKassa.",
            )
        if (missing := _kassa_secret_missing(shop)) is not None:
            raise _StopError(2, missing)
        transport = ApiTransport(shop.api)
        client = McpClient(transport)
        client.connect()
        items = _prepaid_items(client, payment_id)
        body = settlement_receipt(payment_id, items, customer, tax_system_code=shop.seller.tax_system_code)
        receipt = transport.create_receipt(body, key=settlement_key(payment_id))
    except _StopError as stop:
        _say(stop.text)
        return stop.code
    except ReceiptError as exc:
        _say(f"второй чек не собран: {exc.detail}")
        return 2
    except (ReceiptRefusedError, HttpRefusedError, NotSentError) as exc:
        _say(f"второй чек не выбит: {exc}")
        return 1
    except UnknownOutcomeError as exc:
        _say(f"исход неизвестен: {exc}. Повторите ту же команду — ключ тот же, второго чека не будет.")
        return 1
    _say(f"второй чек {receipt.get('id')} по платежу {payment_id}: {receipt.get('status')}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа: недоступный сервер MCP — понятное сообщение и код 1, а не трассировка."""
    from poruchenie.mcp import McpConnectError  # noqa: PLC0415 — клиент MCP грузится только по команде

    try:
        return _run(argv)
    except McpConnectError as exc:
        _say(f"сервер MCP недоступен: {exc}. Подключение — это чтение, его можно просто повторить.")
        return 1


def _kassa_secret_missing(shop: Shop) -> str | None:
    from poruchenie.kassa_api import kassa_secret_missing  # noqa: PLC0415 — сеть грузится только по команде

    return kassa_secret_missing(shop)


def _demo(*, live: bool, lose_answer: bool, journal_path: Path | None = None) -> int:
    from poruchenie.demo import run_demo  # noqa: PLC0415 — сценарий грузится только по команде
    from poruchenie.gateway import GatewayError  # noqa: PLC0415
    from poruchenie.journal import Journal, open_file  # noqa: PLC0415

    if live and lose_answer:
        _say("потерю ответа показывает симулятор: запустите без --live")
        return 2
    if live and (missing := _kassa_secret_missing(load_shop(DEMO_SHOP))) is not None:
        _say(missing)
        return 2
    if journal_path is None:
        return run_demo(_say, live=live, lose_answer=lose_answer)
    journal: Journal | None = None
    try:
        journal = open_file(journal_path, os.environ)  # под блокировкой: второй процесс получит отказ
        return run_demo(_say, live=live, lose_answer=lose_answer, journal=journal, journal_path=journal_path)
    except ValueError as exc:
        _say(str(exc))
        return 2
    except GatewayError as exc:  # журнал сломан или чужой кассы: деньги стоят, пока человек не разберётся
        _say(exc.detail)
        return 1
    finally:
        if journal is not None:
            journal.close()  # блокировка снята: журнал может открыть следующий запуск


def verify_journal(path: Path, anchor: str | None) -> int:
    """Проверка журнала в файле: цепочка, HMAC и — с отпечатком — обрезка хвоста. 0 — цел."""
    from poruchenie.journal import Head, open_file  # noqa: PLC0415

    if not path.is_file():
        _say(f"{path}: файла нет")
        return 2
    try:
        head = Head.parse(anchor) if anchor else None
        journal = open_file(path, os.environ, lock=False)  # только чтение: агенту проверка не мешает
    except ValueError as exc:
        _say(str(exc))
        return 2
    try:
        problems = journal.verify(anchor=head)
        last = journal.head()
    finally:
        journal.close()
    for problem in problems:
        _say(f"  — {problem}")
    if problems:
        _say(f"{path}: журнал повреждён — деньги по нему не двигать, разбирается человек")
        return 1
    tail = "; отпечаток совпал" if head else "; без отпечатка обрезку хвоста не увидеть"
    _say(f"{path}: цепочка и HMAC целы, последняя запись {last}{tail}")
    return 0


def _owner_arguments(owner: argparse.ArgumentParser) -> None:
    owner.add_argument(
        "--live",
        action="store_true",
        help="живая касса ЮKassa: только чтение списков, токен в окружении",
    )
    owner.add_argument(
        "--since", type=float, default=24.0, help="за сколько часов с --live (по умолчанию 24)"
    )
    owner.add_argument("--shop", type=Path, default=DEMO_SHOP, help="папка магазина для --live")
    owner.add_argument(
        "--journal", type=Path, help="с --live: журнал бота (только чтение) — расход модели и путь заказов"
    )


def _run(argv: Sequence[str] | None) -> int:
    parser = argparse.ArgumentParser(prog="poruchenie", description="ИИ-продавец для магазинов ЮKassa")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-shop", help="проверить магазин перед первым покупателем")
    check.add_argument("directories", nargs="+", type=Path, help="папка магазина с shop.yaml и каталогом")
    demo = commands.add_parser("demo", help="покупка через MCP ЮKassa на симуляторе сервера")
    demo.add_argument("--live", action="store_true", help="живая касса ЮKassa; платит человек")
    demo.add_argument(
        "--lose-answer",
        action="store_true",
        help="симулятор выполнит create_payment и потеряет ответ: платёж найдёт поиск, второго не будет",
    )
    demo.add_argument("--journal", type=Path, help="журнал в файле SQLite; ключ — в POR_JOURNAL_KEY")
    journal = commands.add_parser("journal", help="журнал в файле: проверка цепочки, HMAC и отпечатка")
    journal_commands = journal.add_subparsers(dest="journal_command", required=True)
    verify = journal_commands.add_parser("verify", help="проверить журнал; с --anchor — и обрезку хвоста")
    verify.add_argument("path", type=Path, help="файл журнала")
    verify.add_argument("--anchor", help="отпечаток «номер:хеш», снятый раньше")
    _owner_arguments(commands.add_parser("owner-report", help="сводка владельцу: оплаты, чеки, возвраты"))
    probe = commands.add_parser("probe", help="проба всех девяти инструментов MCP ЮKassa")
    probe.add_argument("--live", action="store_true", help="живой сервер MCP ЮKassa вместо симулятора")
    probe.add_argument("--write", type=Path, help="записать отчёт в markdown, например docs/MCP_FACTS.md")
    probe.add_argument("--shop", type=Path, default=DEMO_SHOP, help="папка магазина")
    chaos = commands.add_parser("chaos", help="хаос-прогон: заказы и возвраты при сбоях сети и падениях")
    chaos.add_argument("--orders", type=int, default=500, help="сколько заказов провести (по умолчанию 500)")
    chaos.add_argument("--seed", type=int, default=7, help="зерно случайных сбоев: прогон воспроизводим")
    dialog = commands.add_parser("dialog", help="разговор с агентом от реплики до чека: модель, правила, код")
    dialog.add_argument(
        "--model", action="store_true", help="модель из раздела llm в shop.yaml вместо сценария"
    )
    dialog.add_argument(
        "--llm", type=Path, help="раздел llm из отдельного файла, например docs/llm/openrouter.yaml"
    )
    dialog.add_argument("--html", type=Path, help="страница-протокол разговора: чат и что сделал код")
    dialog.add_argument("--live", action="store_true", help="касса — живая ЮKassa (токен MCP в окружении)")
    dialog.add_argument(
        "--chat",
        action="store_true",
        help="покупатель — вы: реплики с клавиатуры; без --llm отвечают правила",
    )
    handed = commands.add_parser("handed-over", help="товар передан: второй чек «Полный расчёт» через API")
    handed.add_argument("--shop", type=Path, required=True, help="папка магазина с разделом api")
    handed.add_argument("--payment-id", required=True, help="номер платежа ЮKassa")
    handed.add_argument("--email", help="почта покупателя для чека")
    handed.add_argument("--phone", help="телефон покупателя для чека, цифрами: 79000000000")
    stand = commands.add_parser("stand", help="стенд в браузере: покупатель, агент и код, владелец")
    stand.add_argument("--host", default="127.0.0.1", help="адрес; наружу — только за обратным прокси")
    stand.add_argument("--port", type=int, default=8000, help="порт (по умолчанию 8000)")
    stand.add_argument("--llm", type=Path, help="живая модель: раздел llm, как у dialog --llm")
    stand.add_argument("--daily-rub", default="100.00", help="дневной лимит стенда на модель, ₽")
    telegram = commands.add_parser(
        "telegram", help="бот магазина в Telegram: тот же разговор и чат сотрудников"
    )
    telegram.add_argument("--shop", type=Path, required=True, help="папка магазина с разделом telegram")
    telegram.add_argument("--live", action="store_true", help="касса магазина (секрет кассы в окружении)")
    telegram.add_argument("--llm", type=Path, help="модель: раздел llm из файла; без него отвечают правила")
    telegram.add_argument("--journal", type=Path, help="журнал в файле SQLite; ключ — в POR_JOURNAL_KEY")
    args = parser.parse_args(argv)
    if args.command in NEEDS_DATA and not DEMO_SHOP.is_dir():
        _say(NO_DATA)
        return 2
    handlers: dict[str, Callable[[], int]] = {
        "probe": lambda: run_probe_command(args.shop, live=args.live, write=args.write),
        "demo": lambda: _demo(live=args.live, lose_answer=args.lose_answer, journal_path=args.journal),
        "journal": lambda: verify_journal(args.path, args.anchor),
        "chaos": lambda: _chaos(orders=max(args.orders, 1), seed=args.seed),
        "dialog": lambda: _dialog(
            real_model=args.model, llm_file=args.llm, html=args.html, live=args.live, chat=args.chat
        ),
        "owner-report": lambda: (
            run_owner_live(args.shop, hours=args.since, journal=args.journal) if args.live else _owner_day()
        ),
        "stand": lambda: _stand(args.host, args.port, args.llm, args.daily_rub),
        "handed-over": lambda: handed_over(
            args.shop, args.payment_id, Customer(email=args.email, phone=args.phone)
        ),
        "telegram": lambda: _telegram(
            args.shop, live=args.live, llm_file=args.llm, journal_path=args.journal
        ),
    }
    handler = handlers.get(args.command)
    return handler() if handler is not None else max(check_shop(d) for d in args.directories)


def _stand(host: str, port: int, llm_file: Path | None, daily_rub: str) -> int:
    from decimal import Decimal, InvalidOperation  # noqa: PLC0415

    from poruchenie.stand import build_stand, serve  # noqa: PLC0415 — стенд грузится только по команде

    try:
        limit = Decimal(daily_rub)
    except InvalidOperation:
        _say(f"стенд не запустить: дневной лимит {daily_rub!r} — не сумма в рублях")
        return 2
    try:
        stand, label = build_stand(llm_file, limit)
    except ValueError as exc:
        _say(f"стенд не запустить: {exc}")
        return 2
    server = serve(stand, host, port)
    _say(f"Стенд: http://{host}:{server.server_port}/ — {label}. Остановить — Ctrl+C.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def _chaos(*, orders: int, seed: int) -> int:
    from poruchenie.chaos import run_chaos_command  # noqa: PLC0415 — сценарий грузится только по команде

    return run_chaos_command(_say, orders=orders, seed=seed)


def _ask(prompt: str) -> str | None:
    """Строка покупателя с клавиатуры; конец ввода (Ctrl+D) — None."""
    try:
        return input(prompt)
    except EOFError:
        return None


def _dialog(*, real_model: bool, llm_file: Path | None, html: Path | None, live: bool, chat: bool) -> int:
    from poruchenie.demo_dialog import run_dialog_command  # noqa: PLC0415 — сценарий грузится по команде

    ask = _ask if chat else None
    return run_dialog_command(_say, real_model=real_model, llm_file=llm_file, html=html, live=live, ask=ask)


def _telegram(shop: Path, *, live: bool, llm_file: Path | None, journal_path: Path | None) -> int:
    from poruchenie.telegram import run_telegram_command  # noqa: PLC0415 — сеть грузится только по команде

    return run_telegram_command(_say, shop, live=live, llm_file=llm_file, journal_path=journal_path)


def _owner_day() -> int:
    from poruchenie.demo import run_owner_day  # noqa: PLC0415 — сценарий грузится только по команде

    return run_owner_day(_say)


if __name__ == "__main__":
    sys.exit(main())

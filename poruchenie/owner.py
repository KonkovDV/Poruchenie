"""Сводка владельцу по данным ЮKassa: что требует действия, без ручной сверки в кабинете.

Агент сам читает платежи, чеки и возвраты через MCP (`get_payments`, `get_receipts`,
`get_refunds`) по всем страницам и показывает владельцу итог дня и то, где нужен человек:
оплачено, а чек не зарегистрирован; ссылка не оплачена и скоро истечёт; ссылка истекла —
покупателю можно предложить новую; возврат ещё в работе. Если список прочитан не целиком,
сводка так и говорит, а не делает вид, что всё сошлось.

Из журнала разговоров сводка берёт расход модели (`dialog.turn`) — сколько стоила модель за день
и на один оплаченный заказ — и путь заказов (`funnel`): разговор → карточка поручения →
«Подтверждаю» → «Оплачено», сколько оплачено без сотрудника и где застряли деньги — карточку не
подтвердили или подтвердили, а оплаты нет. Список «кому написать сегодня» — до пяти таких заказов,
самые крупные первыми. Ссылка истекла, а агент сам выдал новую (`renewals`), — это не тревога:
такие ссылки сводка считает отдельной строкой и говорит, сколько из них оплачено по новой. Покупатель
сказал «передумал» — его заказа нет в «кому написать сегодня», а сказал «подумаю» — заказ там с пометкой;
ссылка, закрытая после таких слов (`lapses`), — тоже не тревога: агент сам её не возобновлял.

Сводка только читает: `ReadOnly` пропускает к серверу три списка и останавливает любой другой
инструмент до отправки. Поэтому `owner-report --live` можно ставить в расписание (cron).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any, Literal

from poruchenie.journal import Journal
from poruchenie.mcp import Caller, Outcome, fetch_all
from poruchenie.money import KOPECK, ZERO, display_rub
from poruchenie.receipt import closes_prepayment

RECEIPT_GRACE = timedelta(minutes=10)  # чек регистрируется за 20–25 с; через 10 минут это уже сбой
LINK_WARN = timedelta(minutes=45)  # неоплаченную ссылку сервер отменяет примерно через 62 минуты
# Букет везут в тот же или на следующий день: через двое суток после оплаты без чека «Полный расчёт»
# заказ скорее передан, а второй чек (54-ФЗ) не выбит. Срок нарочно с запасом — это напоминание, не тревога.
SETTLE_WARN = timedelta(hours=48)
LIST_TOOLS = ("get_payments", "get_receipts", "get_refunds")
# Платёж агента начинается с кода поручения (`mandate.new_mandate_id`). Списки отдают весь магазин: там и
# платежи из кабинета, пробы и других программ — их покупателей агент не знает и ссылку им не предложит.
AGENT_PAYMENT = re.compile(r"Поручение M-[0-9A-F]{10}\b")

Row = Mapping[str, Any]


@dataclass(frozen=True)
class OwnerReport:
    since: datetime
    now: datetime
    paid: tuple[Row, ...]
    paid_total: Decimal
    without_receipt: tuple[Row, ...]
    links_expiring: tuple[Row, ...]
    links_expired: tuple[Row, ...]
    refunds_open: tuple[Row, ...]
    refunded_total: Decimal
    incomplete: tuple[str, ...]
    unreadable: tuple[str, ...] = ()  # записи списков без суммы или времени: в сверку не входят
    unsettled: tuple[Row, ...] = ()  # первый чек — «Предоплата 100 %», а второго за двое суток нет
    modes: frozenset[bool] = frozenset()  # признак `test` платежей: тестовая касса или боевая


class ReadOnly:
    """Обёртка вызовов для сводки: только `get_payments`, `get_receipts`, `get_refunds`."""

    def __init__(self, caller: Caller) -> None:
        self.caller = caller

    def call(self, tool: str, arguments: Mapping[str, Any]) -> Outcome:
        if tool not in LIST_TOOLS:
            raise PermissionError(f"сводка только читает списки, {tool} ей не разрешён")
        return self.caller.call(tool, arguments)


@dataclass(frozen=True)
class ModelCost:
    """Расход модели за период по журналу разговоров."""

    rub: Decimal
    answers: int  # ответов модели
    dialogs: int


ALARMS = {
    "payment.link_rejected": "касса вернула ссылку, которую агент не отправил покупателю",
}


def alarms(journal: Journal, *, since: datetime) -> list[str]:
    """Тревоги из журнала разговоров с `since`: что агент остановил и о чём должен узнать владелец.

    Покупатель, который позвал человека и ещё не получил ответа сотрудника (`handoff.requested`
    без `handoff.resumed` в том же разговоре), — тоже тревога: агент в этом разговоре молчит.
    """
    found = []
    waiting: dict[str, str] = {}
    for entry in journal.entries():
        if datetime.fromisoformat(entry.at) < since:
            continue
        payload = entry.payload
        if entry.kind in ALARMS:
            found.append(f"{ALARMS[entry.kind]}: платёж {payload.get('payment_id')} — {payload.get('why')}")
        elif entry.kind == "handoff.requested":
            who = (
                "покупатель просит вернуть деньги за оплаченный заказ и ждёт сотрудника"
                if payload.get("why") == "refund"
                else "покупатель ждёт сотрудника"
            )
            waiting[entry.ref] = (
                f"{who}: разговор {entry.ref} ({payload.get('channel')}), "
                f"с {str(payload.get('at'))[11:16]} UTC — «{payload.get('quote')}»"
            )
        elif entry.kind == "handoff.resumed":
            waiting.pop(entry.ref, None)
    return [*found, *waiting.values()]


def model_cost(journal: Journal, *, since: datetime) -> ModelCost:
    """Рубли модели с `since`: сумма по ходам разговоров, ответы модели и число разговоров."""
    rub, answers, dialogs = ZERO, 0, set()
    for entry in journal.entries():
        if entry.kind != "dialog.turn" or datetime.fromisoformat(entry.at) < since:
            continue
        dialogs.add(entry.ref)
        answers += entry.payload.get("by") == "model"
        rub += Decimal(str(entry.payload.get("rub", "0")))
    return ModelCost(rub, answers, len(dialogs))


STUCK_SHOWN = 5  # «кому написать сегодня» — не длиннее пяти строк


@dataclass(frozen=True)
class Stuck:
    """Заказ, на котором остановились деньги: последнее поручение разговора и где оно стоит."""

    ref: str  # разговор
    buyer: str  # как в поручении: канал и номер в нём, например tg:100200300
    at: datetime  # когда выпущено последнее поручение
    total: Decimal
    what: str  # позиции поручения словами
    stage: Literal["card", "confirmed"]  # карточка без «Подтверждаю» или подтверждено, а «Оплачено» нет
    declined: str | None = None  # покупатель сказал «подумаю» (later) или «передумал» (no) — `decline`


@dataclass(frozen=True)
class Funnel:
    """Путь заказов по журналу разговоров: от первой реплики до «Оплачено»."""

    dialogs: int
    carded: int  # разговоров, где код выпустил карточку поручения
    confirmed: int  # где покупатель нажал «Подтверждаю»
    paid: int  # где пришло «Оплачено» после чека
    unattended: int  # оплачено без вызова сотрудника
    stuck: tuple[Stuck, ...]  # последние поручения без «Оплачено», крупные первыми


@dataclass
class _Talk:
    turns: bool = False
    carded: bool = False
    confirmed: bool = False
    paid: bool = False
    staff: bool = False
    last: Mapping[str, Any] = field(default_factory=dict)  # последнее поручение разговора
    last_at: datetime | None = None
    last_confirmed: bool = False
    declined: str | None = None  # последнее «подумаю» или «передумал» после последнего поручения


def funnel(journal: Journal, *, since: datetime) -> Funnel:
    """Разговоры с `since` по журналу: сколько дошло до карточки, «Подтверждаю» и «Оплачено».

    Где застряли деньги — по последнему поручению разговора без «Оплачено»: карточку не подтвердили
    или подтвердили, а оплаты нет (ссылка не оплачена, исход платежа проверяется, касса не совпала).
    Позвал покупатель сотрудника — оплата этого разговора не считается оплатой без сотрудника.
    """
    talks: dict[str, _Talk] = {}
    for entry in journal.entries():
        at = datetime.fromisoformat(entry.at)
        if at < since:
            continue
        talk = talks.setdefault(entry.ref, _Talk())
        payload = entry.payload
        if entry.kind == "dialog.turn":
            talk.turns = True
        elif entry.kind == "mandate.issued" and isinstance(doc := payload.get("doc"), Mapping):
            talk.carded, talk.last, talk.last_at, talk.last_confirmed = True, doc, at, False
            talk.declined = None  # новое поручение — покупатель вернулся к заказу
        elif entry.kind == "dialog.declined":
            talk.declined = str(payload.get("kind"))
        elif entry.kind == "mandate.confirmed":
            talk.confirmed = talk.last_confirmed = True
            talk.declined = None  # «Подтверждаю» после «подумаю» — покупатель вернулся сам
        elif entry.kind == "dialog.paid":
            talk.paid = True
        elif entry.kind == "handoff.requested":
            talk.staff = True
    dialogs = {ref: talk for ref, talk in talks.items() if talk.turns}
    stuck = [
        Stuck(
            ref,
            str(talk.last.get("buyer", "")),
            talk.last_at,
            _total(talk.last),
            _items(talk.last),
            "confirmed" if talk.last_confirmed else "card",
            talk.declined,
        )
        for ref, talk in dialogs.items()
        if talk.carded and not talk.paid and talk.last_at is not None
    ]
    stuck.sort(key=lambda s: (-s.total, s.at, s.ref))
    return Funnel(
        dialogs=len(dialogs),
        carded=sum(talk.carded for talk in dialogs.values()),
        confirmed=sum(talk.confirmed for talk in dialogs.values()),
        paid=sum(talk.paid for talk in dialogs.values()),
        unattended=sum(talk.paid and not talk.staff for talk in dialogs.values()),
        stuck=tuple(stuck),
    )


def renewals(journal: Journal, *, since: datetime) -> dict[str, bool]:
    """Платежи, закрытые без оплаты, по которым агент сам выдал новую ссылку (`payment.renewed`), —
    и оплачен ли заказ по ней: после новой ссылки в том же разговоре пришло «Оплачено» (`dialog.paid`).

    Такая отмена — не тревога: прежняя ссылка закрылась сама, покупатель заплатил по новой. Новая ссылка
    без оплаты — уже в пути заказов («кому написать сегодня»), а не в «Нужно внимание».
    """
    found: dict[str, bool] = {}
    waiting: dict[str, list[str]] = {}  # разговор → прежние платежи, чья новая ссылка ещё не оплачена
    for entry in journal.entries():
        if datetime.fromisoformat(entry.at) < since:
            continue
        if entry.kind == "payment.renewed" and (old := entry.payload.get("payment_id")):
            found[str(old)] = False
            waiting.setdefault(entry.ref, []).append(str(old))
        elif entry.kind == "dialog.paid":
            for old in waiting.pop(entry.ref, []):
                found[old] = True
    return found


def lapses(journal: Journal, *, since: datetime) -> dict[str, str]:
    """Платежи, чья ссылка закрылась после «подумаю» или «передумал» (`payment.lapsed`): агент сам не
    выдал новую — так решил покупатель. Это не тревога, а строка в сводке."""
    return {
        str(entry.payload.get("payment_id")): str(entry.payload.get("kind"))
        for entry in journal.entries()
        if entry.kind == "payment.lapsed" and datetime.fromisoformat(entry.at) >= since
    }


def _total(doc: Mapping[str, Any]) -> Decimal:
    try:
        value = Decimal(str(doc.get("total", "0")))
    except InvalidOperation:
        return ZERO
    return value if value.is_finite() else ZERO


def _items(doc: Mapping[str, Any]) -> str:
    items = doc.get("items")
    lines = [item for item in items if isinstance(item, Mapping)] if isinstance(items, list) else []
    return ", ".join(f"{item.get('title')} × {item.get('qty')}" for item in lines) or "состав не записан"


def funnel_lines(found: Funnel, *, zone: timezone) -> list[str]:
    """Путь заказов, где застряли деньги и кому написать сегодня — словами владельца."""
    if not found.dialogs:
        return []
    lines = [
        f"Путь заказов: разговоров {found.dialogs} → карточка {found.carded} → «Подтверждаю» "
        f"{found.confirmed} → «Оплачено» {found.paid}; без сотрудника оплачено {found.unattended} "
        f"из {found.paid}."
    ]
    gone = [s for s in found.stuck if s.declined == "no"]
    if gone:
        lost = display_rub(sum((s.total for s in gone), start=ZERO))
        lines.append(
            f"Отказались в разговоре: {len(gone)} на {lost} — агент не уговаривал и не напоминал, "
            "писать им не нужно."
        )
    stuck = [s for s in found.stuck if s.declined != "no"]
    cards = [s for s in stuck if s.stage == "card"]
    unpaid = [s for s in stuck if s.stage == "confirmed"]
    parts = [
        f"{label} — {len(group)} на {display_rub(sum((s.total for s in group), start=ZERO))}"
        for label, group in (("карточка без «Подтверждаю»", cards), ("подтверждено, оплаты нет", unpaid))
        if group
    ]
    if not parts:
        return lines
    lines.append("Где застряли деньги: " + "; ".join(parts) + ".")
    lines.append("Кому написать сегодня:")
    for s in stuck[:STUCK_SHOWN]:
        when = s.at.astimezone(zone)
        state = (
            "карточка не подтверждена — можно спросить, что остановило"
            if s.stage == "card"
            else "подтверждено, оплаты нет — ссылка не оплачена или платёж проверяется"
        )
        if s.declined == "later":
            where = "карточка не подтверждена" if s.stage == "card" else "ссылка не оплачена"
            state = f"покупатель сказал, что подумает; агент не напоминает — {where}"
        lines.append(
            f"  — {s.buyer or 'покупатель'}, {when:%d.%m %H:%M}: {s.what}, {display_rub(s.total)} — "
            f"{state} (разговор {s.ref})"
        )
    return lines


def _kopecks(rub: Decimal) -> str:
    return display_rub(rub.quantize(KOPECK, rounding=ROUND_CEILING))


def _at(row: Row) -> datetime | None:
    """Время создания; без часового пояса или испорченное — None, а не падение сводки."""
    try:
        moment = datetime.fromisoformat(str(row.get("created_at", "")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _amount(row: Row) -> Decimal | None:
    """Сумма записи; испорченная — None."""
    amount = row.get("amount")
    try:
        value = Decimal(str(amount.get("value"))) if isinstance(amount, Mapping) else None
    except InvalidOperation:
        return None
    return value if value is not None and value.is_finite() else None


def _readable(row: Row) -> bool:
    return _at(row) is not None and _amount(row) is not None


def _sum(rows: tuple[Row, ...] | list[Row]) -> Decimal:
    return sum((_amount(row) or ZERO for row in rows), start=ZERO)


def _age(row: Row, now: datetime) -> timedelta:
    moment = _at(row)
    return now - moment if moment is not None else timedelta(0)


def build_report(caller: Caller, *, since: datetime, now: datetime) -> OwnerReport:
    """Читает три списка с `created_at_gte = since` и раскладывает записи по действиям владельца."""
    window = {"created_at_gte": since.isoformat(timespec="seconds").replace("+00:00", "Z")}
    listings = {tool: fetch_all(caller, tool, window) for tool in LIST_TOOLS}
    broken = [
        f"{tool} {row.get('id')}"
        for tool in ("get_payments", "get_refunds")
        for row in listings[tool].items
        if not _readable(row)
    ]
    payments = [p for p in listings["get_payments"].items if _readable(p)]
    receipted = {
        str(r.get("payment_id"))
        for r in listings["get_receipts"].items
        if r.get("status") == "succeeded" and not r.get("refund_id")
    }
    paid = tuple(p for p in payments if p.get("status") in {"succeeded", "waiting_for_capture"})
    good = [
        r for r in listings["get_receipts"].items if r.get("status") == "succeeded" and not r.get("refund_id")
    ]
    settled = {str(r.get("payment_id")) for r in good if closes_prepayment(r)}
    prepaid = {str(r.get("payment_id")) for r in good if _prepayment(r)} - settled
    pending = [p for p in payments if p.get("status") == "pending"]
    refunds = [r for r in listings["get_refunds"].items if _readable(r)]
    return OwnerReport(
        since=since,
        now=now,
        paid=paid,
        paid_total=_sum(paid),
        without_receipt=tuple(
            p for p in paid if str(p.get("id")) not in receipted and _age(p, now) > RECEIPT_GRACE
        ),
        links_expiring=tuple(p for p in pending if _age(p, now) > LINK_WARN),
        links_expired=tuple(p for p in payments if p.get("status") == "canceled"),
        refunds_open=tuple(r for r in refunds if r.get("status") == "pending"),
        refunded_total=_sum([r for r in refunds if r.get("status") == "succeeded"]),
        incomplete=tuple(tool for tool, listing in listings.items() if not listing.complete),
        unreadable=tuple(broken),
        modes=frozenset(test for p in payments if isinstance(test := p.get("test"), bool)),
        unsettled=tuple(p for p in paid if str(p.get("id")) in prepaid and _age(p, now) > SETTLE_WARN),
    )


def _prepayment(receipt: Row) -> bool:
    """Первый чек — «Предоплата 100 %»: после передачи заказа нужен второй, «Полный расчёт»."""
    items = receipt.get("items")
    return isinstance(items, list) and any(
        isinstance(item, Mapping) and item.get("payment_mode") == "full_prepayment" for item in items
    )


def _unsettled(p: Row, now: datetime) -> str:
    hours = int(_age(p, now).total_seconds() // 3600)
    return (
        f"второй чек «Полный расчёт» не выбит: платёж {p.get('id')} на {display_rub(_sum([p]))} оплачен "
        f"{hours} ч назад — после передачи заказа: python -m poruchenie handed-over --payment-id "
        f"{p.get('id')} --email <почта покупателя>"
    )


def _no_receipt(p: Row) -> str:
    return f"чек не зарегистрирован: платёж {p.get('id')} на {display_rub(_sum([p]))} — проверьте кассу"


def by_agent(p: Row) -> bool:
    """Платёж создал агент: описание начинается с кода поручения."""
    return AGENT_PAYMENT.match(str(p.get("description") or "")) is not None


def _expiring(p: Row, now: datetime) -> str:
    minutes = int(_age(p, now).total_seconds() // 60)
    description = p.get("description") or ""
    if not by_agent(p):
        return f"ссылка не оплачена {minutes} мин: «{description}» — платёж не агента, напомнит магазин"
    return f"ссылка не оплачена {minutes} мин: «{description}» — агент сам напомнит и предложит новую"


def _expired(p: Row) -> str:
    description = p.get("description") or ""
    if not by_agent(p):
        return f"ссылка истекла без оплаты: «{description}» — платёж не агента, новую ссылку он не предложит"
    return f"ссылка истекла без оплаты: «{description}» — агент предложит новую после подтверждения"


def render(
    report: OwnerReport,
    model: ModelCost | None = None,
    warnings: Sequence[str] = (),
    path: Sequence[str] = (),
    renewed: Mapping[str, bool] | None = None,
    *,
    lapsed: Mapping[str, str] | None = None,
) -> list[str]:
    """Сводка словами владельца: итог, расход модели, путь заказов (`funnel_lines`), потом действия.

    `renewed` — по проверенному журналу бота (`renewals`): истёкшие ссылки, вместо которых агент выдал
    новые, идут одной строкой, а не в «Нужно внимание». Без журнала каждая истёкшая ссылка — действие.
    `lapsed` (`lapses`) — ссылки, закрытые после «подумаю» или «передумал»: тоже строка, не действие.
    """
    renewed, lapsed = renewed or {}, lapsed or {}
    quiet = [p for p in report.links_expired if str(p.get("id")) in lapsed]
    again = [p for p in report.links_expired if str(p.get("id")) in renewed]
    lines = [
        f"Оплачено заказов: {len(report.paid)} на {display_rub(report.paid_total)}; "
        f"возвращено {display_rub(report.refunded_total)}.",
    ]
    if report.modes == {True}:  # показ на тестовой кассе не выдаётся за живые деньги
        lines.append("Касса в тестовом режиме: деньги в этой сводке не настоящие.")
    elif len(report.modes) > 1:
        lines.append("В списках и тестовые, и боевые платежи — проверьте, какая касса подключена.")
    mine = [p for p in report.paid if by_agent(p)]
    others = [p for p in report.paid if not by_agent(p)]
    if others:  # списки отдают весь магазин: оборот агента не смешивается с чужим
        lines.append(
            f"Из них не по поручениям агента: {len(others)} на {display_rub(_sum(others))} — "
            "платежи из кабинета, проб и других программ."
        )
    if model is not None:
        paid = len(mine)
        per_order = f"{_kopecks(model.rub / paid)} на оплаченный заказ" if paid else "оплаченных заказов нет"
        lines.append(
            f"Модель стоила {_kopecks(model.rub)} — {per_order} "
            f"(разговоров: {model.dialogs}, ответов модели: {model.answers})."
        )
    lines += path
    if again:
        paid_again = sum(renewed[str(p.get("id"))] for p in again)
        # Не в «Нужно внимание»: неоплаченная новая ссылка уже в пути заказов («кому написать сегодня»).
        said = f"Ссылки истекли, агент сам выдал новые: {len(again)}; оплачено по новым — {paid_again}."
        lines.append(said)
    if quiet:
        lines.append(
            f"Ссылки закрылись без оплаты после «подумаю» или отказа покупателя: {len(quiet)} — агент не "
            "напоминал и новых не выдавал."
        )
    actions = [
        *warnings,
        *(_no_receipt(p) for p in report.without_receipt),
        *(_unsettled(p, report.now) for p in report.unsettled),
        *(_expiring(p, report.now) for p in report.links_expiring),
        *(_expired(p) for p in report.links_expired if str(p.get("id")) not in renewed | lapsed.keys()),
        *(f"возврат {r.get('id')} на {display_rub(_sum([r]))} ещё в работе" for r in report.refunds_open),
        *(f"список {tool} прочитан не целиком — сверка неполная" for tool in report.incomplete),
        *(
            f"запись {row} без суммы или времени — в сверку не вошла, проверьте кабинет"
            for row in report.unreadable
        ),
    ]
    lines.append("Нужно внимание:" if actions else "Действий не требуется: оплаты, чеки и возвраты сходятся.")
    lines += [f"  — {line}" for line in actions]
    return lines

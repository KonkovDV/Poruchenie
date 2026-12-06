"""Возврат по кнопке владельца: через шлюз денег, с чеком из позиций заказа и без лишнего рубля.

Владелец выбирает в карточке заказа, что вернуть: позиции и доставку. Сумму возврата код считает
по позициям заказа так же, как сумму платежа, и по ним же собирает чек возврата. Предложение с другой
суммой — от модели, из переписки или из устаревшей карточки — отклоняется.

Перед вызовом код читает платёж (`get_payment`) и все возвраты по нему (`get_refunds`) и считает
остаток: сумма платежа минус возвраты, кроме отменённых, минус свои возвраты, которых в списке ещё
нет, — в пути, с неизвестным исходом или на решении у владельца. Поля `refunded_amount` у платежа
сервер не отдаёт, поэтому остаток считается только так. Возврат больше остатка не отправляется,
позиция, которую уже вернули, второй раз не возвращается.

Денежный вызов идёт через `gateway.Ledger`: второе нажатие, пока первый возврат в пути или его исход
неизвестен, получает отказ `ORDER_BUSY`, а потерянный ответ разрешает поиск в `get_refunds` —
повторной отправки нет.

Правила магазина из `policy.refund` в shop.yaml действуют, а не лежат в конфиге:

- `second_approver_from` — с этой суммы возвратов по заказу (считая уже сделанные) нужен второй
  человек: дробление большого возврата на мелкие порог не обходит;
- `days` — срок кнопки «Вернуть» от оплаты. Это правило магазина, а не закон: права покупателя
  по закону о защите прав потребителей срок кнопки не урезает. Поэтому после срока вернуть можно,
  но только с причиной, которая уходит в описание возврата в ЮKassa и в журнал.

Кто подтвердил возврат, пишется в намерение операции в журнале. Позиции возврата пишутся и в его
описание в ЮKassa: даже без нашего журнала по `get_refunds` видно, что уже возвращено.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from poruchenie.canonical import JsonValue
from poruchenie.gateway import GatewayError, Intent, Ledger, Operation, Resolution, refusal, send, settle
from poruchenie.mcp import Caller, Outcome, fetch_all
from poruchenie.money import CURRENCY, ZERO, format_amount
from poruchenie.pricing import PricedCart
from poruchenie.receipt import (
    Customer,
    Handover,
    ReceiptError,
    assert_receipt_matches,
    build_receipt,
    closes_prepayment,
)
from poruchenie.shop import RefundPolicy, Shop

DELIVERY = "delivery"  # позиция «доставка» в выборе возврата
DESCRIPTION_LIMIT = 250  # description в схеме create_refund
LATE_REASON_LIMIT = 100  # причина после срока в описании; целиком она в журнале
# «Возврат по поручению M-… (sku,sku,delivery): …» — позиции возврата видны и в самой ЮKassa.
POSITIONS = re.compile(r"Возврат по поручению (\S+) \(([^)]*)\)")

Status = Literal["done", "searching", "owner", "refused"]
Row = Mapping[str, Any]


class RefundError(ValueError):
    """Возврат не отправлен; `code` — машинный код, `detail` — что сказать владельцу."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class Selection:
    """Что вернуть: позиции заказа по артикулу и доставку."""

    skus: frozenset[str] = frozenset()
    delivery: bool = False

    @classmethod
    def whole(cls, cart: PricedCart) -> Selection:
        """Весь заказ: все позиции и доставка, если она была платной."""
        return cls(frozenset(line.sku for line in cart.lines), cart.delivery is not None)

    @property
    def positions(self) -> tuple[str, ...]:
        return (*sorted(self.skus), *((DELIVERY,) if self.delivery else ()))


@dataclass(frozen=True)
class Approval:
    """Кто из людей разрешил возврат и, если срок магазина прошёл, почему всё же возвращаем."""

    by: tuple[str, ...]
    late_reason: str = ""

    @property
    def people(self) -> tuple[str, ...]:
        """Разные люди, без пустых имён и повторов: один человек дважды — это не двое."""
        return tuple(dict.fromkeys(name.strip() for name in self.by if name.strip()))


@dataclass(frozen=True)
class RefundResult:
    """Чем кончилось нажатие: возврат оформлен, ищем после потерянного ответа, решает владелец, отказ."""

    status: Status
    amount: Decimal
    text: str
    code: str | None = None
    refund_id: str | None = None
    operation: Operation | None = None


def refund_amount(cart: PricedCart, selection: Selection) -> Decimal:
    """Сумма возврата по позициям заказа — цена со скидкой, как в платеже, плюс доставка."""
    if not selection.positions:
        raise RefundError("EMPTY", "не выбрано, что вернуть")
    unknown = selection.skus - {line.sku for line in cart.lines}
    if unknown:
        raise RefundError("UNKNOWN_POSITION", f"в заказе нет позиций: {', '.join(sorted(unknown))}")
    if selection.delivery and cart.delivery is None:
        raise RefundError("NO_DELIVERY", "платной доставки в заказе не было")
    goods = sum((line.net for line in cart.lines if line.sku in selection.skus), start=ZERO)
    return goods + (cart.delivery.price if selection.delivery and cart.delivery else ZERO)


def refund_arguments(
    order: str,
    payment_id: str,
    *,
    cart: PricedCart,
    selection: Selection,
    customer: Customer,
    shop: Shop,
    reason: str,
    late_reason: str = "",
    handover: Handover | None = None,
) -> dict[str, JsonValue]:
    """Аргументы create_refund: сумма по позициям, чек из тех же позиций со сверкой, код поручения.

    Признак расчёта в чеке возврата — как в последнем чеке по платежу: до передачи товара это
    предоплата (по умолчанию), после второго чека «Полный расчёт» — `handover="at_payment"`.
    """
    amount = refund_amount(cart, selection)
    receipt = build_receipt(
        cart,
        customer,
        tax_system_code=shop.seller.tax_system_code,
        handover=handover,
        only_skus=selection.skus,
        with_delivery=selection.delivery,
    )
    assert_receipt_matches(receipt, amount)
    head = f"Возврат по поручению {order} ({','.join(selection.positions)}): "
    late = _clip(late_reason.strip(), LATE_REASON_LIMIT)
    tail = f"; после срока магазина: {late}" if late else ""
    # Обрезается обычная причина, а не код поручения и не причина после срока: по ним ищут и спорят.
    room = DESCRIPTION_LIMIT - len(head) - len(tail)
    text = head + _clip(reason.strip() or "по решению владельца", room) + tail
    return {
        "payment_id": payment_id,
        "amount": {"value": format_amount(amount), "currency": CURRENCY},
        "receipt": receipt,
        "description": _clip(text, DESCRIPTION_LIMIT),
    }


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(limit - 1, 0)] + "…"


def _value(row: Row) -> Decimal | None:
    amount = row.get("amount")
    try:
        return Decimal(str(amount.get("value"))) if isinstance(amount, Mapping) else None
    except InvalidOperation:
        return None


def refundable(payment: Row, refunds: Iterable[Row], operations: Iterable[Operation]) -> Decimal:
    """Остаток: платёж − возвраты из списка, кроме отменённых, − свои возвраты, которых в списке нет."""
    payment_id = str(payment.get("id"))
    paid = _value(payment)
    if paid is None:
        raise RefundError("PAYMENT_UNREAD", "в ответе get_payment нет суммы платежа")
    listed = {str(row.get("id")): row for row in refunds if str(row.get("payment_id")) == payment_id}
    taken = ZERO
    for row in listed.values():
        if row.get("status") == "canceled":
            continue
        value = _value(row)
        if value is None:
            raise RefundError("REFUNDS_UNREAD", f"у возврата {row.get('id')} в списке нет суммы")
        taken += value
    for op in operations:
        intent = op.intent
        if intent.kind != "refund" or intent.payment_id != payment_id or op.state == "failed":
            continue
        if op.object_id is not None and op.object_id in listed:
            continue  # уже посчитан по списку
        taken += intent.amount  # в пути, неизвестен, у владельца или ещё не виден в списке
    return paid - taken


def refunded_positions(
    operations: Iterable[Operation], payment_id: str, refunds: Iterable[Row] = ()
) -> frozenset[str]:
    """Позиции, которые уже вернули или возвращают сейчас: второй раз их не вернуть.

    Источников два: свои операции из журнала и описания возвратов из `get_refunds` — второе
    работает и для возвратов, о которых журнал этого процесса не знает.
    """
    own = {
        position
        for op in operations
        if op.intent.kind == "refund" and op.intent.payment_id == payment_id and op.state != "failed"
        for position in op.intent.positions
    }
    for row in refunds:
        if str(row.get("payment_id")) != payment_id or row.get("status") == "canceled":
            continue
        match = POSITIONS.search(str(row.get("description") or ""))
        if match is not None:
            own.update(position for position in match.group(2).split(",") if position)
    return frozenset(own)


def paid_at(payment: Row) -> datetime | None:
    """Когда платёж оплачен: `captured_at`, иначе `created_at`; без часового пояса — неизвестно."""
    for name in ("captured_at", "created_at"):
        raw = payment.get(name)
        if not isinstance(raw, str):
            continue
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo is not None else None
    return None


def check_policy(
    policy: RefundPolicy,
    *,
    refunded: Decimal,
    amount: Decimal,
    paid: datetime | None,
    approval: Approval,
    now: datetime,
) -> None:
    """Правила магазина до денег: человек подтвердил, с порога — двое, срок или причина."""
    people = approval.people
    if not people:
        raise RefundError("NO_APPROVER", "возврат подтверждает человек — кто нажал «Вернуть», не записано")
    if refunded + amount >= policy.second_approver_from and len(people) < 2:  # noqa: PLR2004 — двое
        raise RefundError(
            "SECOND_APPROVER",
            f"возвраты по заказу от {format_amount(policy.second_approver_from)} ₽ подтверждают двое: "
            f"с этим возвратом выйдет {format_amount(refunded + amount)} ₽ — нужен второй человек",
        )
    if approval.late_reason.strip():
        return  # после срока — можно, причина уйдёт в описание возврата и в журнал
    if paid is None:
        raise RefundError(
            "PAYMENT_UNREAD", "в ответе get_payment нет времени оплаты — срок возврата не проверить"
        )
    deadline = paid + timedelta(days=policy.days)
    if now > deadline:
        raise RefundError(
            "REFUND_WINDOW_PASSED",
            f"срок кнопки «Вернуть» по правилам магазина — {policy.days} дн. от оплаты, он прошёл; "
            "вернуть можно с причиной — она попадёт в описание возврата и в журнал",
        )


def _already(positions: frozenset[str], selection: Selection) -> None:
    again = positions & set(selection.positions)
    if again:
        names = ", ".join("доставка" if position == DELIVERY else position for position in sorted(again))
        raise RefundError("ALREADY_REFUNDED", f"эти позиции уже возвращены: {names}")


@dataclass(frozen=True)
class _Press:
    """Одно нажатие «Вернуть»: что, на сколько, кем и когда."""

    order: str
    payment_id: str
    selection: Selection
    amount: Decimal
    approval: Approval
    now: datetime


def _check(caller: Caller, ledger: Ledger, press: _Press, policy: RefundPolicy) -> None:
    """До денег: заказ свободен, позиции не возвращены, платёж оплачен, остаток есть, правила соблюдены."""
    if ledger.busy(press.order):
        raise RefundError("ORDER_BUSY", "по заказу уже идёт операция с деньгами — дождитесь её исхода")
    operations = ledger.of(press.order)
    _already(refunded_positions(operations, press.payment_id), press.selection)
    payment = caller.call("get_payment", {"id": press.payment_id})
    if not payment.ok or payment.result is None:
        raise RefundError("PAYMENT_UNREAD", "статус платежа не прочитан — возврат не отправлен")
    if payment.result.get("status") != "succeeded":
        raise RefundError("NOT_PAID", f"платёж в статусе {payment.result.get('status')}, возвращать нечего")
    listing = fetch_all(caller, "get_refunds", {"payment_id": press.payment_id})
    if not listing.complete:
        raise RefundError("REFUNDS_UNREAD", "список возвратов прочитан не целиком — остаток не посчитать")
    _already(refunded_positions(operations, press.payment_id, listing.items), press.selection)
    left = refundable(payment.result, listing.items, operations)
    if press.amount > left:
        raise RefundError(
            "OVER_REFUND",
            f"к возврату осталось {format_amount(left)} ₽, а выбрано на {format_amount(press.amount)} ₽",
        )
    total = _value(payment.result) or ZERO
    check_policy(
        policy,
        refunded=total - left,
        amount=press.amount,
        paid=paid_at(payment.result),
        approval=press.approval,
        now=press.now,
    )


def _server_refusal(outcome: Outcome) -> str:
    if outcome.error is None:
        return f"возврат не оформлен: {refusal(outcome)}"
    return f"ЮKassa не оформила возврат: {refusal(outcome)}"


def resolution_result(resolution: Resolution, operation: Operation) -> RefundResult:
    """Итог поиска после потерянного ответа — словами владельца."""
    amount = operation.intent.amount
    if resolution.verdict == "accept":
        text = f"Возврат {format_amount(amount)} ₽ найден в списке после потерянного ответа; второго нет."
        return RefundResult("done", amount, text, refund_id=resolution.found, operation=operation)
    if resolution.verdict == "wait":
        text = (
            "Ответ ЮKassa на возврат потерян. Повторно не отправляем: ищем возврат в get_refunds, "
            "по заказу новых денег нет до ответа."
        )
        return RefundResult("searching", amount, text, operation=operation)
    found = f" Кандидаты: {', '.join(resolution.candidates)}." if resolution.candidates else ""
    text = f"Решите в карточке заказа: {resolution.reason}.{found}"
    return RefundResult("owner", amount, text, operation=operation)


@dataclass(frozen=True)
class OrderCard:
    """Карточка оплаченного заказа у владельца: что куплено, сколько осталось вернуть, кнопки «Вернуть»."""

    order: str
    payment_id: str
    cart: PricedCart
    paid: Decimal
    left: Decimal
    returned: frozenset[str]
    policy: RefundPolicy | None = None
    paid_at: datetime | None = None
    utc_offset_hours: int = 0  # время в карточке — по часам магазина

    def buttons(self) -> tuple[tuple[str, Selection], ...]:
        """Весь заказ — пока из него ничего не возвращали; дальше — каждая невозвращённая позиция."""
        if self.left <= ZERO:
            return ()
        rest = [
            (line.title, Selection(frozenset({line.sku})))
            for line in self.cart.lines
            if line.sku not in self.returned
        ]
        if self.cart.delivery is not None and DELIVERY not in self.returned:
            rest.append((self.cart.delivery.title, Selection(delivery=True)))
        whole = [] if self.returned else [("весь заказ", Selection.whole(self.cart))]
        return (*whole, *rest)

    def lines(self) -> list[str]:
        """Карточка словами владельца: оплачено, возвращено и кнопки с суммами."""
        refunded = self.paid - self.left
        buttons = " ".join(
            f"[Вернуть: {title} — {format_amount(refund_amount(self.cart, selection))} ₽]"
            for title, selection in self.buttons()
        )
        lines = [
            f"Заказ {self.order}: оплачено {format_amount(self.paid)} ₽, "
            f"возвращено {format_amount(refunded)} ₽, можно вернуть {format_amount(self.left)} ₽.",
            buttons or "Возвращать больше нечего.",
        ]
        if self.policy is not None and self.left > ZERO:
            zone = timezone(timedelta(hours=self.utc_offset_hours))
            when = (
                f"до {(self.paid_at + timedelta(days=self.policy.days)).astimezone(zone):%d.%m %H:%M}"
                if self.paid_at is not None
                else f"{self.policy.days} дн. от оплаты"
            )
            lines.append(
                f"Правила магазина: кнопка «Вернуть» — {when}, позже — с причиной; "
                f"с {format_amount(self.policy.second_approver_from)} ₽ возвратов по заказу — второй человек."
            )
        return lines


def order_card(
    caller: Caller,
    ledger: Ledger,
    *,
    order: str,
    payment_id: str,
    cart: PricedCart,
    policy: RefundPolicy | None = None,
    utc_offset_hours: int = 0,
) -> OrderCard:
    """Карточка из свежих данных ЮKassa: платёж, все возвраты по нему и свои операции в пути."""
    payment = caller.call("get_payment", {"id": payment_id})
    if not payment.ok or payment.result is None:
        raise RefundError("PAYMENT_UNREAD", "статус платежа не прочитан — карточку не собрать")
    listing = fetch_all(caller, "get_refunds", {"payment_id": payment_id})
    if not listing.complete:
        raise RefundError("REFUNDS_UNREAD", "список возвратов прочитан не целиком — остаток не посчитать")
    operations = ledger.of(order)
    paid = _value(payment.result) or ZERO
    left = refundable(payment.result, listing.items, operations)
    returned = refunded_positions(operations, payment_id, listing.items)
    return OrderCard(
        order, payment_id, cart, paid, left, returned, policy, paid_at(payment.result), utc_offset_hours
    )


def handed_over_already(caller: Caller, payment_id: str) -> Handover | None:
    """Товар уже у покупателя, если по платежу выбит второй чек: тогда чек возврата — «Полный расчёт».

    До второго чека признак берётся из способа получения (`handover_of`): предоплата.
    """
    listing = fetch_all(caller, "get_receipts", {"payment_id": payment_id})
    if not listing.complete:
        raise RefundError(
            "RECEIPTS_UNREAD",
            "чеки платежа прочитаны не целиком — признак расчёта для чека возврата не выбрать",
        )
    closed = any(
        r.get("type") == "payment" and r.get("status") != "canceled" and closes_prepayment(r)
        for r in listing.items
    )
    return "at_payment" if closed else None


def refund(
    caller: Caller,
    ledger: Ledger,
    *,
    order: str,
    payment_id: str,
    cart: PricedCart,
    selection: Selection,
    customer: Customer,
    shop: Shop,
    reason: str,
    approval: Approval,
    now: datetime,
    proposed: Decimal | None = None,
    handover: Handover | None = None,
) -> RefundResult:
    """Нажатие «Вернуть» в карточке заказа. Деньги уходят один раз; каждый отказ — с кодом и текстом.

    `approval` — кто из людей подтвердил возврат; модель и переписка человеком не считаются.
    `handover="at_payment"` — товар передан и второй чек выбит: чек возврата с полным расчётом.
    """
    try:
        amount = refund_amount(cart, selection)
        if handover is None:
            handover = handed_over_already(caller, payment_id)
        if proposed is not None and proposed != amount:
            raise RefundError(
                "AMOUNT_MISMATCH",
                f"по позициям заказа возврат {format_amount(amount)} ₽, "
                f"а предложено {format_amount(proposed)} ₽",
            )
        args = refund_arguments(
            order,
            payment_id,
            cart=cart,
            selection=selection,
            customer=customer,
            shop=shop,
            reason=reason,
            late_reason=approval.late_reason,
            handover=handover,
        )
        press = _Press(order, payment_id, selection, amount, approval, now)
        _check(caller, ledger, press, shop.policy.refund)
        intent = Intent(
            "refund",
            order,
            amount,
            now,
            payment_id,
            selection.positions,
            approval.people,
            note=approval.late_reason.strip(),  # причина после срока — в журнал целиком
        )
        operation = ledger.begin(order, intent)
    except (RefundError, ReceiptError, GatewayError) as exc:
        return RefundResult("refused", proposed if proposed is not None else ZERO, exc.detail, exc.code)
    sent = send(caller, ledger, operation, args, now=now)
    if sent.status == "created":
        text = f"Возврат {format_amount(amount)} ₽ оформлен с чеком возврата."
        return RefundResult("done", amount, text, refund_id=sent.object_id, operation=operation)
    if sent.resolution is None:  # сервер отказал: возврата точно нет
        text = _server_refusal(sent.outcome)
        return RefundResult("refused", amount, text, "SERVER_REFUSED", operation=operation)
    return resolution_result(sent.resolution, operation)


def follow_up(caller: Caller, ledger: Ledger, operation: Operation, *, now: datetime) -> RefundResult:
    """Следующий поиск по возврату с неизвестным исходом — без повторной отправки."""
    return resolution_result(settle(caller, ledger, operation, now=now), operation)

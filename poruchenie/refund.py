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
- `days` — срок кнопки «Вернуть» от передачи товара: от второго чека «Полный расчёт», который
  выбивают при передаче. До передачи срока нет: от заказа покупатель вправе отказаться в любой момент
  (ЗоЗПП, ст. 26.1, п. 4). Срок — правило магазина, а не закон: права покупателя по закону о защите
  прав потребителей он не урезает. Поэтому после срока вернуть можно, но только с причиной, которая
  уходит в описание возврата в ЮKassa и в журнал.

Кто подтвердил возврат, пишется в намерение операции в журнале. Позиции возврата пишутся и в его
описание в ЮKassa: даже без нашего журнала по `get_refunds` видно, что уже возвращено.

Одобрение (`approve`) привязано к тому, что люди одобрили: отпечаток SHA-256 заказа, платежа, суммы,
позиций, признака расчёта в чеке возврата и того, что по платежу уже вернули. Оно живёт
`approval_minutes` из shop.yaml и годится на один возврат: его номер пишется в намерение операции.
Перед отправкой код считает отпечаток заново по свежим данным ЮKassa. Изменилось хоть что-то —
`APPROVAL_STALE`, срок вышел — `APPROVAL_EXPIRED`, номер уже был — `APPROVAL_USED`, одобрения
без отпечатка — `APPROVAL_UNBOUND`. Каждый такой отказ — запись `refund.refused` в журнале.

Суточные потолки `daily_total`, `daily_count`, `daily_per_buyer` считаются по операциям шлюза, а их
после перезапуска поднимает журнал. В счёт идут возвраты, которые ушли или могли уйти: неизвестный
исход — тоже потрачено. День — по часам магазина. Сверх потолка агент возврат не отправляет:
владелец делает его в личном кабинете ЮKassa. Отказ тоже пишется в журнал.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from poruchenie.canonical import JsonValue, canonical_json
from poruchenie.gateway import (
    GatewayError,
    Intent,
    Ledger,
    Operation,
    Resolution,
    Sent,
    refusal,
    send,
    settle,
)
from poruchenie.mcp import Caller, Outcome, fetch_all
from poruchenie.money import CURRENCY, KOPECK, ZERO, display_rub, format_amount
from poruchenie.pricing import PricedCart
from poruchenie.receipt import (
    PAYMENT_MODE,
    Customer,
    Handover,
    ReceiptError,
    assert_receipt_matches,
    build_receipt,
    closes_prepayment,
    handover_of,
)
from poruchenie.shop import RefundPolicy, Shop

DELIVERY = "delivery"  # позиция «доставка» в выборе возврата
DESCRIPTION_LIMIT = 250  # description в схеме create_refund
LATE_REASON_LIMIT = 100  # причина после срока в описании; целиком она в журнале
# «Возврат по поручению M-… (sku,sku,delivery): …» — позиции возврата видны и в самой ЮKassa.
POSITIONS = re.compile(r"Возврат по поручению (\S+) \(([^)]*)\)")
APPROVAL_DOMAIN = b"poruchenie/refund-approval/v1\n"  # отпечаток одобрения не совпадёт с другим хешем
REFUSED = "refund.refused"  # запись журнала: отказ одобрения или суточного потолка
NOTED = frozenset(
    {
        "APPROVAL_UNBOUND",
        "APPROVAL_USED",
        "APPROVAL_EXPIRED",
        "APPROVAL_STALE",
        "REFUND_DAILY_COUNT",
        "REFUND_DAILY_TOTAL",
        "REFUND_DAILY_BUYER",
    }
)
MODES = {
    PAYMENT_MODE["later"]: "предоплата — товар ещё не передан",
    PAYMENT_MODE["at_payment"]: "полный расчёт — товар передан",
}
CABINET = "агент такой возврат не отправит — вернуть деньги можно в личном кабинете ЮKassa"

Status = Literal["done", "pending", "searching", "owner", "refused"]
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


def _names(positions: Iterable[str]) -> str:
    return ", ".join("доставка" if position == DELIVERY else position for position in positions)


def _quoted(positions: Sequence[str]) -> str:
    return f"«{_names(positions)}»" if positions else "нет"


def _rub(value: Decimal) -> str:
    """Сумма до копейки для отпечатка: 350.0 из списка и 350.00 из журнала — одна и та же сумма."""
    return format_amount(value.quantize(KOPECK))


@dataclass(frozen=True)
class Effect:
    """Что именно сделает возврат — то, что одобряют люди; по этим полям считается отпечаток.

    Изменилось хоть одно поле — одобряли другой возврат: другую сумму или позиции, другой признак
    расчёта в чеке возврата или при другом остатке по платежу.
    """

    order: str
    payment_id: str
    amount: Decimal
    positions: tuple[str, ...]
    payment_mode: str  # признак расчёта в чеке возврата: full_prepayment или full_payment
    refunded: Decimal  # сколько по платежу уже вернули или возвращают
    returned: tuple[str, ...]  # какие позиции уже вернули или возвращают

    def record(self) -> dict[str, JsonValue]:
        return {
            "order": self.order,
            "payment_id": self.payment_id,
            "amount": _rub(self.amount),
            "positions": list(self.positions),
            "payment_mode": self.payment_mode,
            "refunded": _rub(self.refunded),
            "returned": list(self.returned),
        }

    @property
    def digest(self) -> str:
        """Отпечаток: SHA-256 канонического JSON полей. Тот же возврат — тот же отпечаток."""
        return "sha256:" + hashlib.sha256(APPROVAL_DOMAIN + canonical_json(self.record())).hexdigest()

    def changes(self, now: Effect) -> list[str]:
        """Что изменилось после одобрения — словами владельца."""
        found = []
        if (self.order, self.payment_id) != (now.order, now.payment_id):
            found.append(
                f"одобряли возврат по заказу {self.order} (платёж {self.payment_id}), "
                f"а нажат по заказу {now.order} (платёж {now.payment_id})"
            )
        if (self.amount, self.positions) != (now.amount, now.positions):
            found.append(
                f"одобряли возврат {_quoted(self.positions)} на {display_rub(self.amount)}, "
                f"а нажат {_quoted(now.positions)} на {display_rub(now.amount)}"
            )
        if self.payment_mode != now.payment_mode:
            was, became = MODES.get(self.payment_mode, "?"), MODES.get(now.payment_mode, "?")
            found.append(f"признак расчёта в чеке возврата был «{was}», стал «{became}»")
        if _rub(self.refunded) != _rub(now.refunded):
            was, became = display_rub(self.refunded), display_rub(now.refunded)
            found.append(f"по платежу уже вернули {became}, а при одобрении — {was}")
        if self.returned != now.returned:
            was, became = _quoted(self.returned), _quoted(now.returned)
            found.append(f"уже возвращённые позиции: при одобрении {was}, сейчас {became}")
        return found


@dataclass(frozen=True)
class Approval:
    """Кто из людей разрешил возврат, какой именно и до какого времени (`approve`).

    `effect` — что одобрили, `nonce` — одноразовый номер, `issued_at`/`expires_at` — срок. Одобрение
    без них (`Approval(("владелец",))`) годится для `check_policy`, но денег не двигает: `refund`
    отказывает с `APPROVAL_UNBOUND`. Если срок магазина прошёл — `late_reason`, почему всё же возвращаем.
    """

    by: tuple[str, ...]
    late_reason: str = ""
    effect: Effect | None = None
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    nonce: str = ""

    @property
    def people(self) -> tuple[str, ...]:
        """Разные люди, без пустых имён и повторов: один человек дважды — это не двое."""
        return tuple(dict.fromkeys(name.strip() for name in self.by if name.strip()))

    @property
    def digest(self) -> str:
        return self.effect.digest if self.effect is not None else ""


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
    rows = tuple(refunds)
    canceled = {str(row.get("id")) for row in rows if row.get("status") == "canceled"}
    own = {
        position
        for op in operations
        if op.intent.kind == "refund"
        and op.intent.payment_id == payment_id
        and op.state != "failed"
        and op.object_id not in canceled
        for position in op.intent.positions
    }
    for row in rows:
        if str(row.get("payment_id")) != payment_id or row.get("status") == "canceled":
            continue
        match = POSITIONS.search(str(row.get("description") or ""))
        if match is not None:
            own.update(position for position in match.group(2).split(",") if position)
    return frozenset(own)


# Почему ЮKassa отменила возврат (`cancellation_details.reason`) — словами владельца; прочие — кодом.
CANCELED_WHY = {
    "insufficient_funds": "на балансе магазина в ЮKassa не хватило денег на возврат — пополните баланс",
    "general_decline": "ЮKassa не назвала причину — уточните в поддержке",
    "rejected_by_timeout": "банк покупателя не ответил вовремя",
}


def canceled_why(row: Row) -> str:
    details = row.get("cancellation_details")
    reason = str(details.get("reason") or "") if isinstance(details, Mapping) else ""
    return CANCELED_WHY.get(reason, f"причина {reason}" if reason else "причину ЮKassa не прислала")


def void_canceled(ledger: Ledger, operations: Iterable[Operation], refunds: Iterable[Row]) -> None:
    """Свои возвраты, которые касса отменила после ответа: в журнал — «денег не ушло», позиции свободны."""
    canceled = {str(row.get("id")): row for row in refunds if row.get("status") == "canceled"}
    for op in operations:
        if op.intent.kind == "refund" and op.state == "ok" and op.object_id in canceled:
            ledger.void(op, f"ЮKassa отменила возврат {op.object_id}: {canceled_why(canceled[op.object_id])}")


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
    handover: Handover | None = "at_payment",
    handed: datetime | None = None,
) -> None:
    """Правила магазина до денег: человек подтвердил, с порога — двое, срок или причина.

    Срок кнопки считается от передачи товара: `handed` — время второго чека «Полный расчёт». Товар не
    передан (`handover` не "at_payment") — срока нет: отказ до передачи — право покупателя. Передан, а
    время чека не прочитано — срок от оплаты, как раньше: раньше передачи он начаться не мог.
    """
    people = approval.people
    if not people:
        raise RefundError("NO_APPROVER", "возврат подтверждает человек — кто нажал «Вернуть», не записано")
    if refunded + amount >= policy.second_approver_from and len(people) < 2:  # noqa: PLR2004 — двое
        raise RefundError(
            "SECOND_APPROVER",
            f"возвраты по заказу от {display_rub(policy.second_approver_from)} подтверждают двое: "
            f"с этим возвратом выйдет {display_rub(refunded + amount)} — нужен второй человек",
        )
    if approval.late_reason.strip():
        return  # после срока — можно, причина уйдёт в описание возврата и в журнал
    if handover != "at_payment":
        return  # товар не передан: отказаться от заказа покупатель вправе в любой момент (ЗоЗПП, ст. 26.1)
    start = handed or paid
    if start is None:
        raise RefundError(
            "PAYMENT_UNREAD", "в ответе get_payment нет времени оплаты — срок возврата не проверить"
        )
    deadline = start + timedelta(days=policy.days)
    if now > deadline:
        raise RefundError(
            "REFUND_WINDOW_PASSED",
            f"срок кнопки «Вернуть» по правилам магазина — {policy.days} дн. от передачи товара, он "
            "прошёл; вернуть можно с причиной — она попадёт в описание возврата и в журнал",
        )


def check_approval(
    approval: Approval, ledger: Ledger, *, minutes: int, now: datetime, utc_offset_hours: int = 0
) -> None:
    """Одобрение привязано к возврату, не истекло и ещё не двигало денег. Отпечаток — в `_check`."""
    issued, expires = approval.issued_at, approval.expires_at
    if approval.effect is None or not approval.nonce or issued is None or expires is None:
        raise RefundError(
            "APPROVAL_UNBOUND",
            "одобрение не привязано к возврату: в нём нет отпечатка суммы и позиций, срока или номера. "
            "Подтвердите возврат в карточке заказа",
        )
    if any(op.intent.nonce == approval.nonce for ops in ledger.operations.values() for op in ops):
        raise RefundError(
            "APPROVAL_USED",
            "по этому одобрению возврат уже отправляли: одно одобрение — один возврат. "
            "Для нового возврата подтвердите его заново",
        )
    deadline = min(expires, issued + timedelta(minutes=minutes))
    if not issued <= now <= deadline:
        zone = timezone(timedelta(hours=utc_offset_hours))
        raise RefundError(
            "APPROVAL_EXPIRED",
            f"одобрение действовало с {issued.astimezone(zone):%H:%M} "
            f"до {deadline.astimezone(zone):%H:%M} ({minutes} мин по правилам магазина), "
            f"а сейчас {now.astimezone(zone):%H:%M}. Подтвердите возврат заново",
        )


def refunds_today(ledger: Ledger, *, now: datetime, utc_offset_hours: int) -> list[Intent]:
    """Возвраты агента за день магазина по его часам, которые ушли или могли уйти.

    Не в счёт только `failed` — возврата точно нет; неизвестный исход и решение владельца — потрачено.
    Операции шлюза после перезапуска поднимает журнал, поэтому потолок помнит день и через перезапуск.
    """
    zone = timezone(timedelta(hours=utc_offset_hours))
    today = now.astimezone(zone).date()
    return [
        op.intent
        for ops in ledger.operations.values()
        for op in ops
        if op.intent.kind == "refund"
        and op.state != "failed"
        and op.intent.sent_at.astimezone(zone).date() == today
    ]


def check_caps(policy: RefundPolicy, today: Sequence[Intent], *, amount: Decimal, buyer: str) -> None:
    """Суточные потолки возвратов агента: на магазин — штуки и рубли, на покупателя — штуки."""
    if len(today) >= policy.daily_count:
        raise RefundError(
            "REFUND_DAILY_COUNT",
            f"возвратов агента за сегодня по часам магазина уже {len(today)} из {policy.daily_count} "
            f"(policy.refund.daily_count): {CABINET}",
        )
    spent = sum((intent.amount for intent in today), start=ZERO)
    if spent + amount > policy.daily_total:
        raise RefundError(
            "REFUND_DAILY_TOTAL",
            f"возвраты агента за сегодня — {display_rub(spent)}, с этим выйдет "
            f"{display_rub(spent + amount)}, а потолок дня — {display_rub(policy.daily_total)} "
            f"(policy.refund.daily_total): {CABINET}",
        )
    same = sum(1 for intent in today if buyer and intent.buyer == buyer)
    if same >= policy.daily_per_buyer:
        raise RefundError(
            "REFUND_DAILY_BUYER",
            f"возвратов этому покупателю за сегодня уже {same} из {policy.daily_per_buyer} "
            f"(policy.refund.daily_per_buyer): {CABINET}",
        )


def buyer_key(ledger: Ledger, customer: Customer) -> str:
    """Покупатель для потолка: контакт из чека. В журнал идёт отпечаток HMAC, а не почта или телефон."""
    contact = customer.email or customer.phone or ""
    if ledger.journal is not None:
        return ledger.journal.fingerprint("buyer", contact)
    normalized = " ".join(contact.casefold().split())  # без журнала отпечаток живёт только в памяти
    return "sha256:" + hashlib.sha256(f"buyer\n{normalized}".encode()).hexdigest()


def _already(positions: frozenset[str], selection: Selection) -> None:
    again = positions & set(selection.positions)
    if again:
        raise RefundError("ALREADY_REFUNDED", f"эти позиции уже возвращены: {_names(sorted(again))}")


def _effect(
    order: str,
    payment_id: str,
    *,
    cart: PricedCart,
    selection: Selection,
    handover: Handover | None,
    payment: Row,
    refunds: Sequence[Row],
    operations: Sequence[Operation],
) -> Effect:
    """Возврат по свежим данным: сумма и позиции из заказа, признак расчёта, что уже вернули."""
    left = refundable(payment, refunds, operations)
    return Effect(
        order,
        payment_id,
        refund_amount(cart, selection),
        selection.positions,
        PAYMENT_MODE[handover or handover_of(cart)],
        (_value(payment) or ZERO) - left,
        tuple(sorted(refunded_positions(operations, payment_id, refunds))),
    )


@dataclass(frozen=True)
class _Press:
    """Одно нажатие «Вернуть»: что, на сколько, кем, кому и когда."""

    order: str
    payment_id: str
    cart: PricedCart
    selection: Selection
    amount: Decimal
    handover: Handover | None
    buyer: str
    approval: Approval
    now: datetime
    handed: datetime | None = None  # когда выбит второй чек «Полный расчёт»: от него срок кнопки


def _ready(
    ledger: Ledger,
    *,
    order: str,
    payment_id: str,
    selection: Selection,
    approval: Approval,
    now: datetime,
    shop: Shop,
) -> None:
    """Без вызовов, до любого чтения: заказ свободен, одобрение годно, свои возвраты позиций не трогали.

    Второе нажатие получает отказ здесь же — сбой сети на чтении его не подменит другим отказом.
    """
    if ledger.busy(order):
        raise RefundError("ORDER_BUSY", "по заказу уже идёт операция с деньгами — дождитесь её исхода")
    check_approval(
        approval,
        ledger,
        minutes=shop.policy.refund.approval_minutes,
        now=now,
        utc_offset_hours=shop.utc_offset_hours,
    )
    _already(refunded_positions(ledger.of(order), payment_id), selection)


def _check(caller: Caller, ledger: Ledger, press: _Press, shop: Shop) -> Effect:
    """После `_ready`, по свежим данным ЮKassa: платёж оплачен, позиции не возвращены, остаток есть,
    одобряли именно этот возврат, потолки дня и правила магазина соблюдены."""
    policy = shop.policy.refund
    operations = ledger.of(press.order)
    payment = caller.call("get_payment", {"id": press.payment_id})
    if not payment.ok or payment.result is None:
        raise RefundError("PAYMENT_UNREAD", "статус платежа не прочитан — возврат не отправлен")
    if payment.result.get("status") != "succeeded":
        raise RefundError("NOT_PAID", f"платёж в статусе {payment.result.get('status')}, возвращать нечего")
    listing = fetch_all(caller, "get_refunds", {"payment_id": press.payment_id})
    if not listing.complete:
        raise RefundError("REFUNDS_UNREAD", "список возвратов прочитан не целиком — остаток не посчитать")
    void_canceled(ledger, operations, listing.items)
    _already(refunded_positions(operations, press.payment_id, listing.items), press.selection)
    left = refundable(payment.result, listing.items, operations)
    if press.amount > left:
        raise RefundError(
            "OVER_REFUND",
            f"к возврату осталось {display_rub(left)}, а выбрано на {display_rub(press.amount)}",
        )
    effect = _effect(
        press.order,
        press.payment_id,
        cart=press.cart,
        selection=press.selection,
        handover=press.handover,
        payment=payment.result,
        refunds=listing.items,
        operations=operations,
    )
    approved = press.approval.effect
    if approved is None or approved.digest != effect.digest:
        changed = "; ".join(approved.changes(effect) if approved is not None else []) or "возврат изменился"
        raise RefundError(
            "APPROVAL_STALE",
            f"одобрение устарело: {changed}. Люди одобряли другой возврат — "
            "откройте карточку заказа и подтвердите заново",
        )
    today = refunds_today(ledger, now=press.now, utc_offset_hours=shop.utc_offset_hours)
    check_caps(policy, today, amount=press.amount, buyer=press.buyer)
    total = _value(payment.result) or ZERO
    check_policy(
        policy,
        refunded=total - left,
        amount=press.amount,
        paid=paid_at(payment.result),
        approval=press.approval,
        now=press.now,
        handover=press.handover,
        handed=press.handed,
    )
    return effect


def _server_refusal(outcome: Outcome) -> str:
    if outcome.error is None:
        return f"возврат не оформлен: {refusal(outcome)}"
    return f"ЮKassa не оформила возврат: {refusal(outcome)}"


def resolution_result(resolution: Resolution, operation: Operation) -> RefundResult:
    """Итог поиска после потерянного ответа — словами владельца."""
    amount = operation.intent.amount
    if resolution.verdict == "accept":
        text = f"Возврат {display_rub(amount)} найден в списке после потерянного ответа; второго нет."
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
    pending: Decimal = ZERO  # возвраты, которые ЮKassa ещё проводит
    handed_at: datetime | None = None  # когда зарегистрирован второй чек «Полный расчёт»: от него срок кнопки
    handed: bool = False  # второй чек выбит: товар передан (время может быть ещё неизвестно)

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
            f"[Вернуть: {title} — {display_rub(refund_amount(self.cart, selection))}]"
            for title, selection in self.buttons()
        )
        lines = [
            f"Заказ {self.order}: оплачено {display_rub(self.paid)}, "
            f"возвращено {display_rub(refunded)}, можно вернуть {display_rub(self.left)}.",
            buttons or "Возвращать больше нечего.",
        ]
        if self.pending > ZERO:
            lines.insert(
                1,
                f"Из возвращённого {display_rub(self.pending)} ЮKassa ещё проводит: "
                "у покупателя деньги будут, когда возврат пройдёт.",
            )
        if self.policy is not None and self.left > ZERO:
            zone = timezone(timedelta(hours=self.utc_offset_hours))
            if self.handed_at is not None:
                when = (
                    f"до {(self.handed_at + timedelta(days=self.policy.days)).astimezone(zone):%d.%m %H:%M}"
                )
            elif self.handed:
                when = f"{self.policy.days} дн. от второго чека «Полный расчёт» — он ещё регистрируется"
            else:
                when = f"без срока, пока товар не передан, затем {self.policy.days} дн. от второго чека"
            lines.append(
                f"Правила магазина: кнопка «Вернуть» — {when}, позже — с причиной; "
                f"с {display_rub(self.policy.second_approver_from)} возвратов по заказу — второй человек."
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
    void_canceled(ledger, operations, listing.items)
    closing = closing_receipt(caller, payment_id)
    paid = _value(payment.result) or ZERO
    left = refundable(payment.result, listing.items, operations)
    returned = refunded_positions(operations, payment_id, listing.items)
    pending = sum(
        (
            _value(row) or ZERO
            for row in listing.items
            if str(row.get("payment_id")) == payment_id and row.get("status") == "pending"
        ),
        ZERO,
    )
    return OrderCard(
        order,
        payment_id,
        cart,
        paid,
        left,
        returned,
        policy,
        paid_at(payment.result),
        utc_offset_hours,
        pending,
        handed_at(closing),
        closing is not None,
    )


def closing_receipt(caller: Caller, payment_id: str) -> Row | None:
    """Второй чек «Полный расчёт» по платежу: товар передан. None — чека нет, товар ещё не передан."""
    listing = fetch_all(caller, "get_receipts", {"payment_id": payment_id})
    if not listing.complete:
        raise RefundError(
            "RECEIPTS_UNREAD",
            "чеки платежа прочитаны не целиком — признак расчёта для чека возврата не выбрать",
        )
    for row in listing.items:
        if row.get("type") == "payment" and row.get("status") != "canceled" and closes_prepayment(row):
            return row
    return None


def handed_at(receipt: Row | None) -> datetime | None:
    """Когда выбит второй чек — время передачи товара для срока кнопки; без пояса — неизвестно."""
    if receipt is None:
        return None
    for name in ("registered_at", "created_at"):
        raw = receipt.get(name)
        if not isinstance(raw, str):
            continue
        try:
            moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo is not None else None
    return None


def handed_over_already(caller: Caller, payment_id: str) -> Handover | None:
    """Товар уже у покупателя, если по платежу выбит второй чек: тогда чек возврата — «Полный расчёт».

    До второго чека признак берётся из способа получения (`handover_of`): предоплата.
    """
    return "at_payment" if closing_receipt(caller, payment_id) is not None else None


def approve(
    caller: Caller,
    ledger: Ledger,
    *,
    order: str,
    payment_id: str,
    cart: PricedCart,
    selection: Selection,
    shop: Shop,
    by: Sequence[str],
    now: datetime,
    late_reason: str = "",
    handover: Handover | None = None,
) -> Approval:
    """Люди одобрили ровно этот возврат — по свежим данным ЮKassa, как их видит карточка заказа.

    Отпечаток берёт заказ, платёж, сумму, позиции, признак расчёта в чеке возврата и что по платежу
    уже вернули. Одобрение живёт `approval_minutes` из shop.yaml и годится на один возврат.
    Правила магазина (второй человек, срок кнопки) проверяет сам возврат: одобрение их не обходит.
    """
    refund_amount(cart, selection)  # пустой или чужой выбор одобрить нельзя — до чтений
    if handover is None:
        handover = handed_over_already(caller, payment_id)
    payment = caller.call("get_payment", {"id": payment_id})
    if not payment.ok or payment.result is None:
        raise RefundError("PAYMENT_UNREAD", "статус платежа не прочитан — одобрять нечего")
    listing = fetch_all(caller, "get_refunds", {"payment_id": payment_id})
    if not listing.complete:
        raise RefundError("REFUNDS_UNREAD", "список возвратов прочитан не целиком — остаток не посчитать")
    void_canceled(ledger, ledger.of(order), listing.items)
    effect = _effect(
        order,
        payment_id,
        cart=cart,
        selection=selection,
        handover=handover,
        payment=payment.result,
        refunds=listing.items,
        operations=ledger.of(order),
    )
    expires = now + timedelta(minutes=shop.policy.refund.approval_minutes)
    return Approval(tuple(by), late_reason, effect, now, expires, secrets.token_hex(16))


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

    `approval` — одобрение людей из `approve`: оно привязано к этому возврату, живёт недолго и годится
    один раз; модель и переписка человеком не считаются.
    `handover="at_payment"` — товар передан и второй чек выбит: чек возврата с полным расчётом.
    """
    amount = ZERO
    try:
        amount = refund_amount(cart, selection)
        if proposed is not None and proposed != amount:
            raise RefundError(
                "AMOUNT_MISMATCH",
                f"по позициям заказа возврат {display_rub(amount)}, а предложено {display_rub(proposed)}",
            )
        _ready(
            ledger,
            order=order,
            payment_id=payment_id,
            selection=selection,
            approval=approval,
            now=now,
            shop=shop,
        )
        handed: datetime | None = None
        if handover is None and (closing := closing_receipt(caller, payment_id)) is not None:
            # Второй чек ещё регистрируется — времени у него нет: товар передан только что.
            handover, handed = "at_payment", handed_at(closing) or now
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
        buyer = buyer_key(ledger, customer)
        press = _Press(order, payment_id, cart, selection, amount, handover, buyer, approval, now, handed)
        effect = _check(caller, ledger, press, shop)
        intent = Intent(
            "refund",
            order,
            amount,
            now,
            payment_id,
            selection.positions,
            approval.people,
            note=approval.late_reason.strip(),  # причина после срока — в журнал целиком
            buyer=buyer,
            nonce=approval.nonce,
            digest=effect.digest,
        )
        operation = ledger.begin(order, intent)
    except (RefundError, ReceiptError, GatewayError) as exc:
        if exc.code in NOTED:
            note: dict[str, JsonValue] = {
                "code": exc.code,
                "detail": exc.detail,
                "amount": format_amount(amount),
                "positions": list(selection.positions),
                "approved_by": list(approval.people),
                "nonce": approval.nonce,
                "digest": approval.digest,
            }
            ledger.note(REFUSED, order, note)
        return RefundResult("refused", proposed if proposed is not None else ZERO, exc.detail, exc.code)
    sent = send(caller, ledger, operation, args, now=now)
    if sent.status == "created":
        return _created(ledger, sent, amount)
    if sent.resolution is None:  # сервер отказал: возврата точно нет
        text = _server_refusal(sent.outcome)
        return RefundResult("refused", amount, text, "SERVER_REFUSED", operation=operation)
    return resolution_result(sent.resolution, operation)


def _created(ledger: Ledger, sent: Sent, amount: Decimal) -> RefundResult:
    """Касса создала возврат, но деньги ушли, только если он `succeeded`: `canceled` — денег нет."""
    operation, row = sent.operation, sent.outcome.result or {}
    refund_id = operation.object_id
    status = row.get("status")
    if status == "canceled":
        why = canceled_why(row)
        ledger.void(operation, f"ЮKassa отменила возврат {refund_id}: {why}")
        text = (
            f"ЮKassa отменила возврат {display_rub(amount)}: {why}. "
            "Денег покупателю не ушло — эти позиции можно вернуть снова."
        )
        return RefundResult("refused", amount, text, "REFUND_CANCELED", refund_id, operation)
    if status != "succeeded":
        text = (
            f"Возврат {display_rub(amount)} оформлен, ЮKassa его ещё проводит: "
            "чем кончится — видно в карточке заказа."
        )
        return RefundResult("pending", amount, text, refund_id=refund_id, operation=operation)
    text = f"Возврат {display_rub(amount)} оформлен с чеком возврата."
    return RefundResult("done", amount, text, refund_id=refund_id, operation=operation)


def follow_up(caller: Caller, ledger: Ledger, operation: Operation, *, now: datetime) -> RefundResult:
    """Следующий поиск по возврату с неизвестным исходом — без повторной отправки."""
    return resolution_result(settle(caller, ledger, operation, now=now), operation)

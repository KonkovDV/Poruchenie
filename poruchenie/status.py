"""«Где мой заказ?» и «пришлите чек»: ответ кода по свежему чтению кассы, только о платеже покупателя.

Покупатель спрашивает о деньгах — отвечает код, а не модель, и не по памяти разговора, а по тому,
что ЮKassa показывает сейчас. Чтения идут только по платежу этого покупателя: `get_payment(id)`,
`get_receipts(payment_id)`, `get_refunds(payment_id)`. Списков магазина без фильтра здесь нет, а
строки чужих платежей отбрасываются, даже если касса пропустит фильтр мимо.

- Прочитанное сверяется с поручением (`reconcile.py`): не совпало — покупатель узнаёт, что оплату
  проверяет магазин, и ни слова об «оплачено».
- «Оплачено» — только с зарегистрированным чеком, совпавшим с поручением; вместе с ним покупатель
  получает данные для приложения ФНС «Проверка чеков»: ФН, ФД, ФП, время регистрации и сумму прихода.
  Модель этих номеров не видит (`fiscal=False`): ей они не нужны, а эвристика ПДн приняла бы
  шестнадцать цифр накопителя за номер карты.
- Неудачное чтение — «не удалось проверить», а не «не оплачено».
- Пустой список возвратов — не «возвратов нет»: списки ЮKassa отстают, поэтому об отсутствии
  возврата ответ молчит.

Чаще раза в `STATUS_TTL` кассу по вопросам одного покупателя не читаем: повторный вопрос получает
то же чтение с его временем. Модуль без сети и без часов: касса — `Caller`, время — параметром.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from poruchenie.mcp import Caller
from poruchenie.money import display_rub
from poruchenie.reconcile import (
    Expected,
    payment_problems,
    payment_receipt,
    read_payment,
    read_receipts,
    receipt_problems,
)
from poruchenie.visible import forms

STATUS_TTL = timedelta(seconds=15)
MONEY = frozenset({"waiting_for_capture", "succeeded"})
FISCAL_NUMBER = re.compile(r"\d{1,20}")

# Вопросы о деньгах заказа. Граница словаря — как у `handoff.py`: частые формулировки он знает
# (они в тестах), новую может пропустить — тогда отвечает обычный ход с инструментом `order_status`.
ASKED_PATTERNS = (  # текст уже без «ё» и знаков препинания
    r"\bгде\s+(?:же\s+)?(?:мой\s+|моя\s+|наш\s+)?(?:заказ|чек|возврат|деньги|оплата)\b",
    r"\b(?:заказ|чек|возврат|деньги|оплата)\s+где\b",
    r"\b(?:статус|состояние)\s+(?:моего\s+)?(?:заказа|оплаты|платежа|чека|возврата)\b",
    r"\b(?:оплата|платеж|деньги|заказ)\s+(?:уже\s+)?(?:прош|дош|пришл|поступ|списал|получен)\w*",
    r"\b(?:вы\s+)?(?:получили|видите|видно)\s+(?:мою\s+|мой\s+)?(?:оплату|платеж|деньги)\b",
    r"\bоплатил\w*\b",
    r"\b(?:пришлите|пришли|скиньте|скинь|отправьте|отправь|дайте|продублируйте)\s+(?:мне\s+)?(?:\w+\s+)?чек\w*",
    r"\bчек\w*\s+(?:(?:так|и|еще|все|уже|точно|вообще|ли|мне)\s+){0,3}(?:не\s+)?(?:пришел|пришла|получил\w*|дошел)\b",
    r"\bне\s+(?:пришел|получил\w*|дошел)\s+(?:мне\s+)?чек\b",
    r"\b(?:когда|вернули|вернете)\s+(?:мне\s+)?(?:деньги|возврат)\b",
)


def asked(text: str) -> bool:
    """Покупатель спрашивает о деньгах заказа: оплата, чек, возврат."""
    for form in forms(text):
        normalized = " ".join(re.sub(r"[^\w\s]", " ", form.lower().replace("ё", "е")).split())
        if any(re.search(pattern, normalized) for pattern in ASKED_PATTERNS):
            return True
    return False


@dataclass(frozen=True)
class Fiscal:
    """Данные зарегистрированного чека: фискальный накопитель, документ, признак и время."""

    storage: str
    document: str
    attribute: str
    registered_at: datetime | None

    @classmethod
    def of(cls, receipt: Mapping[str, Any]) -> Fiscal | None:
        numbers = [receipt.get(key) for key in ("fiscal_storage_number", "fiscal_document_number")]
        numbers.append(receipt.get("fiscal_attribute"))
        if not all(isinstance(n, str) and FISCAL_NUMBER.fullmatch(n) for n in numbers):
            return None
        storage, document, attribute = (str(n) for n in numbers)
        return cls(storage, document, attribute, _moment(receipt.get("registered_at")))


@dataclass(frozen=True)
class Refund:
    amount: Decimal
    status: str


@dataclass(frozen=True)
class OrderState:
    """Что ЮKassa показала по платежу покупателя в момент `read_at`.

    `payment` и `receipt` — статусы; None — прочитать не удалось или читать было рано
    (чек ищем, только когда деньги пришли). `receipt` равно "none", если чека прихода ещё нет.
    """

    payment_id: str
    amount: Decimal
    read_at: datetime
    payment: str | None
    receipt: str | None = None
    fiscal: Fiscal | None = None
    refunds: tuple[Refund, ...] = ()
    problems: tuple[str, ...] = ()
    # Режим кассы по признаку `test` платежа: True — тестовый магазин, чек ЮKassa только имитирует, в ОФД
    # и ФНС его нет; None — касса режима не сообщила (сервер MCP), тогда письмо с чеком не обещается.
    test: bool | None = None

    @property
    def paid(self) -> bool:
        """Чек прихода зарегистрирован и совпал с поручением."""
        return self.receipt == "succeeded" and not self.problems

    @property
    def refunded(self) -> bool:
        return any(refund.status == "succeeded" for refund in self.refunds)


def _moment(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def read_refunds(caller: Caller, payment_id: str) -> list[Refund] | None:
    """Возвраты по платежу из `get_refunds(payment_id)`; строки других платежей отбрасываются."""
    outcome = caller.call("get_refunds", {"payment_id": payment_id})
    if not outcome.ok or outcome.result is None:
        return None
    rows = outcome.result.get("items")
    found: list[Refund] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping) or row.get("payment_id") != payment_id:
            continue
        amount = row.get("amount")
        value = amount.get("value") if isinstance(amount, Mapping) else None
        status = row.get("status")
        if isinstance(value, str) and isinstance(status, str):
            try:
                found.append(Refund(Decimal(value), status))
            except ArithmeticError:
                continue
    return found


def read_state(caller: Caller, expected: Expected, now: datetime) -> OrderState:
    """Свежее чтение по платежу покупателя: платёж, затем — если деньги пришли — чек и возвраты."""
    payment_id = expected.payment_id
    payment = read_payment(caller, payment_id)
    if payment is None:
        return OrderState(payment_id, expected.amount, now, None)
    problems = list(payment_problems(expected, payment))
    status = str(payment.get("status"))
    if problems or status not in MONEY:
        return OrderState(payment_id, expected.amount, now, status, problems=tuple(problems))
    receipts = read_receipts(caller, payment_id)
    receipt = None if receipts is None else payment_receipt(expected, receipts)
    shown: str | None = (
        None if receipts is None else "none" if receipt is None else str(receipt.get("status"))
    )
    fiscal = None
    if receipt is not None and shown == "succeeded":
        problems = receipt_problems(expected, receipt)
        fiscal = None if problems else Fiscal.of(receipt)
    refunds = read_refunds(caller, payment_id) if status == "succeeded" else None
    return OrderState(
        payment_id,
        expected.amount,
        now,
        status,
        shown,
        fiscal,
        tuple(refunds or ()),
        tuple(problems),
        test=mode if isinstance(mode := payment.get("test"), bool) else None,
    )


REFUND_WORDS = {
    "succeeded": "ЮKassa его провела, срок зачисления зависит от банка",
    "pending": "в обработке у ЮKassa",
    "canceled": "не прошёл — владелец магазина разберётся и напишет вам",
}


def describe(
    state: OrderState, *, zone: timezone, link: str | None, contact: str | None, fiscal: bool = True
) -> str:
    """Ответ покупателю по чтению `state`: что видно в ЮKassa и когда это прочитано.

    `fiscal=False` — тот же ответ без номеров чека: так его видит модель.
    """
    read = f"(проверено в ЮKassa в {state.read_at.astimezone(zone):%H:%M})"
    if state.payment is None:
        return (
            "Сейчас не получилось проверить оплату в ЮKassa. Спросите, пожалуйста, через минуту — "
            "а «Оплачено» я пришлю сам, когда ЮKassa зарегистрирует чек."
        )
    if state.problems:
        return (
            "Магазин сверяет этот платёж с заказом — пожалуйста, пока ничего не оплачивайте повторно. "
            "Владелец магазина напишет вам здесь же."
        )
    text = _payment_text(state, link=link, contact=contact, zone=zone, read=read, fiscal=fiscal)
    refunds = [
        f"возврат {display_rub(refund.amount)} — {REFUND_WORDS.get(refund.status, 'статус уточняет магазин')}"
        for refund in state.refunds
    ]
    if not refunds:
        return text
    said = "; ".join(refunds)
    return f"{text} {said[:1].upper()}{said[1:]}."  # не capitalize(): она опустила бы «ЮKassa» в «юkassa»


def _payment_text(
    state: OrderState, *, link: str | None, contact: str | None, zone: timezone, read: str, fiscal: bool
) -> str:
    if state.payment in MONEY:
        return _money_text(state, contact=contact, zone=zone, read=read, fiscal=fiscal)
    if state.payment == "pending":
        where = f" Ссылка на оплату: {link}" if link else ""
        return f"Оплаты пока нет {read}.{where}"
    if state.payment == "canceled":
        return f"ЮKassa отменила этот платёж, деньги не списаны {read}."
    return f"Статус платежа уточняет магазин {read}: владелец напишет вам здесь же."


def _money_text(state: OrderState, *, contact: str | None, zone: timezone, read: str, fiscal: bool) -> str:
    """Деньги пришли: «Оплачено» с данными чека — только по чеку, совпавшему с поручением."""
    total = display_rub(state.amount)
    if state.paid and state.test is True:
        return (
            f"Оплачено {total} в тестовой кассе ЮKassa {read}: чек она только имитирует — в ОФД и ФНС он "
            "не уходит, письма с ним не будет."
        )
    if state.paid:
        sent = f" Сам чек ЮKassa отправила на {contact}." if contact and state.test is False else ""
        numbers = check_fields(state.fiscal, zone, total) if fiscal else ""
        return f"Оплачено, чек на {total} зарегистрирован {read}.{numbers}{sent}"
    if state.receipt == "canceled":
        return (
            f"Оплата {total} получена, но чек ЮKassa не зарегистрировала {read}. Магазин проверяет чек, "
            "владелец напишет вам здесь же."
        )
    if state.receipt is None:
        return f"Оплата {total} получена {read}; чек проверить не удалось — пришлю его здесь же."
    return f"Оплата {total} получена {read}, ЮKassa оформляет чек — пришлю его здесь же."


def check_fields(fiscal: Fiscal | None, zone: timezone, total: str) -> str:
    """Поля ручной проверки в приложении ФНС «Проверка чеков»: ФН, ФД, ФП, время, вид операции и сумма.

    Пустая строка, если касса не прислала номера чека: тогда сообщение обходится без них.
    """
    if fiscal is None:
        return ""
    when = f"{fiscal.registered_at.astimezone(zone):%d.%m.%Y %H:%M}, " if fiscal.registered_at else ""
    return (
        f" Для проверки в приложении ФНС «Проверка чеков»: ФН {fiscal.storage}, ФД {fiscal.document}, "
        f"ФП {fiscal.attribute}, {when}приход {total}."
    )


def facts(state: OrderState) -> Sequence[str]:
    """Что чтение доказало для проверки ответов модели (`claims.PROOF`)."""
    return [
        *(["receipt_succeeded"] if state.paid else []),
        *(["create_refund"] if state.refunded and not state.problems else []),
    ]

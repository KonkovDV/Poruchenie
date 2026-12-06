"""Сверка платежа и чека ЮKassa с поручением — до ссылки покупателю и до «Оплачено».

Статус `succeeded` говорит, что деньги пришли и чек зарегистрирован, но не какие деньги и какой чек.
Ориентир сверки — аргументы `create_payment`, которые ушли через шлюз денег по подписанному
поручению (`Expected.of`): сумма из каталога и чек из той же корзины.

- Платёж: номер, сумма до копейки и в рублях, код поручения в описании. Если касса сообщает
  магазин и режим (у API ЮKassa — `recipient.account_id` и `test`), сверяются и они.
- Чек прихода: вид `payment`, номер платежа, позиции — название, количество, цена, ставка НДС,
  признак способа расчёта и предмет расчёта; сумма позиций; система налогообложения; оплата
  в чеке (`settlements`) — безналичная, на сумму платежа.

Поля, которых касса не прислала, не сверяются; номер, сумма, описание платежа и позиции чека
нужны всегда. У позиции в схеме `get_receipts` обязательны название, количество, цена и ставка НДС;
признак и предмет расчёта сверяются, если касса их прислала.

Расхождение — не «Оплачено» (`watch.py`): покупатель узнаёт, что оплату проверяет магазин,
владелец — что именно не совпало. Строки из ответа кассы попадают в сообщение владельцу только
очищенными и короткими. Модуль без сети: чтения идут через `Caller`, виды — параметрами.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from poruchenie.gateway import Kassa
from poruchenie.mcp import Caller
from poruchenie.money import CURRENCY, display_rub
from poruchenie.visible import visible

PAYMENT_RECEIPT = "payment"  # вид чека прихода в get_receipts; у чека возврата — refund
CASHLESS = "cashless"  # оплата в чеке прихода — безналичная; зачёт предоплаты бывает только во втором чеке
MAX_SHOWN = 4  # расхождений в одном сообщении владельцу; остальные — числом
SHOWN_CHARS = 60  # сколько символов строки из ответа кассы показать владельцу
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # управляющие знаки; невидимые снимает visible()

# Признак способа расчёта (тег 1214) — как его называет кабинет ЮKassa.
PAYMENT_MODES = {
    "full_prepayment": "предоплата 100%",
    "partial_prepayment": "частичная предоплата",
    "advance": "аванс",
    "full_payment": "полный расчёт",
    "partial_payment": "частичный расчёт и кредит",
    "credit": "передача в кредит",
    "credit_payment": "оплата кредита",
}


class ReconcileError(ValueError):
    """Ориентир сверки не собрать: аргументы платежа не похожи на те, что собирает код."""


def _decimal(value: object) -> Decimal | None:
    """Число из ответа кассы: «2990.00», 1, 1.0; булево, бесконечность и мусор — None."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _money(amount: object) -> tuple[Decimal | None, str | None]:
    """Сумма и валюта из `{"value": "2990.00", "currency": "RUB"}`; нечитаемое — None."""
    if not isinstance(amount, Mapping):
        return None, None
    currency = amount.get("currency")
    return _decimal(amount.get("value")), currency if isinstance(currency, str) else None


def _shown(value: object) -> str:
    """Строка из ответа кассы для владельца: без управляющих и невидимых знаков, коротко."""
    text = CONTROL.sub("", visible(str(value))).strip()
    if not text:
        return "пусто"
    return text if len(text) <= SHOWN_CHARS else text[: SHOWN_CHARS - 1] + "…"


def _id(value: object) -> str:
    text = str(value) if value is not None else ""
    return text if SAFE_ID.fullmatch(text) else "без понятного номера"


def _sum(value: Decimal, currency: str | None = CURRENCY) -> str:
    if currency == CURRENCY:
        return display_rub(value)
    return f"{value} {_shown(currency) if currency else 'без валюты'}"


def _mode(code: str) -> str:
    return PAYMENT_MODES.get(code, f"«{_shown(code)}»")


@dataclass(frozen=True)
class Line:
    """Позиция чека в том виде, в каком она сверяется: что продано, сколько, почём и с какими признаками."""

    description: str
    quantity: Decimal
    price: Decimal
    currency: str
    vat_code: int
    payment_mode: str
    payment_subject: str

    @classmethod
    def of(cls, item: object) -> Line | None:
        """Позиция из аргументов платежа или из ответа кассы; None — позицию не прочитать."""
        if not isinstance(item, Mapping):
            return None
        price, currency = _money(item.get("amount"))
        quantity = _decimal(item.get("quantity"))
        vat = _decimal(item.get("vat_code"))
        texts = (item.get("description"), item.get("payment_mode"), item.get("payment_subject"))
        if price is None or currency is None or quantity is None or vat is None or vat != vat.to_integral():
            return None
        description, mode, subject = texts
        if not isinstance(description, str) or not isinstance(mode, str) or not isinstance(subject, str):
            return None
        return cls(description, quantity, price, currency, int(vat), mode, subject)

    @property
    def total(self) -> Decimal:
        return self.price * self.quantity

    def differences(self, got: Line) -> list[str]:
        """Чем позиция из чека `got` отличается от этой, ожидаемой."""
        found: list[str] = []
        if got.quantity != self.quantity:
            found.append(f"количество {_shown(got.quantity.normalize())} вместо {self.quantity.normalize()}")
        if (got.price, got.currency) != (self.price, self.currency):
            found.append(f"цена {_sum(got.price, got.currency)} вместо {_sum(self.price, self.currency)}")
        if got.vat_code != self.vat_code:
            found.append(f"ставка НДС {got.vat_code} вместо {self.vat_code}")
        if got.payment_mode != self.payment_mode:
            found.append(f"признак расчёта {_mode(got.payment_mode)} вместо {_mode(self.payment_mode)}")
        if got.payment_subject != self.payment_subject:
            found.append(f"предмет расчёта «{_shown(got.payment_subject)}» вместо «{self.payment_subject}»")
        return found


@dataclass(frozen=True)
class Expected:
    """Что должно быть у кассы по платежу: из аргументов `create_payment`, ушедших через шлюз денег.

    `kassa` — касса, к которой привязан журнал (`gateway.Ledger.kassa`); без неё магазин и режим
    платежа не сверяются: у сервера MCP их нет.
    """

    payment_id: str
    mandate_id: str
    amount: Decimal
    lines: tuple[Line, ...]
    tax_system_code: int | None = None
    kassa: Kassa | None = None

    @classmethod
    def of(
        cls,
        payment_id: str,
        mandate_id: str,
        arguments: Mapping[str, Any],
        *,
        kassa: Kassa | None = None,
    ) -> Expected:
        if not payment_id or not mandate_id:
            raise ReconcileError("нужны номер платежа и код поручения")
        amount, currency = _money(arguments.get("amount"))
        receipt = arguments.get("receipt")
        items = receipt.get("items") if isinstance(receipt, Mapping) else None
        lines = tuple(Line.of(item) for item in items) if isinstance(items, list) else ()
        if amount is None or currency != CURRENCY:
            raise ReconcileError("в аргументах платежа нет суммы в рублях")
        if not lines or any(line is None for line in lines):
            raise ReconcileError("в аргументах платежа нет чека с читаемыми позициями")
        checked = tuple(line for line in lines if line is not None)
        if sum(line.total for line in checked) != amount:
            raise ReconcileError("сумма позиций чека не равна сумме платежа")
        tax = receipt.get("tax_system_code") if isinstance(receipt, Mapping) else None
        return cls(
            payment_id,
            mandate_id,
            amount,
            checked,
            tax if isinstance(tax, int) and not isinstance(tax, bool) else None,
            kassa,
        )


def payment_problems(expected: Expected, payment: Mapping[str, Any]) -> list[str]:
    """Чем платёж из ответа кассы расходится с поручением; пустой список — совпадает."""
    problems: list[str] = []
    if str(payment.get("id")) != expected.payment_id:
        problems.append(f"номер платежа {_id(payment.get('id'))} вместо {expected.payment_id}")
    value, currency = _money(payment.get("amount"))
    if value is None:
        problems.append("сумма платежа не читается")
    elif (value, currency) != (expected.amount, CURRENCY):
        problems.append(f"сумма платежа {_sum(value, currency)} вместо {_sum(expected.amount)}")
    description = payment.get("description")
    if not isinstance(description, str) or expected.mandate_id not in description:
        problems.append(f"в описании платежа нет кода поручения {expected.mandate_id}")
    kassa = expected.kassa
    if kassa is None:
        return problems
    recipient = payment.get("recipient")
    account = recipient.get("account_id") if isinstance(recipient, Mapping) else None
    if kassa.account_id and account is not None and str(account) != kassa.account_id:
        problems.append(f"платёж магазина {_id(account)}, а журнал ведёт кассу {kassa.account_id}")
    test = payment.get("test")
    if kassa.test is not None and isinstance(test, bool) and test != kassa.test:
        problems.append("платёж тестовый, а касса боевая" if test else "платёж боевой, а касса тестовая")
    return problems


def _reported(item: object, wants: Sequence[Line]) -> Line | None:
    """Позиция из ответа кассы. Признака и предмета расчёта касса может не прислать — тогда сверять
    нечего, и они берутся из позиции поручения с тем же названием."""
    if not isinstance(item, Mapping):
        return None
    want = next((line for line in wants if line.description == item.get("description")), None)
    if want is None:
        return Line.of(item)
    return Line.of({"payment_mode": want.payment_mode, "payment_subject": want.payment_subject} | dict(item))


def _line_problems(expected: Expected, items: object) -> list[str]:
    lines = [_reported(item, expected.lines) for item in items] if isinstance(items, list) else []
    if not lines:
        return ["в чеке нет позиций"]
    got = [line for line in lines if line is not None]
    if len(got) != len(lines):
        return ["позицию чека не прочитать"]
    missing = list((Counter(expected.lines) - Counter(got)).elements())
    extra = list((Counter(got) - Counter(expected.lines)).elements())
    problems: list[str] = []
    for want in missing:
        pair = next((line for line in extra if line.description == want.description), None)
        if pair is None:
            problems.append(f"в чеке нет позиции «{want.description}»")
            continue
        extra.remove(pair)
        problems.append(f"позиция «{want.description}»: " + ", ".join(want.differences(pair)))
    problems += [f"в чеке лишняя позиция «{_shown(line.description)}»" for line in extra]
    total = sum((line.total for line in got if line.currency == CURRENCY), Decimal(0))
    if total != expected.amount:
        problems.append(f"сумма позиций чека {_sum(total)} вместо {_sum(expected.amount)}")
    return problems


def _settlement_problems(expected: Expected, settlements: object) -> list[str]:
    rows = settlements if isinstance(settlements, list) else []
    paid = [_money(row.get("amount")) if isinstance(row, Mapping) else (None, None) for row in rows]
    if not rows or any(value is None or currency != CURRENCY for value, currency in paid):
        return ["оплата в чеке (settlements) не читается"]
    problems: list[str] = []
    kinds = sorted({_shown(row.get("type")) for row in rows if isinstance(row, Mapping)})
    if kinds != [CASHLESS]:
        problems.append(f"оплата в чеке — {', '.join(kinds)}, а не безналичная ({CASHLESS})")
    total = sum((value for value, _ in paid if value is not None), Decimal(0))
    if total != expected.amount:
        problems.append(f"оплата в чеке {_sum(total)} вместо {_sum(expected.amount)}")
    return problems


def receipt_problems(expected: Expected, receipt: Mapping[str, Any]) -> list[str]:
    """Чем чек прихода из `get_receipts` расходится с поручением; пустой список — совпадает."""
    problems: list[str] = []
    if receipt.get("type") != PAYMENT_RECEIPT:
        problems.append(f"вид чека «{_shown(receipt.get('type'))}» вместо прихода")
    if str(receipt.get("payment_id")) != expected.payment_id:
        problems.append(f"чек по платежу {_id(receipt.get('payment_id'))}, а не {expected.payment_id}")
    problems += _line_problems(expected, receipt.get("items"))
    tax = receipt.get("tax_system_code")
    if tax is not None and expected.tax_system_code is not None and _decimal(tax) != expected.tax_system_code:
        problems.append(f"система налогообложения {_shown(tax)} вместо {expected.tax_system_code}")
    if "settlements" in receipt:
        problems += _settlement_problems(expected, receipt.get("settlements"))
    return problems


def payment_receipt(expected: Expected, receipts: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Чек прихода по платежу из списка `get_receipts`: совпадающий с поручением, иначе первый; None — нет.

    Чеков прихода по платежу может быть два: второй — «Полный расчёт» после передачи товара. Сверке
    нужен первый, тот, что ЮKassa выбила при оплате, поэтому сначала ищется совпадающий.
    """
    found = [row for row in receipts if row.get("type") == PAYMENT_RECEIPT]
    matching = (row for row in found if not receipt_problems(expected, row))
    return next(matching, found[0] if found else None)


def summary(problems: Sequence[str]) -> str:
    """Расхождения для владельца: первые `MAX_SHOWN` через точку с запятой, остальные — числом."""
    shown = "; ".join(problems[:MAX_SHOWN])
    rest = len(problems) - MAX_SHOWN
    return f"{shown}; и ещё {rest}" if rest > 0 else shown


def read_payment(caller: Caller, payment_id: str) -> Mapping[str, Any] | None:
    """Платёж из `get_payment`; None — прочитать не удалось."""
    outcome = caller.call("get_payment", {"id": payment_id})
    result = outcome.result
    return result if outcome.ok and result is not None and "status" in result else None


def read_receipts(caller: Caller, payment_id: str) -> list[Mapping[str, Any]] | None:
    """Чеки платежа из `get_receipts`; None — прочитать не удалось, пустой список — чеков пока нет."""
    outcome = caller.call("get_receipts", {"payment_id": payment_id})
    if not outcome.ok or outcome.result is None:
        return None
    items = outcome.result.get("items")
    return [row for row in items if isinstance(row, Mapping)] if isinstance(items, list) else []

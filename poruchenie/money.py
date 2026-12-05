"""Деньги до копейки.

Суммы — только `Decimal`, в рублях, ровно два знака после точки. `float` в денежный путь
не пускаем: 0.1 + 0.2 в нём не равно 0.3. Строки для ЮKassa — вида "1234.50".
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

CURRENCY = "RUB"
KOPECK = Decimal("0.01")
NBSP = "\u00a0"  # неразрывный пробел: «2 990 ₽» не разорвётся на строки
ZERO = Decimal("0.00")
MAX_DIGITS_BEFORE_POINT = 12  # триллион рублей — заведомо больше любого заказа


class MoneyError(ValueError):
    """Сумма не годится для денежного пути: не число, дробь мельче копейки, минус и т. п."""


def parse_amount(value: str | int | Decimal, *, allow_zero: bool = False) -> Decimal:
    """Строгий разбор суммы: не больше двух знаков после точки, без float, без минуса."""
    if isinstance(value, bool) or not isinstance(value, str | int | Decimal):
        raise MoneyError(f"сумма должна быть строкой, целым или Decimal, а не {type(value).__name__}")
    try:
        amount = Decimal(value.strip()) if isinstance(value, str) else Decimal(value)
    except InvalidOperation as exc:
        raise MoneyError(f"не число: {value!r}") from exc
    if not amount.is_finite():
        raise MoneyError(f"сумма должна быть конечной: {value!r}")
    if amount.adjusted() >= MAX_DIGITS_BEFORE_POINT:
        raise MoneyError(f"сумма слишком велика: {value!r}")
    if amount != amount.quantize(KOPECK):
        raise MoneyError(f"дробь мельче копейки: {value!r}")
    if amount < 0 or (amount == 0 and not allow_zero):
        raise MoneyError(f"сумма должна быть больше нуля: {value!r}")
    return amount.quantize(KOPECK)


def display_rub(amount: Decimal) -> str:
    """Сумма для человека: «2 990 ₽», «3 340,50 ₽» — разряды через неразрывный пробел, копейки через запятую.

    Для ЮKassa и подписи — `format_amount`; эта строка только для глаз покупателя и владельца.
    """
    whole, _, kopecks = format_amount(amount).partition(".")
    sign, digits = ("-", whole[1:]) if whole.startswith("-") else ("", whole)
    groups = [digits[max(0, end - 3) : end] for end in range(len(digits), 0, -3)][::-1]
    tail = f",{kopecks}" if kopecks != "00" else ""
    return f"{sign}{NBSP.join(groups)}{tail}{NBSP}₽"


def format_amount(amount: Decimal) -> str:
    """Строка для ЮKassa и для подписи: два знака после точки, без экспоненты."""
    if amount != amount.quantize(KOPECK):
        raise MoneyError(f"дробь мельче копейки: {amount}")
    return f"{amount.quantize(KOPECK):f}"


def percent_of(amount: Decimal, percent: Decimal) -> Decimal:
    """Процент от суммы с округлением половины вверх, как в чеке."""
    return (amount * percent / Decimal(100)).quantize(KOPECK, rounding=ROUND_HALF_UP)


def allocate(total: Decimal, weights: list[Decimal]) -> list[Decimal]:
    """Делит сумму пропорционально весам методом наибольших остатков.

    Сумма долей равна `total` до копейки — так скидка раскладывается по позициям чека 54-ФЗ.
    """
    if not weights:
        raise MoneyError("нечего делить: пустой список весов")
    if any(w < 0 for w in weights) or sum(weights) <= 0:
        raise MoneyError("веса должны быть неотрицательными и не все нулевыми")
    cents = int((total / KOPECK).to_integral_value())
    if Decimal(cents) * KOPECK != total:
        raise MoneyError(f"дробь мельче копейки: {total}")
    weight_sum = sum(weights)
    raw = [Decimal(cents) * w / weight_sum for w in weights]
    shares = [int(r) for r in raw]  # отбрасываем дробную часть: r >= 0
    leftover = cents - sum(shares)
    by_remainder = sorted(range(len(raw)), key=lambda i: (raw[i] - shares[i], -i), reverse=True)
    for i in by_remainder[:leftover]:
        shares[i] += 1
    return [Decimal(s) * KOPECK for s in shares]

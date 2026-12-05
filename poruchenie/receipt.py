"""Чек для платежа и возврата: позиции собирает код, их сумма равна сумме платежа до копейки.

ЮKassa отклоняет платёж, если позиции чека не дают его сумму, поэтому чек строится из той же
посчитанной корзины, что и поручение, и сверяется до вызова MCP. Отдельного чека сервер MCP
не выдаёт, чек бывает только внутри платежа, счёта или возврата. По умолчанию покупатель
получает товар в момент оплаты, признак расчёта — полный расчёт.

В чеке ЮKassa `amount` позиции — цена за единицу. Если скидка не делится на количество
без остатка, позиция делится на две с ценами, которые отличаются на копейку.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

from poruchenie.canonical import JsonValue
from poruchenie.mandate import describe
from poruchenie.money import CURRENCY, KOPECK, ZERO, format_amount
from poruchenie.pricing import PricedCart, PricedLine
from poruchenie.shop import Shop

MAX_ITEMS = 100
ITEM_DESCRIPTION_LIMIT = 128
EMAIL_LIMIT = 254
VAT_CODES = range(1, 13)
TAX_SYSTEM_CODES = range(1, 7)
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
PHONE = re.compile(r"\d{11,15}")  # E.164 без плюса, например 79000000000

Handover = Literal["at_payment", "later"]
PAYMENT_MODE: dict[Handover, str] = {"at_payment": "full_payment", "later": "full_prepayment"}


class ReceiptError(ValueError):
    """Чек собрать нельзя; `code` — машинный код, `detail` — понятное объяснение."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class Customer:
    """Куда ЮKassa отправит чек: почта или телефон покупателя."""

    email: str | None = None
    phone: str | None = None

    def to_json(self) -> dict[str, JsonValue]:
        if not self.email and not self.phone:
            raise ReceiptError("NO_CONTACT", "для чека нужна почта или телефон покупателя")
        out: dict[str, JsonValue] = {}
        if self.email:
            if len(self.email) > EMAIL_LIMIT or not EMAIL.fullmatch(self.email):
                raise ReceiptError("BAD_EMAIL", "почта для чека записана с ошибкой")
            out["email"] = self.email
        if self.phone:
            if not PHONE.fullmatch(self.phone):
                raise ReceiptError("BAD_PHONE", "телефон для чека нужен цифрами, например 79000000000")
            out["phone"] = self.phone
        return out


def _money(value: Decimal) -> dict[str, JsonValue]:
    return {"value": format_amount(value), "currency": CURRENCY}


def _title(text: str) -> str:
    return text if len(text) <= ITEM_DESCRIPTION_LIMIT else text[: ITEM_DESCRIPTION_LIMIT - 1] + "…"


def _item(
    title: str, qty: int, unit: Decimal, *, vat_code: int, subject: str, mode: str
) -> dict[str, JsonValue]:
    if unit <= ZERO:
        raise ReceiptError("ZERO_PRICE", f"«{title}»: цена позиции в чеке должна быть больше нуля")
    if vat_code not in VAT_CODES:
        raise ReceiptError("BAD_VAT", f"«{title}»: ставка НДС {vat_code} вне справочника 1–12")
    return {
        "description": _title(title),
        "quantity": qty,
        "amount": _money(unit),
        "vat_code": vat_code,
        "payment_mode": mode,
        "payment_subject": subject,
        "measure": "piece",
    }


def _line_items(line: PricedLine, mode: str) -> list[dict[str, JsonValue]]:
    """Позиция корзины → одна или две позиции чека; сумма цен × количество равна `line.net`."""
    unit = (line.net / line.qty).quantize(KOPECK, rounding=ROUND_DOWN)
    extra = int((line.net - unit * line.qty) / KOPECK)  # 0 ≤ extra < qty
    parts = [(line.qty - extra, unit), (extra, unit + KOPECK)]
    return [
        _item(line.title, qty, price, vat_code=line.vat_code, subject=line.kind, mode=mode)
        for qty, price in parts
        if qty
    ]


def receipt_items(
    cart: PricedCart,
    *,
    handover: Handover = "at_payment",
    only_skus: Collection[str] | None = None,
    with_delivery: bool = True,
) -> list[dict[str, JsonValue]]:
    """Позиции чека по корзине. `only_skus` и `with_delivery` нужны для частичного возврата."""
    mode = PAYMENT_MODE[handover]
    lines = [line for line in cart.lines if only_skus is None or line.sku in only_skus]
    if only_skus is not None and {line.sku for line in lines} != set(only_skus):
        raise ReceiptError("UNKNOWN_SKU", "в заказе нет части позиций, указанных для чека")
    items = [item for line in lines for item in _line_items(line, mode)]
    if with_delivery and cart.delivery is not None:
        delivery = cart.delivery
        items.append(
            _item(delivery.title, 1, delivery.price, vat_code=delivery.vat_code, subject="service", mode=mode)
        )
    if not items:
        raise ReceiptError("EMPTY", "в чеке нет ни одной позиции")
    if len(items) > MAX_ITEMS:
        raise ReceiptError("TOO_MANY_ITEMS", f"в чеке ЮKassa не больше {MAX_ITEMS} позиций")
    return items


def build_receipt(
    cart: PricedCart,
    customer: Customer,
    *,
    tax_system_code: int,
    handover: Handover = "at_payment",
    only_skus: Collection[str] | None = None,
    with_delivery: bool = True,
) -> dict[str, JsonValue]:
    """Объект `receipt` для create_payment, create_invoice и create_refund."""
    if tax_system_code not in TAX_SYSTEM_CODES:
        raise ReceiptError("BAD_TAX_SYSTEM", f"система налогообложения {tax_system_code} вне справочника 1–6")
    items: list[JsonValue] = list(
        receipt_items(cart, handover=handover, only_skus=only_skus, with_delivery=with_delivery)
    )
    return {
        "customer": customer.to_json(),
        "items": items,
        "tax_system_code": tax_system_code,
        "internet": True,
    }


def receipt_total(receipt: Mapping[str, Any]) -> Decimal:
    """Сумма чека так, как её посчитает ЮKassa: цена × количество по всем позициям."""
    return sum(
        (Decimal(item["amount"]["value"]) * Decimal(item["quantity"]) for item in receipt["items"]),
        start=ZERO,
    )


def assert_receipt_matches(receipt: Mapping[str, Any], amount: Decimal) -> None:
    """Сверка до вызова MCP: позиции чека дают ровно сумму платежа или возврата."""
    total = receipt_total(receipt)
    if total != amount:
        raise ReceiptError(
            "RECEIPT_SUM",
            f"позиции чека дают {format_amount(total)}, а сумма — {format_amount(amount)}",
        )


def payment_arguments(
    mandate_id: str,
    cart: PricedCart,
    customer: Customer,
    shop: Shop,
    *,
    handover: Handover = "at_payment",
    save_payment_method: bool = False,
    description: str | None = None,
) -> dict[str, JsonValue]:
    """Аргументы create_payment: сумма из корзины, код поручения в описании, чек со сверкой.

    `description` — описание из подписанного поручения (с ним в описании и срок получения);
    без него описание собирается из кода поручения и корзины.
    """
    if description is not None and not description.startswith(f"Поручение {mandate_id}"):
        raise ValueError("описание платежа начинается с кода поручения: по нему шлюз ищет платёж")
    receipt = build_receipt(cart, customer, tax_system_code=shop.seller.tax_system_code, handover=handover)
    assert_receipt_matches(receipt, cart.total)
    args: dict[str, JsonValue] = {
        "amount": _money(cart.total),
        "description": description or describe(mandate_id, cart),
        "receipt": receipt,
    }
    if save_payment_method:
        args["save_payment_method"] = "required"
    if shop.mcp.gateway_id:
        args["gateway_id"] = shop.mcp.gateway_id  # субаккаунт: обязателен, если их у магазина несколько
    return args

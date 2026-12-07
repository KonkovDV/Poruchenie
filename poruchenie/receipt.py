"""Чек для платежа и возврата: позиции собирает код, их сумма равна сумме платежа до копейки.

ЮKassa отклоняет платёж, если позиции чека не дают его сумму, поэтому чек строится из той же
посчитанной корзины, что и поручение, и сверяется до вызова кассы.

Признак способа расчёта (54-ФЗ, тег 1214) следует из того, когда покупатель получает товар. Заказ
из переписки — это доставка или самовывоз, товар передаётся позже оплаты. Поэтому первый чек —
«Предоплата 100 %» (`full_prepayment`). После передачи товара магазин выбивает второй чек «Полный
расчёт» с зачётом предоплаты (`settlement_receipt`, запрос `POST /v3/receipts` в API ЮKassa: у
сервера MCP такого инструмента нет). «Полный расчёт» в первом чеке — только если товар у покупателя
в момент оплаты (`handover="at_payment"`).

В чеке ЮKassa `amount` позиции — цена за единицу. Если скидка не делится на количество
без остатка, позиция делится на две с ценами, которые отличаются на копейку.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

from poruchenie.canonical import JsonValue
from poruchenie.mandate import describe
from poruchenie.money import CURRENCY, KOPECK, ZERO, format_amount
from poruchenie.pricing import Fulfillment, PricedCart, PricedLine
from poruchenie.shop import Shop

MAX_ITEMS = 100
ITEM_DESCRIPTION_LIMIT = 128
EMAIL_LIMIT = 254
VAT_CODES = range(1, 13)
TAX_SYSTEM_CODES = range(1, 7)
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
PHONE = re.compile(r"\d{11,15}")  # E.164 без плюса, например 79000000000

# at_payment — товар у покупателя в момент расчёта или уже передан; later — передаётся после оплаты.
Handover = Literal["at_payment", "later"]
PAYMENT_MODE: dict[Handover, str] = {"at_payment": "full_payment", "later": "full_prepayment"}
# Доставка и самовывоз: товар получают после оплаты, поэтому первый чек — предоплата.
HANDOVER: dict[Fulfillment, Handover] = {"delivery": "later", "pickup": "later"}
# Чек предоплаты несёт расчётную ставку НДС, чек полного расчёта — обычную (54-ФЗ, тег 1199;
# коды ЮKassa): 10% → 10/110, 20% → 20/120, 5% → 5/105, 7% → 7/107, 22% → 22/122. «Без НДС» и 0% — те же.
PREPAID_VAT: dict[int, int] = {3: 5, 4: 6, 7: 9, 8: 10, 11: 12}
SETTLED_VAT: dict[int, int] = {calculated: rate for rate, calculated in PREPAID_VAT.items()}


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
    if mode == PAYMENT_MODE["later"]:
        vat_code = PREPAID_VAT.get(vat_code, vat_code)
    elif mode == PAYMENT_MODE["at_payment"]:
        vat_code = SETTLED_VAT.get(vat_code, vat_code)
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


def handover_of(cart: PricedCart) -> Handover:
    """Когда покупатель получает товар этого заказа: от этого зависит признак расчёта в чеке."""
    return HANDOVER[cart.fulfillment]


def receipt_items(
    cart: PricedCart,
    *,
    handover: Handover | None = None,
    only_skus: Collection[str] | None = None,
    with_delivery: bool = True,
) -> list[dict[str, JsonValue]]:
    """Позиции чека по корзине. `only_skus` и `with_delivery` нужны для частичного возврата.

    Без `handover` признак расчёта берётся из способа получения (`handover_of`).
    """
    mode = PAYMENT_MODE[handover or handover_of(cart)]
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
    handover: Handover | None = None,
    only_skus: Collection[str] | None = None,
    with_delivery: bool = True,
) -> dict[str, JsonValue]:
    """Объект `receipt` для create_payment, create_invoice и create_refund."""
    _check_tax_system(tax_system_code)
    items: list[JsonValue] = list(
        receipt_items(cart, handover=handover, only_skus=only_skus, with_delivery=with_delivery)
    )
    return {
        "customer": customer.to_json(),
        "items": items,
        "tax_system_code": tax_system_code,
        "internet": True,
    }


def _check_tax_system(code: int) -> None:
    if code not in TAX_SYSTEM_CODES:
        raise ReceiptError("BAD_TAX_SYSTEM", f"система налогообложения {code} вне справочника 1–6")


def settlement_receipt(
    payment_id: str,
    first_items: Sequence[Mapping[str, Any]],
    customer: Customer,
    *,
    tax_system_code: int,
) -> dict[str, JsonValue]:
    """Второй чек «Полный расчёт» после передачи товара: тело запроса `POST /v3/receipts`.

    `first_items` — позиции первого чека (предоплата): из корзины (`receipt_items`) или из ответа
    `get_receipts`. Позиции те же, признак — `full_payment`; оплата — зачёт предоплаты на сумму позиций
    (`settlements`). Позиции без предоплаты — отказ: такой чек второго не требует.
    """
    if not payment_id:
        raise ReceiptError("NO_PAYMENT", "второй чек привязывается к платежу: нужен его номер")
    _check_tax_system(tax_system_code)
    if not first_items:
        raise ReceiptError("EMPTY", "в первом чеке нет позиций")
    if any(item.get("payment_mode") != PAYMENT_MODE["later"] for item in first_items):
        raise ReceiptError("NOT_PREPAID", "в первом чеке не предоплата: второй чек не нужен")
    items: list[JsonValue] = []
    for item in first_items:
        unit = Decimal(str(item["amount"]["value"]))
        qty = Decimal(str(item["quantity"]))
        line = _item(
            str(item["description"]),
            int(qty) if qty == qty.to_integral_value() else 0,
            unit,
            vat_code=int(item["vat_code"]),
            subject=str(item["payment_subject"]),
            mode=PAYMENT_MODE["at_payment"],
        )
        if not line["quantity"]:
            raise ReceiptError("BAD_QUANTITY", f"«{item['description']}»: количество не целое")
        items.append(line)
    total = sum((Decimal(str(i["amount"]["value"])) * Decimal(str(i["quantity"])) for i in first_items), ZERO)
    body: dict[str, JsonValue] = {
        "type": "payment",
        "payment_id": payment_id,
        "customer": customer.to_json(),
        "items": items,
        "settlements": [{"type": "prepayment", "amount": _money(total)}],
        "tax_system_code": tax_system_code,
        "send": True,
    }
    assert_receipt_matches(body, total)
    return body


# «Чеки от ЮKassa» (провайдеры в `GET /me` → `fiscalization.provider`), а не своя онлайн-касса магазина:
# такой чек уходит только на почту и не длиннее 80 позиций.
YOO_RECEIPTS = frozenset({"avanpost", "yoo_receipt"})
YOO_RECEIPTS_MAX_ITEMS = 80


def email_only(account: Mapping[str, Any]) -> bool:
    """Чеки магазина отправляют «Чеки от ЮKassa»: телефона покупателя для чека мало, нужна почта."""
    settings = account.get("fiscalization")
    return isinstance(settings, Mapping) and settings.get("provider") in YOO_RECEIPTS


def closes_prepayment(receipt: Mapping[str, Any]) -> bool:
    """Чек зачитывает предоплату (`settlements[].type == "prepayment"`) — это второй чек.

    Поле `settlements` есть у любого чека ЮKassa: у первого там `cashless`, оплата картой. Поэтому
    «у чека есть settlements» — ещё не второй чек.
    """
    rows = receipt.get("settlements")
    return isinstance(rows, list) and any(
        isinstance(row, Mapping) and row.get("type") == "prepayment" for row in rows
    )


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
    handover: Handover | None = None,
    save_payment_method: bool = False,
    description: str | None = None,
) -> dict[str, JsonValue]:
    """Аргументы create_payment: сумма из корзины, код поручения в описании, чек со сверкой.

    `description` — описание из подписанного поручения (с ним в описании и срок получения);
    без него описание собирается из кода поручения и корзины. Признак расчёта в чеке — по способу
    получения: доставка и самовывоз дают предоплату (`handover_of`).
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

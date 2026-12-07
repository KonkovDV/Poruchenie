"""Корзину считает код, а не модель.

Цены берутся только из каталога магазина, количество — из выбора покупателя, скидка —
только по промокоду из правил магазина. Цифры из реплик покупателя или ответа модели
в расчёт не попадают: на вход приходят артикул и количество, больше ничего.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast, get_args

from poruchenie.canonical import JsonValue
from poruchenie.money import CURRENCY, ZERO, allocate, display_rub, format_amount, percent_of
from poruchenie.shop import Kind, Promo, Shop


class PricingError(ValueError):
    """Корзину нельзя посчитать; `code` — машинный код, `detail` — что сказать покупателю."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class CartItem:
    sku: str
    qty: int


@dataclass(frozen=True)
class PricedLine:
    sku: str
    title: str
    unit_price: Decimal
    qty: int
    amount: Decimal  # unit_price × qty
    discount: Decimal  # доля скидки на позицию, метод наибольших остатков
    kind: Kind
    vat_code: int

    @property
    def net(self) -> Decimal:
        return self.amount - self.discount


@dataclass(frozen=True)
class PricedDelivery:
    title: str
    price: Decimal
    vat_code: int


Fulfillment = Literal["delivery", "pickup"]


@dataclass(frozen=True)
class PricedCart:
    shop_id: str
    fulfillment: Fulfillment
    lines: tuple[PricedLine, ...]
    promo: Promo | None
    delivery: PricedDelivery | None
    goods_total: Decimal
    discount_total: Decimal
    total: Decimal

    def to_document(self) -> dict[str, JsonValue]:
        """Часть поручения о деньгах: позиции, скидка, доставка, итог — строками."""
        return {
            "currency": CURRENCY,
            "fulfillment": self.fulfillment,
            "items": [
                {
                    "sku": line.sku,
                    "title": line.title,
                    "qty": line.qty,
                    "unit_price": format_amount(line.unit_price),
                    "amount": format_amount(line.amount),
                    "discount": format_amount(line.discount),
                    "kind": line.kind,
                    "vat_code": line.vat_code,
                }
                for line in self.lines
            ],
            "promo": None
            if self.promo is None
            else {"code": self.promo.code, "percent": str(self.promo.percent)},
            "delivery": None
            if self.delivery is None
            else {
                "title": self.delivery.title,
                "price": format_amount(self.delivery.price),
                "vat_code": self.delivery.vat_code,
            },
            "total": format_amount(self.total),
        }


def _merge(items: list[CartItem]) -> list[CartItem]:
    """Один артикул — одна позиция: повторы складываются, порядок первого появления сохраняется."""
    merged: dict[str, int] = {}
    for item in items:
        merged[item.sku] = merged.get(item.sku, 0) + item.qty
    return [CartItem(sku, qty) for sku, qty in merged.items()]


def price_cart(
    shop: Shop, items: list[CartItem], promo_code: str | None = None, *, delivery: bool = True
) -> PricedCart:
    if not items:
        raise PricingError("EMPTY_CART", "в корзине пока ничего нет")
    policy = shop.policy
    lines_raw = []
    for item in _merge(items):
        product = shop.product(item.sku)
        if product is None:
            raise PricingError("UNKNOWN_SKU", f"товара «{item.sku}» нет в каталоге")
        if not 1 <= item.qty <= policy.max_qty_per_item:
            raise PricingError("BAD_QTY", f"«{product.title}»: можно от 1 до {policy.max_qty_per_item} шт.")
        if product.stock is not None and item.qty > product.stock:
            raise PricingError("OUT_OF_STOCK", f"«{product.title}»: в наличии {product.stock} шт.")
        lines_raw.append((product, item.qty, product.price * item.qty))

    goods_total = sum((amount for _, _, amount in lines_raw), start=ZERO)
    promo = None
    discount_total = ZERO
    if promo_code:
        promo = policy.promos.get(promo_code.strip().upper())
        if promo is None:
            raise PricingError("PROMO_UNKNOWN", f"промокода «{promo_code}» нет")
        if Decimal(1) - promo.percent / Decimal(100) < policy.price_floor_ratio:
            raise PricingError("BELOW_FLOOR", "скидка больше, чем разрешают правила магазина")
        discount_total = percent_of(goods_total, promo.percent)

    shares = allocate(discount_total, [amount for _, _, amount in lines_raw]) if discount_total else None
    lines = tuple(
        PricedLine(
            sku=product.sku,
            title=product.title,
            unit_price=product.price,
            qty=qty,
            amount=amount,
            discount=shares[i] if shares else ZERO,
            kind=product.kind,
            vat_code=product.vat_code,
        )
        for i, (product, qty, amount) in enumerate(lines_raw)
    )

    priced_delivery = None
    after_discount = goods_total - discount_total
    if delivery:
        # Порог бесплатной доставки — по сумме товаров до скидки: промокод не может поднять итог,
        # опустив заказ ниже порога (скидка 5% с 5 000 ₽ не должна стоить покупателю 350 ₽ доставки).
        free = shop.delivery.free_from is not None and goods_total >= shop.delivery.free_from
        price = ZERO if free else shop.delivery.price
        if price > 0:
            priced_delivery = PricedDelivery(shop.delivery.title, price, shop.delivery.vat_code)
    total = after_discount + (priced_delivery.price if priced_delivery else ZERO)
    if total <= 0:
        raise PricingError("BAD_TOTAL", "итог должен быть больше нуля")
    if total > policy.max_order_total:
        raise PricingError(
            "ORDER_TOO_LARGE", f"заказ больше {display_rub(policy.max_order_total)} оформит менеджер"
        )
    fulfillment: Fulfillment = "delivery" if delivery else "pickup"
    return PricedCart(shop.id, fulfillment, lines, promo, priced_delivery, goods_total, discount_total, total)


def cart_from_document(doc: Mapping[str, Any]) -> PricedCart:
    """Корзина из подписанного поручения — как её видел покупатель, до копейки.

    Нужна после перезапуска: `get_payment` позиций не отдаёт, а возврат по позициям считает
    сумму и чек из корзины. Поручение в журнале — её единственный долговечный источник.
    Итог сверяется: позиции минус скидка плюс доставка должны дать `total` документа.
    """
    try:
        lines = tuple(
            PricedLine(
                sku=str(item["sku"]),
                title=str(item["title"]),
                unit_price=Decimal(str(item["unit_price"])),
                qty=int(item["qty"]),
                amount=Decimal(str(item["amount"])),
                discount=Decimal(str(item["discount"])),
                kind=cast("Kind", _choice(item["kind"], get_args(Kind))),
                vat_code=int(item["vat_code"]),
            )
            for item in doc["items"]
        )
        raw_promo, raw_delivery = doc.get("promo"), doc.get("delivery")
        promo = (
            None if raw_promo is None else Promo(str(raw_promo["code"]), Decimal(str(raw_promo["percent"])))
        )
        delivery = (
            None
            if raw_delivery is None
            else PricedDelivery(
                str(raw_delivery["title"]), Decimal(str(raw_delivery["price"])), int(raw_delivery["vat_code"])
            )
        )
        fulfillment = cast("Fulfillment", _choice(doc["fulfillment"], get_args(Fulfillment)))
        total = Decimal(str(doc["total"]))
        shop_id = str(doc["shop"])
    except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise PricingError("BAD_DOCUMENT", f"корзина в поручении не читается: {exc}") from exc
    goods = sum((line.amount for line in lines), start=ZERO)
    discount = sum((line.discount for line in lines), start=ZERO)
    if not lines or goods - discount + (delivery.price if delivery else ZERO) != total:
        raise PricingError("BAD_DOCUMENT", "в поручении позиции, скидка и доставка не дают итог")
    return PricedCart(shop_id, fulfillment, lines, promo, delivery, goods, discount, total)


def _choice(value: object, allowed: tuple[object, ...]) -> object:
    if value not in allowed:
        raise ValueError(f"значение {value!r} не из {allowed}")
    return value

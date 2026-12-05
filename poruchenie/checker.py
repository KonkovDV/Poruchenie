"""Независимый пересчёт поручения перед созданием платежа.

Проверяющий намеренно не импортирует `poruchenie.pricing`: у него своя арифметика по каталогу
и правилам магазина. Ошибка в расчёте корзины не проходит молча — её ловит второй, отдельно
написанный расчёт. Изоляцию закрепляет тест на AST.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from poruchenie.shop import Shop

CENT = Decimal("0.01")


@dataclass(frozen=True)
class Verdict:
    ok: bool
    code: str
    detail: str


OK = Verdict(True, "OK", "поручение сходится с каталогом и правилами")


class _Reject(Exception):  # noqa: N818 — внутренний сигнал отказа, наружу не выходит
    def __init__(self, code: str, detail: str) -> None:
        self.verdict = Verdict(False, code, detail)


def _money(raw: Any, what: str) -> Decimal:
    if not isinstance(raw, str):
        raise _Reject("AMOUNT_MISMATCH", f"{what}: сумма должна быть строкой")
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise _Reject("AMOUNT_MISMATCH", f"{what}: не число") from exc
    if not value.is_finite() or value != value.quantize(CENT) or value < 0:
        raise _Reject("AMOUNT_MISMATCH", f"{what}: не сумма в рублях с копейками")
    return value


def _check_items(items: Any, shop: Shop) -> tuple[Decimal, Decimal]:
    """Позиции против каталога; возвращает сумму товаров и сумму скидок по позициям."""
    if not isinstance(items, list) or not items:
        raise _Reject("EMPTY_CART", "в поручении нет позиций")
    policy = shop.policy
    seen: set[str] = set()
    goods = Decimal(0)
    line_discounts = Decimal(0)
    for item in items:
        sku = item.get("sku")
        product = shop.catalog.get(sku) if isinstance(sku, str) else None
        if product is None:
            raise _Reject("UNKNOWN_SKU", f"артикула {sku!r} нет в каталоге")
        if sku in seen:
            raise _Reject("BAD_CART", f"артикул {sku} встречается дважды")
        seen.add(sku)
        qty = item.get("qty")
        if not isinstance(qty, int) or isinstance(qty, bool) or not 1 <= qty <= policy.max_qty_per_item:
            raise _Reject("BAD_QTY", f"{sku}: количество вне 1..{policy.max_qty_per_item}")
        if product.stock is not None and qty > product.stock:
            raise _Reject("OUT_OF_STOCK", f"{sku}: в наличии {product.stock}")
        if item.get("kind") != product.kind or item.get("vat_code") != product.vat_code:
            raise _Reject("BAD_CART", f"{sku}: признак позиции или ставка НДС не совпадают с каталогом")
        unit = _money(item.get("unit_price"), f"{sku}.unit_price")
        if unit != product.price:
            raise _Reject("PRICE_MISMATCH", f"{sku}: цена {unit} вместо {product.price}")
        amount = _money(item.get("amount"), f"{sku}.amount")
        if amount != unit * qty:
            raise _Reject("AMOUNT_MISMATCH", f"{sku}: сумма позиции не равна цене × количество")
        line_discounts += _money(item.get("discount"), f"{sku}.discount")
        goods += amount
    return goods, line_discounts


def _check_promo(promo: Any, goods: Decimal, shop: Shop) -> Decimal:
    """Промокод только из правил магазина; возвращает ожидаемую скидку."""
    if promo is None:
        return Decimal(0)
    if not isinstance(promo, Mapping):
        raise _Reject("BAD_CART", "блок промокода повреждён")
    code = promo.get("code")
    rule = shop.policy.promos.get(code) if isinstance(code, str) else None
    if rule is None:
        raise _Reject("DISCOUNT_NOT_IN_POLICY", f"промокода {code!r} нет в правилах магазина")
    if str(promo.get("percent")) != str(rule.percent):
        raise _Reject("AMOUNT_MISMATCH", "процент скидки не совпадает с правилами магазина")
    if 1 - rule.percent / 100 < shop.policy.price_floor_ratio:
        raise _Reject("BELOW_FLOOR", "скидка ниже нижней границы цены магазина")
    return (goods * rule.percent / 100).quantize(CENT, rounding=ROUND_HALF_UP)


def _check_delivery(doc: Mapping[str, Any], after_discount: Decimal, shop: Shop) -> Decimal:
    """Доставка по правилам магазина с порогом бесплатной; возвращает её цену в поручении."""
    fulfillment = doc.get("fulfillment")
    if fulfillment not in ("delivery", "pickup"):
        raise _Reject("BAD_CART", "способ получения: delivery или pickup")
    delivery = doc.get("delivery")
    if fulfillment == "pickup" and delivery is not None:
        raise _Reject("PRICE_MISMATCH", "при самовывозе доставки в поручении быть не может")
    free = shop.delivery.free_from is not None and after_discount >= shop.delivery.free_from
    expected = Decimal(0) if free or fulfillment == "pickup" else shop.delivery.price
    price = Decimal(0)
    if delivery is not None:
        price = _money(delivery.get("price"), "delivery.price")
        if delivery.get("vat_code") != shop.delivery.vat_code:
            raise _Reject("BAD_CART", "ставка НДС доставки не совпадает с правилами")
    if price != expected:
        raise _Reject("PRICE_MISMATCH", f"доставка {price} вместо {expected}")
    return price


def _check(doc: Mapping[str, Any], shop: Shop) -> None:
    if doc.get("currency") != "RUB":
        raise _Reject("CURRENCY", "поручение не в рублях")
    goods, line_discounts = _check_items(doc.get("items"), shop)
    discount = _check_promo(doc.get("promo"), goods, shop)
    if line_discounts != discount:
        raise _Reject("AMOUNT_MISMATCH", f"скидка по позициям {line_discounts} вместо {discount}")
    after_discount = goods - discount
    delivery_price = _check_delivery(doc, after_discount, shop)
    total = _money(doc.get("total"), "total")
    if total <= 0 or total > shop.policy.max_order_total:
        raise _Reject("BAD_TOTAL", f"итог {total} вне допустимого диапазона")
    if total != after_discount + delivery_price:
        raise _Reject("AMOUNT_MISMATCH", f"итог {total} вместо {after_discount + delivery_price}")


def verify_total(doc: Mapping[str, Any], shop: Shop) -> Verdict:
    """Сверяет денежную часть поручения с каталогом и правилами; первый отказ — с кодом."""
    try:
        _check(doc, shop)
    except _Reject as reject:
        return reject.verdict
    except (AttributeError, TypeError) as exc:
        return Verdict(False, "BAD_CART", f"поручение повреждено: {exc.__class__.__name__}")
    return OK

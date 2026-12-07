from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from poruchenie.checker import verify_total
from poruchenie.pricing import CartItem, PricingError, price_cart
from poruchenie.shop import load_shop

FLOWERS = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")


def test_simple_cart_with_paid_delivery() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1)])
    assert cart.goods_total == Decimal("2990.00")
    assert cart.delivery is not None
    assert cart.delivery.price == Decimal("350.00")
    assert cart.total == Decimal("3340.00")


def test_free_delivery_from_threshold() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-15", 1)])
    assert cart.delivery is None
    assert cart.total == Decimal("5490.00")


def test_pickup_has_no_delivery() -> None:
    cart = price_cart(FLOWERS, [CartItem("tulip-15", 1)], delivery=False)
    assert cart.fulfillment == "pickup"
    assert cart.total == Decimal("1890.00")


def test_promo_is_split_across_lines_to_the_kopeck() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1), CartItem("vase-glass", 1)], "первый10")
    assert cart.discount_total == Decimal("388.00")
    assert [line.discount for line in cart.lines] == [Decimal("299.00"), Decimal("89.00")]
    assert cart.total == Decimal("3842.00")


def test_promo_never_raises_the_total_by_dropping_free_delivery() -> None:
    # 5 490 ₽ — доставка бесплатная от 5 000 ₽; скидка 10% опускает товары до 4 941 ₽.
    plain = price_cart(FLOWERS, [CartItem("peony-15", 1)])
    promo = price_cart(FLOWERS, [CartItem("peony-15", 1)], "первый10")
    assert plain.delivery is None and promo.delivery is None
    assert promo.total == Decimal("4941.00") < plain.total


def test_repeated_sku_is_one_line() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1), CartItem("rose-11", 2)])
    assert [(line.sku, line.qty) for line in cart.lines] == [("rose-11", 3)]


@pytest.mark.parametrize(
    ("items", "promo", "code"),
    [
        ([], None, "EMPTY_CART"),
        ([CartItem("rose-999", 1)], None, "UNKNOWN_SKU"),
        ([CartItem("rose-11", 0)], None, "BAD_QTY"),
        ([CartItem("rose-11", 11)], None, "BAD_QTY"),
        ([CartItem("peony-15", 7)], None, "OUT_OF_STOCK"),
        ([CartItem("rose-11", 1)], "ДАРОМ", "PROMO_UNKNOWN"),
        ([CartItem("rose-25", 8)], None, "ORDER_TOO_LARGE"),
    ],
)
def test_pricing_refusals(items: list[CartItem], promo: str | None, code: str) -> None:
    with pytest.raises(PricingError) as err:
        price_cart(FLOWERS, items, promo)
    assert err.value.code == code


SKUS = sorted(FLOWERS.catalog)


@settings(max_examples=300, deadline=None)
@given(
    picks=st.lists(st.tuples(st.sampled_from(SKUS), st.integers(1, 3)), min_size=1, max_size=4),
    promo=st.sampled_from([None, "ПЕРВЫЙ10"]),
    delivery=st.booleans(),
)
def test_property_totals_add_up_and_checker_agrees(
    picks: list[tuple[str, int]], promo: str | None, delivery: bool
) -> None:
    try:
        cart = price_cart(FLOWERS, [CartItem(s, q) for s, q in picks], promo, delivery=delivery)
    except PricingError as err:
        assert err.code in {"OUT_OF_STOCK", "ORDER_TOO_LARGE", "BAD_QTY"}
        return
    lines_net = sum((line.net for line in cart.lines), start=Decimal(0))
    assert sum((line.discount for line in cart.lines), start=Decimal(0)) == cart.discount_total
    assert lines_net + (cart.delivery.price if cart.delivery else 0) == cart.total
    assert cart.total > 0
    assert verify_total(cart.to_document(), FLOWERS).ok

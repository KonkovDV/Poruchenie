from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from poruchenie.pricing import CartItem, PricedCart, PricedLine, price_cart
from poruchenie.receipt import (
    Customer,
    ReceiptError,
    assert_receipt_matches,
    build_receipt,
    payment_arguments,
    receipt_items,
    receipt_total,
)
from poruchenie.shop import load_shop

FLOWERS = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
BUYER = Customer(email="buyer@example.com")


def test_payment_with_delivery() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1), CartItem("card-text", 1)])
    receipt = build_receipt(cart, BUYER, tax_system_code=FLOWERS.seller.tax_system_code)
    items = receipt["items"]
    assert isinstance(items, list)
    assert [i["payment_subject"] for i in items if isinstance(i, dict)] == ["commodity", "service", "service"]
    assert {i["payment_mode"] for i in items if isinstance(i, dict)} == {"full_payment"}
    assert {i["measure"] for i in items if isinstance(i, dict)} == {"piece"}
    assert receipt["internet"] is True
    assert receipt["tax_system_code"] == 2
    assert receipt_total(receipt) == cart.total == Decimal("3490.00")


def test_discount_that_does_not_divide_splits_line_by_one_kopeck() -> None:
    line = PricedLine(
        "vase-glass",
        "Стеклянная ваза",
        Decimal("100.00"),
        3,
        Decimal("300.00"),
        Decimal("0.01"),
        "commodity",
        1,
    )
    total = Decimal("299.99")
    cart = PricedCart("flowers", "pickup", (line,), None, None, Decimal("300.00"), Decimal("0.01"), total)
    items = receipt_items(cart)
    assert [(i["quantity"], i["amount"]) for i in items] == [
        (1, {"value": "99.99", "currency": "RUB"}),
        (2, {"value": "100.00", "currency": "RUB"}),
    ]
    assert receipt_total({"items": items}) == total


def test_prepayment_when_goods_are_handed_over_later() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1)])
    items = receipt_items(cart, handover="later")
    assert {i["payment_mode"] for i in items} == {"full_prepayment"}


def test_partial_refund_receipt_takes_only_named_lines() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1), CartItem("vase-glass", 1)])
    receipt = build_receipt(cart, BUYER, tax_system_code=2, only_skus={"vase-glass"}, with_delivery=False)
    assert receipt_total(receipt) == Decimal("890.00")
    with pytest.raises(ReceiptError) as err:
        receipt_items(cart, only_skus={"peony-7"})
    assert err.value.code == "UNKNOWN_SKU"


@pytest.mark.parametrize(
    ("customer", "code"),
    [
        (Customer(), "NO_CONTACT"),
        (Customer(email="buyer at example.com"), "BAD_EMAIL"),
        (Customer(phone="+7 900 000-00-00"), "BAD_PHONE"),
    ],
)
def test_customer_contact_is_checked(customer: Customer, code: str) -> None:
    with pytest.raises(ReceiptError) as err:
        customer.to_json()
    assert err.value.code == code


def test_phone_alone_is_enough() -> None:
    assert Customer(phone="79000000000").to_json() == {"phone": "79000000000"}


def test_tax_system_outside_reference_is_refused() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1)])
    with pytest.raises(ReceiptError) as err:
        build_receipt(cart, BUYER, tax_system_code=7)
    assert err.value.code == "BAD_TAX_SYSTEM"


def test_receipt_sum_mismatch_is_caught_before_sending() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1)])
    receipt = build_receipt(cart, BUYER, tax_system_code=2)
    with pytest.raises(ReceiptError) as err:
        assert_receipt_matches(receipt, cart.total + Decimal("0.01"))
    assert err.value.code == "RECEIPT_SUM"


def test_more_than_hundred_items_is_refused() -> None:
    line = PricedLine(
        "rose-11", "11 красных роз", Decimal("1.00"), 1, Decimal("1.00"), Decimal(0), "commodity", 1
    )
    total = Decimal("101.00")
    cart = PricedCart("flowers", "pickup", (line,) * 101, None, None, total, Decimal(0), total)
    with pytest.raises(ReceiptError) as err:
        receipt_items(cart)
    assert err.value.code == "TOO_MANY_ITEMS"


def test_payment_arguments_carry_mandate_code_amount_and_receipt() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 2)])
    args = payment_arguments("M-1A2B3C4D5E", cart, BUYER, FLOWERS)
    assert args["amount"] == {"value": "5980.00", "currency": "RUB"}
    description = args["description"]
    assert isinstance(description, str)
    assert description.startswith("Поручение M-1A2B3C4D5E: ")
    assert len(description) <= 128
    receipt = args["receipt"]
    assert isinstance(receipt, dict)
    assert receipt_total(receipt) == cart.total
    assert "save_payment_method" not in args
    assert (
        payment_arguments("M-1A2B3C4D5E", cart, BUYER, FLOWERS, save_payment_method=True)[
            "save_payment_method"
        ]
        == "required"
    )


SKUS = sorted(FLOWERS.catalog)


@settings(max_examples=200, deadline=None)
@given(
    picks=st.dictionaries(
        st.sampled_from(SKUS), st.integers(min_value=1, max_value=5), min_size=1, max_size=5
    ),
    promo=st.sampled_from([None, "ПЕРВЫЙ10"]),
    delivery=st.booleans(),
)
def test_receipt_always_sums_to_cart_total(picks: dict[str, int], promo: str | None, delivery: bool) -> None:
    items = [CartItem(sku, qty) for sku, qty in picks.items()]
    try:
        cart = price_cart(FLOWERS, items, promo, delivery=delivery)
    except ValueError:
        return  # корзину отклонили правила магазина — чек не строится
    lines = receipt_items(cart)
    assert receipt_total({"items": lines}) == cart.total
    assert len(lines) <= 2 * len(cart.lines) + 1
    for item in lines:
        amount = item["amount"]
        assert isinstance(amount, dict)
        assert Decimal(str(amount["value"])) > 0


def test_description_from_the_mandate_must_start_with_its_code() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1)])
    signed = "Поручение M-1A2B3C4D5E, доставка 06.12 до 09:00: Букет из 7 розовых пионов"
    assert (
        payment_arguments("M-1A2B3C4D5E", cart, BUYER, FLOWERS, description=signed)["description"] == signed
    )
    with pytest.raises(ValueError, match="кода поручения"):
        payment_arguments("M-1A2B3C4D5E", cart, BUYER, FLOWERS, description="Букет без кода")


def test_gateway_id_from_the_shop_goes_into_the_payment() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1)])
    assert "gateway_id" not in payment_arguments("M-1A2B3C4D5E", cart, BUYER, FLOWERS)
    split = replace(FLOWERS, mcp=replace(FLOWERS.mcp, gateway_id="gw-0001"))
    assert payment_arguments("M-1A2B3C4D5E", cart, BUYER, split)["gateway_id"] == "gw-0001"

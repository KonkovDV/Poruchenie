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
    handover_of,
    payment_arguments,
    receipt_items,
    receipt_total,
    settlement_receipt,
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
    # Доставка: товар у покупателя позже оплаты — первый чек «Предоплата 100 %».
    assert {i["payment_mode"] for i in items if isinstance(i, dict)} == {"full_prepayment"}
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


@pytest.mark.parametrize("delivery", [True, False])
def test_orders_from_chat_are_prepaid_whether_delivered_or_picked_up(delivery: bool) -> None:
    items = [CartItem("rose-11", 1)]
    cart = (
        price_cart(FLOWERS, items) if delivery else replace(price_cart(FLOWERS, items), fulfillment="pickup")
    )
    assert handover_of(cart) == "later"
    receipt = payment_arguments("M-1A2B3C4D5E", cart, BUYER, FLOWERS)["receipt"]
    assert isinstance(receipt, dict) and isinstance(receipt["items"], list)
    assert {i["payment_mode"] for i in receipt["items"] if isinstance(i, dict)} == {"full_prepayment"}


def test_goods_handed_over_at_payment_keep_full_payment() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1)])
    assert {i["payment_mode"] for i in receipt_items(cart, handover="at_payment")} == {"full_payment"}


def test_second_receipt_offsets_the_prepayment_after_handover() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1), CartItem("card-text", 1)])
    first = receipt_items(cart)
    body = settlement_receipt("pay-1", first, BUYER, tax_system_code=2)
    items = body["items"]
    assert isinstance(items, list)
    assert {i["payment_mode"] for i in items if isinstance(i, dict)} == {"full_payment"}
    assert [(i["description"], i["quantity"], i["amount"]) for i in items if isinstance(i, dict)] == [
        (i["description"], i["quantity"], i["amount"]) for i in first
    ]
    assert body["settlements"] == [{"type": "prepayment", "amount": {"value": "3490.00", "currency": "RUB"}}]
    assert (body["type"], body["payment_id"], body["send"], body["tax_system_code"]) == (
        "payment",
        "pay-1",
        True,
        2,
    )
    assert receipt_total(body) == cart.total


def test_second_receipt_reads_items_as_get_receipts_returns_them() -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 2)])
    listed = [
        {**item, "quantity": float(item["quantity"])} for item in receipt_items(cart)
    ]  # 2.0, как у ЮKassa
    body = settlement_receipt("pay-1", listed, BUYER, tax_system_code=2)
    assert receipt_total(body) == cart.total


@pytest.mark.parametrize(
    ("first", "code"),
    [
        ([], "EMPTY"),
        ("paid in full", "NOT_PREPAID"),
    ],
)
def test_second_receipt_needs_a_prepaid_first_receipt(first: object, code: str) -> None:
    cart = price_cart(FLOWERS, [CartItem("rose-11", 1)])
    items = receipt_items(cart, handover="at_payment") if first == "paid in full" else []
    with pytest.raises(ReceiptError) as err:
        settlement_receipt("pay-1", items, BUYER, tax_system_code=2)
    assert err.value.code == code
    with pytest.raises(ReceiptError) as no_payment:
        settlement_receipt("", receipt_items(cart), BUYER, tax_system_code=2)
    assert no_payment.value.code == "NO_PAYMENT"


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


@pytest.mark.parametrize(("rate", "calculated"), [(11, 12), (3, 5), (7, 9), (8, 10), (4, 6), (1, 1), (2, 2)])
def test_prepayment_receipt_carries_the_calculated_vat_rate_and_settlement_the_plain_one(
    rate: int, calculated: int
) -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1)])
    assert cart.delivery is not None
    cart = replace(
        cart,
        lines=tuple(replace(line, vat_code=rate) for line in cart.lines),
        delivery=replace(cart.delivery, vat_code=rate),
    )
    first = receipt_items(cart)  # доставка: товар передадут после оплаты — предоплата
    assert {(i["payment_mode"], i["vat_code"]) for i in first} == {("full_prepayment", calculated)}
    second = settlement_receipt("pay-1", first, BUYER, tax_system_code=1)["items"]
    assert isinstance(second, list)
    assert {(i["payment_mode"], i["vat_code"]) for i in second if isinstance(i, dict)} == {
        ("full_payment", rate)
    }
    handed = receipt_items(cart, handover="at_payment")  # чек возврата после передачи — обычная ставка
    assert {i["vat_code"] for i in handed} == {rate}

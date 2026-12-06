from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from poruchenie.checker import verify_total
from poruchenie.mandate import MandateError, Receiving, assert_payable, confirm, issue
from poruchenie.pricing import CartItem, price_cart
from poruchenie.shop import load_shop
from poruchenie.signing import SigningKey

FLOWERS = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
KEY = SigningKey.generate()
NOW = datetime(2026, 12, 5, 23, 40, tzinfo=UTC)


def fresh() -> object:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1), CartItem("card-text", 1)])
    return issue(cart, buyer="web:b1", channel="web", key=KEY, now=NOW)


def test_issue_signs_cart_and_puts_code_first_in_description() -> None:
    mandate = fresh()
    assert mandate.status == "issued"
    assert mandate.doc["description"].startswith(f"Поручение {mandate.id}: Букет из 7 розовых пионов и ещё 1")
    assert verify_total(mandate.doc, FLOWERS).ok


def test_confirm_happy_path_then_payable() -> None:
    mandate = fresh()
    confirmed = confirm(
        mandate,
        buyer="web:b1",
        channel="web",
        nonce=mandate.doc["nonce"],
        public_key=KEY.public_b64(),
        now=NOW + timedelta(minutes=2),
    )
    assert confirmed.status == "confirmed"
    assert_payable(confirmed, KEY.public_b64(), now=NOW + timedelta(minutes=3))


def test_stale_confirmation_is_not_payable() -> None:
    mandate = fresh()
    confirmed = confirm(
        mandate,
        buyer="web:b1",
        channel="web",
        nonce=mandate.doc["nonce"],
        public_key=KEY.public_b64(),
        now=NOW,
    )
    with pytest.raises(MandateError, match="STALE"):
        assert_payable(confirmed, KEY.public_b64(), now=NOW + timedelta(minutes=16))


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"buyer": "web:intruder"}, "WRONG_BUYER"),
        ({"channel": "telegram"}, "WRONG_BUYER"),
        ({"nonce": "old-button"}, "BAD_NONCE"),
        ({"now": NOW + timedelta(minutes=15)}, "EXPIRED"),
    ],
)
def test_confirm_refusals(kwargs: dict[str, object], code: str) -> None:
    mandate = fresh()
    args = {
        "buyer": "web:b1",
        "channel": "web",
        "nonce": mandate.doc["nonce"],
        "public_key": KEY.public_b64(),
        "now": NOW,
    }
    args.update(kwargs)
    with pytest.raises(MandateError) as err:
        confirm(mandate, **args)  # type: ignore[arg-type]
    assert err.value.code == code


def test_tampered_total_breaks_signature() -> None:
    mandate = fresh()
    forged = replace(mandate, doc={**mandate.doc, "total": "1.00"})
    with pytest.raises(MandateError) as err:
        confirm(
            forged,
            buyer="web:b1",
            channel="web",
            nonce=mandate.doc["nonce"],
            public_key=KEY.public_b64(),
            now=NOW,
        )
    assert err.value.code == "BAD_SIGNATURE"


def test_unconfirmed_or_reused_mandate_is_not_payable() -> None:
    mandate = fresh()
    with pytest.raises(MandateError, match="NOT_CONFIRMED"):
        assert_payable(mandate, KEY.public_b64(), now=NOW)
    confirmed = confirm(
        mandate,
        buyer="web:b1",
        channel="web",
        nonce=mandate.doc["nonce"],
        public_key=KEY.public_b64(),
        now=NOW,
    )
    with pytest.raises(MandateError, match="NOT_ISSUED"):
        confirm(
            confirmed,
            buyer="web:b1",
            channel="web",
            nonce=mandate.doc["nonce"],
            public_key=KEY.public_b64(),
            now=NOW,
        )


def test_receiving_is_signed_and_its_time_leads_the_payment_description() -> None:
    cart = price_cart(FLOWERS, [CartItem("peony-7", 1)])
    terms = Receiving("delivery", day=date(2026, 12, 6), end=time(9), address="hmac-sha256:" + "ab" * 32)
    mandate = issue(cart, buyer="web:b1", channel="web", key=KEY, now=NOW, receiving=terms)
    assert (
        mandate.doc["description"]
        == f"Поручение {mandate.id}, доставка 06.12 до 09:00: Букет из 7 розовых пионов"
    )
    assert Receiving.from_document(mandate.doc["receiving"]) == terms
    assert verify_total(mandate.doc, FLOWERS).ok
    later = {**mandate.doc["receiving"], "end": "18:00"}
    moved = replace(mandate, doc={**mandate.doc, "receiving": later})
    with pytest.raises(MandateError) as err:
        confirm(
            moved,
            buyer="web:b1",
            channel="web",
            nonce=mandate.doc["nonce"],
            public_key=KEY.public_b64(),
            now=NOW,
        )
    assert err.value.code == "BAD_SIGNATURE"  # срок доставки нельзя переписать после подтверждения


def test_an_exact_time_reads_as_one_moment_not_as_a_window() -> None:
    # «заберу завтра в 10» разбор кладёт как окно 10:00–10:00; «с 10:00 до 10:00» в описании платежа
    # плательщик прочёл бы как ошибку — точное время пишется одним моментом.
    pickup = Receiving("pickup", day=date(2026, 12, 6), start=time(10), end=time(10))
    assert pickup.label() == "самовывоз 06.12 в 10:00"
    window = Receiving("delivery", day=date(2026, 12, 6), start=time(10), end=time(12))
    assert window.label() == "доставка 06.12 с 10:00 до 12:00"


def test_mandate_of_version_one_has_no_receiving() -> None:
    assert Receiving.from_document(None) is None
    assert Receiving.from_document({"way": "teleport"}) is None

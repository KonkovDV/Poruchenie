import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from poruchenie.pii import PiiVault, luhn_ok

MASKED = [
    ("Карта 4111 1111 1111 1111", "Карта [КАРТА]"),
    ("карта 5555-5555-5555-4477, срок 12/27", "карта [КАРТА], срок 12/27"),
    ("4111\u00a01111\u00a01111\u00a01111", "[КАРТА]"),
    ("4111\u202f1111\u202f1111\u202f1111", "[КАРТА]"),  # узкий неразрывный пробел: так пишут телефоны
    ("4111\u20091111\u20091111\u20091111", "[КАРТА]"),  # тонкий пробел
    ("тел. +7\u202f999\u202f000-00-01", "тел. [ТЕЛЕФОН]"),
    ("карта4111111111111111", "карта[КАРТА]"),
    ("13 цифр: 4222222222222", "13 цифр: [КАРТА]"),
    ("19 цифр: 2200 1234 5678 9012 341", "19 цифр: [КАРТА]"),
    ("Amex 3782 822463 10005", "Amex [КАРТА]"),
    ("заказ 12 4111 1111 1111 1111 2 шт", "заказ 12 [КАРТА] 2 шт"),
    ("тел. +7 999 000-00-01", "тел. [ТЕЛЕФОН]"),
    ("8 (999) 000-00-01", "[ТЕЛЕФОН]"),
    ("89990000001, звоните", "[ТЕЛЕФОН], звоните"),
    ("+79990000001", "[ТЕЛЕФОН]"),
    ("+7(999)000-00-01", "[ТЕЛЕФОН]"),
    ("8-999-000-00-01", "[ТЕЛЕФОН]"),
    ("7 999 000 00 01", "[ТЕЛЕФОН]"),
    ("Тел: 8 999 0000001", "Тел: [ТЕЛЕФОН]"),
    ("пишите на ivan.petrov+gift@example.com.", "пишите на [ПОЧТА]."),
    ("89990000001@example.com", "[ПОЧТА]"),
    ("ул. Ленина, д. 5, кв. 12", "[АДРЕС]"),
    ("Доставка: улица 8 Марта 15, кв 3, завтра", "Доставка: [АДРЕС], завтра"),
    ("на ул малая бронная 5 сегодня", "на [АДРЕС] сегодня"),
    ("Ленинский пр-т, 12", "[АДРЕС]"),
    ("проспект Мира 101к2", "[АДРЕС]"),
    ("на Ленинском проспекте 12, подъезд 2, этаж 3", "на [АДРЕС]"),
    ("г. Москва, ул. Ленина, 5-12", "г. Москва, [АДРЕС]"),
    ("д. 7, кв. 3", "[АДРЕС]"),
    (
        "Я Иван, тел. +7 999 000-00-01, почта ivan@example.com, на ул. Ленина, д. 5; "
        "карта 4111 1111 1111 1111",
        "Я Иван, тел. [ТЕЛЕФОН], почта [ПОЧТА], на [АДРЕС]; карта [КАРТА]",
    ),
]

UNCHANGED = [
    "Заказ №12345 на 2990.00 ₽",
    "Номер заказа № 80012345678",
    "заказ #80012345678",
    "Итого 3 490 ₽, доставка 300 ₽",
    "цены 2 990, 3 490 и 12 990 ₽",
    "Букет из 15 роз за 8 990 ₽",
    "Поручение M-3F2A9C1B7D, 2 шт.",
    "Платёж 2f4c8a2b-000f-5000-8000-1e4b5c6d7e8f",
    "id 2f4c8a00-000f-5000-8000-123456789012",
    "Доставим 05.12.2026 к 09:00",
    "Карта 1234 5678 9012 3456 не подошла",
    "ИНН 7707083893, счёт 40702810900000000001",
    "Доставка на дом завтра, 15 роз",
    "ул. Ленина",
    "на улице холодно",
    "50 кв. м",
    "peony-7 × 2, vase-glass × 1",
]


@pytest.mark.parametrize(("text", "expected"), MASKED, ids=[m[0][:24] for m in MASKED])
def test_pii_is_masked(text: str, expected: str) -> None:
    assert PiiVault().mask(text) == expected


@pytest.mark.parametrize("text", UNCHANGED)
def test_orders_prices_and_dates_are_not_pii(text: str) -> None:
    assert PiiVault().mask(text) == text


def test_mask_is_idempotent() -> None:
    vault = PiiVault()
    for text, _ in MASKED:
        once = vault.mask(text)
        assert vault.mask(once) == once


def test_same_value_same_label_new_value_next_number() -> None:
    vault = PiiVault()
    masked = vault.mask(
        "+7 999 000-00-01, или 89990000001, или 8 999 000 00 02; A@example.com, a@example.com",
        buyer=True,
    )
    assert masked == "[ТЕЛЕФОН], или [ТЕЛЕФОН], или [ТЕЛЕФОН-2]; [ПОЧТА], [ПОЧТА]"
    assert vault.reveal("[ТЕЛЕФОН]") == "79990000001"  # формат телефона для чека ЮKassa
    assert vault.values("phone") == ["79990000001", "79990000002"]
    assert vault.reveal("[ПОЧТА]") == "A@example.com"


def test_card_number_is_not_kept_even_locally() -> None:
    vault = PiiVault()
    assert vault.mask("4111 1111 1111 1111") == "[КАРТА]"
    assert vault.saw_card
    assert vault.reveal("[КАРТА]") is None
    assert vault.unmask("[КАРТА]", ("card",)) == "[КАРТА]"


def test_unmask_reveals_only_requested_kinds() -> None:
    vault = PiiVault()
    vault.mask("ivan@example.com, +7 999 000-00-01, ул. Ленина, д. 5")
    text = "[ПОЧТА] [ТЕЛЕФОН] [АДРЕС] [ПОЧТА-9]"
    assert vault.unmask(text, ("email",)) == "ivan@example.com [ТЕЛЕФОН] [АДРЕС] [ПОЧТА-9]"
    assert vault.unmask(text, ("phone", "address")) == "[ПОЧТА] 79990000001 ул. Ленина, д. 5 [ПОЧТА-9]"


def test_luhn() -> None:
    assert luhn_ok("4111111111111111")
    assert luhn_ok("5555555555554477")
    assert not luhn_ok("4111111111111112")


def with_check_digit(body: str) -> str:
    return next(body + d for d in "0123456789" if luhn_ok(body + d))


@given(body=st.text("0123456789", min_size=15, max_size=15), sep=st.sampled_from([" ", "-", "", "\u00a0"]))
def test_any_valid_card_is_masked(body: str, sep: str) -> None:
    number = with_check_digit(body)
    text = "оплачу картой " + sep.join(number[i : i + 4] for i in range(0, 16, 4)) + ", спасибо"
    assert PiiVault().mask(text) == "оплачу картой [КАРТА], спасибо"


# Номер заказа — до девяти цифр. 10 и 12 цифр с верной контрольной суммой — это ИНН, 11 — СНИЛС, и такой
# «номер» маскируется намеренно (см. ниже); номера заказов агента — вида M-7E16D7941E, с ними не совпадают.
@given(
    price=st.integers(min_value=1, max_value=10**9),
    order=st.integers(min_value=0, max_value=10**9 - 1),
    sep=st.sampled_from([" ", "\u00a0", ""]),
)
def test_prices_and_order_numbers_stay(price: int, order: int, sep: str) -> None:
    text = f"Заказ № {order}: итого {price:,} ₽".replace(",", sep)
    assert PiiVault().mask(text) == text


def test_digits_with_a_valid_checksum_are_masked_even_as_an_order_number() -> None:
    """Найдено генератором: верные ИНН физлица и СНИЛС; лучше закрыть лишнее, чем пропустить."""
    assert PiiVault().mask("Заказ № 111300006029: итого 1 ₽") == "Заказ № [ИНН]: итого 1 ₽"
    assert PiiVault().mask("Заказ № 30328569964: итого 1 ₽") == "Заказ № [СНИЛС]: итого 1 ₽"


@pytest.mark.parametrize(
    ("text", "masked"),
    [
        ("доставка, Садовая 5", "доставка, [АДРЕС]"),
        ("Тверская 12", "[АДРЕС]"),
        ("Большая Садовая 10", "[АДРЕС]"),
        ("Ленина 5 кв 12", "[АДРЕС]"),
        ("привезите на Ленина 5, кв 3", "привезите на [АДРЕС]"),
        ("9161234567", "[ТЕЛЕФОН]"),
        ("паспорт 4510 123456", "паспорт [ПАСПОРТ]"),
        ("паспорт: 4510123456", "паспорт: [ПАСПОРТ]"),
        ("ИНН 500100732259", "ИНН [ИНН]"),
        ("СНИЛС 112-233-445 95", "СНИЛС [СНИЛС]"),
    ],
)
def test_audit_formats_are_masked(text: str, masked: str) -> None:
    assert PiiVault().mask(text) == masked


@pytest.mark.parametrize(
    "text", ["Красная 5 роз", "Розовая 5 штук", "Новые 3 тюльпана", "доставка завтра к 9", "ИНН 500100732250"]
)
def test_lookalikes_are_not_masked(text: str) -> None:
    assert PiiVault().mask(text) == text


def test_ten_digit_mobile_becomes_a_receipt_phone() -> None:
    vault = PiiVault()
    vault.mask("мой номер 9161234567", buyer=True)
    assert vault.values("phone") == ["79161234567"]


def test_only_what_the_buyer_wrote_counts_as_the_buyers_contact() -> None:
    """Почту из ответа модели хранилище прячет за меткой, но контактом покупателя она не становится."""
    vault = PiiVault()
    assert vault.mask("Чек пришлю на evil@example.com") == "Чек пришлю на [ПОЧТА]"
    assert vault.values("email") == []
    vault.mask("чек на anna@example.ru", buyer=True)
    assert vault.values("email") == ["anna@example.ru"]
    vault.mask("или на evil@example.com", buyer=True)  # сам покупатель написал — значит, его
    assert vault.values("email") == ["evil@example.com", "anna@example.ru"]


@pytest.mark.parametrize(
    "text",
    [
        "1 " * 2048,  # раньше — больше минуты: окна групп цифр перебирались до конца строки
        "1-" * 2048,
        "4111 " * 800 + "1111",
        "a." * 2048,
        "+7 " * 1365,
    ],
)
def test_hostile_text_is_masked_fast(text: str) -> None:
    """Сообщение длиной в сообщение Telegram (4096 знаков) маскируется быстро: бот не зависает."""
    started = time.perf_counter()
    PiiVault().mask(text, buyer=True)
    assert time.perf_counter() - started < 1.0


def test_card_inside_a_long_run_of_numbers_is_still_found() -> None:
    """Потолок окна не теряет карту: она находится и посреди длинной цепочки чисел."""
    text = "1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 4111 1111 1111 1111 22 23"
    assert "[КАРТА]" in PiiVault().mask(text)

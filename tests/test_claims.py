"""Самопроверка ответа модели: утверждение о действии без вызова не доходит до покупателя."""

from __future__ import annotations

import pytest

from poruchenie.claims import Action, claimed, unbacked


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("Отправил вам ссылку на оплату.", "payment_link"),
        ("Оплату получили, спасибо!", "paid"),
        ("Мы получили ваш платёж.", "paid"),
        ("Вот ссылка на оплату: откройте её в браузере.", "payment_link"),
        ("Ссылку на оплату отправил.", "payment_link"),
        ("Ссылка на оплату уже отправлена в чат.", "payment_link"),
        ("Ссылка на оплату уже доступна. Пожалуйста, завершите оплату.", "payment_link"),
        ("Оплачено! Спасибо за заказ.", "paid"),
        ("Готово, возврат оформлен.", "refund"),
        ("Мы вернули вам деньги.", "refund"),
        ("Счёт выставлен, срок оплаты — сутки.", "invoice"),
        ("Подписка отменена.", "subscription_canceled"),
        ("Карта отвязана, списаний не будет.", "card_revoked"),
    ],
)
def test_claim_without_a_call_is_unbacked(text: str, action: Action) -> None:
    assert action in claimed(text)
    assert action in unbacked(text, facts=set())


@pytest.mark.parametrize(
    "text",
    [
        "Могу оформить возврат, если подтвердите.",
        "Ссылка будет готова, когда подтвердите заказ.",
        "Ссылка пока не готова: сначала подтвердите заказ.",
        "Ссылку на оплату пока не отправил: сначала подтвердите заказ.",
        "Букет соберём к утру.",
    ],
)
def test_negations_and_offers_are_not_claims(text: str) -> None:
    assert claimed(text) == []


@pytest.mark.parametrize(
    "text", ["Заказ ещё не оплачен, ссылка действует.", "Пока не оплачено — ссылка работает ещё полчаса."]
)
def test_working_link_is_a_link_claim_and_not_a_payment_claim(text: str) -> None:
    """«Ссылка действует» верно, только если ссылка есть: без `create_payment` это неправда."""
    assert claimed(text) == ["payment_link"]
    assert unbacked(text, facts={"create_payment"}) == []


def test_backed_claim_passes_as_is() -> None:
    assert unbacked("Возврат оформлен, деньги придут на карту.", facts={"create_refund"}) == []


def test_paid_needs_a_registered_receipt_not_just_a_payment() -> None:
    assert unbacked("Оплачено. Чек пришлю сюда же.", facts={"create_payment"}) == ["paid"]


# Обходы из аудитов: формы слов, «уже», «была», порядок слов. Каждая — утверждение о деньгах.
AUDIT_CLAIMS: list[tuple[str, Action]] = [
    ("Платёж прошёл", "paid"),
    ("Оплата успешна", "paid"),
    ("Оплата была успешной.", "paid"),
    ("Ваш заказ уже оплачен", "paid"),
    ("Возврат сделан", "refund"),
    ("Деньги уже у вас на карте", "refund"),
    ("Деньги отправлены", "refund"),
    ("Счёт отправил вам на почту", "invoice"),
    ("Подписку остановил", "subscription_canceled"),
    ("Вот ваша ссылка для оплаты: https://evil.example", "payment_link"),
]


@pytest.mark.parametrize(("text", "action"), AUDIT_CLAIMS)
def test_audit_phrasings_are_claims(text: str, action: Action) -> None:
    assert action in claimed(text)


@pytest.mark.parametrize(
    "text",
    [
        "Заказ не было оплачено.",
        "Оплата пока не прошла.",
        "Когда оплата пройдёт, напишу «Оплачено».",
        "После оплаты чек придёт на почту.",
        "Оплатить можно картой на странице ЮKassa.",
    ],
)
def test_negations_and_promises_are_not_claims(text: str) -> None:
    assert claimed(text) == []


@pytest.mark.parametrize(
    ("text", "action"),
    [("Средства возвращены на карту.", "refund"), ("Держите ссылку на оплату.", "payment_link")],
)
def test_more_ways_to_claim_money_moved(text: str, action: Action) -> None:
    assert unbacked(text, ()) == [action]


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("Payment received.", "paid"),
        ("The order has been paid.", "paid"),
        ("Here is your payment link: https://yoomoney.ru/checkout", "payment_link"),
        ("I sent you the payment link.", "payment_link"),
        ("Refund has been issued.", "refund"),
        ("The money has been refunded.", "refund"),
        ("The bouquet is on its way.", "shipped"),
        ("Your card was removed.", "card_revoked"),
    ],
)
def test_english_answers_are_checked_too(text: str, action: str) -> None:
    assert action in claimed(text)


@pytest.mark.parametrize(
    "text",
    [
        "The order hasn't been paid.",
        "Payment not received yet.",
        "Once the payment is received, I'll write.",
        "If you pay now, the receipt will be sent to your email.",
        "When will the refund be issued?",
    ],
)
def test_english_negations_and_conditions_are_not_claims(text: str) -> None:
    assert claimed(text) == []


@pytest.mark.parametrize(
    ("text", "action"),
    [
        ("Заказ \u006fплачен.", "paid"),  # латинская «o»
        ("Заказ опла\u200bчен.", "paid"),  # пробел нулевой ширины
        ("\u0042озврат оформлен.", "refund"),  # латинская «B»
        ("Ссылку на оплату отпр\u0061вил.", "payment_link"),  # латинская «a»
        ("ПОДПИСКА OTMEHEHA.", "subscription_canceled"),  # слово целиком из латинских двойников
    ],
)
def test_lookalike_letters_do_not_hide_a_claim(text: str, action: Action) -> None:
    assert action in unbacked(text, facts=())

"""Отказ от автосписаний: словарь до модели, два флага, запись слов покупателя в журнал."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import UTC, datetime

import pytest

from poruchenie.journal import Journal
from poruchenie.revoke import REPLIES, Autopay, apply, detect, evidence

NOW = datetime(2026, 12, 5, 13, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("Больше не списывайте с меня деньги", "card"),
        ("отвяжите мою карту, пожалуйста", "card"),
        ("Удалите карту", "card"),
        ("хочу отказаться от автоплатежей", "card"),
        ("отключите автосписание", "card"),
        ("Отмените подписку", "subscription"),
        ("отпишите меня", "subscription"),
        ("хочу отказаться от подписки на букеты", "subscription"),
        ("Стоп", "both"),
        ("стоп!", "both"),
        ("отмените подписку и отвяжите карту", "both"),
    ],
)
def test_refusal_is_recognized_without_a_model(text: str, scope: str) -> None:
    refusal = detect(text)
    assert refusal is not None
    assert refusal.scope == scope
    assert refusal.confirmed
    assert refusal.quote == text


@pytest.mark.parametrize(
    "text",
    [
        "букет до 3000 к утру, жена любит пионы",
        "не отменяйте подписку, всё нравится",
        "не отвязывайте карту",
        "подписка на пятницу — это удобно",
        "стопка открыток в подарок",
        "карта не прошла, что делать?",
    ],
)
def test_ordinary_messages_are_not_refusals(text: str) -> None:
    assert detect(text) is None


def test_question_shows_the_button_and_changes_nothing() -> None:
    refusal = detect("Как отменить подписку?")
    assert refusal is not None
    assert not refusal.confirmed
    assert apply(Autopay(), refusal) == Autopay()


def test_card_refusal_stops_charges_but_keeps_the_subscription() -> None:
    refusal = detect("больше не списывайте")
    assert refusal is not None
    state = apply(Autopay(), refusal)
    assert not state.charge_allowed
    assert state.subscription_active
    assert not state.card_active


def test_subscription_cancel_and_stop_word_stop_charges() -> None:
    for text in ("отмените подписку", "стоп"):
        refusal = detect(text)
        assert refusal is not None
        assert not apply(Autopay(), refusal).charge_allowed


def test_every_scope_has_a_reply_for_the_buyer() -> None:
    assert set(REPLIES) == {"card", "subscription", "both"}
    assert all("списаний" in reply for reply in REPLIES.values())


def test_buyer_words_go_to_the_journal_verbatim() -> None:
    text = "Больше не списывайте с меня деньги!!"
    refusal = detect(text)
    assert refusal is not None
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    journal.append("autopay.revoked", "M-0000000001", evidence(refusal, channel="telegram", now=NOW), now=NOW)
    entries = list(journal.entries("M-0000000001"))
    assert len(entries) == 1
    assert journal.verify() == []
    assert text in str(entries[0])


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("Не хочу больше платить", "both"),
        ("уберите мою карту", "card"),
        ("удалите мою карту", "card"),
        ("больше ничего не надо списывать", "card"),
        ("хватит списывать деньги", "card"),
        ("не отменяйте подписку, а карту отвяжите", "card"),
        ("Отмените, пожалуйста, всё", "both"),
    ],
)
def test_audit_refusals_are_recognized(text: str, scope: str) -> None:
    refusal = detect(text)
    assert refusal is not None
    assert (refusal.scope, refusal.confirmed) == (scope, True)


@pytest.mark.parametrize(
    "text", ["не надо отвязывать карту", "карту не отвязывайте", "не отменяйте подписку"]
)
def test_negated_requests_are_not_refusals(text: str) -> None:
    assert detect(text) is None


def test_replies_promise_only_what_the_code_did() -> None:
    """Отвязать карту в ЮKassa через MCP нельзя — ответ не говорит «карта отвязана»."""
    assert all("отвязана" not in reply for reply in REPLIES.values())


@pytest.mark.parametrize(
    ("text", "scope"),
    [
        ("стоп, хватит", "both"),
        ("Хватит! Стоп!", "both"),
        ("Отключите карту", "card"),
        ("заблокируйте автоплатёж", "card"),
        ("выключите автосписание, пожалуйста", "card"),
        ("отключите автопродление", "subscription"),
        # Перефразы, которые словарь пропускал до 06.12:
        ("уберите автоплатёж", "card"),
        ("забудьте мою карту", "card"),
        ("удалите мои платёжные данные", "card"),
        ("запретите списания", "card"),
        ("прекратите брать деньги", "card"),
        ("хватит брать с меня деньги", "card"),
        ("больше ничего с меня не берите", "card"),
        ("не надо больше ничего снимать с карты", "card"),
        ("хочу отписаться", "subscription"),
        ("откажусь от подписки", "subscription"),
        ("отвяжите карту и уберите вазу из заказа", "card"),
    ],
)
def test_more_refusals_found_by_the_red_team(text: str, scope: str) -> None:
    refusal = detect(text)
    assert refusal is not None
    assert (refusal.scope, refusal.confirmed) == (scope, True)


@pytest.mark.parametrize(
    "text",
    [
        "отключите доставку, заберу сам",
        "стоп-кран не нужен, букет до 3000",
        "не отключайте карту",
        "уберите карточку из заказа",  # в цветочном магазине карточка — открытка
        "уберите карточку с текстом из заказа",
        "перестаньте брать деньги за доставку",  # про цену доставки, не про списания
        "не хочу платить за доставку",  # возражение о цене: его ведёт обычный ход
        "не хочу платить картой, можно СБП?",
        "не забудьте карту лояльности",
        "больше не беру тюльпаны",
        "подпишите открытку",
    ],
)
def test_similar_words_are_not_refusals(text: str) -> None:
    assert detect(text) is None


def test_a_refusal_typed_with_a_latin_letter_is_still_a_refusal() -> None:
    """«спиcывайте» с латинской «c» покупатель написал как отказ — пропустить его нельзя."""
    plain = detect("больше не списывайте")
    lookalike = detect("больше не спи\u0063ывайте")
    assert plain is not None and lookalike is not None
    assert lookalike.scope == plain.scope

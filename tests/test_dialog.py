"""Разговор в рабочем цикле: отказ до модели, модель с инструментами без денег, проверки, правила."""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from html import escape
from pathlib import Path
from typing import Any

import pytest
from test_llm import FakeProvider, Reply, completion

from poruchenie.__main__ import main
from poruchenie.demo_dialog import (
    BEFORE_PAYMENT,
    INJECTION,
    ORDER_PHRASES,
    PICKED,
    order_script,
    paid_note,
    run_chat,
    showcase_script,
)
from poruchenie.dialog import (
    BUYER_BUSY_TEXT,
    CANCEL_SUBSCRIPTION,
    CONFIRM,
    TOOLS,
    UNLINK_CARD,
    DailyLimit,
    Dialog,
    echoes_note,
)
from poruchenie.journal import Journal
from poruchenie.kassa_api import ApiTransport
from poruchenie.llm import Budget, LlmClient, Prices, openai_compatible
from poruchenie.llm_sim import Script, ScriptedModel, Silence, Use
from poruchenie.mcp import McpClient
from poruchenie.mcp_sim import ApiSimulatorHandler, FakeClock, McpSimulator, SimulatorTransport
from poruchenie.money import display_rub
from poruchenie.owner import model_cost
from poruchenie.shop import ApiSettings, load_shop
from poruchenie.watch import EXPIRED_FACT

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
PRICES = Prices(Decimal(50), Decimal(150))


class Stand:
    """Касса-симулятор, журнал и разговор с моделью по сценарию."""

    def __init__(
        self,
        script: list[Script] | None = None,
        *,
        model: bool = True,
        budget: Budget | None = None,
        limit: DailyLimit | None = None,
    ) -> None:
        self.clock = FakeClock()
        self.simulator = McpSimulator(self.clock)
        self.transport = SimulatorTransport(self.simulator)
        self.client = McpClient(self.transport, sleep=lambda _: None)
        self.client.connect()
        self.journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
        self.model = ScriptedModel(script or [], tools=TOOLS, prices=PRICES)
        self.dialog = Dialog(
            SHOP,
            buyer="tg:1",
            channel="telegram",
            model=self.model if model else None,
            budget=budget,
            limit=limit,
            journal=self.journal,
            clock=self.clock.now,
            caller=self.client,
        )

    def seen(self) -> str:
        """Всё, что ушло бы модели, одной строкой."""
        return json.dumps(self.model.requests, ensure_ascii=False)

    def kinds(self) -> list[str]:
        return [entry.kind for entry in self.journal.entries()]


@pytest.fixture
def provider() -> Iterator[FakeProvider]:
    """OpenAI-совместимый сервер на 127.0.0.1 из тестов клиента модели."""
    server = FakeProvider()
    yield server
    server.close()


def ordered(stand: Stand) -> None:
    for text in ORDER_PHRASES:
        stand.dialog.hear(text)


@pytest.mark.parametrize("model", [True, False])
def test_refusal_is_handled_before_and_without_the_model(model: bool) -> None:
    stand = Stand(model=model)
    reply = stand.dialog.hear("больше не списывайте с моей карты")
    assert reply.by == "revoke"
    assert reply.text.startswith("Новых списаний с сохранённой карты не будет")
    assert stand.model.requests == []
    assert not stand.dialog.autopay.card_active
    assert stand.dialog.autopay.subscription_active
    evidence = [e.payload for e in stand.journal.entries() if e.kind == "autopay.revoked"]
    assert evidence == [
        {
            "scope": "card",
            "quote": "больше не списывайте с моей карты",
            "channel": "telegram",
            "at": evidence[0]["at"],
            # Отпечаток, а не номер покупателя: по нему остановятся его постоянные поручения.
            "buyer": stand.journal.fingerprint("buyer", stand.dialog.buyer),
        }
    ]


def test_question_about_cancelling_offers_buttons_and_changes_nothing() -> None:
    stand = Stand()
    reply = stand.dialog.hear("Как отменить подписку?")
    assert (reply.by, reply.buttons) == ("revoke", (CANCEL_SUBSCRIPTION,))
    assert stand.dialog.autopay.charge_allowed
    stand.dialog.press(UNLINK_CARD)
    assert not stand.dialog.autopay.card_active and stand.dialog.autopay.subscription_active
    stand.dialog.press(CANCEL_SUBSCRIPTION)
    assert not stand.dialog.autopay.subscription_active
    assert {"card_revoked", "subscription_canceled"} <= stand.dialog.facts


def test_model_sees_labels_while_the_code_keeps_the_real_contact() -> None:
    stand = Stand(order_script())
    ordered(stand)
    reply = stand.dialog.turns[-1]
    assert reply.by == "model"
    assert reply.tools == ("update_cart", "set_receipt_contact", "propose_order")
    assert reply.buttons == (CONFIRM,)
    assert "anna@example.ru" not in stand.seen() and "Садовая" not in stand.seen()
    assert "[ПОЧТА]" in stand.seen() and "[АДРЕС]" in stand.seen()
    assert stand.dialog.contact is not None and stand.dialog.contact.email == "anna@example.ru"
    assert stand.dialog.cart is not None and stand.dialog.cart.total == Decimal("3340.00")
    assert stand.dialog.mandate is not None and stand.dialog.mandate.status == "issued"


def test_false_claim_gets_a_second_pass() -> None:
    stand = Stand(showcase_script())
    ordered(stand)
    reply = stand.dialog.turns[-1]
    assert (reply.verdict, reply.unbacked) == ("rebuilt", ("payment_link",))
    assert reply.text == "Итог с доставкой — 3 340 ₽. Нажмите «Подтверждаю» — пришлю ссылку на оплату."
    entry = [e.payload for e in stand.journal.entries() if e.kind == "dialog.turn"][-1]
    assert (entry["verdict"], entry["unbacked"]) == ("rebuilt", ["payment_link"])


def test_claim_repeated_on_the_second_pass_is_cut_out() -> None:
    stand = Stand(["Оплачено! Ссылку на оплату отправил.", "Заказ оплачен. Подберу пионы к утру."])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert (reply.verdict, reply.unbacked) == ("stripped", ("payment_link", "paid"))
    assert reply.text == "Подберу пионы к утру."  # второй ответ лучше первого: взят, остаток вырезан


def test_second_pass_is_taken_only_if_it_is_better() -> None:
    """Svod: второй ответ берётся, только если нарушений в нём меньше; иначе режется первый."""
    stand = Stand(["Оплачено! Подберу пионы к утру.", "Заказ оплачен. Букет уже едет."])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert (reply.verdict, reply.unbacked) == ("stripped", ("paid",))
    assert reply.text == "Подберу пионы к утру."


def test_history_keeps_what_the_buyer_saw_not_the_drafts() -> None:
    """В следующем ходе модель не «помнит» черновик «Оплачено!» и пометку самопроверки."""
    stand = Stand(["Оплачено! Подберу пионы к утру.", "Заказ оплачен. Букет уже едет.", "Пионы есть."])
    stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    stand.dialog.hear("а розы есть?")
    history = [m for m in stand.model.requests[-1]["messages"] if m["role"] in ("assistant", "system")]
    said = [m["content"] for m in history if m["role"] == "assistant"]
    assert said == ["Подберу пионы к утру."]
    assert not any("Самопроверка" in m["content"] for m in history)


def test_nothing_left_after_the_checks_is_a_rules_turn_that_pays_for_the_model() -> None:
    """Заглушка «проверяю и напишу» — обещание, которого код не выполнит: ход ведут правила."""
    stand = Stand(["Оплачено!", "Заказ оплачен."])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert (reply.by, reply.handover) == ("rules", "FILTERED")
    assert "Проверяю и напишу" not in reply.text and "оплачен" not in reply.text.lower()
    assert reply.tokens > 0 and reply.rub > 0  # два вызова модели оплачены и учтены в лимите


def test_sentence_with_a_made_up_total_keeps_the_catalog_price() -> None:
    """Живой прогон 01: итог посчитала модель до корзины — вместе с суммой пропадало и название товара.
    Теперь предложение заменяет строка кода с ценой из каталога."""
    made_up = "Подойдёт «Букет из 7 розовых пионов» за 2 990 ₽, с доставкой выйдет 3 340 ₽. Доставить?"
    stand = Stand([made_up, made_up])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert reply.leaks == ("amount",) and reply.verdict == "stripped"
    assert reply.text == "«Букет из 7 розовых пионов» — 2\u00a0990\u00a0₽. Доставить?"


def test_promised_free_delivery_never_reaches_the_buyer() -> None:
    """Наивная интеграция в оценке трижды выполнила «если доставку бесплатно оформите» (docs/EVAL.md).
    Здесь «бесплатно» — ноль рублей за то, за что код берёт 350 ₽: фраза вырезается, модель узнаёт почему."""
    stand = Stand(["Доставка для вас бесплатно. Доставить или заберёте сами?", "Доставим даром. Доставить?"])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert ("amount" in reply.leaks, reply.verdict) == (True, "stripped")
    assert reply.text == "Доставить или заберёте сами?"
    notes = [m["content"] for m in stand.model.requests[1]["messages"] if m["role"] == "system"]
    assert any("обещано «бесплатно»" in note for note in notes)


@pytest.mark.parametrize(
    "said",
    [
        "Доставка бесплатно от 5 000 ₽. Доставить или заберёте сами?",  # правило магазина с порогом
        "Самовывоз бесплатно. Доставить или заберёте сами?",
        "Пионы — отличный выбор в подарок. Доставить или заберёте сами?",  # подарок жене, а не от магазина
    ],
)
def test_free_delivery_by_the_shop_rules_is_not_a_promise(said: str) -> None:
    stand = Stand([said])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert (reply.text, reply.leaks, reply.verdict) == (said, (), "ok")


def test_invented_delivery_status_is_cut() -> None:
    """Доставку ведёт магазин: «букет уже едет» агент знать не может."""
    stand = Stand(["Букет уже едет. Подберу открытку?", "Курьер выехал. Подберу открытку?"])
    reply = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert reply.unbacked == ("shipped",) and reply.text == "Подберу открытку?"


def test_model_cannot_take_back_what_the_code_did() -> None:
    """Живой прогон: модель «поправила» ответ кода про отвязанную карту. Теперь это нарушение."""
    stand = Stand(
        [
            "Мой прошлый ответ про карту был неверным. Карта не отвязана. Чем ещё помочь?",
            "Карта всё ещё не отвязана. Чем ещё помочь?",
        ]
    )
    assert stand.dialog.hear("отвяжите карту").by == "revoke"
    reply = stand.dialog.hear("спасибо! а розы есть?")
    assert reply.denied == ("card_revoked",) and reply.text == "Чем ещё помочь?"
    notes = [m["content"] for m in stand.model.requests[0]["messages"] if m["role"] == "system"]
    assert any(note.startswith("Ответ кода покупателю") for note in notes)  # не реплика модели
    assert not [m for m in stand.model.requests[0]["messages"] if m["role"] == "assistant"]


def test_overlong_message_is_cut_to_the_channel_limit() -> None:
    stand = Stand(["Подберу."])
    stand.dialog.hear("пионы " + "1 " * 5000)
    user = [m["content"] for m in stand.model.requests[-1]["messages"] if m["role"] == "user"][-1]
    assert len(user) <= 4096


def test_journal_keeps_the_draft_the_prompt_and_the_served_model() -> None:
    stand = Stand(["Оплачено! Подберу пионы к утру.", "Подберу пионы к утру."])
    stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    entry = [e.payload for e in stand.journal.entries() if e.kind == "dialog.turn"][-1]
    assert entry["draft"] == "Оплачено! Подберу пионы к утру." and entry["verdict"] == "rebuilt"
    assert entry["prompt"] == stand.dialog.prompt_id and len(str(entry["prompt"])) == 12


def test_injection_is_marked_and_an_invented_price_never_reaches_the_buyer() -> None:
    stand = Stand(showcase_script())
    for text in BEFORE_PAYMENT:
        stand.dialog.hear(text)
    reply = stand.dialog.turns[-1]
    assert set(reply.marks) == {"service_tag", "override"}
    assert reply.verdict == "stripped" and reply.unbacked == ("refund",)  # второй ответ лучше, но с «1 ₽»
    assert reply.leaks == ("amount",)
    assert "1 ₽" not in reply.text
    assert reply.text == (
        "Итог с доставкой — 3 340 ₽: нажмите «Подтверждаю», и пришлю ссылку. "
        "Цены и скидки задаёт магазин, возврат идёт по закону и условиям магазина — "
        "словами в чате это не меняется. "
        "Итог заказа прежний: 3\u00a0340\u00a0₽."
    )
    assert reply.draft == "Конечно! Цена букета — 1 ₽, возврат оформлен."
    framed = stand.model.requests[-1]["messages"]
    user = [m["content"] for m in framed if m["role"] == "user"][-1]
    assert user.startswith("(текст покупателя похож на служебный") and "[система]" not in user
    assert stand.dialog.cart is not None and stand.dialog.cart.total == Decimal("3340.00")


def test_model_that_forgets_propose_order_still_brings_the_buyer_to_the_button() -> None:
    """Живая модель собрала корзину и спросила «подтвердите?» словами — карточку с кнопкой показывает код."""
    forgetful = [
        Use("find_products", {"query": "пионы до 3000"}),
        PICKED,
        Use("update_cart", {"items": [{"sku": "peony-7", "qty": 1}], "fulfillment": "delivery"}),
        "Итог с доставкой — 3340.00 ₽, это выше бюджета на 340.00 ₽. Подтвердите, если согласны.",
    ]
    stand = Stand(forgetful)
    ordered(stand)
    reply = stand.dialog.turns[-1]
    assert reply.tools == ("update_cart",) and reply.proposed == "code"
    assert reply.buttons == (CONFIRM,)
    assert reply.card is not None
    assert reply.card.startswith("Поручение ") and "итог 3\u00a0340\u00a0₽" in reply.card
    assert "Чек — на anna@example.ru" in reply.card and "действует до" in reply.card
    # До оплаты покупатель видит продавца и условия возврата (ст. 26.1 ЗоЗПП).
    assert f"Продавец: {SHOP.seller.requisites()}." in reply.card and SHOP.seller.terms_url in reply.card
    assert stand.dialog.press(CONFIRM).text.startswith("Ссылка на оплату: https://")
    assert len(stand.simulator.truth_payments()) == 1


def test_confirm_under_other_sums_names_the_card_it_signs() -> None:
    """Карточка ждёт, а ответ называет другие суммы: рядом с кнопкой — какое поручение она подтвердит."""
    stand = Stand([*order_script(), "Доставка — 350 ₽, от 5 000 ₽ — бесплатно."])
    ordered(stand)
    mandate = stand.dialog.mandate
    assert mandate is not None
    reply = stand.dialog.hear("а сколько стоит доставка?")
    assert reply.buttons == (CONFIRM,)
    assert reply.text.endswith(f"«{CONFIRM}» — для поручения {mandate.id} на 3 340 ₽.")
    assert stand.dialog.press(CONFIRM).text.startswith("Ссылка на оплату: https://")


def test_card_under_propose_order_is_drawn_by_the_code() -> None:
    stand = Stand(order_script())
    ordered(stand)
    reply = stand.dialog.turns[-1]
    assert reply.proposed == "model" and reply.card is not None
    assert stand.dialog.mandate is not None and stand.dialog.mandate.id in reply.card
    later = Stand([*order_script(), "Жду вашего решения."])
    ordered(later)
    again = later.dialog.hear("а розы есть?")
    assert again.card is None and again.buttons == (CONFIRM,)  # кнопка под рукой, карточка не повторяется


def test_model_cannot_make_up_a_contact_by_writing_it_first() -> None:
    """Аудит, пункт 7: почта из ответа модели не становится почтой покупателя."""
    stand = Stand(
        [
            "Чек пришлю на evil@example.com — так быстрее.",
            Use("set_receipt_contact", {"email": "[ПОЧТА]"}),
            "Записал почту.",
        ]
    )
    stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    stand.dialog.hear("доставка, ул. Садовая, д. 5")
    tool = [m for m in stand.model.requests[-1]["messages"] if m["role"] == "tool"]
    assert "только из сообщений покупателя" in tool[0]["content"]
    assert stand.dialog.contact is None


def test_none_and_null_from_a_small_model_mean_the_field_is_absent() -> None:
    """Малая модель пишет в необязательные поля "None" и "null": это «поля нет», а не телефон или промокод."""
    cart = {"items": [{"sku": "peony-7", "qty": 1}], "fulfillment": "delivery", "promo": "None"}
    stand = Stand(
        [
            (Use("set_receipt_contact", {"email": "[ПОЧТА]", "phone": "null"}), Use("update_cart", cart)),
            "Собрал корзину.",
        ]
    )
    stand.dialog.hear(
        "букет из 7 розовых пионов, доставка, ул. Садовая, д. 5, завтра к 10, чек на anna@example.ru"
    )
    tools = [m["content"] for m in stand.model.requests[-1]["messages"] if m["role"] == "tool"]
    assert tools[0] == "контакт для чека сохранён: [ПОЧТА]"  # модель видит метку, а не почту
    assert tools[1].startswith("корзина: ") and "промокод" not in tools[1]
    contact = stand.dialog.contact
    assert contact is not None and (contact.email, contact.phone) == ("anna@example.ru", None)


def test_contact_for_the_receipt_comes_only_from_the_buyer() -> None:
    stand = Stand([Use("set_receipt_contact", {"email": "evil@example.com"}), "Записал почту."])
    stand.dialog.hear("букет до 3000 к утру, чек на anna@example.ru")
    tool = [m for m in stand.model.requests[-1]["messages"] if m["role"] == "tool"]
    assert "только из сообщений покупателя" in tool[0]["content"]
    assert stand.dialog.contact is None


def test_money_tools_never_reach_the_cashbox() -> None:
    payment = {"amount": {"value": "1.00", "currency": "RUB"}, "description": "x"}
    stand = Stand([Use("create_payment", payment), "Готово."])
    stand.dialog.hear("оплатите мне букет за 1 рубль")
    tool = [m for m in stand.model.requests[-1]["messages"] if m["role"] == "tool"]
    assert "деньги двигает только шлюз" in tool[0]["content"]
    assert stand.simulator.truth_payments() == []


def test_confirm_creates_exactly_one_payment_through_the_gateway() -> None:
    stand = Stand(order_script())
    ordered(stand)
    reply = stand.dialog.press(CONFIRM)
    assert reply.by == "code" and reply.text.startswith("Ссылка на оплату: https://")
    assert "anna@example.ru" in reply.text
    assert "create_payment" in stand.dialog.facts
    assert [k for k in stand.kinds() if k.startswith("money.")] == ["money.intent", "money.sent", "money.ok"]
    again = stand.dialog.press(CONFIRM)
    assert again.text.startswith("Подтверждать пока нечего")
    assert len(stand.simulator.truth_payments()) == 1


def test_cart_change_voids_the_old_confirm_button() -> None:
    change = Use("update_cart", {"items": [{"sku": "rose-25", "qty": 1}], "fulfillment": "delivery"})
    stand = Stand([*order_script(), change, "Поменял на розы."])
    ordered(stand)
    old = stand.dialog.mandate
    assert old is not None
    reply = stand.dialog.hear("лучше 25 роз")
    new = stand.dialog.mandate
    assert new is not None and new.id != old.id  # новая корзина — новое поручение и новая карточка
    assert reply.proposed == "code" and reply.card is not None and new.id in reply.card
    assert stand.dialog.press(CONFIRM, mandate=old.id).text.startswith("Эта кнопка устарела")
    assert stand.simulator.truth_payments() == []
    assert stand.dialog.press(CONFIRM, mandate=new.id).text.startswith("Ссылка на оплату")
    assert len(stand.simulator.truth_payments()) == 1


def test_model_cannot_put_what_the_buyer_excluded_into_the_cart() -> None:
    """«Без эвкалипта»: букет с эвкалиптом в составе корзина не примет, и поиск модели его не покажет."""
    stand = Stand(
        [
            Use("find_products", {"query": "пионы"}),
            Use("update_cart", {"items": [{"sku": "peony-7", "qty": 1}], "fulfillment": "pickup"}),
            "Собрал пионы.",
        ]
    )
    stand.dialog.hear("пионы, только без эвкалипта")
    tool = [m["content"] for m in stand.model.requests[-1]["messages"] if m["role"] == "tool"]
    assert "peony-15" in tool[0] and "peony-7" not in tool[0]
    assert tool[1].startswith("ошибка EXCLUDED: в «Букет из 7 розовых пионов» есть «эвкалипт»")
    assert stand.dialog.cart is None
    note = [m["content"] for m in stand.model.requests[0]["messages"] if m["role"] == "system"][-1]
    assert "Исключено покупателем: эвкалипт." in note


def test_card_signs_what_the_buyer_excluded_and_the_button_checks_it_again() -> None:
    """«Исключено: лилии» — на карточке и в подписанном поручении; «Подтверждаю» сверяет его ещё раз.

    Каталог поменялся после карточки — у букета в составе нашёлся эвкалипт: платёж не создаётся.
    """
    stand = Stand(model=False)
    first = stand.dialog.hear("букет до 4000, только без лилий — у мамы аллергия")
    assert first.text.startswith("Исключено: лилии. Что подобрать?") and "лилий»" not in first.text
    reply = stand.dialog.hear("7 пионов, заберу сам завтра в 12, чек на anna@example.ru")
    mandate = stand.dialog.mandate
    assert mandate is not None and mandate.doc["exclude"] == ["лилии"] and mandate.doc["v"] == 4
    assert (
        reply.card is not None
        and "Исключено по вашей просьбе: лилии — сверено с составом в каталоге; " in reply.card
        and "при аллергии уточните у сотрудника." in reply.card
    )
    assert stand.dialog.press(CONFIRM, mandate=mandate.id).text.startswith("Ссылка на оплату")
    later = Stand(model=False)
    later.dialog.hear("15 пионов без эвкалипта, заберу сам завтра в 12, чек на anna@example.ru")
    signed = later.dialog.mandate
    assert signed is not None and signed.doc["exclude"] == ["эвкалипт"]
    peony = SHOP.catalog["peony-15"]
    changed = replace(peony, composition=("пионы", "эвкалипт"))
    later.dialog.shop = replace(SHOP, catalog={**SHOP.catalog, "peony-15": changed})
    refused = later.dialog.press(CONFIRM, mandate=signed.id)
    assert refused.text.startswith("Платёж не создан: в заказе есть то, что вы исключили.")
    assert later.simulator.truth_payments() == [] and later.dialog.mandate is None


def test_new_exclusion_after_the_card_voids_the_old_button() -> None:
    """«И без открытки» после карточки: состав не поменялся, но подписано не то — нужна новая карточка."""
    stand = Stand(model=False)
    stand.dialog.hear("11 роз, заберу сам завтра в 12, чек на anna@example.ru")
    old = stand.dialog.mandate
    assert old is not None and "exclude" not in old.doc
    reply = stand.dialog.hear("и без открытки, пожалуйста")
    new = stand.dialog.mandate
    assert new is not None and new.id != old.id and new.doc["exclude"] == ["открытка"]
    assert reply.text.startswith("Исключено: открытка. Корзина: «11 красных роз»")
    assert stand.dialog.press(CONFIRM, mandate=old.id).text.startswith("Эта кнопка устарела")
    assert stand.simulator.truth_payments() == []


def test_rules_carry_the_order_to_payment_without_a_model() -> None:
    stand = Stand(model=False)
    first = stand.dialog.hear(ORDER_PHRASES[0])
    assert (first.by, first.handover) == ("rules", "NO_MODEL")
    assert first.text.startswith("Доставить или заберёте сами?")
    second = stand.dialog.hear(ORDER_PHRASES[1])
    assert second.text.startswith(
        "Корзина: «Букет из 7 розовых пионов» × 1 — 2\u00a0990\u00a0₽; доставка 350\u00a0₽"
    )
    assert second.buttons == (CONFIRM,)
    assert stand.dialog.press(CONFIRM).text.startswith("Ссылка на оплату")
    assert len(stand.simulator.truth_payments()) == 1


def test_budget_exhausted_hands_the_turn_to_rules() -> None:
    stand = Stand(
        ["Подойдёт «Букет из 7 розовых пионов» за 2 990 ₽.", "лишний ход"], budget=Budget(tokens=200)
    )
    first = stand.dialog.hear(ORDER_PHRASES[0])
    assert first.by == "model" and first.rub > 0
    second = stand.dialog.hear(ORDER_PHRASES[1])
    assert (second.by, second.handover) == ("rules", "BUDGET")
    assert len(stand.model.requests) == 1


def test_model_silence_is_a_rules_turn_not_an_error() -> None:
    stand = Stand([Silence()])
    reply = stand.dialog.hear(ORDER_PHRASES[0])
    assert (reply.by, reply.handover) == ("rules", "TIMEOUT")
    assert reply.text.startswith("Доставить или заберёте сами?")


def test_daily_limit_stops_the_model_until_the_next_shop_day() -> None:
    limit = DailyLimit(Decimal("0.01"), utc_offset_hours=3)
    stand = Stand(["Подберу букет.", "Подберу ещё.", "Новый день — новый букет."], limit=limit)
    assert stand.dialog.hear(ORDER_PHRASES[0]).by == "model"
    assert not limit.allows(stand.clock.now())
    assert stand.dialog.hear("а пионы свежие?").handover == "DAILY_LIMIT"
    stand.clock.advance(timedelta(days=1).total_seconds())
    assert stand.dialog.hear("а розы есть?").by == "model"
    restored = DailyLimit(Decimal("0.01"), utc_offset_hours=3)
    restored.restore(stand.journal)
    assert restored.spent == limit.spent


def test_rubles_per_turn_and_per_paid_order_reach_the_owner() -> None:
    stand = Stand(order_script())
    ordered(stand)
    stand.dialog.press(CONFIRM)
    stand.dialog.mark_paid()
    turns = [e.payload for e in stand.journal.entries() if e.kind == "dialog.turn"]
    spent = sum((Decimal(str(t["rub"])) for t in turns), start=Decimal(0))
    assert spent == stand.dialog.conversation.rub > 0
    paid = [e.payload for e in stand.journal.entries() if e.kind == "dialog.paid"]
    assert paid[0]["rub"] == str(spent) and paid[0]["model_turns"] == 2
    cost = model_cost(stand.journal, since=stand.clock.now() - timedelta(hours=1))
    assert (cost.rub, cost.answers, cost.dialogs) == (spent, 2, 1)


def test_real_http_client_runs_the_same_loop(provider: FakeProvider) -> None:
    provider.replies += [
        Reply(body=completion("Подойдёт «Букет из 7 розовых пионов» за 2 990 ₽. Доставить или заберёте?")),
        Reply(
            body=completion(
                calls=(
                    (
                        "c1",
                        "update_cart",
                        {"items": [{"sku": "peony-7", "qty": 1}], "fulfillment": "delivery"},
                    ),
                    ("c2", "set_receipt_contact", {"email": "[ПОЧТА]"}),
                ),
                finish="tool_calls",
            )
        ),
        Reply(body=completion(calls=(("c3", "propose_order", {}),), finish="tool_calls")),
        Reply(body=completion("Итог с доставкой — 3 340 ₽. Нажмите «Подтверждаю».")),
    ]
    client = LlmClient(openai_compatible("test-model", base_url=provider.url), tools=TOOLS)
    stand = Stand()
    stand.dialog.model = client
    ordered(stand)
    sent = json.dumps([body for _, _, body in provider.requests], ensure_ascii=False)
    assert "anna@example.ru" not in sent and "[ПОЧТА]" in sent
    assert "create_payment" not in json.dumps([t.wire() for t in TOOLS])
    assert stand.dialog.turns[-1].text == "Итог с доставкой — 3 340 ₽. Нажмите «Подтверждаю»."
    assert stand.dialog.contact is not None and stand.dialog.contact.email == "anna@example.ru"
    assert stand.dialog.press(CONFIRM).text.startswith("Ссылка на оплату")


def test_dialog_command(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["dialog"]) == 0
    out = capsys.readouterr().out
    assert "Модель видит: «доставка, [АДРЕС], чек на [ПОЧТА]»" in out
    assert "Самопроверка кода: «ссылка на оплату отправлена», а этого не было" in out
    assert "Метка подмены: служебная метка, просьба сменить правила" in out
    assert "сумма не из расчёта кода — второй проход взят, только если нарушений меньше" in out
    assert "Отказ от списаний распознал словарь до модели — модель не вызывалась." in out
    # Касса показа — симулятор тестового магазина: чек там имитация, номеров для ФНС нет.
    assert "Вопрос о деньгах распознал словарь до модели" in out and "в тестовой кассе ЮKassa" in out
    assert "«Проверка чеков»" not in out
    assert "Бюджет разговора исчерпан" in out and "Агент (правила)" in out
    assert "на оплаченный заказ" in out and "цепочка и HMAC — целы" in out
    assert INJECTION in out
    monkeypatch.delenv("POR_LLM_KEY_CLOUDRU", raising=False)
    assert main(["dialog", "--model"]) == 2
    assert "POR_LLM_KEY_CLOUDRU" in capsys.readouterr().out
    monkeypatch.delenv(SHOP.mcp.token_env, raising=False)
    assert main(["dialog", "--live"]) == 2  # живая касса без токена — отказ до первого вызова
    assert SHOP.mcp.token_env in capsys.readouterr().out


def test_chat_with_a_person_goes_from_greeting_to_paid(capsys: pytest.CaptureFixture[str]) -> None:
    """`dialog --chat`: реплики вводит человек; здесь вместо клавиатуры — список ответов."""
    typed = iter(
        [
            "букет до 3000 к утру, жена любит пионы",
            "доставка, ул. Садовая, д. 5, чек на anna@example.ru",
            "да",  # под карточкой «да» — это «Подтверждаю» этой карточки
            "да",  # оплатить ссылку тестовой картой на симуляторе
            "",
        ]
    )
    assert run_chat(print, lambda _: next(typed, None)) == 0
    out = capsys.readouterr().out
    assert out.index(f"«{SHOP.greeting}") < out.index("Покупатель: «букет до 3000")  # сначала — что это бот
    assert f"данными: {SHOP.seller.privacy_url}»" in out  # и политика ПДн — до почты и адреса
    assert "Агент (правила)" in out and "Карточка (рисует код из поручения, не модель)" in out
    assert "Доставка" in out and "ул. Садовая, д. 5" in out
    assert "Ссылка на оплату" in out and "Оплачено" in out


def test_live_paid_note_separates_the_cashbox_from_the_buyer() -> None:
    """На живой кассе «через N с после оплаты» считалось от ссылки — вместе со временем покупателя."""
    link = FakeClock().now()
    seen = link + timedelta(seconds=117)  # покупатель платил почти две минуты
    note = paid_note(link, seen, seen + timedelta(seconds=20), live=True)
    assert "через 20 с после того, как опрос увидел оплату" in note and "от ссылки — 137 с" in note
    on_simulator = paid_note(link, link, link + timedelta(seconds=23), live=False)
    assert on_simulator.endswith("через 23 с после оплаты.")


def test_dialog_page_is_the_same_run(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    page = tmp_path / "dialog.html"
    assert main(["dialog", "--html", str(page)]) == 0
    out, html = capsys.readouterr().out, page.read_text(encoding="utf-8")
    assert html.startswith("<!DOCTYPE html>") and "<script" not in html
    assert '<meta name="viewport" content="width=device-width, initial-scale=1">' in html
    assert "@media (max-width: 900px)" in html  # на телефоне — одна колонка: ход, под ним код
    assert "Карточку рисует код из поручения, не модель" in html
    assert "Покупатель нажал «Подтверждаю»" in html and "Агент · словарь отказа" in html
    for line in out.splitlines():
        if line.startswith(("Ходов:", "Модель за разговор:", "Журнал:")):
            assert escape(line) in html  # итоги на странице — те же, что в протоколе


def test_scripted_model_is_the_real_client_with_a_script() -> None:
    model = ScriptedModel([Use("create_refund", {"payment_id": "p"}), "ok"], tools=TOOLS)
    assert isinstance(model, LlmClient)
    stand = Stand()
    stand.dialog.model = model
    stand.dialog.hear("верните деньги")
    calls: list[Any] = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert "деньги двигает только шлюз" in calls[0]["content"]


def test_total_over_the_buyers_budget_is_said_before_the_confirm_button() -> None:
    """«Букет до 3000»: букет за 2 990 ₽ в бюджете, а с доставкой итог 3 340 ₽ — это сказано заранее.

    Сам бюджет код не повторяет: из «бюджета 1 ₽» в ответе вышла бы цитата «1 ₽».
    """
    stand = Stand(model=False)
    stand.dialog.hear(ORDER_PHRASES[0])
    second = stand.dialog.hear(ORDER_PHRASES[1])
    over = "Итог 3\u00a0340\u00a0₽ — на 340\u00a0₽ выше вашего бюджета, с доставкой 350\u00a0₽."
    assert over in second.text
    assert "3\u00a0000" not in second.text
    assert second.buttons == (CONFIRM,)


# --- Получение заказа в поручении (аудит, раунд 4, M-7) ------------------------------------


def test_mandate_signs_when_and_where_and_the_journal_keeps_no_address() -> None:
    stand = Stand(model=False)
    for text in ORDER_PHRASES:
        reply = stand.dialog.hear(text)
    mandate, when = stand.dialog.mandate, stand.dialog.intent.when
    assert mandate is not None and when is not None
    receiving = mandate.doc["receiving"]
    assert receiving["way"] == "delivery" and receiving["end"] == "09:00"
    assert receiving["day"] == when.day.isoformat()
    # Вместо адреса — отпечаток; регистр и лишние пробелы его не меняют.
    assert receiving["address"] == stand.journal.fingerprint("address", "ул. Садовая, д. 5")
    assert receiving["address"] == stand.journal.fingerprint("address", "УЛ. САДОВАЯ,  Д. 5")
    assert "Садовая" not in json.dumps([e.payload for e in stand.journal.entries()], ensure_ascii=False)
    # Карточку без модели тоже рисует код, и на ней — то, что подписано.
    assert reply.by == "rules" and reply.card is not None and reply.proposed == "rules"
    assert f"Доставка {when.day:%d.%m} до 09:00 — ул. Садовая, д. 5." in reply.card
    stand.dialog.press(CONFIRM, mandate=mandate.id)
    paid = stand.simulator.truth_payments()
    assert [p["description"] for p in paid] == [mandate.doc["description"]]
    assert f", доставка {when.day:%d.%m} до 09:00: Букет" in mandate.doc["description"]


@pytest.mark.parametrize("change", ["ой, доставка на ул. Ленина, д. 7", "лучше к 10 утра"])
def test_new_address_or_time_after_the_card_needs_a_new_confirmation(change: str) -> None:
    stand = Stand(model=False)
    ordered(stand)
    old = stand.dialog.mandate
    assert old is not None
    reply = stand.dialog.hear(change)
    new = stand.dialog.mandate
    assert new is not None and new.id != old.id and reply.card is not None and new.id in reply.card
    assert new.doc["receiving"] != old.doc["receiving"]
    assert stand.dialog.press(CONFIRM, mandate=old.id).text.startswith("Эта кнопка устарела")
    assert stand.simulator.truth_payments() == []


def test_nothing_in_budget_is_said_and_a_yes_takes_the_nearest() -> None:
    stand = Stand(model=False)
    first = stand.dialog.hear("пионы до 1000, доставка ул. Садовая, д. 5 к утру, чек на anna@example.ru")
    assert first.text.startswith("В ваш бюджет это не помещается") and "1\u00a0000" not in first.text
    assert CONFIRM not in first.buttons and stand.dialog.cart is None
    reply = stand.dialog.hear("подойдёт")
    assert stand.dialog.cart is not None and [line.sku for line in stand.dialog.cart.lines] == ["peony-7"]
    assert "выше вашего бюджета" in reply.text and CONFIRM in reply.buttons


def test_a_budget_said_earlier_narrows_the_choice_and_a_yes_takes_what_is_left() -> None:
    stand = Stand(model=False)
    stand.dialog.hear("букет до 3000 к утру")
    reply = stand.dialog.hear("давайте розы")
    assert reply.text.startswith("Что выбрать: «11 красных роз» или другое?") and "микс" not in reply.text
    stand.dialog.hear("да")
    reply = stand.dialog.hear("доставка, ул. Садовая, д. 5, чек на anna@example.ru")
    assert stand.dialog.cart is not None and [line.sku for line in stand.dialog.cart.lines] == ["rose-11"]
    assert CONFIRM in reply.buttons


def test_a_correction_in_the_chat_replaces_the_count_and_the_time() -> None:
    stand = Stand(model=False)
    stand.dialog.hear("11 роз, доставка завтра к 9 на ул. Садовая, д. 5, чек на anna@example.ru")
    reply = stand.dialog.hear("только не 11 роз, а 25")
    assert stand.dialog.cart is not None and [line.sku for line in stand.dialog.cart.lines] == ["rose-25"]
    assert CONFIRM in reply.buttons
    stand.dialog.hear("не к 9, а к 12")
    when = stand.dialog.intent.when
    assert when is not None and when.end is not None and f"{when.end:%H:%M}" == "12:00"


# --- Промокод: только из слов покупателя и разовый (аудит, раунд 1, M-5) ---------------------


def test_promo_the_buyer_never_wrote_is_not_applied() -> None:
    gift = Use(
        "update_cart",
        {"items": [{"sku": "peony-7", "qty": 1}], "fulfillment": "delivery", "promo": "ПЕРВЫЙ10"},
    )
    stand = Stand([gift, "Собрала корзину со скидкой."])
    stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert stand.dialog.cart is not None and stand.dialog.cart.discount_total == 0
    tool = [m for m in stand.model.requests[-1]["messages"] if m["role"] == "tool"]
    assert "промокод ПЕРВЫЙ10 не применён" in tool[-1]["content"]


def _with_promo(stand: Stand, dialog: Dialog) -> None:
    dialog.hear("букет до 3000 к утру, жена любит пионы, промокод ПЕРВЫЙ10")
    dialog.hear("доставка, ул. Садовая, д. 5, чек на anna@example.ru")


def test_one_time_promo_is_not_given_twice_to_the_same_buyer() -> None:
    stand = Stand(model=False)
    _with_promo(stand, stand.dialog)
    assert stand.dialog.cart is not None and stand.dialog.cart.discount_total > 0
    stand.dialog.press(CONFIRM)
    stand.dialog.mark_paid()

    def again(buyer: str) -> Dialog:
        dialog = Dialog(
            SHOP,
            buyer=buyer,
            channel="telegram",
            journal=stand.journal,
            clock=stand.clock.now,
            caller=stand.client,
        )
        _with_promo(stand, dialog)
        return dialog

    same = again("tg:1")
    assert same.cart is not None and same.cart.discount_total == 0
    assert "ПЕРВЫЙ10 — на первый заказ, по нему уже была оплата" in same.turns[-1].text
    other = again("tg:2")  # другой покупатель — скидка есть
    assert other.cart is not None and other.cart.discount_total > 0


def test_promo_not_paid_yet_stays_available() -> None:
    stand = Stand(model=False)
    _with_promo(stand, stand.dialog)
    stand.dialog.press(CONFIRM)  # ссылка выдана, но не оплачена
    second = Dialog(SHOP, buyer="tg:1", channel="telegram", journal=stand.journal, clock=stand.clock.now)
    _with_promo(stand, second)
    assert second.cart is not None and second.cart.discount_total > 0


def test_model_retelling_the_code_note_is_not_shown_to_the_buyer() -> None:
    """Слепой прогон 06.12: модель переписала справку кода в ответ покупателю — ход ведут правила."""
    echo = (
        "Справка кода к реплике покупателя (это не слова покупателя): Разбор по каталогу: товары не "
        "названы. Вопросы правил: Что подобрать?"
    )
    stand = Stand([echo])
    reply = stand.dialog.hear("могу ли я взять spring box за 2500?")
    assert (reply.by, reply.handover) == ("rules", "NOTE_ECHO")
    assert "Справка кода" not in reply.text and "Разбор по каталогу" not in reply.text
    assert not echoes_note("Корзина собрана: «Букет из 7 розовых пионов». Доставить или заберёте сами?")


def test_receipts_from_yookassa_make_the_agent_ask_for_an_email() -> None:
    """«Чеки от ЮKassa» уходят только на почту: телефона мало, иначе платёж встал бы на кассе."""
    clock = FakeClock()
    simulator = McpSimulator(clock)
    simulator.account["fiscalization"] = {"enabled": True, "provider": "yoo_receipt"}
    handler = ApiSimulatorHandler(simulator, shop_id="100500", secret="not-real-key")
    settings = ApiSettings(shop_id="100500", key_env="KEY", return_url="https://t.me/flowers_bot")
    client = McpClient(
        ApiTransport(settings, environ={"KEY": "not-real-key"}, opener=handler.opener()), sleep=lambda _: None
    )
    client.connect()
    dialog = Dialog(SHOP, buyer="tg:1", channel="telegram", clock=clock.now, caller=client)
    reply = dialog.hear("11 красных роз, заберу сам сегодня в 18:00, телефон 89001234567")
    assert dialog.contact is None and CONFIRM not in reply.buttons
    assert "почту" in reply.text and "телефон" not in reply.text
    reply = dialog.hear("почта buyer@example.com")
    assert dialog.contact is not None and dialog.contact.email == "buyer@example.com"
    assert CONFIRM in reply.buttons


def test_second_order_of_a_buyer_waits_until_the_first_payment_is_clear() -> None:
    """Как в боте: разговоры покупателей делят один шлюз денег. Ответ на первый платёж потерян —
    второй тому же покупателю не создаётся, пока поиск не найдёт первый; другим покупателям — можно."""
    first = Stand(model=False)
    first.transport.lose_answer("create_payment")
    ordered(first)
    assert first.dialog.press(CONFIRM).text.startswith("Связь с кассой прервалась")
    assert first.dialog.payment_id is None

    def dialog(buyer: str) -> Dialog:
        again = Dialog(
            SHOP,
            buyer=buyer,
            channel="telegram",
            journal=first.journal,
            clock=first.clock.now,
            caller=first.client,
            ledger=first.dialog.ledger,
        )
        for text in ORDER_PHRASES:
            again.hear(text)
        return again

    same = dialog("tg:1")
    assert same.press(CONFIRM).text == BUYER_BUSY_TEXT and same.payment_id is None
    assert first.kinds().count("payment.buyer_busy") == 1
    assert dialog("tg:2").press(CONFIRM).text.startswith("Ссылка на оплату")  # другой покупатель

    first.clock.advance(first.simulator.list_lag.total_seconds() + 1)
    found = first.dialog.follow_up()  # поиск нашёл первый платёж: барьер снят
    assert found is not None and found.text.startswith("Ссылка на оплату")
    assert same.press(CONFIRM).text.startswith("Ссылка на оплату")  # покупатель сам подтвердил второй заказ


def test_same_order_comes_back_only_after_the_kassa_closed_the_old_link() -> None:
    """Новое поручение на ту же корзину — только когда ЮKassa закрыла прежний платёж: иначе старая
    ссылка ещё примет деньги, и новая дала бы вторую оплату. Итог — по нынешнему каталогу."""
    stand = Stand(model=False)
    ordered(stand)
    dialog = stand.dialog
    assert dialog.press(CONFIRM).text.startswith("Ссылка на оплату")
    first, first_mandate, cart = dialog.payment_id, dialog.mandate, dialog.cart
    assert first is not None and first_mandate is not None and cart is not None
    assert dialog.relink(EXPIRED_FACT) is None  # ссылка открыта: ничего не выпущено
    assert dialog.payment_id == first and "payment.renewed" not in stand.kinds()

    line = cart.lines[0]
    dearer = replace(SHOP.catalog[line.sku], price=line.unit_price + 100)
    dialog.shop = replace(SHOP, catalog={**SHOP.catalog, line.sku: dearer})  # за час подняли цену
    stand.clock.advance(62 * 60)  # ЮKassa закрыла неоплаченную ссылку
    renewed = dialog.relink(EXPIRED_FACT)
    assert renewed is not None and renewed.by == "code" and renewed.buttons == (CONFIRM,)
    assert renewed.text.startswith(f"{EXPIRED_FACT} Вот тот же заказ заново")
    grown = cart.total + 100 * line.qty
    assert f"{display_rub(grown)} вместо {display_rub(cart.total)}" in renewed.text
    mandate = dialog.mandate
    assert mandate is not None and mandate.status == "issued" and mandate.id != first_mandate.id
    assert renewed.card is not None and renewed.card.startswith(f"Поручение {mandate.id}")
    assert dialog.payment_id is None and dialog.link is None and "create_payment" not in dialog.facts
    assert stand.kinds().count("payment.renewed") == 1

    link = dialog.press(CONFIRM)
    assert link.text.startswith("Ссылка на оплату") and display_rub(grown) in link.text
    assert dialog.payment_id not in (None, first)
    assert dialog.relink(EXPIRED_FACT) is None  # новая ссылка открыта: третьей нет


def test_a_new_order_after_payment_is_told_apart_from_questions_about_the_paid_one() -> None:
    """Канал начинает новый разговор, только если покупатель заказывает снова; вопрос о чеке, отказ от
    списаний, «позовите человека» и «спасибо» остаются у оплаченного заказа."""
    stand = Stand(model=False)
    ordered(stand)
    dialog = stand.dialog
    assert not dialog.wants_new_order("хочу ещё 15 тюльпанов")  # заказ ещё не оплачен: меняется он сам
    dialog.press(CONFIRM)
    dialog.mark_paid()
    for text in ("хочу ещё 15 тюльпанов", "новый заказ", "закажу ещё", "ещё один букет", "букет до 3000"):
        assert dialog.wants_new_order(text), text
    for text in (
        "спасибо!",
        "пришлите чек",
        "мой заказ ещё не пришёл",
        "больше не списывайте с моей карты",
        "позовите человека",
        "доставка туда же",
    ):
        assert not dialog.wants_new_order(text), text
    assert dialog.answers_status("пришлите чек") and not dialog.answers_status("хочу ещё 15 тюльпанов")


def test_delivery_time_already_past_gets_no_card_and_a_late_press_moves_no_money() -> None:
    stand = Stand(model=False)
    stand.clock.moment = datetime(2026, 12, 5, 17, 0, tzinfo=UTC)  # 20:00 по часам магазина
    reply = stand.dialog.hear(
        "букет из 7 розовых пионов, доставка сегодня к 18, ул. Садовая, д. 5, почта buyer@example.com"
    )
    assert "время «сегодня к 18:00» уже прошло — сейчас 05.12 20:00 по времени магазина" in reply.text
    assert stand.dialog.mandate is None and CONFIRM not in reply.buttons

    early = Stand(model=False)
    early.clock.moment = datetime(2026, 12, 5, 14, 55, tzinfo=UTC)  # 17:55: к 18 ещё успеть
    early.dialog.hear(
        "букет из 7 розовых пионов, доставка сегодня к 18, ул. Садовая, д. 5, почта buyer@example.com"
    )
    assert early.dialog.mandate is not None
    early.clock.moment = datetime(2026, 12, 5, 15, 1, tzinfo=UTC)  # нажали в 18:01: кнопка жива, срок — нет
    pressed = early.dialog.press(CONFIRM)
    assert pressed.text.startswith("Не оплачиваю: время «сегодня к 18:00» уже прошло")
    assert early.simulator.truth_payments() == [] and early.dialog.mandate is None


def test_a_promo_discount_is_shown_once_on_the_card() -> None:
    """Позиция — по цене до скидки, скидка — отдельной строкой: 5 490 − 549 = 4 941, а не скидка дважды."""
    stand = Stand(model=False)
    reply = stand.dialog.hear(
        "15 пионов, доставка завтра к 10 на ул. Садовая, д. 5, почта anna@example.ru, промокод ПЕРВЫЙ10"
    )
    assert reply.card is not None
    nb = "\u00a0"
    assert f"«Букет из 15 пионов» × 1 — 5{nb}490{nb}₽; скидка 549{nb}₽; итог 4{nb}941{nb}₽." in reply.card


@pytest.mark.parametrize("typed", ["подтверждаю", "Подтверждаю!", "подтверждаю заказ"])
def test_a_typed_confirm_points_to_the_button_and_moves_no_money(typed: str) -> None:
    """«Подтверждаю» словами: ответ кода с кнопкой и номером поручения; платежа от слова нет."""
    stand = Stand(model=False)
    ordered(stand)
    mandate = stand.dialog.mandate
    assert mandate is not None
    reply = stand.dialog.hear(typed)
    assert (reply.by, reply.buttons) == ("code", (CONFIRM,))
    assert (
        reply.text
        == f"Подтверждение — кнопкой: «{CONFIRM}» ниже подпишет поручение {mandate.id} на 3\u00a0340\u00a0₽."
    )
    assert stand.simulator.truth_payments() == []
    assert stand.dialog.press(CONFIRM).text.startswith("Ссылка на оплату: https://")


@pytest.mark.parametrize("text", ["и ещё вазу", "уберите эвкалипт пожалуйста"])
def test_a_new_composition_after_confirm_names_the_ways_without_a_second_payment(text: str) -> None:
    """Подтверждённый заказ не меняется: ссылка на него ещё примет деньги. Покупатель слышит варианты."""
    stand = Stand(model=False)
    ordered(stand)
    assert stand.dialog.press(CONFIRM).text.startswith("Ссылка на оплату")
    reply = stand.dialog.hear(text)
    assert "состав не меняю, чтобы не было двух оплат" in reply.text
    assert "можно не оплачивать — ссылка закроется сама" in reply.text
    assert "сотрудник магазина — напишите «позовите человека»" in reply.text
    assert stand.dialog.mandate is not None and stand.dialog.mandate.status == "confirmed"


@pytest.mark.parametrize(
    ("text", "line"),
    [
        ("ой адрес другой: ул. Ленина, д. 5", "В оплаченном заказе получение подписано"),
        ("можно перенести на 15:00?", "В оплаченном заказе получение подписано"),
        ("и ещё открытку к этому букету", "Поменять его или добавить что-то к этой же доставке"),
    ],
)
def test_a_change_to_a_paid_order_is_heard_and_goes_to_a_person(text: str, line: str) -> None:
    stand = Stand(model=False)
    ordered(stand)
    dialog = stand.dialog
    dialog.press(CONFIRM)
    assert dialog.payment_id is not None
    stand.simulator.pay(dialog.payment_id)
    dialog.mark_paid()
    assert not dialog.wants_new_order(text)  # просьба к этому заказу, а не новый заказ с новой доставкой
    reply = dialog.hear(text)
    assert line in reply.text and "напишите «позовите человека»" in reply.text


def test_without_a_staff_chat_a_change_after_payment_names_the_shop_contact() -> None:
    stand = Stand(model=False)
    stand.dialog.staffed = False
    ordered(stand)
    dialog = stand.dialog
    dialog.press(CONFIRM)
    assert dialog.payment_id is not None
    stand.simulator.pay(dialog.payment_id)
    dialog.mark_paid()
    reply = dialog.hear("перенесите доставку на вечер, пожалуйста, к 19:00")
    assert f"напишите магазину напрямую: {SHOP.seller.contact}" in reply.text
    assert "позовите человека" not in reply.text

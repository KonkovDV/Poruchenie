"""Человек вместо агента и честный ответ на «вы бот?»: словарь до модели, пауза, запись владельцу."""

from __future__ import annotations

from datetime import timedelta

import pytest
from test_dialog import SHOP, Stand

from poruchenie import handoff
from poruchenie.dialog import CONFIRM, UNLINK_CARD
from poruchenie.llm_sim import Use
from poruchenie.owner import alarms

HUMAN = (
    "позовите человека",
    "Позовите, пожалуйста, живого человека!",
    "оператор",
    "Менеджера!",
    "человека, пожалуйста",
    "можно поговорить с менеджером?",
    "хочу поговорить с живым человеком",
    "свяжите меня с вашим сотрудником",
    "переключите на оператора",
    "соедините с флористом",
    "можно с человеком поговорить",
    "нужен менеджер",
    "дайте живого человека",
    "есть живой человек?",
    "не хочу общаться с ботом",
    "надоел ваш робот",
)
BOT = (
    "вы бот?",
    "Ты живой?",
    "это бот?",
    "с кем я говорю?",
    "Вы человек или программа?",
    "я разговариваю с роботом?",
)
NEITHER = (
    "хочу подарить букет человеку",
    "букет нужен человеку, который любит розы",
    "торт на 8 человек",
    "нужно на 10 человек",
    "не надо менеджера, сам разберусь",
    "без оператора, пожалуйста",
    "не зовите человека",
    "букет для продавщицы из соседнего магазина",
    "вы бот? мне нужен букет из 7 пионов до 3000 к утру на Садовую 5",  # длинное — это ещё и заказ
    "букет до 3000 к утру, жена любит пионы",
)


@pytest.mark.parametrize("text", HUMAN)
def test_request_for_a_person_is_recognised(text: str) -> None:
    assert handoff.detect(text) == "human"


@pytest.mark.parametrize("text", BOT)
def test_question_about_a_bot_is_recognised(text: str) -> None:
    assert handoff.detect(text) == "bot"


@pytest.mark.parametrize("text", NEITHER)
def test_ordinary_messages_are_left_to_the_conversation(text: str) -> None:
    assert handoff.detect(text) is None


@pytest.mark.parametrize("model", [True, False])
def test_call_for_a_person_pauses_the_agent_without_the_model(model: bool) -> None:
    stand = Stand(model=model)
    reply = stand.dialog.hear("позовите человека, мой телефон +7 999 123-45-67")
    assert (reply.by, reply.text) == ("code", handoff.called(SHOP.name, CONFIRM))
    assert stand.model.requests == []
    assert stand.dialog.human_since is not None
    [request] = [e.payload for e in stand.journal.entries() if e.kind == "handoff.requested"]
    assert request["channel"] == "telegram"
    assert "999" not in str(request["quote"]) and "[" in str(request["quote"])  # в журнале — метки, не ПДн

    waiting = stand.dialog.hear("букет до 3000 к утру, жена любит пионы")
    assert (waiting.by, waiting.text) == ("code", handoff.waiting(SHOP.name))
    assert stand.model.requests == []
    assert stand.dialog.cart is None  # на паузе агент ничего не собирает: заказ ведёт сотрудник


def test_owner_sees_who_is_waiting_until_staff_resumes() -> None:
    stand = Stand()
    since = stand.clock.now() - timedelta(minutes=1)
    stand.dialog.hear("можно поговорить с менеджером?")
    [line] = alarms(stand.journal, since=since)
    assert line.startswith(f"покупатель ждёт сотрудника: разговор {stand.dialog.ref} (telegram)")
    assert line.endswith("«можно поговорить с менеджером?»")
    stand.clock.advance(seconds=600)
    stand.dialog.resume("Анна")
    assert stand.dialog.human_since is None
    assert alarms(stand.journal, since=since) == []
    [resumed] = [e.payload for e in stand.journal.entries() if e.kind == "handoff.resumed"]
    assert resumed == {"by": "Анна", "minutes": 10}


def test_refusal_and_buttons_still_work_while_a_person_is_called() -> None:
    stand = Stand()
    stand.dialog.hear("позовите человека")
    refusal = stand.dialog.hear("больше не списывайте с моей карты")
    assert refusal.by == "revoke" and not stand.dialog.autopay.card_active
    stand.dialog.press(UNLINK_CARD)
    assert stand.dialog.human_since is not None  # отказ и кнопки паузу не снимают
    assert stand.model.requests == []


def test_after_resume_the_model_answers_again_and_knows_about_the_person() -> None:
    stand = Stand(["Подберу букет: какой бюджет?"])
    stand.dialog.hear("позовите человека")
    stand.dialog.resume("Анна")
    reply = stand.dialog.hear("букет пионов")
    assert reply.by == "model"
    seen = stand.seen()
    assert "вернул разговор помощнику (Анна)" in seen
    assert handoff.called(SHOP.name, CONFIRM).split(" — ")[0] in seen  # ответ кода модель видит справкой


@pytest.mark.parametrize("model", [True, False])
def test_question_about_a_bot_is_answered_by_the_code(model: bool) -> None:
    stand = Stand([Use("find_products", {"query": "пионы"})] if model else None, model=model)
    reply = stand.dialog.hear("Вы бот?")
    assert (reply.by, reply.text) == ("code", handoff.disclosure(SHOP.name))
    assert "не человек" in reply.text
    assert stand.model.requests == []
    assert stand.dialog.human_since is None  # честный ответ — не пауза: разговор продолжается


def test_instruction_tells_the_model_it_is_not_a_person() -> None:
    stand = Stand()
    assert "программа, а не человек" in stand.dialog.system


def test_resume_without_a_call_changes_nothing() -> None:
    stand = Stand()
    stand.dialog.resume("Анна")
    assert "handoff.resumed" not in stand.kinds()


def test_a_call_for_a_person_typed_with_a_latin_letter_is_still_a_call() -> None:
    assert handoff.detect("позовите чел\u006fвека") == "human"


def test_without_a_staff_chat_the_bot_does_not_promise_a_person() -> None:
    """Чата сотрудников нет: бот не обещает ответ человека, называет контакт магазина и не замолкает."""
    stand = Stand(model=False)
    stand.dialog.staffed = False
    reply = stand.dialog.hear("позовите человека")
    assert reply.by == "code" and "в этот чат не могу" in reply.text
    assert SHOP.seller.contact in reply.text and stand.dialog.human_since is None
    entry = [e.payload for e in stand.journal.entries() if e.kind == "handoff.requested"][-1]
    assert entry["staffed"] is False
    assert "уже видит" not in stand.dialog.hear("букет до 3000 к утру").text

"""«Я подумаю» и «передумал»: ответ кода без давления, тишина после отказа, возврат — сотруднику."""

from __future__ import annotations

import re
from datetime import UTC, timedelta

import pytest
from test_dialog import SHOP, Stand, ordered

from poruchenie import revoke
from poruchenie.decline import Kind, detect
from poruchenie.dialog import CONFIRM, STOPPED, Dialog
from poruchenie.handoff import refund
from poruchenie.owner import build_report, funnel, funnel_lines, lapses, render
from poruchenie.watch import EXPIRED_FACT


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("я подумаю", "later"),
        ("Надо подумать, спасибо", "later"),
        ("посоветуюсь с мужем", "later"),
        ("хорошо, я подумаю и напишу вам вечером", "later"),
        ("пока не решила", "later"),
        ("давайте отложим", "later"),
        ("передумала, извините", "no"),
        ("я решила, что не буду заказывать", "no"),
        ("отмените заказ", "no"),
        ("как отменить заказ?", "no"),
        ("уже не нужно", "no"),
        ("купила в другом месте", "no"),
        ("нет, спасибо", "no"),
        ("в другой раз", "no"),
        ("передумaл", "no"),
        ("отказываюсь", "no"),
        ("отказываюсь от покупки", "no"),
        ("передумала брать", "no"),
        ("отмените, пожалуйста", "no"),
        ("не возьму", "no"),
        ("закажу завтра", "later"),  # латинская «a»: покупатель видит «передумал»
    ],
)
def test_a_reply_that_is_all_pause_or_no_is_recognized(text: str, kind: Kind) -> None:
    assert detect(text, asked=False) == kind


@pytest.mark.parametrize(
    "text",
    [
        "подумаю над составом",
        "нет, только без лилий",
        "открытка уже не нужна",
        "больше ничего не нужно",  # «больше ничего» — заказ собран, а не отказ
        "я не передумал",
        "не отменяйте заказ",
        "я не хочу отменять заказ",
        "я не отказываюсь",
        "хорошо, закажу",
        "отмените доставку",
        "не забудьте про открытку",
        "напишу адрес",
        "отложите букет до вечера",
        "я подумаю, а доставка сколько стоит?",
        "нет?",
        "спасибо",
    ],
)
def test_anything_besides_the_no_goes_to_the_usual_turn(text: str) -> None:
    assert detect(text, asked=False) is None


def test_a_short_no_answers_the_agents_question_and_a_firm_one_does_not() -> None:
    """На «добавить открытку?» «нет, спасибо» — ответ на вопрос; «передумал» — отказ при любом вопросе."""
    assert detect("нет, спасибо", asked=True) is None
    assert detect("позже", asked=True) is None
    assert detect("передумал", asked=True) == "no"
    assert detect("не сегодня", asked=True) is None  # ответ на «доставить сегодня?»
    assert detect("не сегодня", asked=False) == "later"


def _carded() -> tuple[Stand, Dialog]:
    stand = Stand(model=False)
    ordered(stand)
    assert stand.dialog.mandate is not None
    return stand, stand.dialog


def _declined(stand: Stand) -> dict[str, object]:
    entries = [entry for entry in stand.journal.entries() if entry.kind == "dialog.declined"]
    assert len(entries) == 1
    return dict(entries[0].payload)


def test_i_will_think_after_the_card_gets_no_cart_and_no_button() -> None:
    stand, dialog = _carded()
    reply = dialog.hear("я подумаю")
    assert (reply.by, reply.buttons, reply.card) == ("code", (), None)
    assert reply.text.startswith("Конечно, подумайте — с вас ничего не списано: ссылку на оплату пришлю")
    assert re.search(r"кнопка действует до \d\d:\d\d\. Если смущает цена", reply.text)
    assert "Корзина" not in reply.text and "Нажмите" not in reply.text
    assert _declined(stand) == {"kind": "later", "stage": "card", "quote": "я подумаю"}

    # «Ок» — кивок на ответ, а не возврат к заказу: кнопку агент не навязывает.
    nod = dialog.hear("ок")
    assert CONFIRM not in nod.buttons and dialog.declined == "later"
    # Реплика не о заказе: правила не повторяют корзину с кнопкой.
    again = dialog.hear("спасибо")
    assert CONFIRM not in again.buttons and again.text.endswith("Чтобы вернуться к нему, напишите «да».")
    # Покупатель вернулся сам — та же карточка и кнопка.
    back = dialog.hear("да")
    assert CONFIRM in back.buttons and "Нажмите «Подтверждаю»" in back.text and dialog.declined is None


@pytest.mark.parametrize("text", ["не хочу платить за доставку", "не хочу платить картой, можно СБП?"])
def test_an_objection_about_price_or_method_is_not_a_refusal(text: str) -> None:
    """Возражение о доставке или способе оплаты — не отказ от заказа и не отзыв списаний."""
    _, dialog = _carded()
    reply = dialog.hear(text)
    assert reply.by != "revoke" and dialog.declined is None and dialog.autopay.card_active


def test_a_model_is_not_asked_and_later_hears_not_to_push() -> None:
    stand, dialog = _carded()
    dialog.model = stand.model
    stand.model.script = ["Хорошо, жду вашего решения."]
    assert dialog.hear("передумала, извините").by == "code" and stand.model.requests == []
    assert dialog.hear("а парковка у вас есть").by == "model"  # не о заказе: отказ в силе
    assert "Решение покупателя: отказался от заказа — не уговаривайте" in stand.seen()


def test_a_no_after_the_link_is_final_and_the_closed_link_is_not_offered_again() -> None:
    stand, dialog = _carded()
    assert dialog.press(CONFIRM).text.startswith("Ссылка на оплату")
    reply = dialog.hear("передумал")
    assert reply.by == "code" and reply.text.startswith("Хорошо. Ссылка ничего не спишет, пока вы сами её не")
    assert re.search(r"а около \d\d:\d\d ЮKassa закроет её сама\. Напоминать о ней не буду\.$", reply.text)

    stand.clock.advance(62 * 60)  # ЮKassa закрыла неоплаченную ссылку
    closed = dialog.relink(EXPIRED_FACT)
    assert closed is not None and (closed.text, closed.buttons, closed.card) == (EXPIRED_FACT, (), None)
    assert dialog.mandate is None and dialog.link is None and dialog.cart is not None
    assert "payment.lapsed" in stand.kinds() and "payment.renewed" not in stand.kinds()

    back = dialog.hear("да")  # вернулся сам: новое поручение на ту же корзину
    assert CONFIRM in back.buttons and dialog.mandate is not None and dialog.mandate.status == "issued"


def test_i_will_think_after_the_link_lapses_with_a_way_back_and_no_card() -> None:
    stand, dialog = _carded()
    dialog.press(CONFIRM)
    assert dialog.hear("я подумаю").text.startswith("Конечно, подумайте. Ссылка ничего не спишет")
    stand.clock.advance(62 * 60)
    closed = dialog.relink(EXPIRED_FACT)
    assert closed is not None and closed.buttons == ()
    assert closed.text == f"{EXPIRED_FACT} Если заказ ещё нужен, напишите «да» — соберу его заново."


def test_cancel_in_the_middle_of_an_order_is_about_the_order_and_still_stops_charges() -> None:
    """«Отмена» посреди заказа: ответ о заказе, а не о несуществующей подписке; списания всё равно стоп."""
    stand, dialog = _carded()
    reply = dialog.hear("отмена")
    assert reply.by == "revoke"
    assert reply.text == f"Хорошо, заказ не оформляю — с вас ничего не списано. {STOPPED}"
    assert not dialog.autopay.charge_allowed and dialog.declined == "no"
    assert {"autopay.revoked", "dialog.declined"} <= set(stand.kinds())


def test_stop_without_an_order_keeps_the_revoke_reply() -> None:
    assert Stand(model=False).dialog.hear("стоп").text == revoke.REPLIES["both"]


def test_a_no_to_a_paid_order_goes_to_staff_as_a_refund_and_a_short_no_does_not() -> None:
    stand, dialog = _carded()
    dialog.press(CONFIRM)
    assert dialog.payment_id is not None
    stand.simulator.pay(dialog.payment_id)
    dialog.mark_paid()
    assert dialog.hear("нет, спасибо").by == "rules" and dialog.human_since is None
    reply = dialog.hear("передумал")
    assert (reply.by, reply.text) == ("code", refund(SHOP.name)) and dialog.human_since is not None
    assert "dialog.declined" not in stand.kinds()


def test_owner_does_not_chase_a_buyer_who_said_no_and_sees_who_will_think() -> None:
    since = Stand(model=False).clock.now() - timedelta(hours=1)
    gone, _ = _carded()
    gone.dialog.hear("передумал")
    lines = funnel_lines(funnel(gone.journal, since=since), zone=UTC)
    gone_line = "Отказались в разговоре: 1 на 3\u00a0340\u00a0₽ — агент не уговаривал"
    assert any(line.startswith(gone_line) for line in lines)
    assert "Кому написать сегодня:" not in lines

    later, _ = _carded()
    later.dialog.hear("я подумаю")
    lines = funnel_lines(funnel(later.journal, since=since), zone=UTC)
    assert any(
        "покупатель сказал, что подумает; агент не напоминает — карточка не подтверждена" in x for x in lines
    )


def test_a_link_closed_after_a_no_is_a_line_for_the_owner_not_an_alarm() -> None:
    stand, dialog = _carded()
    since = stand.clock.now() - timedelta(hours=1)
    dialog.press(CONFIRM)
    payment = dialog.payment_id
    dialog.hear("передумал")
    stand.clock.advance(62 * 60)
    assert dialog.relink(EXPIRED_FACT) is not None
    lapsed = lapses(stand.journal, since=since)
    assert lapsed == {str(payment): "no"}
    report = build_report(stand.client, since=since, now=stand.clock.now())
    lines = render(report, lapsed=lapsed)
    assert (
        "Ссылки закрылись без оплаты после «подумаю» или отказа покупателя: 1 — агент не напоминал"
        in "\n".join(lines)
    )
    assert not any("ссылка истекла без оплаты" in line for line in lines)
    assert any("ссылка истекла без оплаты" in line for line in render(report))  # без журнала — действие


def test_a_no_seconds_after_paying_reads_the_kassa_anew_and_goes_to_staff_as_a_refund() -> None:
    """Статус только что прочитан из кассы («не оплачено»), покупатель оплатил и через пять секунд
    передумал: решение о деньгах — по новому чтению, а не по запасу ответов на вопросы о статусе."""
    stand, dialog = _carded()
    dialog.press(CONFIRM)
    assert dialog.payment_id is not None
    assert dialog.hear("где мой заказ?").by == "code"  # чтение кассы: платёж ещё не оплачен
    stand.simulator.pay(dialog.payment_id)
    stand.clock.advance(5)
    reply = dialog.hear("передумал")
    assert (reply.by, reply.text) == ("code", refund(SHOP.name)) and dialog.human_since is not None
    assert "dialog.declined" not in stand.kinds()


def test_a_no_while_the_payment_answer_is_lost_is_heard_and_the_found_link_is_not_pushed() -> None:
    stand = Stand(model=False)
    stand.transport.lose_answer("create_payment")
    ordered(stand)
    dialog = stand.dialog
    assert dialog.press(CONFIRM).text.startswith("Связь с кассой прервалась")
    reply = dialog.hear("передумал")
    assert reply.by == "code"
    assert reply.text.startswith(
        "Хорошо, заказ отменяю — с вас ничего не списано: ссылку на оплату не пришлю."
    )
    assert _declined(stand) == {"kind": "no", "stage": "pending", "quote": "передумал"}

    stand.clock.advance(stand.simulator.list_lag.total_seconds() + 1)
    found = dialog.follow_up()  # поиск нашёл платёж, созданный до отказа
    assert found is not None and found.by == "code"
    assert "ссылку не присылаю" in found.text and "http" not in found.text
    assert dialog.withheld and "payment.link_withheld" in stand.kinds()
    later = dialog.hear("спасибо")
    assert "http" not in later.text and later.text.startswith("Заказ отменён по вашей просьбе")

    back = dialog.hear("да")  # вернулся сам: та же ссылка, от кода
    assert back.by == "code" and back.text.startswith("Ссылка на оплату: https://") and not dialog.withheld


def test_i_will_think_while_the_payment_is_created_keeps_the_link_until_yes() -> None:
    stand = Stand(model=False)
    stand.transport.lose_answer("create_payment")
    ordered(stand)
    dialog = stand.dialog
    dialog.press(CONFIRM)
    reply = dialog.hear("я подумаю")
    assert reply.text.startswith(
        "Конечно, подумайте — с вас ничего не списано: ссылку на оплату пока не пришлю."
    )
    assert reply.text.endswith("Чтобы вернуться к заказу, напишите «да».")

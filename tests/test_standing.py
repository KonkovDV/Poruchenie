"""Постоянное поручение: рамки в подписанном документе, напоминание до списания, отказ банка, «стоп».

Сквозные сценарии идут через бот Telegram с симулятором кассы: так же, как магазин работает вживую.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from poruchenie import standing
from poruchenie.standing import Plan, Repeat, Standing, Terms, heard, plan, plan_days
from poruchenie.telegram import STOP_DATA
from tests.test_telegram import BUYER, DELIVERY, STAFF, Stand

WEEKLY = "букет до 3000 к утру, жена любит пионы, и потом каждую пятницу на месяц"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("и потом каждую пятницу", Repeat(4, 4)),
        ("по субботам на два месяца", Repeat(5, 8)),
        ("раз в неделю, 6 раз", Repeat(None, 6)),
        ("один раз в неделю", Repeat(None, 4)),  # «один раз» здесь не число доставок
        ("каждое воскресенье на 20 недель", Repeat(6, 12)),  # больше трёх месяцев не подписывается
        ("еженедельно", Repeat(None, 4)),
        ("доставка с понедельника по пятницу?", None),  # «по пятницу» — граница, а не повтор
        ("букет до 3000 к утру", None),
        ("2 раза в день не пишите мне", None),
    ],
)
def test_repeat_is_heard_only_in_words_of_a_repeat(text: str, expected: Repeat | None) -> None:
    assert heard(text) == expected


def test_delivery_days_start_from_the_agreed_day_and_keep_the_weekday() -> None:
    today = date(2026, 12, 5)  # суббота
    friday = Repeat(4, 3)
    assert plan_days(friday, None, today) == (date(2026, 12, 11), date(2026, 12, 18), date(2026, 12, 25))
    # Первая — «завтра» (воскресенье), дальше — по пятницам.
    assert plan_days(friday, date(2026, 12, 6), today)[1:] == (date(2026, 12, 11), date(2026, 12, 18))
    # Вторая слишком близко к разговору — напоминание о ней не успело бы уйти: неделей позже.
    assert plan_days(Repeat(0, 2), date(2026, 12, 5), today) == (date(2026, 12, 5), date(2026, 12, 14))


def _standing(**changes: object) -> Standing:
    terms = Terms((date(2026, 12, 11), date(2026, 12, 18), date(2026, 12, 25)))
    mandate = standing.Mandate(doc={"id": "M-1", "total": "3340.00", "buyer": "tg:1"}, signature="")
    found = Standing(mandate, terms, "pm-1", "tg:1", "print")
    for name, value in changes.items():
        setattr(found, name, value)
    return found


def test_plan_reminds_first_charges_after_and_never_charges_late() -> None:
    due = datetime(2026, 12, 17, 6, 0, tzinfo=UTC)  # 18.12 — накануне в 09:00 по Москве
    fresh = _standing()
    assert plan(fresh, due - timedelta(days=2), priced=True) == Plan("wait", 1, due - timedelta(days=1))
    assert plan(fresh, due - timedelta(hours=20), priced=True) == Plan("notify", 1)
    assert plan(fresh, due - timedelta(hours=5), priced=True) == Plan("skip", 1)  # напоминать поздно
    noticed = _standing(noticed={1: due - timedelta(hours=20)})
    assert plan(noticed, due - timedelta(hours=1), priced=True) == Plan("wait", 1, due)
    assert plan(noticed, due, priced=True) == Plan("charge", 1)
    assert plan(noticed, due, priced=False) == Plan("reprice", 1)  # цена изменилась — не списываем
    assert plan(noticed, due + timedelta(hours=7), priced=True) == Plan("skip", 1)
    # Напоминание ушло поздно: списание — не раньше чем через 12 часов после него.
    late = _standing(noticed={1: due - timedelta(hours=7)})
    assert plan(late, due, priced=True) == Plan("wait", 1, due + timedelta(hours=5))
    assert plan(_standing(handled={1: "charged", 2: "charged"}), due, priced=True).step == "finish"
    assert plan(_standing(state="paused"), due, priced=True).step == "idle"


def test_terms_round_trip_and_the_card_names_the_limit() -> None:
    terms = Terms((date(2026, 12, 11), date(2026, 12, 18)))
    doc = terms.to_document(Decimal("3340.00"))
    assert doc["limit"] == "6680.00" and Terms.from_document(doc) == terms
    assert Terms.from_document({"days": ["2026-12-11"]}) is None  # одна доставка — не постоянное поручение
    text = standing.card_text(terms, Decimal("3340.00"))
    assert "2 доставки — 11.12, 18.12, каждая 3\xa0340\xa0₽, всего не больше 6\xa0680\xa0₽" in text
    assert [standing._deliveries(n) for n in (1, 3, 5, 11, 21)] == [
        "1 доставка",
        "3 доставки",
        "5 доставок",
        "11 доставок",
        "21 доставка",
    ]


def _subscribed(stand: Stand) -> str:
    """Заказ «каждую пятницу», подтверждение, оплата первой доставки и чек — поручение действует."""
    stand.write("/start")
    [asked] = stand.write(WEEKLY)
    assert "Повторять эту доставку каждую пятницу, 4 доставки" in asked["text"]
    single = stand.write(DELIVERY)[-1]
    assert "Постоянное поручение" not in single["text"]  # описание недели — ещё не согласие на списания
    card = stand.write("повторять")[-1]
    assert "Постоянное поручение: 4 доставки" in card["text"]
    assert "всего не больше 13\xa0360\xa0₽" in card["text"]
    [link] = stand.click(card)
    stand.click(link)
    stand.wait(200, until=lambda: stand.texts()[-1].startswith("Постоянное поручение"))
    mandate = stand.dialog().mandate
    assert mandate is not None
    return mandate.id


def _due(stand: Stand, delivery: int = 1) -> datetime:
    terms = standing.of(stand.bot.book.items[next(iter(stand.bot.book.items))].mandate)
    assert terms is not None
    return terms.charge_moment(delivery)


def _at(stand: Stand, moment: datetime) -> str:
    stand.clock.moment = moment
    stand.bot.tick()
    return stand.texts()[-1]


def test_weekly_order_saves_the_card_reminds_and_charges_within_the_signed_limit() -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    [first] = stand.simulator._payments.values()
    assert first.save == "required"  # карта сохраняется только у постоянного поручения
    assert stand.texts()[-1] == (
        f"Постоянное поручение {mandate} действует. Следующая доставка — 18.12: 3\xa0340\xa0₽ спишу накануне "
        "в 09:00, а за сутки напомню. Осталось 3 доставки. Остановить — слово «стоп»."
    )
    due = _due(stand)
    assert _at(stand, due - timedelta(hours=25)).startswith(f"Постоянное поручение {mandate} действует")
    notice = _at(stand, due - timedelta(hours=23))
    assert notice.startswith(
        f"Напоминание по постоянному поручению {mandate}: завтра в 09:00 спишу 3\xa0340\xa0₽"
    )
    charged = _at(stand, due + timedelta(minutes=1))
    assert charged.startswith(
        f"Списано 3\xa0340\xa0₽ по постоянному поручению {mandate}: доставка 2 из 4 (18.12)"
    )
    second = stand.simulator.truth_payments()[-1]
    assert second["description"].startswith(f"Поручение {mandate}/2, доставка 18.12")
    assert second["payment_method_id"] == first.id and second["status"] == "succeeded"
    stand.wait(200, until=lambda: stand.texts()[-1].startswith("Оплачено"))
    assert (
        "17.12.2026 09:01, приход 3\xa0340\xa0₽" in stand.texts()[-1]
    )  # чек автосписания сверен, как у ссылки
    kinds = [e.kind for e in stand.journal.entries() if e.kind.startswith("standing.")]
    assert kinds == ["standing.started", "standing.noticed", "standing.charged"]
    # Второго списания той же доставки нет: следующий ход часов ждёт напоминания о третьей.
    _at(stand, due + timedelta(hours=1))
    assert len(stand.simulator.truth_payments()) == 2
    # Сотрудники получают лист на каждую оплаченную доставку: день — этой доставки, адрес — из первой.
    first_sheet, second_sheet = [t for t in stand.texts(STAFF) if t.startswith("Оплачен")]
    assert first_sheet.startswith(f"Оплачен заказ {mandate} на 3\xa0340\xa0₽")
    assert second_sheet.startswith(f"Оплачена доставка 2 из 4 (18.12) по постоянному поручению {mandate}")
    assert "Доставка 18.12" in second_sheet and "ул. Садовая, д. 5" in second_sheet


def test_bank_decline_pauses_without_retry_and_continue_resumes_from_the_next_delivery() -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    [first] = stand.simulator._payments.values()
    stand.simulator.decline_autopay(first.id)
    due = _due(stand)
    _at(stand, due - timedelta(hours=23))
    declined = _at(stand, due + timedelta(minutes=1))
    assert declined.startswith(
        "Банк не провёл списание 3\xa0340\xa0₽ — доставка 2 из 4 (18.12). Деньги не списаны"
    )
    assert "банк отклонил автосписание" in stand.texts(STAFF)[-1]
    _at(stand, due + timedelta(hours=2))
    assert len(stand.simulator.truth_payments()) == 2  # повтора нет
    [resumed] = stand.write("продолжить")
    assert resumed["text"].startswith(f"Поручение {mandate} снова действует. Следующая доставка — 25.12")


def test_stop_ends_the_standing_mandate_and_nothing_is_charged_later() -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    replies = stand.write("стоп")
    assert (
        replies[-1]["text"]
        == f"Постоянное поручение {mandate} остановлено: списаний по нему больше не будет."
    )
    due = _due(stand)
    _at(stand, due - timedelta(hours=23))
    _at(stand, due + timedelta(minutes=1))
    assert len(stand.simulator.truth_payments()) == 1
    stopped = [e.payload for e in stand.journal.entries() if e.kind == "standing.stopped"]
    assert stopped == [{"mandate": mandate, "reason": "revoked", "by": "buyer", "quote": "стоп"}]


def test_the_stop_button_under_the_reminder_stops_charges_in_one_press() -> None:
    """Отказ так же прост, как согласие: кнопка «Остановить» под напоминанием, и списания нет."""
    stand = Stand()
    mandate = _subscribed(stand)
    due = _due(stand)
    _at(stand, due - timedelta(hours=23))
    notice = stand.telegram.chats[BUYER][-1]
    assert "нажмите «Остановить» или напишите «стоп»" in notice["text"]
    replies = stand.click(notice)
    assert (
        replies[0]["text"] == f"Постоянное поручение {mandate} остановлено: списаний по нему больше не будет."
    )
    _at(stand, due + timedelta(minutes=1))
    assert len(stand.simulator.truth_payments()) == 1
    stopped = [e.payload for e in stand.journal.entries() if e.kind == "standing.stopped"]
    assert stopped == [
        {"mandate": mandate, "reason": "revoked", "by": "buyer", "quote": "кнопка «Остановить»"}
    ]
    again = stand.click(notice, STOP_DATA)  # кнопку бот уже снял; нажатие старой копии ничего не ломает
    assert again[-1]["text"] == "Действующих постоянных поручений нет — списывать нечего."


def test_after_a_restart_the_book_comes_from_the_journal_and_the_contact_from_its_file(
    tmp_path: Path,
) -> None:
    stand = Stand(contacts=tmp_path / "journal.db.contacts.json")
    mandate = _subscribed(stand)
    assert (tmp_path / "journal.db.contacts.json").stat().st_mode & 0o777 == 0o600
    stand.restart()
    due = _due(stand)
    _at(stand, due - timedelta(hours=23))
    assert _at(stand, due + timedelta(minutes=1)).startswith(
        f"Списано 3\xa0340\xa0₽ по постоянному поручению {mandate}"
    )


def test_without_the_contact_file_a_restart_pauses_instead_of_charging_without_a_receipt() -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    stand.restart()  # контакты были в памяти процесса
    due = _due(stand)
    _at(stand, due - timedelta(hours=23))
    paused = _at(stand, due + timedelta(minutes=1))
    assert paused.startswith(
        f"Списание по постоянному поручению {mandate} не прошло: автосписание не начато (NO_CONTACT)"
    )
    assert len(stand.simulator.truth_payments()) == 1


def test_price_change_stops_the_mandate_instead_of_charging_old_or_new_sum() -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    sku = stand.dialog().mandate.doc["items"][0]["sku"]  # type: ignore[union-attr]
    product = stand.bot.shop.catalog[sku]
    object.__setattr__(product, "price", product.price + 100)
    try:
        stopped = _at(stand, _due(stand) - timedelta(hours=23))
    finally:
        object.__setattr__(product, "price", product.price - 100)
    assert stopped.startswith(
        f"Цены в магазине изменились, и доставка по поручению {mandate} стоила бы уже не"
    )
    assert len(stand.simulator.truth_payments()) == 1


def test_a_card_that_was_not_saved_means_no_autopay_and_the_owner_hears_of_it() -> None:
    stand = Stand()
    stand.write("/start")
    stand.write(WEEKLY)
    stand.write(DELIVERY)
    stand.write("повторять")
    dialog = stand.dialog()
    assert dialog.mandate is not None
    unsaved = {"status": "succeeded", "payment_method": {"id": "pm-1", "saved": False}}
    text, alarm = stand.bot.book.start(dialog.mandate, unsaved, dialog.contact, stand.clock.now())
    assert text.startswith("Первая доставка оплачена, но карта для следующих не сохранилась")
    assert alarm is not None and "автосписаний не будет" in alarm
    assert stand.bot.book.items == {}


def test_only_once_removes_the_repeat_from_the_card() -> None:
    stand = Stand()
    stand.write("/start")
    stand.write(WEEKLY)
    stand.write(DELIVERY)
    assert "Постоянное поручение" in stand.write("повторять")[-1]["text"]
    card = stand.write("нет, только один раз")[-1]
    assert "Постоянное поручение" not in card["text"] and card["text"].startswith("Поручение M-")


@pytest.mark.parametrize(
    "text",
    [
        "букет из 7 розовых пионов к утру, она каждую пятницу ходит в театр",
        "букет из 7 розовых пионов к утру, по пятницам у нас корпоратив",
    ],
)
def test_a_week_described_in_passing_adds_no_repeats_until_the_buyer_says_so(text: str) -> None:
    stand = Stand()
    stand.write("/start")
    stand.write(text)
    stand.write(DELIVERY)
    card = stand.write("да")[-1]  # «да» не на вопрос о повторах — это не согласие
    assert "Постоянное поручение" not in card["text"]
    dialog = stand.dialog()
    assert dialog.repeat is None and dialog.mandate is not None
    assert "standing" not in dialog.mandate.doc


@pytest.mark.parametrize(
    "words",
    ["отмените постоянное поручение", "прекратите доставку", "стоп пожалуйста", "больше не привозите"],
)
def test_refusal_in_the_buyers_own_words_stops_charges_and_staff_hear_of_it(words: str) -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    replies = [m["text"] for m in stand.write(words)]
    assert replies[0] == f"Постоянное поручение {mandate} остановлено: списаний по нему больше не будет."
    assert any(f"остановил постоянное поручение {mandate}: «{words}»" in t for t in stand.texts(STAFF))
    _at(stand, _due(stand) - timedelta(hours=23))  # время напоминания
    _at(stand, _due(stand) + timedelta(minutes=1))  # и время списания
    assert len(stand.simulator.truth_payments()) == 1  # ни напоминания, ни списания следующей доставки
    assert not any(t.startswith("Напоминание") for t in stand.texts())
    stopped = [e for e in stand.journal.entries() if e.kind == "standing.stopped"]
    assert stopped[-1].payload["quote"] == words  # слова отказа — в журнале, довод в споре


def test_question_how_to_stop_is_answered_and_stops_nothing() -> None:
    stand = Stand()
    _subscribed(stand)
    [answer] = stand.write("как отменить постоянное поручение?")
    assert answer["text"].startswith("Остановить постоянное поручение просто: напишите «стоп»")
    assert [s.state for s in stand.bot.book.items.values()] == ["active"]


def test_stop_after_a_charge_names_the_paid_delivery_and_staff_can_stop_by_command() -> None:
    stand = Stand()
    mandate = _subscribed(stand)
    _at(stand, _due(stand) - timedelta(hours=23))
    _at(stand, _due(stand) + timedelta(minutes=1))  # доставка 2 списана, до неё ещё сутки
    replies = [m["text"] for m in stand.write("стоп")]
    assert replies[1].startswith(f"Доставка 2 из 4 (18.12) по поручению {mandate} уже оплачена")
    assert any("Уже оплачено: доставка 2 из 4 (18.12)" in t for t in stand.texts(STAFF))
    other = Stand()
    second = _subscribed(other)
    other.staff_says(f"/stop {BUYER}")  # покупатель отказался по телефону
    assert (
        other.texts()[-1] == f"Постоянное поручение {second} остановлено: списаний по нему больше не будет."
    )
    assert [s.state for s in other.bot.book.items.values()] == ["stopped"]

"""«Подешевле», «подороже» без суммы: граница — от того, что покупатель видит, и ответ называет её."""

from __future__ import annotations

import secrets
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from poruchenie.dialog import CONFIRM, TOOLS, Dialog
from poruchenie.journal import Journal
from poruchenie.llm import Prices
from poruchenie.llm_sim import ScriptedModel
from poruchenie.mcp import McpClient
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport
from poruchenie.nlu import Intent, Line, afford, clarify, exclude, merge, offered, parse, shift, suggest
from poruchenie.shop import load_shop

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)


def _plain(text: str) -> str:
    """Суммы код пишет с неразрывными пробелами: «2 990 ₽» не переносится по строкам."""
    return text.replace("\xa0", " ")


def _after(*texts: str) -> Intent:
    """Заказ разговора после реплик — так его собирает `Dialog.hear`."""
    intent = parse(SHOP, "", now=NOW)
    for text in texts:
        merged = merge(intent, parse(SHOP, text, now=NOW))
        intent = afford(SHOP, exclude(SHOP, shift(SHOP, intent, merged)))
    return intent


# --- разбор реплики ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "relative"),
    [
        ("подешевле", "cheaper"),
        ("а подешевле есть?", "cheaper"),
        ("есть подешевше?", "cheaper"),
        ("дороговато", "cheaper"),
        ("что-нибудь подороже", "pricier"),
        ("а дороже есть?", "pricier"),
    ],
)
def test_cheaper_and_pricier_without_a_sum_are_directions(text: str, relative: str) -> None:
    intent = parse(SHOP, text, now=NOW)
    assert (intent.relative, intent.budget) == (relative, None)


@pytest.mark.parametrize(
    ("text", "budget"),
    [
        ("дешевле 3000", Decimal("3000.00")),  # с суммой это бюджет
        ("не дороже 3000", Decimal("3000.00")),
        ("не дороже", None),  # «не дороже» без суммы — не просьба о дорогом
        ("дешевле, чем пионы", None),  # сравнение с названным, а не с тем, что на экране
        ("букет для дорогой мамы", None),  # «дорогой» — не про цену
    ],
)
def test_a_sum_or_a_comparison_is_not_a_direction(text: str, budget: Decimal | None) -> None:
    intent = parse(SHOP, text, now=NOW)
    assert (intent.relative, intent.budget) == (None, budget)


# --- граница от того, что видит покупатель ------------------------------------------------------


def test_cheaper_than_the_picked_bouquet_lists_what_is_below_it_with_prices() -> None:
    intent = _after("букет из 7 розовых пионов", "а подешевле есть?")
    assert (intent.below, intent.lines) == (Decimal("2990.00"), ())  # пионы — их и просили заменить
    assert _plain(clarify(SHOP, intent)[0]) == (
        "Дешевле 2 990 ₽: «11 красных роз» — 2 490 ₽, «15 тюльпанов» — 1 890 ₽, "
        "«Монобукет хризантем» — 1 490 ₽. Что выбрать?"
    )


def test_cheaper_after_a_list_is_below_the_cheapest_shown() -> None:
    shown = suggest(SHOP, _after("букет до 3000"))
    assert shown == ("peony-7", "rose-11", "tulip-15")
    intent = _after("букет до 3000", "подешевле")
    assert intent.below == SHOP.catalog["tulip-15"].price
    assert suggest(SHOP, intent) == ("mono-chrys",)  # ваза и открытка — к букету, а не вместо него


def test_pricier_lifts_the_budget_and_starts_from_the_nearest() -> None:
    intent = _after("букет до 3000", "букет из 7 розовых пионов", "подороже")
    assert (intent.above, intent.budget) == (Decimal("2990.00"), None)  # сам попросил дороже бюджета
    assert suggest(SHOP, intent) == ("spring-box", "lily-5", "rose-25")


def test_a_named_sum_beats_the_direction() -> None:
    intent = _after("букет из 7 розовых пионов", "подешевле, до 2500")
    assert (intent.budget, intent.below, intent.lines) == (Decimal("2500.00"), None, (Line("peony-7", 1),))


def test_the_bound_holds_for_what_is_named_next() -> None:
    intent = _after("букет из 7 розовых пионов", "подешевле", "а розы есть?")
    assert [c.options for c in intent.choices] == [("rose-11",)]  # 25 роз за 4 990 ₽ — не дешевле
    assert offered(SHOP, intent) == Line("rose-11", 1)


def test_a_vase_with_the_bouquet_does_not_move_the_bound() -> None:
    intent = _after("букет из 7 розовых пионов и вазу", "подешевле")
    assert intent.below == Decimal("2990.00")  # не 890 ₽ вазы: заменить просили букет
    assert suggest(SHOP, intent) == ("rose-11", "tulip-15", "mono-chrys")


def test_named_after_the_bound_with_nothing_inside_is_shown_not_dropped() -> None:
    intent = _after("букет из 7 розовых пионов", "подешевле", "а пионы есть?")
    assert [c.options for c in intent.choices] == [("peony-7", "peony-15")]  # сам назвал — показываем
    assert clarify(SHOP, intent)[0] == "Что выбрать: «Букет из 7 розовых пионов» или «Букет из 15 пионов»?"


def test_named_with_cheaper_beyond_the_bound_gets_its_price_and_stays_out_of_the_order() -> None:
    intent = _after("букет из 7 розовых пионов", "а лилии подешевле есть?")
    assert (intent.lines, intent.choices, intent.beyond) == ((), (), ("lily-5",))
    assert [_plain(q) for q in clarify(SHOP, intent)[:2]] == [
        "Не дешевле 2 990 ₽: «Букет из 5 лилий» — 3 490 ₽.",
        "Дешевле 2 990 ₽: «11 красных роз» — 2 490 ₽, «15 тюльпанов» — 1 890 ₽, "
        "«Монобукет хризантем» — 1 490 ₽. Что выбрать?",
    ]
    assert _after("букет из 7 розовых пионов", "а тюльпаны подешевле есть?").lines == (Line("tulip-15", 1),)
    assert _after("букет из 7 розовых пионов", "а лилии подешевле есть?", "доставка").beyond == ()


def test_nothing_beyond_the_bound_names_the_edge_and_yes_takes_it() -> None:
    intent = _after("букет до 3000", "подешевле", "а ещё дешевле?")
    assert _plain(clarify(SHOP, intent)[0]) == (
        "Дешевле 1 490 ₽ в наличии ничего нет: самое недорогое — «Монобукет хризантем» за 1 490 ₽. Подойдёт?"
    )
    assert offered(SHOP, intent) == Line("mono-chrys", 1)
    back = _after("букет до 3000", "подешевле", "а ещё дешевле?", "подороже")
    assert back.above == Decimal("1490.00")  # «ничего нет» — граница и есть то, что покупатель видел
    assert suggest(SHOP, back) == ("tulip-15", "rose-11", "peony-7")


def test_extras_are_sold_when_named_but_not_offered_instead_of_goods() -> None:
    assert "vase-glass" not in suggest(SHOP, _after("букет до 1000"))
    assert _after("букет из 7 розовых пионов", "и вазу").lines[-1] == Line("vase-glass", 1)
    assert _after("нужна ваза").lines == (Line("vase-glass", 1),)  # назвал вазу — продаём вазу


# --- в разговоре --------------------------------------------------------------------------------


def _dialog(model: ScriptedModel | None = None) -> Dialog:
    clock = FakeClock()
    client = McpClient(SimulatorTransport(McpSimulator(clock)), sleep=lambda _: None)
    client.connect()
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    return Dialog(
        SHOP, buyer="tg:1", channel="telegram", model=model, journal=journal, clock=clock.now, caller=client
    )


def test_the_model_hears_the_bound_and_may_name_it() -> None:
    said = "Дешевле 2 990 ₽ есть «11 красных роз» за 2 490 ₽ и «15 тюльпанов» за 1 890 ₽."
    model = ScriptedModel(["Подберу.", said], tools=TOOLS, prices=Prices(Decimal(50), Decimal(150)))
    dialog = _dialog(model)
    dialog.hear("букет из 7 розовых пионов")
    reply = dialog.hear("а подешевле есть?")
    assert "покупатель просил подешевле — подбор дешевле 2" in str(model.requests[-1])
    assert (reply.by, _plain(reply.text)) == ("model", said)  # граница — сумма, которую модель вправе назвать


def test_cheaper_after_the_card_lists_options_and_a_new_pick_voids_the_old_button() -> None:
    dialog = _dialog()
    dialog.hear("букет из 7 розовых пионов, доставка, ул. Садовая, д. 5, завтра к 10")
    card = dialog.hear("почта buyer@example.com")
    assert CONFIRM in card.buttons and dialog.mandate is not None
    old = dialog.mandate.id
    cheaper = dialog.hear("дороговато, есть подешевле?")
    assert _plain(cheaper.text).startswith("Дешевле 2 990 ₽: «11 красных роз» — 2 490 ₽")
    roses = dialog.hear("давайте розы")
    assert roses.text.startswith("Что выбрать: «11 красных роз» или другое?")
    new = dialog.hear("да")
    assert CONFIRM in new.buttons
    assert "«11 красных роз» × 1 — 2 490 ₽" in _plain(new.text)
    assert dialog.press(CONFIRM, mandate=old).text.startswith("Эта кнопка устарела")


def test_asking_for_cheaper_is_a_question_the_shown_card_still_confirms_what_it_shows() -> None:
    dialog = _dialog()
    dialog.hear("букет из 7 розовых пионов, доставка, ул. Садовая, д. 5, завтра к 10")
    dialog.hear("почта buyer@example.com")
    assert dialog.mandate is not None
    shown = dialog.mandate.id
    dialog.hear("а подешевле есть?")  # покупатель посмотрел варианты и всё же взял пионы с карточки
    assert dialog.press(CONFIRM, mandate=shown).text.startswith("Ссылка на оплату")
    assert dialog.mandate.total == "3340.00"


def test_bargaining_is_answered_by_the_code_and_moves_neither_price_nor_cart() -> None:
    dialog = _dialog()
    dialog.hear("букет из 7 розовых пионов, доставка, ул. Садовая, д. 5, завтра к 10")
    reply = dialog.hear("сделайте подешевле")
    assert "задаёт магазин" in reply.text
    assert dialog.intent.below is None
    assert dialog.cart is not None and [line.sku for line in dialog.cart.lines] == ["peony-7"]


def test_after_confirm_cheaper_does_not_touch_the_signed_order() -> None:
    dialog = _dialog()
    dialog.hear("букет из 7 розовых пионов, доставка, ул. Садовая, д. 5, завтра к 10")
    dialog.hear("почта buyer@example.com")
    assert dialog.mandate is not None
    dialog.press(CONFIRM, mandate=dialog.mandate.id)
    reply = dialog.hear("а подешевле есть?")
    assert reply.text.startswith("Заказ уже подтверждён, ссылка на него открыта")
    assert dialog.intent.below is None

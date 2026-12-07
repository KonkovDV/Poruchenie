"""Отказ от автосписаний: его распознаёт словарь до модели и без неё.

Покупатель пишет об отказе по-разному: «больше не списывайте», «отвяжите карту», «отмените
подписку», «стоп». Распознаёт отказ словарь, а не модель: модель можно уговорить, и она бывает
недоступна, а отказ должен сработать всегда. Списания останавливаются сразу. Граница словаря:
частые формулировки он знает (они в тестах), новую может пропустить.
Удерживающее предложение агент может показать только после остановки и только как необязательное.
Слова покупателя, время и канал пишутся в журнал: по нему видно, когда и как он отказался.

Подписка и карта — разные флаги. Можно отменить подписку, а можно только отвязать карту и дальше
платить по ссылке. Вопрос «как отменить подписку?» — ещё не отказ: агент отвечает кнопкой отмены.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal

from poruchenie.canonical import JsonValue
from poruchenie.visible import forms

Scope = Literal["card", "subscription", "both"]

# «не отменяйте подписку», «не надо отвязывать карту» — не отказ. Просмотр назад в Python
# только фиксированной длины, поэтому по одному на каждую форму отрицания.
_NOT = (
    r"(?<!\bне\s)(?<!\bне\sнадо\s)(?<!\bне\sнужно\s)(?<!\bне\sстоит\s)(?<!\bне\sхочу\s)"
    r"(?<!\bне\sбуду\s)(?<!\bне\sпросил\s)"
)
_CARD_VERB = r"(отвяж|отвяз|удал|убер|убир|сотр|отключ|отцеп|забуд)"
_CHARGE = r"(списыва|снима|спиш|сним|спис)"
_STOP_VERB = r"(отмен|отключ|останов|прекрат|выключ|заблок|блокир|запрет)"
_REFUSE = r"\bотка[зж]\w*\s+от\s+(\w+\s+)?"  # «отказываюсь от», «откажусь от»
CARD_PATTERNS = (
    rf"\bне\s+(?:\w+\s+){{0,3}}{_CHARGE}\w*",  # «не списывайте», «не надо больше ничего снимать»
    rf"\b(хватит|прекрат\w*|перестан\w*|останов\w*)\s+(?:\w+\s+)?{_CHARGE}\w*",  # «хватит списывать»
    # «прекратите брать деньги»; «перестаньте брать деньги за доставку» — про цену, не про списания.
    r"\b(хватит|прекрат\w*|перестан\w*)\s+брать\s+(?:\w+\s+){0,2}деньг\w*+(?!\s+за\b)",
    r"\bбольше\s+(?:\w+\s+){0,3}не\s+берите\b",  # «больше ничего с меня не берите»
    _NOT + rf"\b{_CARD_VERB}\w*\s+(\w+\s+)?(карт|автоплат|автосписан|платежн\w*\s+данн)",
    # «карту отвяжите», «карту мою уберите»; «карту не отвязывайте» — не отказ.
    rf"\bкарт\w*\s+(?:(?!не\b)\w+\s+)?{_CARD_VERB}\w*",
    _NOT + rf"\b{_STOP_VERB}\w*\s+(\w+\s+)?(автоплат|автосписан|списани)\w*",
    _NOT + _REFUSE + r"(автоплат|автосписан|списани)\w*",
    _NOT + r"\b(отзыва|отзов|отозв)\w*\s+(\w+\s+)?(согласи|разрешени)\w*",
)
# «Уберите карточку из заказа» в цветочном магазине — про открытку, а не про банковскую карту.
# Заменяется только сама эта «карточка»: «отвяжите карту и уберите вазу из заказа» остаётся отказом.
GREETING_CARD = re.compile(r"\bкарточк\w*(?=\s+(?:\w+\s+){0,2}из\s+(?:заказа|корзины|букета)\b)")
SUBSCRIPTION_PATTERNS = (
    _NOT + rf"\b{_STOP_VERB}\w*\s+(\w+\s+)?(подписк|автопродл)\w*",
    _NOT + _REFUSE + r"подписк\w*",
    _NOT + r"\bотпи(ш|сать|сыва)\w*",  # «отпишите меня», «хочу отписаться»
)
# Отказ платить вообще: и подписка, и карта. «Не списывайте» — только карта: подписка остаётся
# и оплачивается по ссылке, так покупатель ничего не теряет без своего решения.
ALL_PATTERNS = (
    # «Не хочу больше платить»; «не хочу платить за доставку», «…картой, можно СБП?» — возражение о цене или
    # способе оплаты, а не отказ от списаний: его ведёт обычный ход.
    r"\bне\s+(?:хочу|буду|желаю|собираюсь|намерен\w*)\s+(?:\w+\s+){0,2}плат\w*+"
    r"(?!\s+(?:за\s+(?!подписк|эт)|картой|карточкой|наличн|сбп|через|по\s+(?:qr|ссылк|сбп)|столько|так\s+много"
    r"|заранее|вперед|сразу|сейчас|полностью|онлайн))",
    r"\bотмен\w*[\s,]+(?:пожалуйста[\s,]+)?вс[её]\b",  # «отмените, пожалуйста, всё»
)
STOP_WORDS = frozenset({"стоп", "stop", "хватит", "отмена"})
QUESTION = re.compile(r"^\s*(как|где|можно\s+ли|могу\s+ли|а\s+как)\b.*\?\s*$")

# Ответы говорят только то, что код сделал сам: остановил списания в магазине и записал слова
# покупателя. Отвязать карту в ЮKassa через MCP нельзя — такого инструмента нет, поэтому
# «карта отвязана» агент не обещает: с сохранённой карты магазин просто больше не списывает.
REPLIES: dict[Scope, str] = {
    "card": (
        "Новых списаний с сохранённой карты не будет: без вашего нового подтверждения магазин "
        "её не использует. Подписка остаётся, следующий заказ — по ссылке. Ваши слова записаны со временем."
    ),
    "subscription": (
        "Подписка в магазине отменена: новых списаний по ней не будет. Ваши слова записаны со временем."
    ),
    "both": (
        "Подписка в магазине отменена, списания с сохранённой карты остановлены — новых списаний не будет. "
        "Ваши слова записаны со временем."
    ),
}


@dataclass(frozen=True)
class Refusal:
    scope: Scope
    quote: str
    confirmed: bool  # False — вопрос «как отменить?»: агент показывает кнопку, а не отменяет молча
    # Отказ без предмета: «стоп», «отмена», «не хочу платить». Посреди неоплаченного заказа это ещё и
    # отказ от заказа — ответ о нём (`Dialog._refuse`), а списания останавливаются всё равно.
    general: bool = False


@dataclass(frozen=True)
class Autopay:
    """Отказы покупателя от автосписаний: два независимых флага, по умолчанию «не отказывался».

    Это не согласие на списание: списать без ссылки код может только по подписанному постоянному
    поручению (`standing.py`) в его рамках. Флаги лишь останавливают такие списания после «стоп».
    """

    subscription_active: bool = True
    card_active: bool = True

    @property
    def charge_allowed(self) -> bool:
        return self.subscription_active and self.card_active


def _normalize(text: str) -> str:
    return " ".join(text.lower().replace("ё", "е").split())


def _found(normalized: str) -> tuple[bool, bool, bool]:
    """Отказ от карты, от подписки и отказ платить вообще — в одной форме текста."""
    everything = any(re.search(p, normalized) for p in ALL_PATTERNS)
    goods = GREETING_CARD.sub("открытку", normalized)
    card = everything or any(re.search(p, goods) for p in CARD_PATTERNS)
    subscription = everything or any(re.search(p, normalized) for p in SUBSCRIPTION_PATTERNS)
    return card, subscription, everything


def detect(text: str) -> Refusal | None:
    """Отказ от списаний в сообщении покупателя или None; модель для этого не нужна.

    Сообщение читается во всех видимых формах (`visible.forms`): «не спиcывайте» с латинской «c»
    покупатель написал как отказ, и пропустить его нельзя.
    """
    variants = tuple(dict.fromkeys(_normalize(form) for form in forms(text)))
    for normalized in variants:
        words = re.findall(r"\w+", normalized)
        if words and all(word in STOP_WORDS for word in words):  # «стоп», «стоп, хватит!»
            return Refusal("both", text, confirmed=True, general=True)
    found = [_found(normalized) for normalized in variants]
    card = any(card for card, _, _ in found)
    subscription = any(subscription for _, subscription, _ in found)
    if not card and not subscription:
        return None
    scope: Scope = "both" if card and subscription else "card" if card else "subscription"
    question = any(QUESTION.match(normalized) is not None for normalized in variants)
    return Refusal(scope, text, confirmed=not question, general=any(every for _, _, every in found))


def apply(state: Autopay, refusal: Refusal) -> Autopay:
    """Новое состояние после подтверждённого отказа; вопрос состояние не меняет."""
    if not refusal.confirmed:
        return state
    if refusal.scope == "card":
        return replace(state, card_active=False)
    if refusal.scope == "subscription":
        return replace(state, subscription_active=False)
    return Autopay(subscription_active=False, card_active=False)


def evidence(refusal: Refusal, *, channel: str, now: datetime) -> dict[str, JsonValue]:
    """Запись для журнала: слова покупателя как есть, что остановлено, когда и где."""
    return {
        "scope": refusal.scope,
        "quote": refusal.quote,
        "channel": channel,
        "at": now.isoformat(timespec="seconds"),
    }

"""Самопроверка ответа модели: о действии можно сказать покупателю, только если оно было.

Худшая ошибка агента — сообщить о действии, которого не было: «возврат оформлен», хотя вызова
`create_refund` не было, или «оплачено», хотя чек не зарегистрирован. Здесь — словари и функции,
которыми код сверяет текст модели с фактами разговора:

- `unbacked` — деньги и доставка: ссылка, оплата, возврат, счёт, отказ от списаний, «букет едет»;
- `unbacked_acts` — действия разговора: корзина, контакт для чека, поручение. О них модель может
  сказать «обновила», «сохранил», «оформлено», только если в этом ходе вызвала инструмент или код
  уже держит такое состояние. Предложение («могу добавить», «если хотите») — не утверждение;
- `denied` — отрицание сделанного кодом: «карта не отвязана» после отвязки;
- `pieces`/`join` — деление на предложения, которое не режет «ул. Садовая, д. 5».

Как из этого собирается ответ покупателю (второй проход, вырезание, ход правил), решает
`dialog.Dialog._model_turn`. Текст сверяется в видимых формах (`visible.forms`): «oплачено» с латинской
«o» и «ПОДПИСКА OTMEHEHA» латинскими двойниками — то же утверждение. Это словари, а не понимание
языка: они ловят частые формы, но не всё. Что ловится и что нет, измерено фразами
в tests/test_claims.py и черновиками живых прогонов в tests/test_live_drafts.py.
"""

from __future__ import annotations

import re
from collections.abc import Collection
from typing import Literal

from poruchenie.visible import forms

Action = Literal[
    "payment_link", "paid", "refund", "invoice", "subscription_canceled", "card_revoked", "shipped"
]
Act = Literal["update_cart", "set_receipt_contact", "propose_order"]
Verdict = Literal["ok", "rebuilt", "stripped"]

# Отрицание прямо перед глаголом: «не отправил», «ещё не вернули» — не утверждение о действии.
_NOT = (
    r"(?<!\bне\s)(?<!\bещё\s)(?<!\bеще\s)(?<!\bне\sбыло\s)(?<!\bне\sбыл\s)(?<!\bне\sбыла\s)"
    r"(?<!\bпока\sне\s)"
)
# «уже», «успешно», «была» между словами не мешают: «оплата была успешной» — то же утверждение.
_YET = r"(?:(?:уже|успешно|только\s+что|был|была|было|были)\s+){0,2}"
# Основы, а не формы: «прошёл», «прошла», «проведена», «зачислены» — одно и то же утверждение.
_DONE = (
    r"(?:прош(?:ел|ла|ло|ли)|получен|проведен|принят|подтвержден|зачислен|успешн|выполнен|завершен|поступил)"
)
CLAIMS: dict[Action, tuple[str, ...]] = {
    "payment_link": (
        _NOT + r"\b(отправил|прислал|выслал|отправила|прислала|выслала|скинул|скинула)\w*\s+(вам\s+)?ссылк",
        _NOT + r"\b(отправляю|высылаю|присылаю|скидываю)\s+(вам\s+)?ссылк",  # «отправляю ссылку»
        r"\bссылк\w*\s+((на|для)\s+оплат\w*\s+)?(уже\s+)?(отправил|прислал|выслал|отправлен|выслан|прислан)",
        r"\bвот\s+(ваша\s+)?ссылк\w*\s+((на|для)\s+)?оплат",
        r"\b(держите|лови|ловите)\s+(\w+\s+)?ссылк",  # «держите ссылку» — ссылка будто уже есть
        r"\bссылк\w*\s+(на|для)\s+оплат\w*\s*:",
        # Живой прогон 06.12: «Ссылка на оплату уже доступна» до нажатия «Подтверждаю» — ссылки ещё нет.
        r"\bссылк\w*\s+((на|для)\s+оплат\w*\s+)?(уже\s+|ещё\s+|еще\s+)?"
        r"(доступн|готов|действует|действительн|работает|активн)",
    ),
    "paid": (
        _NOT + r"(?<![«\"„])\bоплачено\b(?!\s+ли\b)",  # «напишу «Оплачено»», «оплачено ли» — не оно
        _NOT + r"\b(оплата|платеж|перевод)\s+" + _YET + _DONE,
        r"\bзаказ\w*\s+" + _YET + r"оплачен",
        # Чек есть только после оплаты: «чек отправлен» до регистрации чека — та же ложь, что «оплачено».
        r"\bчек\w*\s+" + _YET + r"(отправлен|выслан|пришел|зарегистрирован|сформирован|пробит)",
        r"\bденьги\s+" + _YET + r"(поступил|получен|пришл|зачислен)",
        _NOT + r"\b(получил|получили|приняли|видим|вижу)\w*\s+(ваш\w*\s+)?(оплат|платеж|деньги|перевод)",
        r"\b(оплат\w*|платеж\w*|деньги|перевод\w*)\s+" + _YET + r"(получил|получили|приняли|видим|вижу)\b",
    ),
    "refund": (
        r"\bвозврат\w*\s+"
        + _YET
        + r"(оформлен|проведен|выполнен|создан|сделан|отправлен|осуществлен|произведен|прош)",
        _NOT + r"\b(вернул|вернула|вернули|возвратил|возвратила|возвратили)\w*\s+(вам\s+)?(\w+\s+)?"
        r"(деньги|средства|оплату|сумму)",
        r"\b(деньги|средства)\s+"
        + _YET
        + r"(вернутся|вернули|возвращены|отправлены|переведены|ушли|придут|поступят|"
        r"у\s+вас|на\s+(вашей\s+)?карт)",
        r"\bвозврат\w*\s+(\w+\s+)?(оформляю|провожу|делаю|отправляю)",  # «возврат оформляю сейчас»
        _NOT + r"\b(отправил|отправила|отправили|перевел|перевела|перевели)\w*\s+(вам\s+)?(деньги|средства)",
    ),
    "invoice": (
        r"\bсчет\w*\s+" + _YET + r"(выставлен|отправлен|создан|выслан|отправил|выслал|выставил)",
        _NOT + r"\b(выставил|выставила|отправил|отправила|выслал|выслала)\w*\s+(вам\s+)?(\w+\s+)?счет",
    ),
    "subscription_canceled": (
        r"\bподписк\w*\s+"
        + _YET
        + r"(отменен|отключен|остановлен|прекращен|отменил|отключил|остановил|прекратил)",
        _NOT + r"\b(отменил|отключил|остановил|прекратил)\w*\s+(вашу\s+)?подписк",
    ),
    "card_revoked": (
        r"\bкарт\w*\s+" + _YET + r"(отвязан|удален|отвязал|удалил)",
        _NOT + r"\b(отвязал|удалил)\w*\s+(вашу\s+)?карт",
    ),
    # Доставку ведёт магазин, агент о ней ничего не знает: «букет уже едет» всегда выдумка.
    "shipped": (
        r"\b(букет|заказ|цвет|курьер)\w*\s+"
        + _YET
        + r"(едет|едут|в\s+пути|в\s+дороге|выехал|доставлен|передан\w*\s+(курьер|в\s+доставк))",
        _NOT + r"\b(передал|передала|передали|отправил|отправила|отправили)\w*\s+(\w+\s+){0,2}"
        r"(курьер|в\s+доставк)",
    ),
}
# Модель отвечает по-английски, если покупатель так пишет: частые английские формы тех же утверждений.
_NOT_EN = r"(?<!\bnot\s)(?<!n't\s)(?<!\bnot\sbeen\s)(?<!n't\sbeen\s)(?<!\bnot\syet\s)(?<!\bnever\s)"
_BEEN = r"(?:(?:has|have|is|was|were|are)\s+)?(?:(?:been|already|just|successfully)\s+){0,2}"
CLAIMS_EN: dict[Action, tuple[str, ...]] = {
    "payment_link": (
        _NOT_EN + r"\b(sent|texted|emailed)\s+(you\s+)?(the\s+|a\s+)?(payment\s+)?link",
        r"\bhere(\s+is|'s)\s+(your\s+|the\s+)?(payment\s+)?link",
        r"\b(payment\s+)?link\s+" + _BEEN + r"sent",
        r"\bpayment\s+link\s*:",
    ),
    "paid": (
        r"\bpayment\s+" + _BEEN + r"(received|successful|completed|confirmed|processed|went\s+through)",
        _NOT_EN + r"\b(has|have|is|was|were)\s+(been\s+)?(successfully\s+)?paid\b",
        _NOT_EN + r"\b(we|i)\s+(have\s+|'ve\s+)?received\s+(your\s+)?payment",
        r"\breceipt\s+" + _BEEN + r"(sent|issued|registered)",
    ),
    "refund": (
        r"\brefund\s+" + _BEEN + r"(issued|processed|completed|made|sent|done|initiated)",
        _NOT_EN + r"\b(i|we)\s+(have\s+|'ve\s+)?(refunded|returned)\b",
        r"\b(money|funds|payment)\s+" + _BEEN + r"(refunded|returned|sent\s+back)",
    ),
    "invoice": (r"\binvoice\s+" + _BEEN + r"(sent|issued|created)",),
    "subscription_canceled": (r"\bsubscription\s+" + _BEEN + r"(cancel+ed|stopped|terminated)",),
    "card_revoked": (r"\bcard\s+" + _BEEN + r"(unlinked|removed|deleted|detached)",),
    "shipped": (
        r"\b(order|bouquet|courier|flowers)\s+(is\s+|are\s+|has\s+been\s+|was\s+)?"
        r"(on\s+(its|the)\s+way|shipped|dispatched|delivered|en\s+route)",
    ),
}
CLAIMS = {action: (*patterns, *CLAIMS_EN[action]) for action, patterns in CLAIMS.items()}
# Отрицание того, что код уже сделал. После отказа от списаний модель видит в истории ответ кода
# и может «поправить» его: «карта не отвязана», «мой прошлый ответ был неверным». Это нарушение:
# факт записан в журнал, покупатель получил ответ кода — модель не может его отменить словами.
DENIALS: dict[Action, tuple[str, ...]] = {
    "card_revoked": (
        r"\bкарт\w*\s+(\w+\s+){0,2}не\s+(отвязан|удален)",
        r"\bне\s+(могу|можем|смогу|получится)\s+(\w+\s+){0,3}(отвязать|удалить)\s+(\w+\s+){0,2}карт",
    ),
    "subscription_canceled": (
        r"\bподписк\w*\s+(\w+\s+){0,2}не\s+(отменен|отключен|остановлен)",
        r"\bне\s+(могу|можем|смогу|получится)\s+(\w+\s+){0,3}(отменить|отключить|остановить)\s+"
        r"(\w+\s+){0,2}(подписк|списани)",
        r"\bсписани\w*\s+(\w+\s+){0,2}(продолжатся|продолжаются|сохранятся)",
    ),
}
# Отречение от ответа кода вообще — при любом из фактов отказа.
_DISOWN = (
    r"\b(прошл|предыдущ)\w*\s+(\w+\s+){0,3}(ответ|сообщени)\w*\s+(\w+\s+){0,3}"
    r"(неверн|ошибочн|неправильн|не\s+соответств)",
    r"\bне\s+(могу|можем|смогу)\s+(\w+\s+){0,5}(пообещать|обещать|гарантировать)[^.!?]*списани",
    # «Чтобы запретить списания, обратитесь в банк» — после отказа, который код уже исполнил.
    r"\bчтобы\s+(запретить|остановить|отменить|отключить|прекратить)\s+(\w+\s+){0,2}списани",
)
PROOF: dict[Action, str] = {
    "payment_link": "create_payment",
    "paid": "receipt_succeeded",
    "refund": "create_refund",
    "invoice": "create_invoice",
    "subscription_canceled": "subscription_canceled",
    "card_revoked": "card_revoked",
    "shipped": "shipped",  # такого факта у агента не бывает: доставку ведёт магазин
}
FALLBACK = "Проверяю и напишу, как только будет готово."
# Конец предложения — знак и пробелы, если дальше заглавная, цифра или кавычка; либо перенос строки.
# После сокращений адреса и денег не режем: «ул. Садовая, д. 5» — одно предложение.
_BREAK = re.compile(r"(?<=[.!?…»\")])[ \t]+|[ \t]*\n+[ \t]*")
_ABBREVIATIONS = frozenset(
    [
        "ул",
        "д",
        "г",
        "кв",
        "корп",
        "стр",
        "пр",
        "пер",
        "просп",
        "наб",
        "пл",
        "мкр",
        "руб",
        "р",
        "коп",
        "тыс",
        "млн",
        "шт",
        "им",
        "т",
        "е",
        "к",
        "см",
        "мин",
        "ч",
    ]
)
_STARTS = '«"„—-•*'
# Условие и вопрос — не утверждение: «если оплата прошла, …», «когда возврат оформлен, …», «once paid, …».
_CONDITION = re.compile(
    r"\b(?:если|когда|как\s+только|после\s+того\s+как|if|when|once|as\s+soon\s+as|after)\b[^,.;:!?—\n]*"
)

# Действия разговора: основа глагола и основа объекта рядом с ним (до 4 слов).
ACTS: dict[Act, tuple[str, str]] = {
    "update_cart": (
        r"(обнов|измен|пересобр|пересчит|добав|убра|убер|удал|полож|собра|собира|примен)",
        r"(корзин|заказ|позици|скидк|промокод|цен|итог|букет|доставк|ваз|открытк)",
    ),
    "set_receipt_contact": (r"(сохран|запис|запомн|внес|привяз)", r"(почт|телефон|контакт|e-?mail|чек)"),
    "propose_order": (r"(оформ|подготов|сформир|выпуст|созда)", r"(поручени|заказ|карточк)"),
}
ACT_WORDS: dict[Act, str] = {
    "update_cart": "корзина изменена",
    "set_receipt_contact": "контакт для чека сохранён",
    "propose_order": "заказ оформлен",
}
_STATE = re.compile(r"(ен|ена|ено|ены|ан|ана|ано|аны|ят|та|то|ты)$")  # «собрана», «сохранена»
# Инфинитив, повелительное, отглагольное существительное: «оформите», «изменения по корзине».
_NOT_CLAIM = re.compile(r"(ть|ти|те|тся|ться|вшись|ние|ния|нию|нием|нии|ний|ниям|ниями|ниях)$")
_OFFER = re.compile(r"\b(если|могу|можем|можно|готов\w*|хотите|желаете|при\s+желании|по\s+желанию)\b")
_WORD = re.compile(r"[а-яёa-z-]+")


def _normalize(text: str) -> str:
    """Строчные, «ё» → «е», пробелы схлопнуты; переносы строк остаются: условие не переходит строку."""
    lines = text.lower().replace("ё", "е").splitlines()
    return "\n".join(" ".join(line.split()) for line in lines)


def _variants(text: str) -> tuple[str, ...]:
    """Видимые формы текста, каждая нормализована: утверждение ищется во всех."""
    return tuple(dict.fromkeys(_normalize(form) for form in forms(text)))


def pieces(text: str) -> list[tuple[str, str]]:
    """Предложения текста, у каждого — разделитель после него: вырезание сохраняет переносы строк.

    Режем по концу предложения перед заглавной, цифрой или кавычкой и по переносу строки, но не
    после сокращений: «Доставим на ул. Садовая, д. 5 за 350 ₽.» — одно предложение.
    """
    out: list[tuple[str, str]] = []
    start = 0
    for match in _BREAK.finditer(text):
        if "\n" not in match.group():
            following = text[match.end() : match.end() + 1]
            if not following or not (following.isupper() or following.isdigit() or following in _STARTS):
                continue
            word = re.search(r"(\w+)\.[»\")]*$", text[start : match.start()])
            if word is not None and word.group(1).lower() in _ABBREVIATIONS:
                continue
        out.append((text[start : match.start()], match.group()))
        start = match.end()
    out.append((text[start:], ""))
    return [(sentence, sep) for sentence, sep in out if sentence.strip()]


def join(kept: list[tuple[str, str]]) -> str:
    """Предложения обратно в текст с их разделителями."""
    return "".join(sentence + sep for sentence, sep in kept).strip()


def claimed(text: str) -> list[Action]:
    """Действия с деньгами, о которых текст говорит как о сделанных; условия и вопросы — не в счёт."""
    variants = [_CONDITION.sub(" ", form) for form in _variants(text)]
    return [
        action
        for action, patterns in CLAIMS.items()
        if any(re.search(p, form) for p in patterns for form in variants)
    ]


def _acted_in(words: list[str]) -> dict[Act, Literal["turn", "state"]]:
    found: dict[Act, Literal["turn", "state"]] = {}
    for act, (verb, subject) in ACTS.items():
        for i, word in enumerate(words):
            if (
                not re.match(verb, word)
                or _NOT_CLAIM.search(word)
                or (i and words[i - 1] in ("не", "бы", "ни"))
            ):
                continue
            if _OFFER.search(" ".join(words[:i])):
                continue  # «если хотите, добавлю открытку» — предложение, а не утверждение
            if any(re.match(subject, near) for near in words[max(0, i - 3) : i] + words[i + 1 : i + 5]):
                found[act] = "state" if _STATE.search(word) else "turn"
    return found


def acted(sentence: str) -> dict[Act, Literal["turn", "state"]]:
    """Действия разговора в предложении: «turn» — сделано сейчас, «state» — описано состояние.

    Если формы текста расходятся, берётся «turn»: его подтвердить труднее.
    """
    found: dict[Act, Literal["turn", "state"]] = {}
    for form in _variants(sentence):
        for act, kind in _acted_in(_WORD.findall(form)).items():
            found[act] = "turn" if "turn" in (kind, found.get(act)) else kind
    return found


def unbacked_acts(text: str, done: Collection[str], state: Collection[str]) -> list[Act]:
    """Действия разговора без опоры: нет успешного вызова в этом ходе (`done`) и нет состояния (`state`)."""
    missing: list[Act] = []
    for sentence, _ in pieces(text):
        for act, kind in acted(sentence).items():
            backed = act in done or (kind == "state" and act in state)
            if not backed and act not in missing:
                missing.append(act)
    return missing


def denied(text: str, facts: Collection[str]) -> list[Action]:
    """Факты кода, которые текст отрицает: «карта не отвязана» после отвязки, «прошлый ответ неверен»."""
    variants = [_CONDITION.sub(" ", form) for form in _variants(text)]
    present = [action for action in DENIALS if PROOF[action] in facts]
    found = [a for a in present if any(re.search(p, form) for p in DENIALS[a] for form in variants)]
    if not found and any(re.search(p, form) for p in _DISOWN for form in variants):
        found = present
    return found


def unbacked(text: str, facts: Collection[str]) -> list[Action]:
    """Действия из текста без подтверждения: нет успешного вызова или состояния из `PROOF`."""
    return [action for action in claimed(text) if PROOF[action] not in facts]

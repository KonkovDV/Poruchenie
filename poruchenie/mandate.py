"""Поручение покупателя: подписанная корзина, которую покупатель подтвердил сам.

Поручение заменяет ручную проверку каждой ссылки сотрудником. Магазин подписывает корзину,
итог, срок кнопки, то, как покупатель получит заказ (`Receiving`: доставка или самовывоз,
день и окно по часам магазина, отпечаток адреса), и то, что покупатель исключил («без лилий»,
`exclude`); покупатель подтверждает это кнопкой в том же канале, где шёл разговор. Платёж
создаётся только по подтверждённому поручению и только на его сумму.

Причину исключения («у мамы аллергия») документ не хранит — только что исключено: сведения
о здоровье — особая категория персональных данных (152-ФЗ, ст. 10).

Адреса в документе нет — только отпечаток HMAC ключом журнала (`Journal.fingerprint`). Документ
пишется в неизменяемый журнал, а адрес — персональные данные: их удаляют по запросу покупателя
(152-ФЗ, ст. 21), а запись журнала удалить нельзя. Сам адрес покупатель видит на карточке; магазин
держит его в заказе и сверяет с поручением тем же ключом.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

from poruchenie.canonical import JsonValue
from poruchenie.journal import Journal
from poruchenie.pricing import PricedCart
from poruchenie.signing import SigningKey, secure_equal, verify

MANDATE_VERSION = 4  # 2: получение (`receiving`); 3: исключённое (`exclude`); 4: рамки повторов (`standing`)
CONFIRM_WINDOW = timedelta(minutes=15)
DESCRIPTION_LIMIT = 128  # длина description платежа ЮKassa

# Статусов «использовано» и «истекло» у поручения нет нарочно: срок проверяется по времени
# (`expires_at`, окно оплаты), а одноразовость — журналом денежных операций (`gateway.Ledger`):
# второй платёж по тому же поручению получает отказ и после перезапуска процесса.
Status = Literal["issued", "confirmed"]


class MandateError(ValueError):
    """Поручение нельзя подтвердить или использовать; `code` — машинный код отказа."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class Mandate:
    doc: dict[str, Any]
    signature: str
    status: Status = "issued"
    confirmed_at: str | None = None

    @property
    def id(self) -> str:
        return str(self.doc["id"])

    @property
    def total(self) -> str:
        return str(self.doc["total"])


@dataclass(frozen=True)
class Receiving:
    """Как и когда покупатель получит заказ — то, о чём договорились в разговоре.

    День и окно — по часам магазина (`utc_offset_hours`); `address` — отпечаток адреса доставки,
    не сам адрес (см. описание модуля).
    """

    way: Literal["delivery", "pickup"]
    day: date | None = None
    start: time | None = None
    end: time | None = None
    utc_offset_hours: int = 3
    address: str | None = None

    def label(self) -> str:
        """Словами для карточки и описания платежа: «доставка 06.12 до 09:00»."""
        way = "доставка" if self.way == "delivery" else "самовывоз"
        if self.day is None:
            return way
        if self.start is not None and self.start == self.end:  # «завтра в 10» — точное время, а не окно
            return f"{way} {self.day:%d.%m} в {self.start:%H:%M}"
        start = f" с {self.start:%H:%M}" if self.start else ""
        end = f" до {self.end:%H:%M}" if self.end else ""
        return f"{way} {self.day:%d.%m}{start}{end}"

    @classmethod
    def from_document(cls, doc: object) -> Receiving | None:
        """Обратно из документа поручения; поручение версии 1 этих полей не знает — None."""
        if not isinstance(doc, dict) or doc.get("way") not in ("delivery", "pickup"):
            return None
        day, start, end = doc.get("day"), doc.get("start"), doc.get("end")
        return cls(
            doc["way"],
            date.fromisoformat(day) if isinstance(day, str) else None,
            time.fromisoformat(start) if isinstance(start, str) else None,
            time.fromisoformat(end) if isinstance(end, str) else None,
            int(doc.get("utc_offset_hours", 3)),
            doc.get("address") if isinstance(doc.get("address"), str) else None,
        )

    def to_document(self) -> dict[str, JsonValue]:
        return {
            "way": self.way,
            "day": self.day.isoformat() if self.day else None,
            "start": f"{self.start:%H:%M}" if self.start else None,
            "end": f"{self.end:%H:%M}" if self.end else None,
            "utc_offset_hours": self.utc_offset_hours,
            "address": self.address,
        }


def new_mandate_id() -> str:
    return "M-" + secrets.token_hex(5).upper()


def describe(mandate_id: str, cart: PricedCart, when: str | None = None) -> str:
    """Описание платежа для ЮKassa: код поручения первым — по нему шлюз ищет платёж (P9).

    Срок получения (`when`) — сразу за кодом: плательщик видит его при оплате, магазин — в кабинете,
    а длинное название при обрезке до 128 знаков его не вытеснит. Адреса в описании нет: описание
    видят кабинет и страница оплаты, а дополнительных полей (`metadata`) у create_payment на сервере
    MCP ЮKassa нет.
    """
    first = cart.lines[0].title
    rest = len(cart.lines) - 1
    head = f"Поручение {mandate_id}" + (f", {when}" if when else "")
    text = f"{head}: {first}" + (f" и ещё {rest}" if rest else "")
    return text if len(text) <= DESCRIPTION_LIMIT else text[: DESCRIPTION_LIMIT - 1] + "…"


def issue(
    cart: PricedCart,
    *,
    buyer: str,
    channel: str,
    key: SigningKey,
    now: datetime | None = None,
    receiving: Receiving | None = None,
    exclude: tuple[str, ...] = (),
    standing: dict[str, JsonValue] | None = None,
) -> Mandate:
    """Выпускает поручение на корзину. До подтверждения покупателем оно ничего не разрешает.

    `standing` — рамки повторных доставок (`standing.Terms.to_document`): даты, час списания, общий предел.
    Они подписаны вместе с корзиной, и покупатель подтверждает их той же кнопкой.
    """
    issued = (now or datetime.now(UTC)).astimezone(UTC)
    mandate_id = new_mandate_id()
    when = receiving.label() if receiving is not None and receiving.day is not None else None
    doc: dict[str, JsonValue] = {
        "v": MANDATE_VERSION,
        "id": mandate_id,
        "shop": cart.shop_id,
        "buyer": buyer,
        "channel": channel,
        "issued_at": issued.isoformat(timespec="seconds"),
        "expires_at": (issued + CONFIRM_WINDOW).isoformat(timespec="seconds"),
        "nonce": secrets.token_urlsafe(16),
        "description": describe(mandate_id, cart, when),
        **cart.to_document(),
    }
    if receiving is not None:
        doc["receiving"] = receiving.to_document()
    if exclude:
        doc["exclude"] = list(exclude)
    if standing is not None:
        doc["standing"] = standing
    return Mandate(doc=doc, signature=key.sign(doc))


def order_sheet(
    doc: dict[str, JsonValue],
    *,
    head: str,
    address: str | None = None,
    phone: str | None = None,
    day: date | None = None,
) -> str:
    """Лист заказа для сотрудников: что собрать, когда и куда отдать, без чего, кому звонить.

    Всё — из подписанного документа, кроме адреса и телефона: документ хранит адрес только отпечатком,
    а сам адрес знает разговор. `day` — день повторной доставки постоянного поручения.
    """
    items = doc.get("items")
    lines = [head]
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict):
            lines.append(f"• «{item.get('title')}» × {item.get('qty')}")
    receiving = Receiving.from_document(doc.get("receiving"))
    if receiving is not None:
        receiving = replace(receiving, day=day) if day is not None else receiving
        unknown = " — адреса у бота нет: уточните у покупателя" if receiving.way == "delivery" else ""
        lines.append(f"{receiving.label().capitalize()}{f' — {address}' if address else unknown}.")
    excluded = doc.get("exclude")
    if isinstance(excluded, list) and excluded:
        lines.append("Без: " + ", ".join(str(item) for item in excluded) + ".")
    if phone:
        lines.append(f"Телефон покупателя: {phone}.")
    return "\n".join(lines)


def exclusions(mandate: Mandate) -> tuple[str, ...]:
    """Что покупатель исключил — из подписанного документа; поручения версий 1–2 этого не знают."""
    raw = mandate.doc.get("exclude")
    return tuple(str(item) for item in raw) if isinstance(raw, list) else ()


def confirm(
    mandate: Mandate,
    *,
    buyer: str,
    channel: str,
    nonce: str,
    public_key: str,
    now: datetime | None = None,
) -> Mandate:
    """Подтверждение кнопкой: этот покупатель, этот канал, этот nonce, в срок, подпись цела."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    if mandate.status != "issued":
        raise MandateError("NOT_ISSUED", f"поручение уже в статусе {mandate.status}")
    if not verify(public_key, mandate.doc, mandate.signature):
        raise MandateError("BAD_SIGNATURE", "подпись поручения не сходится: состав или сумма изменены")
    if not secure_equal(mandate.doc["buyer"], buyer) or mandate.doc["channel"] != channel:
        raise MandateError(
            "WRONG_BUYER", "подтвердить поручение может только тот покупатель, которому оно выпущено"
        )
    if not secure_equal(str(mandate.doc["nonce"]), nonce):
        raise MandateError("BAD_NONCE", "кнопка устарела: корзина менялась после неё")
    if moment >= datetime.fromisoformat(str(mandate.doc["expires_at"])):
        raise MandateError("EXPIRED", "срок подтверждения прошёл, соберём корзину заново")
    return replace(mandate, status="confirmed", confirmed_at=moment.isoformat(timespec="seconds"))


def assert_payable(mandate: Mandate, public_key: str, *, now: datetime | None = None) -> None:
    """Перед create_payment: поручение подтверждено, подпись цела, подтверждение свежее.

    Подтверждение старше окна подтверждения платежа не создаёт: кнопку нажимали под другую
    ситуацию — цены, остатки и намерение покупателя могли измениться.
    """
    if mandate.status != "confirmed" or mandate.confirmed_at is None:
        raise MandateError("NOT_CONFIRMED", "платёж создаётся только по подтверждённому поручению")
    if not verify(public_key, mandate.doc, mandate.signature):
        raise MandateError("BAD_SIGNATURE", "подпись поручения не сходится: состав или сумма изменены")
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    if moment - datetime.fromisoformat(mandate.confirmed_at) > CONFIRM_WINDOW:
        raise MandateError("STALE", "подтверждение устарело — соберём корзину и подтвердим заново")


def record(mandate: Mandate, public_key: str) -> dict[str, JsonValue]:
    """Поручение для журнала: документ, подпись и открытый ключ — проверить можно и через год.

    Открытый ключ лежит рядом с подписью: ключ подписи процесса может смениться, а запись
    в журнале заверена HMAC, и подменить в ней ключ без ключа журнала нельзя.
    """
    return {
        "mandate": mandate.id,
        "total": mandate.total,
        "doc": mandate.doc,
        "signature": mandate.signature,
        "public_key": public_key,
    }


def recall(journal: Journal, mandate_id: str) -> Mandate:
    """Поручение из журнала после перезапуска: последняя запись о выпуске, подпись проверена.

    Подтверждение ищется в записи `mandate.confirmed` того же поручения.
    """
    issued: dict[str, Any] | None = None
    confirmed_at: str | None = None
    for entry in journal.entries():
        if entry.ref != mandate_id and entry.payload.get("mandate") != mandate_id:
            continue
        if entry.kind == "mandate.issued" and "doc" in entry.payload:
            issued = entry.payload
        elif entry.kind == "mandate.confirmed":
            confirmed_at = entry.at
    if issued is None:
        raise MandateError("NOT_FOUND", f"поручения {mandate_id} с документом в журнале нет")
    doc, signature = issued["doc"], str(issued["signature"])
    if not isinstance(doc, dict) or not verify(str(issued["public_key"]), doc, signature):
        raise MandateError("BAD_SIGNATURE", "подпись поручения из журнала не сходится")
    status: Status = "confirmed" if confirmed_at is not None else "issued"
    return Mandate(doc=doc, signature=signature, status=status, confirmed_at=confirmed_at)

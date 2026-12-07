"""Неизвестный исход денежной операции: один поиск вместо повторной отправки.

У сервера MCP ЮKassa нет ключа идемпотентности, а тайм-аут не значит, что операции нет: платёж
мог создаться, а ответ потеряться. Повторная отправка в таком случае — второе списание или второй
возврат. Поэтому операцию с неизвестным исходом код не отправляет снова никогда.

До вызова записывается намерение: код поручения в описании, сумма и время отправки. После потери
ответа — поиск без записи: платёж ищется в `get_payments` в окне вокруг отправки, возврат —
в `get_refunds(payment_id)`. Решение по найденному:

- ровно один кандидат — это наша операция, принимаем её;
- два и больше — решает владелец, ему уходит список;
- ни одного, пока не прошло окно задержки списка, — ждём и ищем снова;
- ни одного после окна — владелец решает, создавать ли заново.

Счёт с неизвестным исходом найти нельзя (списка счетов у сервера нет), поэтому он сразу уходит
владельцу. Пока у заказа есть операция в пути, с неизвестным исходом или на решении у владельца,
новые денежные операции по нему запрещены: второе нажатие «вернуть деньги» получает отказ, а не
второй возврат. Платёж по поручению создаётся один раз: поручение одноразовое, и это помнит журнал,
а не память процесса, — после перезапуска второй платёж по тому же поручению тоже получает отказ.

Все денежные вызовы агента — платёж, возврат, счёт — идут через `send`: операция начинается
в `Ledger.begin`, вызов уходит один раз, ответ или поиск закрывают её.

Состояния операции: `intent → sent → ok | unknown | failed`; `unknown → ok | escalated`;
`escalated → ok | failed` — только решением владельца. `failed` значит, что операции точно нет:
сервер отказал или запрос не ушёл; заказ после этого снова свободен.

С журналом каждый шаг сначала записывается и фиксируется на диске и только потом происходит:
намерение и отметка «отправлено» лежат в журнале раньше, чем денежный вызов уходит на сервер.
После перезапуска процесса `Ledger.restore` проверяет цепочку журнала и восстанавливает операции.
Операция, которая застыла на намерении, на сервер не уходила и становится `failed`. Застывшая
на «отправлено» могла дойти до сервера: она получает неизвестный исход, и новых денег по заказу
нет, пока её не найдёт поиск или не решит владелец. Сломанный журнал останавливает деньги.

Журнал ведёт деньги одной кассы. Первая денежная операция пишет запись `journal.bound`: магазин,
номер кассы `account_id` и режим `test` из ответа `GET /me`. Дальше каждая операция сверяет с ней
кассу процесса (`Ledger.kassa`): другой магазин, другая касса или другой режим — отказ
`KASSA_MISMATCH`, деньги стоят, а чтения идут как шли. Тестовый журнал не двигает боевые деньги,
боевой — тестовые. Журнал в файле под блокировкой без названной кассы денег не двигает.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, cast, get_args

from poruchenie.canonical import JsonValue
from poruchenie.journal import Journal
from poruchenie.mcp import Caller, KeyedCaller, Outcome, fetch_all
from poruchenie.stock import PREFIX as STOCK
from poruchenie.stock import Stock, StockError

Kind = Literal["payment", "refund", "invoice"]
State = Literal["intent", "sent", "ok", "unknown", "escalated", "failed"]
Verdict = Literal["accept", "wait", "owner"]
SendStatus = Literal["created", "refused", "lost"]

LIST_LAG_WINDOW = timedelta(seconds=90)  # в живой пробе платёж появился в списке через 19 с
CLOCK_SKEW = timedelta(minutes=2)  # часы сервера и наши могут расходиться
# Заказ занят, пока операция в пути, с неизвестным исходом или ждёт решения владельца.
OPEN_STATES = frozenset({"intent", "sent", "unknown", "escalated"})
MONEY = "money."  # префикс записей журнала о денежных операциях
BOUND = "journal.bound"  # запись журнала: чьи деньги он ведёт — магазин, касса и её режим
BOUND_REF = "journal"
TOOLS: dict[str, str] = {"payment": "create_payment", "refund": "create_refund", "invoice": "create_invoice"}

Row = Mapping[str, Any]


class GatewayError(RuntimeError):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class Intent:
    """Что отправляем: вид операции, код поручения в описании, сумма, время отправки."""

    kind: Kind
    marker: str
    amount: Decimal
    sent_at: datetime
    payment_id: str | None = None  # у возврата — платёж, по которому он
    positions: tuple[str, ...] = ()  # у возврата — какие позиции заказа он возвращает
    approved_by: tuple[str, ...] = ()  # у возврата — кто из людей его подтвердил
    note: str = ""  # у возврата после срока магазина — почему всё же возвращаем, целиком
    # У платежа — отпечаток покупателя (канал и номер в нём): барьер «один неясный платёж на покупателя».
    # У возврата — отпечаток контакта покупателя из чека: потолок возвратов на покупателя.
    buyer: str = ""
    nonce: str = ""  # у возврата — одноразовый номер одобрения: второй возврат по нему не уйдёт
    digest: str = ""  # у возврата — отпечаток одобренного: сумма, позиции, признак расчёта, что уже вернули

    def __post_init__(self) -> None:
        if not self.marker:
            raise GatewayError("NO_MARKER", "без кода поручения операцию потом не найти")
        if self.kind == "refund" and not self.payment_id:
            raise GatewayError("NO_PAYMENT", "возврату нужен идентификатор платежа")


@dataclass(frozen=True)
class Resolution:
    verdict: Verdict
    found: str | None
    candidates: tuple[str, ...]
    reason: str


@dataclass
class Operation:
    order: str
    intent: Intent
    state: State = "intent"
    object_id: str | None = None
    key: str = ""  # номер операции в журнале: «заказ/порядковый номер»


def _broken(detail: str) -> GatewayError:
    return GatewayError("JOURNAL_BROKEN", f"журнал денежных операций не читается, деньги стоят: {detail}")


def _state(raw: str) -> State:
    if raw not in get_args(State):
        raise _broken(f"неизвестное состояние {raw}")
    return cast("State", raw)


def _intent_record(intent: Intent) -> dict[str, JsonValue]:
    record: dict[str, JsonValue] = {
        "kind": intent.kind,
        "marker": intent.marker,
        "amount": str(intent.amount),
        "sent_at": intent.sent_at.isoformat(),
        "payment_id": intent.payment_id,
        "positions": list(intent.positions),
        "approved_by": list(intent.approved_by),
        "note": intent.note,
    }
    approval = {"buyer": intent.buyer, "nonce": intent.nonce, "digest": intent.digest}
    record.update({name: value for name, value in approval.items() if value})  # у платежа их нет
    return record


def _intent_from(payload: Mapping[str, Any]) -> Intent:
    try:
        kind = str(payload["kind"])
        if kind not in get_args(Kind):
            raise _broken(f"неизвестный вид операции {kind}")
        payment_id = payload.get("payment_id")
        return Intent(
            cast("Kind", kind),
            str(payload["marker"]),
            Decimal(str(payload["amount"])),
            datetime.fromisoformat(str(payload["sent_at"])),
            None if payment_id is None else str(payment_id),
            tuple(str(position) for position in payload.get("positions") or ()),
            tuple(str(person) for person in payload.get("approved_by") or ()),
            str(payload.get("note") or ""),
            str(payload.get("buyer") or ""),
            str(payload.get("nonce") or ""),
            str(payload.get("digest") or ""),
        )
    except (KeyError, InvalidOperation, ValueError) as exc:
        raise _broken(f"намерение не читается: {exc}") from exc


@dataclass(frozen=True)
class Kassa:
    """Чьи деньги двигает процесс: магазин и касса ЮKassa — номер и режим из ответа `GET /me`.

    Сервер MCP номера и режима кассы не сообщает: у такой кассы они `None`, и сверка с журналом
    видит только магазин и то, что номер и режим неизвестны.
    """

    shop: str
    account_id: str | None = None
    test: bool | None = None

    @classmethod
    def of(cls, shop: str, server_info: Mapping[str, Any]) -> Kassa:
        """Касса из `serverInfo` подключения: API ЮKassa кладёт туда `account_id` и `test` из `GET /me`."""
        account, test = server_info.get("account_id"), server_info.get("test")
        return cls(
            shop,
            None if account is None or str(account) == "" else str(account),
            test if isinstance(test, bool) else None,
        )

    @classmethod
    def from_record(cls, payload: Mapping[str, Any]) -> Kassa:
        account, test = payload.get("account_id"), payload.get("test")
        return cls(
            str(payload.get("shop", "")),
            None if account is None else str(account),
            test if isinstance(test, bool) else None,
        )

    def record(self) -> dict[str, JsonValue]:
        return {"shop": self.shop, "account_id": self.account_id, "test": self.test}

    def label(self) -> str:
        """«магазин flowers, касса 100500, тестовый режим» — для сообщений человеку."""
        account = f"касса {self.account_id}" if self.account_id else "номер кассы неизвестен"
        mode = {True: "тестовый режим", False: "боевой режим", None: "режим неизвестен"}[self.test]
        return f"магазин {self.shop}, {account}, {mode}"


def _foreign(bound: Kassa, current: Kassa) -> GatewayError:
    """Отказ, когда журнал привязан к одной кассе, а процесс подключён к другой."""
    why = "журнал ведёт деньги одной кассы"
    if bound.test is True and current.test is False:
        why = "тестовый журнал не двигает боевые деньги"
    elif bound.test is False and current.test is True:
        why = "боевой журнал не двигает тестовые деньги"
    return GatewayError(
        "KASSA_MISMATCH",
        f"журнал привязан к кассе «{bound.label()}», а подключена «{current.label()}»: {why}. "
        "Деньги по этому журналу стоят, чтения работают; для этой кассы заведите свой файл журнала",
    )


def _amount(row: Row) -> Decimal | None:
    """Сумма строки списка; испорченная сумма — None: такая строка ни с чем не совпадёт."""
    amount = row.get("amount")
    if not isinstance(amount, Mapping):
        return None
    try:
        value = Decimal(str(amount.get("value")))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _created(row: Row) -> datetime | None:
    """Время создания из списка; без часового пояса или испорченное — None, а не падение поиска."""
    raw = row.get("created_at")
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _window(intent: Intent) -> tuple[datetime, datetime]:
    return intent.sent_at - CLOCK_SKEW, intent.sent_at + LIST_LAG_WINDOW + CLOCK_SKEW


def search_arguments(intent: Intent) -> tuple[str, dict[str, str]]:
    """Какой список читать и с какими фильтрами; у счёта списка нет."""
    if intent.kind == "payment":
        low, high = _window(intent)
        return "get_payments", {"created_at_gte": _iso(low), "created_at_lte": _iso(high)}
    if intent.kind == "refund" and intent.payment_id:
        return "get_refunds", {"payment_id": intent.payment_id}
    raise GatewayError("NO_SEARCH", "списка счетов у сервера нет: исход счёта узнаёт владелец")


def _matches(intent: Intent, row: Row, known: frozenset[str]) -> bool:
    if str(row.get("id")) in known or _amount(row) != intent.amount:
        return False
    created = _created(row)
    low, high = _window(intent)
    if created is None or not low <= created <= high:
        return False
    if intent.kind == "refund":
        # Описание есть — в нём должен быть код поручения: возврат той же суммы, сделанный
        # вручную в кабинете, не примем за свой. Описания нет — сверка по платежу и сумме.
        description = row.get("description")
        marked = description is None or intent.marker in str(description)
        return str(row.get("payment_id")) == intent.payment_id and marked
    return intent.marker in str(row.get("description", ""))


def resolve(
    intent: Intent,
    rows: Iterable[Row],
    *,
    now: datetime,
    complete: bool = True,
    known: frozenset[str] = frozenset(),
) -> Resolution:
    """Решение по результату поиска; `known` — объекты, уже записанные в журнал заказа."""
    if intent.kind == "invoice":
        return Resolution("owner", None, (), "счёт найти нельзя: списка счетов у сервера нет")
    found = tuple(str(r.get("id")) for r in rows if _matches(intent, r, known))
    if len(found) == 1 and complete:
        return Resolution("accept", found[0], found, "найдена ровно одна операция с той же суммой и кодом")
    if len(found) > 1:
        return Resolution("owner", None, found, "найдено несколько подходящих операций — решает владелец")
    return _unproven(intent, found, now=now, complete=complete)


def _unproven(intent: Intent, found: tuple[str, ...], *, now: datetime, complete: bool) -> Resolution:
    """Операции нет — или она одна, но в неполном списке: он доказывает, что операция есть, но не что
    она одна (вторая могла остаться на непрочитанной странице). Пока список может отставать — читаем
    снова, потом решает владелец."""
    if now - intent.sent_at < LIST_LAG_WINDOW:
        why = "список прочитан не целиком" if found else "список ещё может отставать"
        return Resolution("wait", None, found, why + " — ищем снова, повтора нет")
    if found:
        return Resolution(
            "owner",
            None,
            found,
            "найдена одна подходящая операция, но список прочитан не целиком — решает владелец",
        )
    tail = "" if complete else "; список прочитан не целиком"
    return Resolution("owner", None, (), "операция не найдена после окна задержки списка" + tail)


@dataclass
class Ledger:
    """Денежные операции заказов: одна в работе на заказ, с неизвестным исходом — новых нет.

    С журналом (`journal` и часы `clock`) каждый шаг пишется в журнал до того, как случится.
    `kassa` — касса, через которую процесс двигает деньги: с журналом она сверяется до каждой операции.
    `stock` — резервы товара под платежи и продажи бота (`stock.py`): тот же журнал, те же разговоры.
    """

    operations: dict[str, list[Operation]] = field(default_factory=dict)
    journal: Journal | None = None
    clock: Callable[[], datetime] | None = None
    kassa: Kassa | None = None
    stock: Stock = field(default_factory=Stock)
    _bound: Kassa | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.journal is not None and self.clock is None:
            raise GatewayError("NO_CLOCK", "журналу операций нужны часы: время приходит параметром")
        if self.stock.journal is None:
            self.stock.journal = self.journal

    def bound(self) -> Kassa | None:
        """К какой кассе привязан журнал: первая запись `journal.bound`; None — ещё ни к какой."""
        if self._bound is None and self.journal is not None:
            first = next((e for e in self.journal.entries(BOUND_REF) if e.kind == BOUND), None)
            self._bound = None if first is None else Kassa.from_record(first.payload)
        return self._bound

    def check_kassa(self) -> None:
        """Касса процесса против кассы журнала: чужая — `KASSA_MISMATCH`, денег нет, чтения идут."""
        bound = self.bound()
        if bound is not None and self.kassa is not None and bound != self.kassa:
            raise _foreign(bound, self.kassa)

    def _bind(self) -> None:
        """Перед денежной операцией: первая привязывает журнал к кассе, следующие сверяются с ней."""
        if self.journal is None or self.clock is None:
            return
        if self.kassa is None:
            if self.journal.exclusive:
                raise GatewayError(
                    "NO_KASSA",
                    "журнал в файле ведёт деньги одной кассы, а процесс не назвал свою — деньги стоят",
                )
            return
        self.check_kassa()
        if self.bound() is None:
            self.journal.append(BOUND, BOUND_REF, self.kassa.record(), now=self.clock())
            self.journal.commit()
            self._bound = self.kassa

    def note(self, kind: str, ref: str, payload: dict[str, JsonValue]) -> None:
        """Запись в журнал не о движении денег — например, отказ в возврате; без журнала — ничего."""
        if kind.startswith((MONEY, STOCK)) or kind == BOUND:
            raise GatewayError("BAD_KIND", f"запись {kind} пишут только шлюз и резерв товара")
        if self.journal is None or self.clock is None:
            return
        self.journal.append(kind, ref, payload, now=self.clock())
        self.journal.commit()

    @classmethod
    def restore(cls, journal: Journal, clock: Callable[[], datetime], kassa: Kassa | None = None) -> Ledger:
        """Операции и резервы товара из журнала после перезапуска; журнал сначала проверяется целиком."""
        problems = journal.verify()
        if problems:
            raise _broken("; ".join(problems[:3]))
        try:
            stock = Stock.restore(journal)
        except (StockError, ValueError, TypeError) as exc:
            raise _broken(f"резерв товара: {exc}") from exc
        ledger = cls(journal=journal, clock=clock, kassa=kassa, stock=stock)
        by_key: dict[str, Operation] = {}
        for entry in journal.entries():
            if not entry.kind.startswith(MONEY):
                continue
            state = _state(entry.kind.removeprefix(MONEY))
            key = str(entry.payload.get("op", ""))
            if state == "intent":
                operation = Operation(entry.ref, _intent_from(entry.payload), key=key)
                ledger.operations.setdefault(entry.ref, []).append(operation)
                by_key[key] = operation
                continue
            known = by_key.get(key)
            if known is None:
                raise _broken(f"запись {entry.seq}: операция {key} без намерения")
            known.state = state
            if entry.payload.get("object_id") is not None:
                known.object_id = str(entry.payload["object_id"])
        for operation in by_key.values():
            ledger.recover(operation)
        return ledger

    def recover(self, operation: Operation) -> None:
        """Операция, застывшая при перезапуске: без «отправлено» вызова не было, с ним — исход неизвестен."""
        if operation.state == "intent":
            self._move(
                operation, "intent", "failed", note={"reason": "перезапуск до отправки: вызова не было"}
            )
        elif operation.state == "sent":
            note: dict[str, JsonValue] = {"reason": "перезапуск после отправки: ответа в журнале нет"}
            self._move(operation, "sent", "unknown", note=note)

    def busy(self, order: str) -> bool:
        return any(op.state in OPEN_STATES for op in self.operations.get(order, []))

    def buyer_busy(self, buyer: str, *, besides: str = "") -> Operation | None:
        """Платёж покупателя по другому заказу — в пути, с неизвестным исходом или на решении владельца.

        Пока такой есть, нового платежа покупателю не создаём: оплати он оба — деньги списались бы
        дважды. Покупатель без отпечатка (старые записи журнала) барьера не знает.
        """
        if not buyer:
            return None
        return next(
            (
                operation
                for order, operations in self.operations.items()
                if order != besides
                for operation in operations
                if operation.intent.kind == "payment"
                and operation.intent.buyer == buyer
                and operation.state in OPEN_STATES
            ),
            None,
        )

    def known(self, order: str) -> frozenset[str]:
        return frozenset(op.object_id for op in self.operations.get(order, []) if op.object_id)

    def of(self, order: str) -> tuple[Operation, ...]:
        """Операции заказа в порядке начала."""
        return tuple(self.operations.get(order, []))

    def begin(self, order: str, intent: Intent) -> Operation:
        self._bind()
        if self.busy(order):
            raise GatewayError(
                "ORDER_BUSY", "по заказу есть операция в пути, с неизвестным исходом или на решении владельца"
            )
        if intent.kind == "payment" and (other := self.buyer_busy(intent.buyer, besides=order)) is not None:
            raise GatewayError(
                "BUYER_BUSY",
                f"у покупателя есть платёж по поручению {other.order}, исход которого ещё не ясен: "
                "новый — когда станет ясно, чем кончился прежний",
            )
        if intent.kind == "payment" and any(
            op.intent.kind == "payment" and op.state == "ok" for op in self.operations.get(order, [])
        ):
            raise GatewayError(
                "PAYMENT_EXISTS",
                "по этому поручению платёж уже создан: поручение одноразовое, второго не будет",
            )
        started = self.operations.get(order, [])
        operation = Operation(order, intent, key=f"{order}/{len(started) + 1}")
        self._record(operation, "intent", _intent_record(intent))
        self.operations.setdefault(order, []).append(operation)
        return operation

    def sent(self, operation: Operation) -> None:
        self._move(operation, "intent", "sent")

    def done(self, operation: Operation, object_id: str) -> None:
        self._move(operation, "sent", "ok", object_id=object_id)

    def lost(self, operation: Operation) -> None:
        self._move(operation, "sent", "unknown")

    def failed(self, operation: Operation, reason: str = "") -> None:
        """Операции точно нет: сервер отказал или запрос не ушёл. Заказ снова свободен."""
        self._move(operation, "sent", "failed", note={"reason": reason} if reason else None)

    def void(self, operation: Operation, reason: str) -> None:
        """Объект в кассе создан, но касса его отменила (возврат `canceled`): денег не ушло — как отказ.

        Идентификатор остаётся в записи `ok`, а запись `failed` говорит, почему объект не в счёт.
        """
        self._move(operation, "ok", "failed", note={"reason": reason, "voided": True})

    def decide(self, operation: Operation, object_id: str | None) -> None:
        """Решение владельца по операции, которую поиск не разрешил: это она — или её не было."""
        if operation.state != "escalated":
            raise GatewayError("BAD_STATE", f"решает владелец только эскалацию, а не {operation.state}")
        target: State = "failed" if object_id is None else "ok"
        self._move(operation, "escalated", target, object_id=object_id, note={"by": "owner"})

    def apply(self, operation: Operation, resolution: Resolution) -> None:
        if operation.state != "unknown":
            raise GatewayError(
                "BAD_STATE", f"разрешать можно только неизвестный исход, а не {operation.state}"
            )
        note: dict[str, JsonValue] = {"reason": resolution.reason, "candidates": list(resolution.candidates)}
        if resolution.verdict == "accept":
            self._move(operation, "unknown", "ok", object_id=resolution.found, note=note)
        elif resolution.verdict == "owner":
            self._move(operation, "unknown", "escalated", note=note)

    def _move(
        self,
        operation: Operation,
        source: State,
        target: State,
        *,
        object_id: str | None = None,
        note: dict[str, JsonValue] | None = None,
    ) -> None:
        """Переход: сначала запись в журнал, потом новое состояние."""
        if operation.state != source:
            raise GatewayError("BAD_STATE", f"переход {operation.state} → {target} невозможен")
        payload: dict[str, JsonValue] = dict(note or {})
        if object_id is not None:
            payload["object_id"] = object_id
        self._record(operation, target, payload)
        operation.state = target
        if object_id is not None:
            operation.object_id = object_id

    def _record(self, operation: Operation, state: State, payload: dict[str, JsonValue]) -> None:
        """Запись шага в журнал и фиксация на диске; без журнала шаг живёт только в памяти."""
        if self.journal is None or self.clock is None:
            return
        self.journal.append(
            MONEY + state, operation.order, {"op": operation.key, **payload}, now=self.clock()
        )
        self.journal.commit()


def settle(caller: Caller, ledger: Ledger, operation: Operation, *, now: datetime) -> Resolution:
    """Один поиск без записи по операции с неизвестным исходом и решение по нему."""
    intent = operation.intent
    if intent.kind == "invoice":
        resolution = resolve(intent, (), now=now)
    else:
        tool, filters = search_arguments(intent)
        listing = fetch_all(caller, tool, filters)
        known = ledger.known(operation.order)
        resolution = resolve(intent, listing.items, now=now, complete=listing.complete, known=known)
    ledger.apply(operation, resolution)
    return resolution


@dataclass(frozen=True)
class Sent:
    """Чем кончился денежный вызов через шлюз.

    `created` — ответ с идентификатором; `refused` — операции точно нет; `lost` — ответ потерян,
    и уже был один поиск без записи, его решение — в `resolution`.
    """

    status: SendStatus
    operation: Operation
    outcome: Outcome
    resolution: Resolution | None = None

    @property
    def object_id(self) -> str | None:
        """Идентификатор операции — из ответа сервера или найденный поиском."""
        return self.operation.object_id if self.operation.state == "ok" else None


def refusal(outcome: Outcome) -> str:
    """Почему сервер не провёл операцию: код, поле и сообщение ЮKassa."""
    error = outcome.error
    if error is None:
        return f"исход {outcome.status}"
    field_ = f" ({error.field})" if error.field else ""
    return f"{error.code}{field_} — {error.message}"


def idempotence_key(operation: Operation) -> str:
    """Ключ идемпотентности операции: один на запись журнала и тот же после перезапуска процесса."""
    digest = hashlib.sha256(f"{operation.key}|{operation.intent.kind}".encode()).hexdigest()
    return f"poruchenie-{digest[:40]}"


def send(
    caller: Caller, ledger: Ledger, operation: Operation, arguments: Mapping[str, Any], *, now: datetime
) -> Sent:
    """Денежный вызов по начатой операции — ровно одна операция в кассе.

    Отметка «отправлено» ложится в журнал до вызова. Ответ с идентификатором — операция состоялась;
    отказ сервера или неотправленный запрос — операции точно нет, заказ снова свободен; всё остальное —
    неизвестный исход и один поиск без записи. Через сервер MCP повторной отправки нет ни в одной ветке.
    Через API ЮKassa запрос несёт ключ операции, и клиент может переждать сбой повтором с тем же
    ключом: касса вернёт первую операцию, а не проведёт вторую.
    """
    tool = TOOLS[operation.intent.kind]
    ledger.sent(operation)
    if isinstance(caller, KeyedCaller) and operation.key:
        outcome = caller.call_keyed(tool, arguments, idempotence_key(operation))
    else:
        outcome = caller.call(tool, arguments)
    created = outcome.result.get("id") if outcome.ok and outcome.result is not None else None
    if created:
        ledger.done(operation, str(created))
        return Sent("created", operation, outcome)
    if outcome.status in ("refused", "not_sent"):
        ledger.failed(operation, f"отказ сервера: {refusal(outcome)}")
        return Sent("refused", operation, outcome)
    ledger.lost(operation)
    return Sent("lost", operation, outcome, settle(caller, ledger, operation, now=now))

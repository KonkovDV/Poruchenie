"""Наблюдение за оплатой после выдачи ссылки: «Оплачено» — только после чека.

У сервера MCP ЮKassa нет `return_url`, поэтому об оплате узнаём только опросом `get_payment`:
каждые 3 с первые две минуты, каждые 15 с до десятой минуты, дальше раз в минуту. Пришедшие
деньги — ещё не конец: чек прихода ЮKassa регистрирует через 20–25 с после оплаты, а список
`get_receipts` отстаёт ещё на 3–5 с. Поэтому покупатель получает два сообщения: «оплата получена,
чек оформляется» и «Оплачено» — второе только после чека в статусе `succeeded`.

Отказ банка платёж не отменяет: платёж остаётся `pending`, и по той же ссылке можно заплатить
другой картой — об этом одно напоминание вне тихих часов магазина. Неоплаченный платёж ЮKassa
закрывает сама, примерно через 62 минуты. Новую ссылку предлагаем только после этого — когда чтение
показало `canceled`: прежняя ссылка денег уже не примет, и двух оплат одного заказа не будет. Для
новой ссылки покупатель заново подтверждает поручение на ту же корзину. «Не оплачено» говорим только
по свежему чтению статуса.

Статусу кассы на слово не верим: каждый прочитанный платёж и зарегистрированный чек сверяются
с поручением (`reconcile.py`) — сумма, код поручения, позиции чека, признак расчёта, оплата в чеке.
Расхождение — этап mismatch: «Оплачено» не уходит, покупатель узнаёт, что оплату проверяет магазин,
владелец — что именно не совпало.

`Watchlist` ведёт все открытые платежи магазина одним циклом: агент сам опрашивает каждый
платёж в свой срок и сам пишет покупателю и владельцу.

Модуль без сети и без часов: прочитанное у кассы и время приходят параметрами.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Literal

from poruchenie.money import display_rub
from poruchenie.reconcile import Expected, payment_problems, payment_receipt, receipt_problems, summary
from poruchenie.shop import PLATFORM, Policy
from poruchenie.status import Fiscal, check_fields

Stage = Literal["link_issued", "waiting", "money_received", "paid", "canceled", "mismatch", "indeterminate"]
Recipient = Literal["buyer", "owner"]
View = Mapping[str, Any]
PaymentReader = Callable[[str], View | None]  # платёж из get_payment; None — прочитать не удалось
ReceiptReader = Callable[[str], Sequence[View] | None]  # чеки из get_receipts; None — не прочитать
Schedule = tuple[tuple[timedelta, timedelta], ...]  # фазы опроса: с какого момента и с каким шагом

# Опрос get_payment от выдачи ссылки: узлы через 3 с до второй минуты, через 15 с до десятой,
# дальше раз в минуту.
PAYMENT_POLLS: Schedule = (
    (timedelta(0), timedelta(seconds=3)),
    (timedelta(minutes=2), timedelta(seconds=15)),
    (timedelta(minutes=10), timedelta(minutes=1)),
)
# Опрос get_receipts от поступления денег: с 20-й секунды через 5 с, после пятой минуты раз в минуту.
RECEIPT_POLLS: Schedule = (
    (timedelta(seconds=20), timedelta(seconds=5)),
    (timedelta(minutes=5), timedelta(minutes=1)),
)
RECEIPT_LATE = timedelta(minutes=5)  # чека всё нет — тревога владельцу
RECEIPT_GIVE_UP = timedelta(minutes=30)  # чека так и нет — опрос прекращаем, разбирает владелец
# ЮKassa закрывает неоплаченную ссылку на 62–63-й минуте: отмена после часа — по сроку, раньше — иная.
LINK_LIFETIME = timedelta(minutes=60)
CANCEL_WAIT = timedelta(minutes=70)  # к этому сроку ЮKassa должна была отменить неоплаченный платёж
REMINDER_DEADLINE = timedelta(minutes=PLATFORM.max_reminder_minutes)  # позже — уже новая ссылка
FRESH_READ = timedelta(minutes=2)  # «не оплачено» — только по статусу не старше двух минут
MINUTE = timedelta(minutes=1)

KNOWN_PAYMENT_STATUSES = frozenset({"pending", "waiting_for_capture", "succeeded", "canceled"})
MONEY_STATUSES = frozenset({"waiting_for_capture", "succeeded"})
UNPAID_STAGES: frozenset[Stage] = frozenset({"link_issued", "waiting"})
STATUS_WORD = re.compile(r"[a-z_]{1,32}")  # незнакомый статус показываем владельцу, если он похож на слово

MONEY_RECEIVED_TEXT = "Оплата получена, ЮKassa оформляет чек — пришлю его здесь же."
PAID_TEXT = "Оплачено. Чек ЮKassa отправила на почту или телефон, указанные в заказе."
# Тестовый магазин ЮKassa чек только имитирует: в онлайн-кассу и ОФД данные не уходят, письма покупателю
# нет (yookassa.ru/developers/payment-acceptance/testing-and-going-live/testing, «Работа с чеками»).
# Поэтому ни «отправила на почту», ни номеров для приложения ФНС — такого чека там нет.
PAID_TEST_TEXT = (
    "Оплачено в тестовой кассе ЮKassa: чек она только имитирует — в ОФД и ФНС он не уходит, "
    "письма с ним не будет."
)
# Режим кассы неизвестен: `get_payment` сервера MCP поля `test` не отдаёт. Письмо не обещается — в тестовом
# магазине его нет; «зарегистрировала» — это и есть статус чека `succeeded` в ЮKassa.
PAID_REGISTERED_TEXT = "Оплачено: ЮKassa зарегистрировала чек по заказу."
# Доставка и самовывоз: первый чек — «Предоплата 100 %», второй магазин выбивает при передаче заказа
# (`receipt.settlement_receipt`). Без этой фразы второй чек выглядел бы как второе списание.
PREPAID_NOTE = (
    " Этот чек — «Предоплата 100\u00a0%». При получении заказа по 54-ФЗ оформляется второй чек — «Полный "
    "расчёт»; денег он не списывает."
)
REMINDER_TEXT = (
    "Напоминаю об оплате: ссылка по-прежнему действует. "
    "Если банк отклонил карту, по той же ссылке можно заплатить другой картой."
)
NEW_LINK_TEXT = (
    "Если заказ ещё нужен, пришлю новую ссылку на ту же корзину — для неё нужно заново подтвердить поручение."
)
EXPIRED_FACT = "Срок ссылки на оплату истёк, ЮKassa её закрыла — деньги не списаны."
CANCELED_FACT = "ЮKassa отменила платёж, деньги не списаны."
EXPIRED_TEXT = f"{EXPIRED_FACT} {NEW_LINK_TEXT}"
CANCELED_TEXT = f"{CANCELED_FACT} {NEW_LINK_TEXT}"
OWNER_WRITES = "Владелец магазина напишет вам здесь же."
CHECK_LINK_TEXT = "Магазин проверяет платёж по ссылке — пожалуйста, пока не платите по ней. " + OWNER_WRITES
CHECK_PAYMENT_TEXT = "Деньги поступили, но магазин должен сверить оплату с заказом. " + OWNER_WRITES
CHECK_RECEIPT_TEXT = "Оплата получена, но чек ЮKassa не совпал с заказом. " + OWNER_WRITES


@dataclass(frozen=True)
class Message:
    """Сообщение покупателю или владельцу магазина; `kind` — машинный вид сообщения."""

    to: Recipient
    kind: str
    text: str


class WatchError(ValueError):
    """Наблюдение не может выполнить запрос; `code` — машинный код, `detail` — объяснение."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        raise WatchError("NAIVE_TIME", "момент без часового пояса нельзя сравнить со сроками платежа")
    return moment.astimezone(UTC)


def next_poll(schedule: Schedule, elapsed: timedelta) -> timedelta:
    """Следующий узел сетки опроса строго после `elapsed`; до начала сетки — её первый узел.

    Узлы считаются от начала отсчёта, а не от прошлого чтения: опоздавший опрос не сдвигает сетку.
    """
    start, step = schedule[0]
    if elapsed < start:
        return start
    for phase_start, phase_step in schedule:
        if phase_start <= elapsed:
            start, step = phase_start, phase_step
    return start + ((elapsed - start) // step + 1) * step


class PaymentWatch:
    """Наблюдение за одним платежом: от выдачи ссылки до чека, отмены или истечения срока.

    Этапы: link_issued — ссылка выдана; waiting — платёж ждёт покупателя; money_received —
    деньги пришли, ждём чек; paid — чек зарегистрирован и совпал с поручением; canceled — ЮKassa
    закрыла платёж без оплаты (по сроку или по другой причине), покупателю предложена новая ссылка;
    mismatch — платёж или чек не совпал с поручением; indeterminate — исход не узнать, разбирает
    владелец. Пока ЮKassa не закрыла платёж, ссылка работает, даже после часа: деньги могут прийти
    и в последние минуты, поэтому до отмены новой ссылки нет.

    `expected` — что должно быть у кассы (`reconcile.Expected`): по нему сверяется каждое чтение.
    `observe_payment` и `observe_receipts` принимают прочитанное, `tick` — ход часов; все три
    возвращают сообщения к отправке. Повтор того же статуса ничего не шлёт.
    """

    def __init__(self, expected: Expected, started: datetime, policy: Policy, utc_offset_hours: int) -> None:
        self._expected = expected
        self._payment_id = expected.payment_id
        self._mandate_id = expected.mandate_id
        self._started = _utc(started)
        self._policy = policy
        self._zone = timezone(timedelta(hours=utc_offset_hours))
        self._stage: Stage = "link_issued"
        self._done = False
        self._next_payment_read: datetime | None = self._started + next_poll(PAYMENT_POLLS, timedelta(0))
        self._next_receipt_read: datetime | None = None
        self._last_pending: datetime | None = None
        self._money_at: datetime | None = None
        self._reminder_at = self._reminder_slot(
            self._started + timedelta(minutes=policy.reminder_after_minutes)
        )
        self._late_alerted = False
        self._unknown_alerted = False
        # Режим кассы — признак `test` платежа: API ЮKassa его отдаёт, сервер MCP — нет (тогда None).
        self._test: bool | None = None

    @property
    def payment_id(self) -> str:
        return self._payment_id

    @property
    def mandate_id(self) -> str:
        return self._mandate_id

    @property
    def expected(self) -> Expected:
        return self._expected

    @property
    def stage(self) -> Stage:
        return self._stage

    @property
    def done(self) -> bool:
        """Наблюдение закончено: читать и ждать больше нечего."""
        return self._done

    @property
    def next_payment_read(self) -> datetime | None:
        """Когда читать `get_payment`; None — платёж больше не опрашиваем."""
        return self._next_payment_read

    @property
    def next_receipt_read(self) -> datetime | None:
        """Когда читать `get_receipts`; None — чек не ждём."""
        return self._next_receipt_read

    def next_check(self, now: datetime) -> datetime:
        """Когда проверить снова: ближайшее чтение или срок, но не раньше `now`."""
        moment = _utc(now)
        if self._done:
            raise WatchError("FINISHED", "наблюдение закончено, проверять больше нечего")
        due = [
            m for m in (self._next_payment_read, self._next_receipt_read, *self._deadlines()) if m is not None
        ]
        return max(min(due), moment)

    def observe_payment(self, payment: View | None, now: datetime) -> list[Message]:
        """Платёж из `get_payment`; None — прочитать не удалось, ждём следующего опроса.

        Платёж не того номера, не на ту сумму или без кода поручения — не оплата заказа:
        наблюдение останавливается на этапе mismatch, владелец узнаёт, что не совпало.
        """
        moment = _utc(now)
        if self._done:
            return []
        status = None if payment is None else str(payment.get("status"))
        if payment is not None and (problems := payment_problems(self._expected, payment)):
            return self._mismatch("payment", problems, money=status in MONEY_STATUSES)
        if payment is not None and isinstance(mode := payment.get("test"), bool):
            self._test = mode
        if self._stage == "money_received":
            return self._payment_after_money(status)
        self._next_payment_read = self._started + next_poll(PAYMENT_POLLS, moment - self._started)
        if payment is None or status is None:
            return []
        return self._on_payment(status, moment, _cancel_reason(payment))

    def _paid_text(self, receipt: View) -> str:
        """«Оплачено» по режиму кассы. ФН, ФД и ФП — сразу в сообщении: чек проверяется в приложении ФНС,
        не дожидаясь письма. У тестовой кассы чек — имитация: проверять в ФНС нечего, письма нет.
        """
        note = PREPAID_NOTE if _prepaid(receipt) else ""
        if self._test is True:
            return PAID_TEST_TEXT + note
        fields = check_fields(Fiscal.of(receipt), self._zone, display_rub(self._expected.amount))
        return (PAID_TEXT if self._test is False else PAID_REGISTERED_TEXT) + fields + note

    def observe_receipts(self, receipts: Sequence[View] | None, now: datetime) -> list[Message]:
        """Чеки из `get_receipts(payment_id)`; None — прочитать не удалось. Ждём чек прихода.

        «Оплачено» — только когда чек прихода зарегистрирован и совпал с поручением: позиции,
        цены, признак расчёта, налогообложение и оплата в чеке. Иначе — этап mismatch.
        """
        moment = _utc(now)
        if self._stage != "money_received" or self._money_at is None:
            return []
        self._next_receipt_read = self._money_at + next_poll(RECEIPT_POLLS, moment - self._money_at)
        receipt = None if receipts is None else payment_receipt(self._expected, receipts)
        status = "pending" if receipt is None else str(receipt.get("status"))
        if receipt is None or status == "pending":
            return []
        if status == "succeeded":
            if problems := receipt_problems(self._expected, receipt):
                return self._mismatch("receipt", problems, money=True)
            self._stage = "paid"
            self._finish()
            return [Message("buyer", "paid", self._paid_text(receipt))]
        if status == "canceled":
            return self._give_up(
                "ЮKassa не зарегистрировала чек: статус чека canceled. "
                "Деньги получены, покупатель ждёт чек — проверьте чек в кабинете ЮKassa."
            )
        return self._unknown_status(status, "чека")

    def tick(self, now: datetime) -> list[Message]:
        """Ход часов: напоминание, истечение ссылки, тревоги о чеке и конец наблюдения."""
        moment = _utc(now)
        if self._done:
            return []
        if self._stage == "money_received":
            return self._receipt_deadlines(moment)
        messages: list[Message] = []
        if self._stage in UNPAID_STAGES:
            messages += self._maybe_remind(moment)
        if moment >= self._started + CANCEL_WAIT:
            messages += self._give_up(self._unresolved_text())
        return messages

    # Реакции на статусы

    def _on_payment(self, status: str, moment: datetime, reason: str | None) -> list[Message]:
        self._last_pending = moment if status == "pending" else None
        if status == "pending":
            if self._stage == "link_issued":
                self._stage = "waiting"
            return []
        if status in MONEY_STATUSES:
            return self._money_received(moment)
        if status == "canceled":
            return self._canceled(moment, reason)
        return self._unknown_status(status, "платежа")

    def _money_received(self, moment: datetime) -> list[Message]:
        self._stage = "money_received"
        self._money_at = moment
        self._next_payment_read = None
        self._next_receipt_read = moment + next_poll(RECEIPT_POLLS, timedelta(0))
        self._reminder_at = None
        return [Message("buyer", "money_received", MONEY_RECEIVED_TEXT)]

    def _canceled(self, moment: datetime, reason: str | None) -> list[Message]:
        """ЮKassa закрыла платёж без оплаты: прежняя ссылка денег не примет — можно предлагать новую."""
        expired = reason == "expired_on_confirmation" or moment - self._started >= LINK_LIFETIME
        self._stage = "canceled"
        self._finish()
        return [Message("buyer", "offer_new_link", EXPIRED_TEXT if expired else CANCELED_TEXT)]

    def _payment_after_money(self, status: str | None) -> list[Message]:
        """После денег платёж не опрашиваем; отмена здесь — противоречие, его разбирает владелец."""
        if status == "canceled":
            return self._give_up(
                "ЮKassa отменила платёж уже после поступления денег. "
                "Наблюдение остановлено: проверьте платёж в кабинете ЮKassa и напишите покупателю."
            )
        if status is None or status in KNOWN_PAYMENT_STATUSES:
            return []
        return self._unknown_status(status, "платежа")

    def _mismatch(
        self, what: Literal["payment", "receipt"], problems: list[str], *, money: bool
    ) -> list[Message]:
        """Касса показала не то, что подтвердил покупатель: «Оплачено» не уходит, разбирает владелец."""
        money = money or self._stage == "money_received"
        self._stage = "mismatch"
        self._finish()
        if what == "receipt":
            buyer = CHECK_RECEIPT_TEXT
            action = (
                "Деньги получены, «Оплачено» покупателю не отправлено. Проверьте чек в кабинете ЮKassa: "
                "неверный чек исправляют чеком коррекции."
            )
            subject = "чек не совпадает с поручением"
        else:
            buyer = CHECK_PAYMENT_TEXT if money else CHECK_LINK_TEXT
            state = "деньги поступили" if money else "денег по нему пока нет, покупателя попросили не платить"
            action = (
                f"Наблюдение остановлено, {state}. Проверьте платёж в кабинете ЮKassa и напишите покупателю."
            )
            subject = "платёж не совпадает с поручением"
        return [
            Message("buyer", "mismatch", buyer),
            self._owner("mismatch", f"{subject}: {summary(problems)}. {action}"),
        ]

    def _unknown_status(self, status: str, subject: str) -> list[Message]:
        if self._unknown_alerted:
            return []
        self._unknown_alerted = True
        shown = f"«{status}»" if STATUS_WORD.fullmatch(status) else "без понятного названия"
        return [
            self._owner(
                "unknown_status",
                f"ЮKassa вернула незнакомый статус {subject} {shown}. "
                "Наблюдение продолжается, покупателю об этом не пишем.",
            )
        ]

    # Сроки

    def _deadlines(self) -> list[datetime | None]:
        if self._stage in UNPAID_STAGES:
            return [self._reminder_at, self._started + CANCEL_WAIT]
        if self._stage == "money_received" and self._money_at is not None:
            late = None if self._late_alerted else self._money_at + RECEIPT_LATE
            return [late, self._money_at + RECEIPT_GIVE_UP]
        return []

    def _known_unpaid(self, moment: datetime) -> bool:
        """Платёж не оплачен по свежему чтению: без него «не оплачено» покупателю не пишем."""
        return self._last_pending is not None and moment - self._last_pending <= FRESH_READ

    def _maybe_remind(self, moment: datetime) -> list[Message]:
        if self._reminder_at is None or moment < self._reminder_at:
            return []
        slot = self._reminder_slot(moment)
        if slot is None or slot > moment:
            self._reminder_at = slot  # тихие часы — ждём их конца; к концу ссылка истечёт — молчим
            return []
        if not self._known_unpaid(moment):
            self._reminder_at = self._next_payment_read  # ждём свежего статуса
            return []
        self._reminder_at = None
        return [Message("buyer", "reminder", REMINDER_TEXT)]

    def _receipt_deadlines(self, moment: datetime) -> list[Message]:
        if self._money_at is None:
            return []
        messages: list[Message] = []
        if not self._late_alerted and moment >= self._money_at + RECEIPT_LATE:
            self._late_alerted = True
            paid_local = self._money_at.astimezone(self._zone)
            messages.append(
                self._owner(
                    "receipt_late",
                    f"деньги поступили в {paid_local:%H:%M}, а чек ЮKassa через "
                    f"{RECEIPT_LATE // MINUTE} мин всё ещё не зарегистрирован. Покупателю сказано "
                    "только, что оплата получена и чек оформляется. Проверьте чек в кабинете ЮKassa.",
                )
            )
        if moment >= self._money_at + RECEIPT_GIVE_UP:
            messages += self._give_up(
                f"чек ЮKassa не зарегистрирован за {RECEIPT_GIVE_UP // MINUTE} мин после оплаты, "
                "наблюдение остановлено. Деньги получены, покупатель ждёт чек — проверьте чек "
                "в кабинете ЮKassa."
            )
        return messages

    def _unresolved_text(self) -> str:
        minutes = CANCEL_WAIT // MINUTE
        if self._last_pending is not None:
            return (
                f"через {minutes} мин после выдачи ссылки ЮKassa так и не закрыла неоплаченный платёж — "
                "ссылка может ещё работать. Наблюдение остановлено, новую ссылку покупателю не "
                "предлагали: проверьте платёж в кабинете ЮKassa и напишите покупателю."
            )
        return (
            f"за {minutes} мин после выдачи ссылки не удалось узнать, оплачен ли платёж. "
            "Наблюдение остановлено, новую ссылку покупателю не предлагали — проверьте платёж "
            "в кабинете ЮKassa."
        )

    def _reminder_slot(self, due: datetime) -> datetime | None:
        """Ближайший момент не раньше `due` вне тихих часов; None — это уже позже 55-й минуты."""
        slot = self._quiet_end_after(due) if self._quiet(due) else due
        return slot if slot - self._started <= REMINDER_DEADLINE else None

    def _quiet(self, moment: datetime) -> bool:
        return self._policy.in_quiet_hours(moment.astimezone(self._zone).time())

    def _quiet_end_after(self, moment: datetime) -> datetime:
        local = moment.astimezone(self._zone)
        end = datetime.combine(local.date(), self._policy.quiet_end, tzinfo=self._zone)
        if end <= local:
            end += timedelta(days=1)
        return end.astimezone(UTC)

    # Служебное

    def _owner(self, kind: str, text: str) -> Message:
        return Message("owner", kind, f"Платёж {self._payment_id} (поручение {self._mandate_id}): {text}")

    def _give_up(self, text: str) -> list[Message]:
        self._stage = "indeterminate"
        self._finish()
        return [self._owner("indeterminate", text)]

    def _finish(self) -> None:
        self._done = True
        self._next_payment_read = self._next_receipt_read = None
        self._reminder_at = None


def _prepaid(receipt: View) -> bool:
    """Чек прихода — предоплата: товар получат после оплаты, второй чек «Полный расчёт» ещё впереди."""
    items = receipt.get("items")
    return (
        isinstance(items, list)
        and bool(items)
        and all(isinstance(item, Mapping) and item.get("payment_mode") == "full_prepayment" for item in items)
    )


def _cancel_reason(payment: View) -> str | None:
    """Причина отмены из `cancellation_details` ЮKassa; MCP её может и не прислать."""
    details = payment.get("cancellation_details")
    reason = details.get("reason") if isinstance(details, Mapping) else None
    return reason if isinstance(reason, str) else None


def offer_fact(text: str) -> str:
    """Сообщение `offer_new_link` без обещания: канал с разговором сразу выпускает новое поручение."""
    return text.removesuffix(f" {NEW_LINK_TEXT}")


def run_once(
    watch: PaymentWatch, now: datetime, read_payment: PaymentReader, read_receipts: ReceiptReader
) -> list[Message]:
    """Делает чтения, которым подошёл срок, затем ход часов; возвращает сообщения к отправке.

    `read_payment` возвращает платёж из `get_payment`, `read_receipts` — чеки из
    `get_receipts(payment_id)`; None — прочитать не удалось (`reconcile.read_payment`,
    `reconcile.read_receipts`). Чтение идёт раньше часов: если деньги пришли в последний момент,
    напоминание и новая ссылка не уйдут.
    """
    moment = _utc(now)
    messages: list[Message] = []
    due = watch.next_payment_read
    if due is not None and due <= moment:
        messages += watch.observe_payment(read_payment(watch.payment_id), moment)
    due = watch.next_receipt_read
    if due is not None and due <= moment:
        messages += watch.observe_receipts(read_receipts(watch.payment_id), moment)
    return messages + watch.tick(moment)


class Watchlist:
    """Все открытые платежи магазина под одним циклом: агент следит за ними сам, без сотрудника.

    Каждый платёж ведёт свой `PaymentWatch`; законченное наблюдение уходит из списка. `due` говорит,
    когда снова проверить хотя бы один платёж, `run` делает все проверки, которым подошёл срок.
    """

    def __init__(self) -> None:
        self._watches: dict[str, PaymentWatch] = {}

    def add(self, watch: PaymentWatch) -> None:
        if watch.payment_id in self._watches:
            raise WatchError("ALREADY_WATCHED", f"платёж {watch.payment_id} уже под наблюдением")
        self._watches[watch.payment_id] = watch

    @property
    def open(self) -> tuple[PaymentWatch, ...]:
        """Платежи, за которыми ещё следим."""
        return tuple(self._watches.values())

    def due(self, now: datetime) -> datetime | None:
        """Ближайшая проверка, но не раньше `now`; None — следить не за чем."""
        moments = [watch.next_check(now) for watch in self._watches.values()]
        return min(moments) if moments else None

    def run(
        self, now: datetime, read_payment: PaymentReader, read_receipts: ReceiptReader
    ) -> list[tuple[PaymentWatch, Message]]:
        """Проверки, которым подошёл срок, по всем платежам; сообщения — вместе с наблюдением."""
        moment = _utc(now)
        sent: list[tuple[PaymentWatch, Message]] = []
        for watch in list(self._watches.values()):
            if watch.next_check(moment) <= moment:
                sent += [(watch, message) for message in run_once(watch, moment, read_payment, read_receipts)]
            if watch.done:
                del self._watches[watch.payment_id]
        return sent

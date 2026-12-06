"""Наблюдение за оплатой: «Оплачено» только после чека, сверенного с поручением; напоминание, тревоги."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from poruchenie.pricing import CartItem, price_cart
from poruchenie.receipt import Customer, payment_arguments
from poruchenie.reconcile import Expected, ReconcileError
from poruchenie.shop import load_shop
from poruchenie.watch import (
    CANCELED_TEXT,
    CHECK_LINK_TEXT,
    CHECK_PAYMENT_TEXT,
    CHECK_RECEIPT_TEXT,
    EXPIRED_FACT,
    EXPIRED_TEXT,
    MONEY_RECEIVED_TEXT,
    PAID_REGISTERED_TEXT,
    PAID_TEST_TEXT,
    PAID_TEXT,
    PAYMENT_POLLS,
    PREPAID_NOTE,
    RECEIPT_POLLS,
    Message,
    PaymentWatch,
    View,
    WatchError,
    Watchlist,
    next_poll,
    offer_fact,
    run_once,
)

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
NOON_MSK = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
PAID_AT = timedelta(seconds=40)
RECEIPT_AT = timedelta(seconds=70)
MANDATE = "M-0000000001"
CART = price_cart(SHOP, [CartItem("rose-11", 3), CartItem("card-text", 1)])
ARGUMENTS: dict[str, Any] = payment_arguments(MANDATE, CART, Customer(email="buyer@example.com"), SHOP)

Status = Callable[[timedelta], str | None]
Log = list[tuple[timedelta, Message]]


def _expected(payment_id: str = "pay-1", mandate_id: str = MANDATE) -> Expected:
    return Expected.of(payment_id, mandate_id, ARGUMENTS)


def _watch(start: datetime = NOON_MSK, payment_id: str = "pay-1") -> PaymentWatch:
    return PaymentWatch(_expected(payment_id), start, SHOP.policy, SHOP.utc_offset_hours)


def _payment(status: str, payment_id: str = "pay-1", **changes: Any) -> dict[str, Any]:
    """Платёж так, как его отдаёт get_payment API ЮKassa боевого магазина: по аргументам create_payment."""
    return {
        "id": payment_id,
        "status": status,
        "amount": dict(ARGUMENTS["amount"]),
        "description": ARGUMENTS["description"],
        "created_at": "2026-12-05T09:00:00.000Z",
        "test": False,
    } | changes


def _receipt(status: str, payment_id: str = "pay-1", **changes: Any) -> dict[str, Any]:
    """Чек прихода так, как его отдаёт get_receipts: количество — число с точкой, оплата — картой."""
    receipt = ARGUMENTS["receipt"]
    return {
        "id": "rcpt-1",
        "type": "payment",
        "payment_id": payment_id,
        "status": status,
        "items": [item | {"quantity": float(item["quantity"])} for item in receipt["items"]],
        "tax_system_code": receipt["tax_system_code"],
        "settlements": [{"type": "cashless", "amount": dict(ARGUMENTS["amount"])}],
    } | changes


def _payment_reader(status: Status, elapsed: timedelta) -> Callable[[str], View | None]:
    return lambda payment_id: None if (s := status(elapsed)) is None else _payment(s, payment_id)


def _receipt_reader(status: Status, elapsed: timedelta) -> Callable[[str], Sequence[View] | None]:
    return lambda payment_id: [] if (s := status(elapsed)) is None else [_receipt(s, payment_id)]


def _drive(watch: PaymentWatch, payment: Status, receipt: Status, until: timedelta, start: datetime) -> Log:
    """Секунда за секундой: чтения, которым подошёл срок, и ход часов — как в рабочем цикле."""
    log: Log = []
    moment = start
    while moment <= start + until and not watch.done:
        elapsed = moment - start
        messages = run_once(
            watch, moment, _payment_reader(payment, elapsed), _receipt_reader(receipt, elapsed)
        )
        log += [(elapsed, m) for m in messages]
        moment += timedelta(seconds=1)
    return log


def _plain(text: str) -> str:
    """Суммы в сообщениях — с неразрывными пробелами; для сравнения с образцом — обычные."""
    return text.replace("\xa0", " ")


def _buyer(log: Log) -> list[str]:
    return [m.kind for _, m in log if m.to == "buyer"]


def _owner(log: Log) -> list[str]:
    return [m.kind for _, m in log if m.to == "owner"]


def _pending(_: timedelta) -> str | None:
    return "pending"


def _paid_at_40s(elapsed: timedelta) -> str | None:
    return "succeeded" if elapsed >= PAID_AT else "pending"


def _receipt_at_70s(elapsed: timedelta) -> str | None:
    return "succeeded" if elapsed >= RECEIPT_AT else None


def _no_receipt(_: timedelta) -> str | None:
    return None


def _closed_at_62(elapsed: timedelta) -> str | None:
    """Неоплаченный платёж: ЮKassa закрывает его сама на 62-й минуте, как живой сервер."""
    return "canceled" if elapsed >= timedelta(minutes=62) else "pending"


def test_paid_only_after_registered_receipt() -> None:
    watch = _watch()
    log = _drive(watch, _paid_at_40s, _receipt_at_70s, timedelta(minutes=5), NOON_MSK)
    assert _buyer(log) == ["money_received", "paid"]
    received, paid = (t for t, m in log if m.to == "buyer")
    assert PAID_AT <= received < PAID_AT + timedelta(seconds=4)
    assert paid >= RECEIPT_AT
    assert all("Оплачено" not in m.text for t, m in log if t < paid)
    assert [m.text for _, m in log] == [MONEY_RECEIVED_TEXT, PAID_TEXT + PREPAID_NOTE]
    assert watch.stage == "paid"
    assert watch.done


FISCAL = {
    "fiscal_storage_number": "9286000100001341",
    "fiscal_document_number": "290551002",
    "fiscal_attribute": "756525002",
    "registered_at": "2026-12-05T09:01:10.000Z",
}


def test_paid_message_carries_the_fields_for_the_tax_service_app() -> None:
    """ФН, ФД, ФП, время, вид операции и сумма — сразу в «Оплачено»; без номеров — как раньше."""
    watch = _watch()
    watch.observe_payment(_payment("succeeded"), NOON_MSK)
    [paid] = watch.observe_receipts([_receipt("succeeded", **FISCAL)], NOON_MSK + timedelta(seconds=30))
    assert _plain(paid.text) == (
        f"{PAID_TEXT} Для проверки в приложении ФНС «Проверка чеков»: ФН 9286000100001341, ФД 290551002, "
        "ФП 756525002, 05.12.2026 12:01, приход 7 620 ₽." + _plain(PREPAID_NOTE)
    )
    plain = _watch()
    plain.observe_payment(_payment("succeeded"), NOON_MSK)
    [paid] = plain.observe_receipts(
        [_receipt("succeeded", fiscal_attribute="нет")], NOON_MSK + timedelta(seconds=30)
    )
    assert paid.text == PAID_TEXT + PREPAID_NOTE


def test_a_test_kassa_paid_message_calls_the_receipt_an_imitation() -> None:
    """Тестовый магазин ЮKassa чек только имитирует: номера для ФНС покупателю не показываются."""
    watch = _watch()
    watch.observe_payment(_payment("succeeded", test=True), NOON_MSK)
    [paid] = watch.observe_receipts([_receipt("succeeded", **FISCAL)], NOON_MSK + timedelta(seconds=30))
    assert paid.text == PAID_TEST_TEXT + PREPAID_NOTE
    assert "ФН " not in paid.text
    assert "Проверка чеков" not in paid.text
    assert watch.stage == "paid"


def test_without_the_kassa_mode_the_paid_message_promises_no_letter() -> None:
    """Сервер MCP режима кассы не отдаёт: письмо не обещается, номера для ФНС — если касса их дала."""
    mcp = {key: value for key, value in _payment("succeeded").items() if key != "test"}
    watch = _watch()
    watch.observe_payment(mcp, NOON_MSK)
    [paid] = watch.observe_receipts([_receipt("succeeded")], NOON_MSK + timedelta(seconds=30))
    assert paid.text == PAID_REGISTERED_TEXT + PREPAID_NOTE
    assert "почт" not in paid.text and "тестов" not in paid.text


def test_the_second_receipt_is_explained_only_after_a_prepayment() -> None:
    """Доставка и самовывоз — предоплата: «Оплачено» говорит, что при получении будет второй чек и денег
    он не спишет. Товар у покупателя уже в момент оплаты — чек сразу «Полный расчёт», фразы нет."""
    paid_now = payment_arguments(
        MANDATE, CART, Customer(email="buyer@example.com"), SHOP, handover="at_payment"
    )
    watch = PaymentWatch(
        Expected.of("pay-1", MANDATE, paid_now), NOON_MSK, SHOP.policy, SHOP.utc_offset_hours
    )
    watch.observe_payment(_payment("succeeded"), NOON_MSK)
    items = [item | {"quantity": float(item["quantity"])} for item in paid_now["receipt"]["items"]]
    [paid] = watch.observe_receipts([_receipt("succeeded", items=items)], NOON_MSK + timedelta(seconds=30))
    assert paid.text == PAID_TEXT and "Предоплата" not in paid.text
    assert "второй чек" in PREPAID_NOTE and "не списывает" in PREPAID_NOTE


def test_one_reminder_then_new_link_once_the_kassa_closes_the_old_one() -> None:
    """Новая ссылка — только после отмены прежней в ЮKassa: до неё старая ещё принимает деньги."""
    log = _drive(_watch(), _closed_at_62, _no_receipt, timedelta(minutes=65), NOON_MSK)
    assert _buyer(log) == ["reminder", "offer_new_link"]
    reminder, offer = (t for t, m in log if m.to == "buyer")
    after = timedelta(minutes=SHOP.policy.reminder_after_minutes)
    assert after <= reminder < after + timedelta(minutes=1)
    assert timedelta(minutes=62) <= offer < timedelta(minutes=63)
    assert log[-1][1].text == EXPIRED_TEXT and log[-1][1].text.startswith(EXPIRED_FACT)
    assert offer_fact(log[-1][1].text) == EXPIRED_FACT  # канал с разговором сразу выпускает поручение
    assert _owner(log) == []


def test_a_link_the_kassa_never_closes_goes_to_the_owner_without_a_new_link() -> None:
    watch = _watch()
    log = _drive(watch, _pending, _no_receipt, timedelta(minutes=75), NOON_MSK)
    assert _buyer(log) == ["reminder"] and _owner(log) == ["indeterminate"]
    [(_, alarm)] = [(t, m) for t, m in log if m.to == "owner"]
    assert "так и не закрыла неоплаченный платёж" in alarm.text
    assert "новую ссылку покупателю не предлагали" in alarm.text
    assert watch.done


def test_no_reminder_in_quiet_hours() -> None:
    zone = timedelta(hours=SHOP.utc_offset_hours)
    quiet = datetime.combine(NOON_MSK.date(), SHOP.policy.quiet_start, tzinfo=UTC) - zone
    start = quiet - timedelta(minutes=10)
    log = _drive(_watch(start), _closed_at_62, _no_receipt, timedelta(minutes=65), start)
    assert "reminder" not in _buyer(log)
    assert "offer_new_link" in _buyer(log)


def test_canceled_payment_offers_new_link() -> None:
    def canceled_at_5min(elapsed: timedelta) -> str | None:
        return "canceled" if elapsed >= timedelta(minutes=5) else "pending"

    watch = _watch()
    log = _drive(watch, canceled_at_5min, _no_receipt, timedelta(minutes=10), NOON_MSK)
    assert _buyer(log) == ["offer_new_link"]
    assert log[0][1].text == CANCELED_TEXT and "деньги не списаны" in log[0][1].text
    assert watch.stage == "canceled"
    early = _watch()  # причину отмены ЮKassa пишет в cancellation_details: по ней — «срок истёк»
    details = {"party": "yoo_money", "reason": "expired_on_confirmation"}
    expired = _payment("canceled", cancellation_details=details)
    [message] = early.observe_payment(expired, NOON_MSK + timedelta(minutes=5))
    assert message.text == EXPIRED_TEXT


def test_late_receipt_alerts_owner_once_and_never_says_paid() -> None:
    watch = _watch()
    log = _drive(watch, _paid_at_40s, _no_receipt, timedelta(minutes=40), NOON_MSK)
    assert _buyer(log) == ["money_received"]
    assert _owner(log) == ["receipt_late", "indeterminate"]
    assert watch.stage == "indeterminate"
    assert watch.done


def test_money_in_the_last_minutes_of_a_link_is_an_ordinary_payment() -> None:
    """После часа, но до отмены в ЮKassa ссылка ещё работает: новой не предлагали — и двух оплат нет."""

    def paid_late(elapsed: timedelta) -> str | None:
        return "succeeded" if elapsed >= timedelta(minutes=61) else "pending"

    def receipt_late(elapsed: timedelta) -> str | None:
        return "succeeded" if elapsed >= timedelta(minutes=61, seconds=30) else None

    watch = _watch()
    log = _drive(watch, paid_late, receipt_late, timedelta(minutes=63), NOON_MSK)
    assert _buyer(log) == ["reminder", "money_received", "paid"]
    assert _owner(log) == [] and watch.stage == "paid"


def test_unpaid_is_never_claimed_without_a_fresh_read() -> None:
    def unreadable(_: timedelta) -> str | None:
        return None

    watch = _watch()
    log = _drive(watch, unreadable, _no_receipt, timedelta(minutes=75), NOON_MSK)
    assert _buyer(log) == []
    assert _owner(log) == ["indeterminate"]
    assert watch.done


def test_repeated_status_sends_nothing() -> None:
    watch = _watch()
    moment = NOON_MSK + PAID_AT
    assert [m.kind for m in watch.observe_payment(_payment("succeeded"), moment)] == ["money_received"]
    assert watch.observe_payment(_payment("succeeded"), moment + timedelta(seconds=3)) == []


def test_unknown_status_goes_to_owner_only() -> None:
    messages = _watch().observe_payment(_payment("weird_state"), NOON_MSK + timedelta(seconds=3))
    assert [(m.to, m.kind) for m in messages] == [("owner", "unknown_status")]
    assert "weird_state" in messages[0].text


def test_unknown_receipt_status_goes_to_owner_only() -> None:
    watch = _watch()
    watch.observe_payment(_payment("succeeded"), NOON_MSK + PAID_AT)
    messages = watch.observe_receipts([_receipt("weird_state")], NOON_MSK + RECEIPT_AT)
    assert [(m.to, m.kind) for m in messages] == [("owner", "unknown_status")]
    assert watch.stage == "money_received"


def test_canceled_receipt_stops_the_watch_without_paid() -> None:
    watch = _watch()
    watch.observe_payment(_payment("succeeded"), NOON_MSK + PAID_AT)
    messages = watch.observe_receipts([_receipt("canceled")], NOON_MSK + RECEIPT_AT)
    assert [(m.to, m.kind) for m in messages] == [("owner", "indeterminate")]
    assert "canceled" in messages[0].text
    assert watch.stage == "indeterminate"


def test_ids_are_required() -> None:
    with pytest.raises(ReconcileError):
        _expected(payment_id="")
    with pytest.raises(ReconcileError):
        _expected(mandate_id="")


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (timedelta(0), timedelta(seconds=3)),
        (timedelta(seconds=119), timedelta(seconds=120)),
        (timedelta(minutes=2), timedelta(minutes=2, seconds=15)),
        (timedelta(minutes=10), timedelta(minutes=11)),
    ],
)
def test_payment_poll_schedule(elapsed: timedelta, expected: timedelta) -> None:
    assert next_poll(PAYMENT_POLLS, elapsed) == expected


def test_receipt_polls_start_at_twenty_seconds() -> None:
    assert next_poll(RECEIPT_POLLS, timedelta(0)) == timedelta(seconds=20)
    assert next_poll(RECEIPT_POLLS, timedelta(seconds=20)) == timedelta(seconds=25)


def test_watchlist_runs_every_open_payment_and_drops_finished_ones() -> None:
    paid = _watch(payment_id="pay-paid")
    unpaid = _watch(payment_id="pay-open")
    watchlist = Watchlist()
    watchlist.add(paid)
    watchlist.add(unpaid)
    with pytest.raises(WatchError, match="ALREADY_WATCHED"):
        watchlist.add(paid)

    def payment(payment_id: str) -> View:
        if payment_id == "pay-paid":
            return _payment("succeeded" if moment - NOON_MSK >= PAID_AT else "pending", payment_id)
        return _payment(_closed_at_62(moment - NOON_MSK) or "pending", payment_id)

    def receipts(payment_id: str) -> list[View]:
        return [_receipt("succeeded", payment_id)] if moment - NOON_MSK >= RECEIPT_AT else []

    log: list[tuple[str, str]] = []
    moment = NOON_MSK
    while (due := watchlist.due(moment)) is not None and due - NOON_MSK < timedelta(hours=2):
        moment = max(due, moment + timedelta(seconds=1))
        sent = watchlist.run(moment, payment, receipts)
        log += [(watch.payment_id, message.kind) for watch, message in sent]
    assert [kind for pid, kind in log if pid == "pay-paid"] == ["money_received", "paid"]
    assert [kind for pid, kind in log if pid == "pay-open"] == ["reminder", "offer_new_link"]
    assert paid not in watchlist.open and unpaid not in watchlist.open
    assert watchlist.due(moment) is None


# Сверка с поручением: статус succeeded ещё не значит «оплачен этот заказ этим чеком».


def _paid_then(receipt: View) -> tuple[PaymentWatch, list[Message]]:
    """Деньги пришли, затем касса показала `receipt` как зарегистрированный чек."""
    watch = _watch()
    assert [m.kind for m in watch.observe_payment(_payment("succeeded"), NOON_MSK + PAID_AT)] == [
        "money_received"
    ]
    return watch, watch.observe_receipts([receipt], NOON_MSK + RECEIPT_AT)


def _wrong_price() -> View:
    items = _receipt("succeeded")["items"]
    return _receipt(
        "succeeded", items=[items[0] | {"amount": {"value": "249.00", "currency": "RUB"}}, items[1]]
    )


def test_receipt_that_differs_from_the_mandate_is_never_paid() -> None:
    watch, messages = _paid_then(_wrong_price())
    assert [(m.to, m.kind) for m in messages] == [("buyer", "mismatch"), ("owner", "mismatch")]
    buyer, owner = messages
    assert buyer.text == CHECK_RECEIPT_TEXT
    assert "Оплачено" not in buyer.text
    assert owner.text.startswith(f"Платёж pay-1 (поручение {MANDATE}): чек не совпадает с поручением")
    assert "позиция «11 красных роз»: цена 249 ₽ вместо 2 490 ₽" in _plain(owner.text)
    assert "чеком коррекции" in owner.text
    assert watch.stage == "mismatch"
    assert watch.done
    with pytest.raises(WatchError, match="FINISHED"):
        watch.next_check(NOON_MSK + RECEIPT_AT)


@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({"payment_id": "pay-2"}, "чек по платежу pay-2, а не pay-1"),
        ({"tax_system_code": 1}, "система налогообложения 1 вместо 2"),
        (
            {"settlements": [{"type": "prepayment", "amount": {"value": "7620.00", "currency": "RUB"}}]},
            "не безналичная",
        ),
        (
            {"settlements": [{"type": "cashless", "amount": {"value": "7000.00", "currency": "RUB"}}]},
            "оплата в чеке",
        ),
    ],
)
def test_receipt_fields_beyond_items_are_checked(change: dict[str, Any], found: str) -> None:
    watch, messages = _paid_then(_receipt("succeeded", **change))
    assert [m.kind for m in messages] == ["mismatch", "mismatch"]
    assert found in messages[1].text
    assert watch.stage == "mismatch"


def test_payment_for_another_sum_stops_before_the_buyer_pays() -> None:
    watch = _watch()
    wrong = _payment("pending", amount={"value": "76.20", "currency": "RUB"})
    messages = watch.observe_payment(wrong, NOON_MSK + timedelta(seconds=3))
    assert [(m.to, m.kind) for m in messages] == [("buyer", "mismatch"), ("owner", "mismatch")]
    assert messages[0].text == CHECK_LINK_TEXT
    assert "сумма платежа 76,20 ₽ вместо 7 620 ₽" in _plain(messages[1].text)
    assert "денег по нему пока нет" in messages[1].text
    assert watch.stage == "mismatch"
    assert run_once(watch, NOON_MSK + timedelta(minutes=30), _fail_payment, _fail_receipts) == []


def test_money_on_a_payment_without_the_mandate_code_is_not_this_order() -> None:
    watch = _watch()
    stranger = _payment("succeeded", description="Поручение M-0000000777: 11 красных роз и ещё 1")
    messages = watch.observe_payment(stranger, NOON_MSK + PAID_AT)
    assert [m.text for m in messages if m.to == "buyer"] == [CHECK_PAYMENT_TEXT]
    assert f"в описании платежа нет кода поручения {MANDATE}" in messages[1].text
    assert "деньги поступили" in messages[1].text
    assert all(m.kind != "money_received" for m in messages)


def test_mismatch_alert_comes_once() -> None:
    watch = _watch()
    wrong = _payment("pending", id="pay-9")
    assert len(watch.observe_payment(wrong, NOON_MSK + timedelta(seconds=3))) == 2
    assert watch.observe_payment(wrong, NOON_MSK + timedelta(seconds=6)) == []
    assert watch.observe_receipts([_wrong_price()], NOON_MSK + RECEIPT_AT) == []
    assert watch.tick(NOON_MSK + timedelta(hours=2)) == []


def test_second_receipt_and_refund_receipt_do_not_hide_the_first() -> None:
    settled = _receipt(
        "succeeded",
        id="rcpt-2",
        items=[item | {"payment_mode": "full_payment"} for item in _receipt("succeeded")["items"]],
        settlements=[{"type": "prepayment", "amount": {"value": "7620.00", "currency": "RUB"}}],
    )
    refund = _receipt("succeeded", id="rcpt-3", type="refund")
    watch = _watch()
    watch.observe_payment(_payment("succeeded"), NOON_MSK + PAID_AT)
    messages = watch.observe_receipts([refund, settled, _receipt("succeeded")], NOON_MSK + RECEIPT_AT)
    assert [m.kind for m in messages] == ["paid"]


def test_only_a_refund_receipt_is_not_a_payment_receipt() -> None:
    watch = _watch()
    watch.observe_payment(_payment("succeeded"), NOON_MSK + PAID_AT)
    assert watch.observe_receipts([_receipt("succeeded", type="refund")], NOON_MSK + RECEIPT_AT) == []
    assert watch.stage == "money_received"


def test_pending_receipt_is_not_reconciled_yet() -> None:
    watch = _watch()
    watch.observe_payment(_payment("succeeded"), NOON_MSK + PAID_AT)
    pending = _receipt("pending", items=[])
    assert watch.observe_receipts([pending], NOON_MSK + RECEIPT_AT) == []
    assert watch.stage == "money_received"


def _fail_payment(_payment_id: str) -> View | None:
    raise AssertionError("законченное наблюдение не читает платёж")


def _fail_receipts(_payment_id: str) -> Sequence[View] | None:
    raise AssertionError("законченное наблюдение не читает чеки")

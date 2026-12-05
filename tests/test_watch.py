"""Наблюдение за оплатой: «Оплачено» только после чека, одно напоминание, новая ссылка, тревоги владельцу."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from poruchenie.shop import load_shop
from poruchenie.watch import (
    MONEY_RECEIVED_TEXT,
    PAID_TEXT,
    PAYMENT_POLLS,
    RECEIPT_POLLS,
    Message,
    PaymentWatch,
    WatchError,
    Watchlist,
    next_poll,
    run_once,
)

SHOP = load_shop(Path(__file__).resolve().parents[1] / "data" / "shops" / "flowers")
NOON_MSK = datetime(2026, 12, 5, 9, 0, tzinfo=UTC)
PAID_AT = timedelta(seconds=40)
RECEIPT_AT = timedelta(seconds=70)

Status = Callable[[timedelta], str | None]
Log = list[tuple[timedelta, Message]]


def _watch(start: datetime = NOON_MSK) -> PaymentWatch:
    return PaymentWatch("pay-1", "M-0000000001", start, SHOP.policy, SHOP.utc_offset_hours)


def _reader(status: Status, elapsed: timedelta) -> Callable[[str], str | None]:
    return lambda _payment_id: status(elapsed)


def _drive(watch: PaymentWatch, payment: Status, receipt: Status, until: timedelta, start: datetime) -> Log:
    """Секунда за секундой: чтения, которым подошёл срок, и ход часов — как в рабочем цикле."""
    log: Log = []
    moment = start
    while moment <= start + until and not watch.done:
        elapsed = moment - start
        messages = run_once(watch, moment, _reader(payment, elapsed), _reader(receipt, elapsed))
        log += [(elapsed, m) for m in messages]
        moment += timedelta(seconds=1)
    return log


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


def test_paid_only_after_registered_receipt() -> None:
    watch = _watch()
    log = _drive(watch, _paid_at_40s, _receipt_at_70s, timedelta(minutes=5), NOON_MSK)
    assert _buyer(log) == ["money_received", "paid"]
    received, paid = (t for t, m in log if m.to == "buyer")
    assert PAID_AT <= received < PAID_AT + timedelta(seconds=4)
    assert paid >= RECEIPT_AT
    assert all("Оплачено" not in m.text for t, m in log if t < paid)
    assert [m.text for _, m in log] == [MONEY_RECEIVED_TEXT, PAID_TEXT]
    assert watch.stage == "paid"
    assert watch.done


def test_one_reminder_then_new_link_after_an_hour() -> None:
    log = _drive(_watch(), _pending, _no_receipt, timedelta(minutes=65), NOON_MSK)
    assert _buyer(log) == ["reminder", "offer_new_link"]
    reminder, offer = (t for t, m in log if m.to == "buyer")
    after = timedelta(minutes=SHOP.policy.reminder_after_minutes)
    assert after <= reminder < after + timedelta(minutes=1)
    assert offer >= timedelta(minutes=60)


def test_no_reminder_in_quiet_hours() -> None:
    zone = timedelta(hours=SHOP.utc_offset_hours)
    quiet = datetime.combine(NOON_MSK.date(), SHOP.policy.quiet_start, tzinfo=UTC) - zone
    start = quiet - timedelta(minutes=10)
    log = _drive(_watch(start), _pending, _no_receipt, timedelta(minutes=65), start)
    assert "reminder" not in _buyer(log)
    assert "offer_new_link" in _buyer(log)


def test_canceled_payment_offers_new_link() -> None:
    def canceled_at_5min(elapsed: timedelta) -> str | None:
        return "canceled" if elapsed >= timedelta(minutes=5) else "pending"

    watch = _watch()
    log = _drive(watch, canceled_at_5min, _no_receipt, timedelta(minutes=10), NOON_MSK)
    assert _buyer(log) == ["offer_new_link"]
    assert "деньги не списаны" in log[0][1].text
    assert watch.stage == "canceled"


def test_late_receipt_alerts_owner_once_and_never_says_paid() -> None:
    watch = _watch()
    log = _drive(watch, _paid_at_40s, _no_receipt, timedelta(minutes=40), NOON_MSK)
    assert _buyer(log) == ["money_received"]
    assert _owner(log) == ["receipt_late", "indeterminate"]
    assert watch.stage == "indeterminate"
    assert watch.done


def test_money_after_new_link_warns_owner_about_double_payment() -> None:
    def paid_late(elapsed: timedelta) -> str | None:
        return "succeeded" if elapsed >= timedelta(minutes=61) else "pending"

    log = _drive(_watch(), paid_late, _receipt_at_70s, timedelta(minutes=63), NOON_MSK)
    assert _buyer(log)[:3] == ["reminder", "offer_new_link", "money_received"]
    assert "paid_after_expiry" in _owner(log)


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
    assert [m.kind for m in watch.observe_payment("succeeded", moment)] == ["money_received"]
    assert watch.observe_payment("succeeded", moment + timedelta(seconds=3)) == []


def test_unknown_status_goes_to_owner_only() -> None:
    messages = _watch().observe_payment("weird_state", NOON_MSK + timedelta(seconds=3))
    assert [(m.to, m.kind) for m in messages] == [("owner", "unknown_status")]
    assert "weird_state" in messages[0].text


def test_empty_ids_are_rejected() -> None:
    with pytest.raises(WatchError):
        PaymentWatch("", "M-0000000001", NOON_MSK, SHOP.policy, SHOP.utc_offset_hours)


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
    paid = PaymentWatch("pay-paid", "M-0000000001", NOON_MSK, SHOP.policy, SHOP.utc_offset_hours)
    unpaid = PaymentWatch("pay-open", "M-0000000002", NOON_MSK, SHOP.policy, SHOP.utc_offset_hours)
    watchlist = Watchlist()
    watchlist.add(paid)
    watchlist.add(unpaid)
    with pytest.raises(WatchError, match="ALREADY_WATCHED"):
        watchlist.add(paid)

    def payment(payment_id: str) -> str:
        return "succeeded" if payment_id == "pay-paid" and moment - NOON_MSK >= PAID_AT else "pending"

    def receipt(_payment_id: str) -> str | None:
        return "succeeded" if moment - NOON_MSK >= RECEIPT_AT else None

    log: list[tuple[str, str]] = []
    moment = NOON_MSK
    while (due := watchlist.due(moment)) is not None and due - NOON_MSK < timedelta(hours=2):
        moment = max(due, moment + timedelta(seconds=1))
        sent = watchlist.run(moment, payment, receipt)
        log += [(watch.payment_id, message.kind) for watch, message in sent]
    assert [kind for pid, kind in log if pid == "pay-paid"] == ["money_received", "paid"]
    assert [kind for pid, kind in log if pid == "pay-open"][:2] == ["reminder", "offer_new_link"]
    assert paid not in watchlist.open
    assert watchlist.due(moment) is None or unpaid in watchlist.open

import sqlite3

import pytest

from poruchenie.journal import KEY_ENV, Head, Journal, key_from_env

KEY = b"k" * 32


def make() -> tuple[sqlite3.Connection, Journal]:
    db = sqlite3.connect(":memory:")
    journal = Journal(db, KEY)
    for i in range(5):
        journal.append("order.paid", f"O-{i}", {"amount": f"{100 + i}.00", "by": "агент сам"})
    return db, journal


def test_clean_journal_verifies() -> None:
    _, journal = make()
    assert journal.verify() == []
    assert [e.seq for e in journal.entries()] == [1, 2, 3, 4, 5]
    assert [e.payload["amount"] for e in journal.entries("O-2")] == ["102.00"]


def test_changed_payload_is_detected() -> None:
    db, journal = make()
    db.execute("""UPDATE journal SET payload = '{"amount":"1.00","by":"агент сам"}' WHERE seq = 3""")
    assert "запись 3: содержимое изменено" in journal.verify()


def test_deleted_entry_is_detected() -> None:
    db, journal = make()
    db.execute("DELETE FROM journal WHERE seq = 2")
    problems = journal.verify()
    assert "запись 2: пропала" in problems
    assert "запись 3: разрыв цепочки" in problems


def test_recomputed_hash_without_key_fails_hmac() -> None:
    db, journal = make()
    forger = Journal(sqlite3.connect(":memory:"), b"x" * 32)
    fake = forger.append("order.paid", "O-1", {"amount": "1.00", "by": "агент сам"})
    db.execute("DELETE FROM journal")
    db.execute(
        "INSERT INTO journal VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            1,
            fake.at,
            fake.kind,
            fake.ref,
            '{"amount":"1.00","by":"агент сам"}',
            fake.prev_hash,
            fake.hash,
            fake.mac,
        ),
    )
    assert journal.verify() == ["запись 1: подпись HMAC не сходится"]


def test_short_key_is_refused() -> None:
    with pytest.raises(ValueError, match="32 байт"):
        Journal(sqlite3.connect(":memory:"), b"short")


def test_tail_truncation_is_seen_only_with_an_anchor() -> None:
    """Цепочка не видит удалённых последних записей; отпечаток, снятый раньше, видит."""
    db, journal = make()
    anchor = journal.head()
    assert anchor.seq == 5
    db.execute("DELETE FROM journal WHERE seq = 5")
    assert journal.verify() == []  # честно: без отпечатка обрезка не видна
    assert journal.verify(anchor=anchor) == ["журнал обрезан: отпечаток знает запись 5, а последняя — 4"]


def test_rewritten_journal_does_not_match_an_old_anchor() -> None:
    """Владелец ключа пересобрал цепочку заново — отпечаток, снятый раньше, это покажет."""
    _, original = make()
    anchor = original.head()
    rewritten = Journal(sqlite3.connect(":memory:"), KEY)
    for i in range(5):
        rewritten.append("order.paid", f"O-{i}", {"amount": "1.00", "by": "агент сам"})
    assert rewritten.verify() == []
    assert rewritten.verify(anchor=anchor) == ["запись 5: хеш не совпадает с отпечатком — журнал переписан"]


def test_anchor_text_round_trips_and_garbage_is_refused() -> None:
    _, journal = make()
    head = journal.head()
    assert Head.parse(str(head)) == head
    for garbage in ("", "5", "x:abc", "5:" + "g" * 64, "-1:" + "0" * 64):
        with pytest.raises(ValueError, match="отпечаток"):
            Head.parse(garbage)


def test_journal_key_comes_only_from_the_environment() -> None:
    assert key_from_env({KEY_ENV: "ab" * 32}) == bytes.fromhex("ab" * 32)
    for bad in ({}, {KEY_ENV: ""}, {KEY_ENV: "zz" * 32}, {KEY_ENV: "ab" * 16}):
        with pytest.raises(ValueError, match=KEY_ENV):
            key_from_env(bad)


def test_fingerprint_hides_the_value_and_depends_on_the_key() -> None:
    journal = Journal(sqlite3.connect(":memory:"), b"k" * 32)
    other = Journal(sqlite3.connect(":memory:"), b"o" * 32)
    mark = journal.fingerprint("address", "ул. Садовая, д. 5")
    assert mark.startswith("hmac-sha256:") and "Садовая" not in mark
    assert mark == journal.fingerprint("address", "Ул. Садовая,   д. 5")
    assert mark != journal.fingerprint("address", "ул. Садовая, д. 7")
    assert mark != journal.fingerprint("phone", "ул. Садовая, д. 5")  # вид данных входит в отпечаток
    assert mark != other.fingerprint("address", "ул. Садовая, д. 5")  # без ключа журнала не подобрать

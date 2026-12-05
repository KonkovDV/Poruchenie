"""Журнал событий: каждая запись сцеплена с предыдущей хешем и заверена HMAC.

Журнал отвечает на вопрос «кто, когда и на каком основании двинул деньги». Запись нельзя
незаметно изменить, удалить или вставить задним числом: ломается цепочка SHA-256, а без
ключа HMAC подделку не пересчитать. Ключ HMAC живёт в окружении, не в базе.

Одного не видит никакая цепочка: обрезки хвоста — удалённые последние записи оставляют
журнал целым. Для этого есть отпечаток `Head` — номер и хеш последней записи. Отпечаток
сохраняют вне машины (в сводке владельцу, в почте, в тикете); `verify(anchor=...)` по нему
скажет, что журнал обрезан или переписан после того, как отпечаток был снят.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from poruchenie.canonical import JsonValue, canonical_json

GENESIS = "0" * 64
KEY_ENV = "POR_JOURNAL_KEY"  # ключ HMAC журнала в файле: 64 шестнадцатеричных знака

SCHEMA = """
CREATE TABLE IF NOT EXISTS journal (
    seq        INTEGER PRIMARY KEY,
    at         TEXT NOT NULL,
    kind       TEXT NOT NULL,
    ref        TEXT NOT NULL,
    payload    TEXT NOT NULL,
    prev_hash  TEXT NOT NULL,
    hash       TEXT NOT NULL UNIQUE,
    mac        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_ref ON journal(ref);
"""


@dataclass(frozen=True)
class Entry:
    seq: int
    at: str
    kind: str
    ref: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str
    mac: str


@dataclass(frozen=True)
class Head:
    """Отпечаток журнала: номер последней записи и её хеш, в виде «seq:hash»."""

    seq: int
    hash: str

    def __str__(self) -> str:
        return f"{self.seq}:{self.hash}"

    @classmethod
    def parse(cls, text: str) -> Head:
        seq, _, digest = text.strip().partition(":")
        if (
            not seq.isdigit()
            or len(digest) != len(GENESIS)
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            raise ValueError("отпечаток журнала — «номер:хеш», хеш — 64 шестнадцатеричных знака")
        return cls(int(seq), digest)


def _entry_hash(*, seq: int, at: str, kind: str, ref: str, payload_json: str, prev_hash: str) -> str:
    body = canonical_json(
        {"seq": seq, "at": at, "kind": kind, "ref": ref, "payload": payload_json, "prev": prev_hash}
    )
    return hashlib.sha256(body).hexdigest()


class Journal:
    """Журнал поверх SQLite. Запись идёт в транзакции вызывающего кода."""

    def __init__(self, db: sqlite3.Connection, mac_key: bytes) -> None:
        if len(mac_key) < 32:  # noqa: PLR2004 — 256 бит, как у SHA-256
            raise ValueError("ключ HMAC журнала — не короче 32 байт")
        self._db = db
        self._key = mac_key
        db.executescript(SCHEMA)

    def fingerprint(self, kind: str, value: str) -> str:
        """Отпечаток персональных данных вместо них самих: HMAC-SHA256 ключом, выведенным из ключа журнала.

        По отпечатку значение не подобрать без ключа, а с ключом магазин сверит адрес из заказа
        с тем, что подтвердил покупатель. Регистр, «ё» и пробелы на отпечаток не влияют.
        """
        sub_key = hmac.new(self._key, b"poruchenie/fingerprint/v1", hashlib.sha256).digest()
        normalized = " ".join(value.casefold().replace("ё", "е").split())
        message = f"{kind}\n{normalized}".encode()
        return "hmac-sha256:" + hmac.new(sub_key, message, hashlib.sha256).hexdigest()

    def append(
        self, kind: str, ref: str, payload: dict[str, JsonValue], *, now: datetime | None = None
    ) -> Entry:
        at = (now or datetime.now(UTC)).astimezone(UTC).isoformat(timespec="milliseconds")
        payload_json = canonical_json(payload).decode("utf-8")
        row = self._db.execute("SELECT seq, hash FROM journal ORDER BY seq DESC LIMIT 1").fetchone()
        seq, prev_hash = (row[0] + 1, row[1]) if row else (1, GENESIS)
        digest = _entry_hash(
            seq=seq, at=at, kind=kind, ref=ref, payload_json=payload_json, prev_hash=prev_hash
        )
        mac = hmac.new(self._key, digest.encode("ascii"), hashlib.sha256).hexdigest()
        self._db.execute(
            "INSERT INTO journal (seq, at, kind, ref, payload, prev_hash, hash, mac)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (seq, at, kind, ref, payload_json, prev_hash, digest, mac),
        )
        return Entry(seq, at, kind, ref, json.loads(payload_json), prev_hash, digest, mac)

    def commit(self) -> None:
        """Фиксирует записи на диске: денежный вызов уходит только после этого."""
        self._db.commit()

    def entries(self, ref: str | None = None) -> Iterator[Entry]:
        query = "SELECT seq, at, kind, ref, payload, prev_hash, hash, mac FROM journal"
        rows = (
            self._db.execute(query + " WHERE ref = ? ORDER BY seq", (ref,))
            if ref is not None
            else self._db.execute(query + " ORDER BY seq")
        )
        for seq, at, kind, ref_, payload, prev_hash, digest, mac in rows:
            yield Entry(seq, at, kind, ref_, json.loads(payload), prev_hash, digest, mac)

    def head(self) -> Head:
        """Отпечаток: последняя запись; у пустого журнала — нулевая."""
        row = self._db.execute("SELECT seq, hash FROM journal ORDER BY seq DESC LIMIT 1").fetchone()
        return Head(int(row[0]), str(row[1])) if row else Head(0, GENESIS)

    def verify(self, anchor: Head | None = None) -> list[str]:
        """Проверяет всю цепочку. Пустой список — журнал цел; иначе — что и где сломано.

        С отпечатком `anchor`, снятым раньше, проверка видит и обрезку хвоста: запись с его
        номером должна быть в журнале и иметь тот же хеш.
        """
        problems = self._chain()
        if anchor is not None and anchor.seq > 0:
            row = self._db.execute("SELECT hash FROM journal WHERE seq = ?", (anchor.seq,)).fetchone()
            if row is None:
                last = self.head().seq
                problems.append(f"журнал обрезан: отпечаток знает запись {anchor.seq}, а последняя — {last}")
            elif not hmac.compare_digest(str(row[0]), anchor.hash):
                problems.append(f"запись {anchor.seq}: хеш не совпадает с отпечатком — журнал переписан")
        return problems

    def _chain(self) -> list[str]:
        problems = []
        expected_prev = GENESIS
        expected_seq = 1
        for seq, at, kind, ref, payload, prev_hash, digest, mac in self._db.execute(
            "SELECT seq, at, kind, ref, payload, prev_hash, hash, mac FROM journal ORDER BY seq"
        ):
            if seq != expected_seq:
                problems.append(f"запись {expected_seq}: пропала")
            if prev_hash != expected_prev:
                problems.append(f"запись {seq}: разрыв цепочки")
            recomputed = _entry_hash(
                seq=seq, at=at, kind=kind, ref=ref, payload_json=payload, prev_hash=prev_hash
            )
            if recomputed != digest:
                problems.append(f"запись {seq}: содержимое изменено")
            good_mac = hmac.new(self._key, digest.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(good_mac, mac):
                problems.append(f"запись {seq}: подпись HMAC не сходится")
            expected_prev = digest
            expected_seq = seq + 1
        return problems


def key_from_env(environ: Mapping[str, str]) -> bytes:
    """Ключ HMAC журнала из окружения: без него файл журнала нельзя ни вести, ни проверить."""
    raw = environ.get(KEY_ENV, "").strip()
    if not raw:
        raise ValueError(
            f"ключ журнала — в переменной {KEY_ENV}: 64 шестнадцатеричных знака "
            "(python -c 'import secrets; print(secrets.token_hex(32))')"
        )
    try:
        key = bytes.fromhex(raw)
    except ValueError as exc:
        raise ValueError(f"{KEY_ENV}: ключ — шестнадцатеричная строка") from exc
    if len(key) < 32:  # noqa: PLR2004 — 256 бит
        raise ValueError(f"{KEY_ENV}: ключ короче 32 байт")
    return key


def open_file(path: Path, environ: Mapping[str, str]) -> Journal:
    """Журнал в файле SQLite: переживает перезапуск процесса, ключ HMAC — из окружения.

    Это запись самого магазина: ключ у него же. Подделку без ключа журнал покажет, а свою правку
    магазина — только сверка с отпечатком `Head`, сохранённым вне машины, и с выпиской кассы.
    """
    return Journal(sqlite3.connect(path), key_from_env(environ))

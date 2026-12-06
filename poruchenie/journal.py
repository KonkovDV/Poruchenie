"""Журнал событий: каждая запись сцеплена с предыдущей хешем и заверена HMAC.

Журнал отвечает на вопрос «кто, когда и на каком основании двинул деньги». Запись нельзя
незаметно изменить, удалить или вставить задним числом: ломается цепочка SHA-256, а без
ключа HMAC подделку не пересчитать. Ключ HMAC живёт в окружении, не в базе.

Одного не видит никакая цепочка: обрезки хвоста — удалённые последние записи оставляют
журнал целым. Для этого есть отпечаток `Head` — номер и хеш последней записи. Отпечаток
сохраняют вне машины (в сводке владельцу, в почте, в тикете); `verify(anchor=...)` по нему
скажет, что журнал обрезан или переписан после того, как отпечаток был снят.

Файл журнала ведёт один процесс: `open_file` берёт исключительную блокировку `fcntl.flock`
соседнего файла `<журнал>.lock`. Второй процесс с тем же файлом получает `JournalLockError`
и денег не двигает: «одна операция на заказ» живёт в памяти процесса и между процессами не делится.
Блокировку снимает `Journal.close` или конец процесса, в том числе падение. Сам файл `.lock`
остаётся — так и задумано: удалённый файл блокировки дал бы двум процессам две разные блокировки.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from poruchenie.canonical import JsonValue, canonical_json

if sys.platform != "win32":
    import fcntl

GENESIS = "0" * 64
KEY_ENV = "POR_JOURNAL_KEY"  # ключ HMAC журнала в файле: 64 шестнадцатеричных знака
LOCK_SUFFIX = ".lock"  # блокировка журнала journal.db — в файле journal.db.lock рядом с ним


class JournalLockError(ValueError):
    """Файл журнала не открыть для денег: его ведёт другой процесс или блокировку не взять."""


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
    """Журнал поверх SQLite. Запись идёт в транзакции вызывающего кода.

    `lock` — открытый файл блокировки (`open_file`): пока он открыт, другой процесс этот журнал
    не откроет; `close` закрывает базу и снимает блокировку.
    """

    def __init__(self, db: sqlite3.Connection, mac_key: bytes, *, lock: int | None = None) -> None:
        if len(mac_key) < 32:  # noqa: PLR2004 — 256 бит, как у SHA-256
            raise ValueError("ключ HMAC журнала — не короче 32 байт")
        self._db = db
        self._key = mac_key
        self._lock = lock
        db.executescript(SCHEMA)

    @property
    def exclusive(self) -> bool:
        """Журнал в файле, и только этот процесс его ведёт: блокировка взята и не снята."""
        return self._lock is not None

    def close(self) -> None:
        """Закрывает базу и снимает блокировку: теперь журнал может открыть другой процесс."""
        self._db.close()
        if self._lock is not None:
            os.close(self._lock)  # закрытие файла снимает flock
            self._lock = None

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


def lock_file(path: Path) -> int:
    """Исключительная блокировка журнала `path` без ожидания: открытый файл `<журнал>.lock`.

    Занято — `JournalLockError` сразу, а не ожидание: второй процесс должен остановиться и сказать
    почему. В файл блокировки пишется номер процесса — его увидит тот, кто получит отказ.
    """
    if sys.platform == "win32":
        raise JournalLockError(
            "на Windows нет fcntl: журнал в файле для денег не открыть — один процесс на журнал "
            "здесь не проверить. Запустите агента на Linux или macOS"
        )
    lock_path = path.with_name(path.name + LOCK_SUFFIX)
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise JournalLockError(f"блокировку журнала не взять: {lock_path} — {exc.strerror}") from exc
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            holder = os.read(fd, 32).decode("ascii", errors="replace").strip()
        except OSError:
            holder = ""
        finally:
            os.close(fd)
        who = f" (процесс {holder})" if holder.isdigit() else ""
        raise JournalLockError(
            f"журнал {path} уже ведёт другой процесс{who}: второй процесс с тем же журналом "
            "денег не двигает. Остановите первый или дайте этому магазину свой файл журнала"
        ) from None
    except OSError as exc:
        os.close(fd)
        raise JournalLockError(f"блокировку журнала не взять: {lock_path} — {exc.strerror}") from exc
    with contextlib.suppress(OSError):  # номер процесса — подсказка человеку, блокировка взята и без него
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    return fd


def _read_only(path: Path) -> sqlite3.Connection:
    """Файл журнала только на чтение: проверка не пишет в него ни байта и не мешает процессу-владельцу."""
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        found = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'journal'").fetchone()
    except sqlite3.Error as exc:
        raise ValueError(f"{path}: файл не читается как журнал SQLite ({exc})") from exc
    if found is None:
        db.close()
        raise ValueError(f"{path}: в файле нет журнала")
    return db


def open_file(path: Path, environ: Mapping[str, str], *, lock: bool = True) -> Journal:
    """Журнал в файле SQLite: переживает перезапуск процесса, ключ HMAC — из окружения.

    Это запись самого магазина: ключ у него же. Подделку без ключа журнал покажет, а свою правку
    магазина — только сверка с отпечатком `Head`, сохранённым вне машины, и с выпиской кассы.

    По умолчанию журнал открывается для денег: под блокировкой `lock_file`, второй процесс получит
    `JournalLockError`. `lock=False` — для проверки: файл открывается только на чтение, запись в него
    отклонит сама SQLite, поэтому деньги через такой журнал не пойдут.
    """
    key = key_from_env(environ)
    if not lock:
        return Journal(_read_only(path), key)
    fd = lock_file(path)
    try:
        return Journal(sqlite3.connect(path), key, lock=fd)
    except BaseException:
        os.close(fd)
        raise

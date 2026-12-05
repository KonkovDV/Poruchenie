"""Подпись поручений магазина: Ed25519 над каноническим JSON.

Подпись доказывает, что корзину, сумму и срок выпустил этот магазин и после подтверждения
покупателем в них не изменилось ни копейки. Закрытый ключ живёт только в окружении процесса.
"""

from __future__ import annotations

import base64
import hmac

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from poruchenie.canonical import JsonValue, canonical_json

SEED_BYTES = 32


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SigningKey:
    """Ключ подписи магазина."""

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._key = private_key

    @classmethod
    def generate(cls) -> SigningKey:
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_seed(cls, seed: bytes) -> SigningKey:
        if len(seed) != SEED_BYTES:
            raise ValueError("семя ключа Ed25519 — ровно 32 байта")
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    @classmethod
    def from_b64(cls, text: str) -> SigningKey:
        return cls.from_seed(unb64url(text.strip()))

    def public_b64(self) -> str:
        raw = self._key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        return b64url(raw)

    def sign_bytes(self, message: bytes) -> str:
        return b64url(self._key.sign(message))

    def sign(self, document: JsonValue) -> str:
        return self.sign_bytes(canonical_json(document))


def verify_bytes(public_b64: str, message: bytes, signature_b64: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(unb64url(public_b64))
        key.verify(unb64url(signature_b64), message)
    except (InvalidSignature, ValueError):
        return False
    return True


def verify(public_b64: str, document: JsonValue, signature_b64: str) -> bool:
    """Подпись сходится с документом и открытым ключом магазина."""
    return verify_bytes(public_b64, canonical_json(document), signature_b64)


def secure_equal(a: str, b: str) -> bool:
    """Сравнение секретов за постоянное время; строки сравниваются байтами UTF-8."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))

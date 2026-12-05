import pytest

from poruchenie.signing import SigningKey, b64url, secure_equal, verify, verify_bytes

# RFC 8032, раздел 7.1, TEST 1 и TEST 2 — опубликованные тестовые векторы Ed25519.
RFC8032 = [
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",  # secret-scan: allow
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",  # secret-scan: allow
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
]


@pytest.mark.parametrize(("seed", "public", "message", "signature"), RFC8032)
def test_rfc8032_vectors(seed: str, public: str, message: str, signature: str) -> None:
    key = SigningKey.from_seed(bytes.fromhex(seed))
    assert key.public_b64() == b64url(bytes.fromhex(public))
    assert key.sign_bytes(bytes.fromhex(message)) == b64url(bytes.fromhex(signature))
    assert verify_bytes(key.public_b64(), bytes.fromhex(message), b64url(bytes.fromhex(signature)))


def test_document_signature_breaks_on_one_kopeck() -> None:
    key = SigningKey.generate()
    doc = {"mandate": "M-1", "total": "2990.00", "items": [{"sku": "peony-15", "qty": 1}]}
    signature = key.sign(doc)
    assert verify(key.public_b64(), doc, signature)
    assert not verify(key.public_b64(), {**doc, "total": "2989.99"}, signature)


def test_foreign_key_and_garbage_are_rejected() -> None:
    doc = {"total": "100.00"}
    signature = SigningKey.generate().sign(doc)
    assert not verify(SigningKey.generate().public_b64(), doc, signature)
    assert not verify("не-ключ", doc, signature)
    assert not verify(SigningKey.generate().public_b64(), doc, "не-подпись")


def test_seed_length_is_checked() -> None:
    with pytest.raises(ValueError, match="32 байта"):
        SigningKey.from_seed(b"short")


def test_secure_equal_handles_non_ascii() -> None:
    assert secure_equal("пароль", "пароль")
    assert not secure_equal("пароль", "пароль!")

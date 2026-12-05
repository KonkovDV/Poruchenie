from decimal import Decimal

import pytest

from poruchenie.canonical import canonical_json


def test_rfc8785_key_order_by_utf16_code_units() -> None:
    # Пример сортировки из RFC 8785, раздел 3.2.3: эмодзи (суррогатная пара) идёт раньше U+FB33.
    doc = {
        "€": "Euro Sign",
        "\r": "Carriage Return",
        "דּ": "Hebrew Letter Dalet With Dagesh",
        "1": "One",
        "\U0001f600": "Emoji: Grinning Face",
        "\u0080": "Control",
        "ö": "Latin Small Letter O With Diaeresis",
    }
    text = canonical_json(doc).decode("utf-8")
    order = [
        text.index(f'"{name}"')
        for name in (
            "Carriage Return",
            "One",
            "Control",
            "Latin Small Letter O With Diaeresis",
            "Euro Sign",
            "Emoji: Grinning Face",
            "Hebrew Letter Dalet With Dagesh",
        )
    ]
    assert order == sorted(order)


def test_no_whitespace_and_utf8_text() -> None:
    doc = {"b": [1, True, None], "a": {"сумма": "1500.00"}}
    assert canonical_json(doc) == '{"a":{"сумма":"1500.00"},"b":[1,true,null]}'.encode()


def test_control_characters_are_escaped() -> None:
    assert canonical_json("a\nb\u001f") == b'"a\\nb\\u001f"'


def test_same_data_same_bytes_regardless_of_insertion_order() -> None:
    assert canonical_json({"x": 1, "y": 2}) == canonical_json({"y": 2, "x": 1})


@pytest.mark.parametrize("bad", [1.5, Decimal("1.50"), {1: "a"}, 2**53, b"bytes"])
def test_unsupported_values_are_rejected(bad: object) -> None:
    with pytest.raises((TypeError, ValueError)):
        canonical_json(bad)  # type: ignore[arg-type]


@pytest.mark.parametrize("doc", [{"note": "\ud800"}, {"\udfff": "x", "a": 1}])
def test_lone_surrogate_is_a_clear_error(doc: dict[str, str | int]) -> None:
    # I-JSON (RFC 7493), основа JCS, запрещает одиночные суррогаты: ошибка с текстом, не падение кодека.
    with pytest.raises(ValueError, match="суррогат"):
        canonical_json(doc)


def test_line_separators_stay_raw_and_astral_keys_sort_by_utf16() -> None:
    # Как JSON.stringify: U+2028 не экранируется; U+1F600 (D83D…) раньше U+FFFF по кодовым единицам UTF-16.
    assert canonical_json({"a": " "}) == '{"a":" "}'.encode()
    assert canonical_json({"￿": 3, "\U0001f600": 1, "z": 2}).decode() == '{"z":2,"\U0001f600":1,"￿":3}'

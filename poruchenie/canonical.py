"""Каноническая форма JSON для подписи поручений: подмножество RFC 8785 (JCS).

Одни и те же данные всегда дают одни и те же байты: ключи отсортированы по кодовым единицам
UTF-16, пробелов нет, строки экранированы как в JSON.stringify. Чем это уже полного RFC 8785:
числа с плавающей точкой запрещены (суммы в поручении — строки "1234.50", каноническая форма
чисел не нужна), целые — только в безопасном диапазоне, а одиночный суррогат в строке —
ошибка с понятным текстом: I-JSON (RFC 7493), на котором стоит JCS, такие строки запрещает.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from json.encoder import encode_basestring  # то же, что json.dumps(s, ensure_ascii=False), без лишнего

JsonValue = None | bool | int | str | Sequence["JsonValue"] | Mapping[str, "JsonValue"]


_SURROGATE = re.compile("[\ud800-\udfff]")  # U+D800–U+DFFF: в UTF-8 их не записать


def _whole(value: str) -> str:
    if _SURROGATE.search(value):
        raise ValueError("одиночный суррогат в строке: I-JSON (RFC 7493) такие строки запрещает")
    return value


def repair(text: str) -> str:
    """Одиночные суррогаты — в U+FFFD: такие строки даёт json.loads на «\\ud83d» без пары.

    Сообщение покупателя и ответ модели чинятся на входе в разговор: иначе подпись, журнал и
    запрос к модели упали бы на строке, которую нельзя записать в UTF-8.
    """
    return _SURROGATE.sub("\ufffd", text)


def _utf16_key(key: str) -> bytes:
    return _whole(key).encode("utf-16-be")


def _text(value: str) -> str:
    return encode_basestring(_whole(value))


def _order(item: tuple[str, object]) -> str:
    return item[0]


def _order_utf16(item: tuple[str, object]) -> bytes:
    return _utf16_key(item[0])


def _encode(value: object, out: list[str]) -> None:
    if value is None or isinstance(value, bool):
        out.append(json.dumps(value))
    elif isinstance(value, int):
        if abs(value) > 2**53 - 1:
            raise ValueError("целое вне безопасного диапазона JSON (I-JSON, RFC 7493)")
        out.append(str(value))
    elif isinstance(value, str):
        out.append(_text(value))
    elif isinstance(value, Mapping):
        if not all(isinstance(k, str) for k in value):
            raise TypeError("ключи объекта JSON должны быть строками")
        out.append("{")
        # Порядок кодовых единиц UTF-16 совпадает с порядком строк Python, пока ключи в ASCII.
        order = _order if all(key.isascii() for key in value) else _order_utf16
        for i, (key, item) in enumerate(sorted(value.items(), key=order)):
            if i:
                out.append(",")
            out.append(_text(key))
            out.append(":")
            _encode(item, out)
        out.append("}")
    elif isinstance(value, list | tuple):
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _encode(item, out)
        out.append("]")
    else:
        raise TypeError(f"в каноническом JSON нет типа {type(value).__name__}: суммы передаются строками")


def canonical_json(value: JsonValue) -> bytes:
    """Канонические байты значения (UTF-8)."""
    out: list[str] = []
    _encode(value, out)
    return "".join(out).encode("utf-8")

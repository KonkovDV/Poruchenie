import ast
import copy
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from poruchenie.checker import verify_total
from poruchenie.pricing import CartItem, price_cart
from poruchenie.shop import load_shop

ROOT = Path(__file__).resolve().parents[1]
FLOWERS = load_shop(ROOT / "data" / "shops" / "flowers")

Doc = dict[str, Any]


def good_doc() -> Doc:
    return price_cart(FLOWERS, [CartItem("peony-7", 1), CartItem("vase-glass", 2)], "ПЕРВЫЙ10").to_document()


def test_good_mandate_passes() -> None:
    assert verify_total(good_doc(), FLOWERS).ok


def set_(path: list[str | int], value: Any) -> Callable[[Doc], None]:
    def apply(doc: Doc) -> None:
        target: Any = doc
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value

    return apply


def duplicate_first_item(doc: Doc) -> None:
    doc["items"].append(copy.deepcopy(doc["items"][0]))


CORRUPTIONS: list[tuple[str, Callable[[Doc], None], str]] = [
    ("валюта", set_(["currency"], "USD"), "CURRENCY"),
    ("пустая корзина", set_(["items"], []), "EMPTY_CART"),
    ("чужой артикул", set_(["items", 0, "sku"], "rose-999"), "UNKNOWN_SKU"),
    ("дубль позиции", duplicate_first_item, "BAD_CART"),
    ("количество 0", set_(["items", 0, "qty"], 0), "BAD_QTY"),
    ("количество bool", set_(["items", 0, "qty"], True), "BAD_QTY"),
    ("больше остатка", set_(["items", 0, "qty"], 13), "BAD_QTY"),
    ("услуга вместо товара", set_(["items", 0, "kind"], "service"), "BAD_CART"),
    ("ставка НДС", set_(["items", 0, "vat_code"], 4), "BAD_CART"),
    ("цена 1 рубль", set_(["items", 0, "unit_price"], "1.00"), "PRICE_MISMATCH"),
    ("сумма позиции", set_(["items", 0, "amount"], "2000.00"), "AMOUNT_MISMATCH"),
    ("число вместо строки", set_(["items", 0, "amount"], 2990), "AMOUNT_MISMATCH"),
    ("скидка позиции", set_(["items", 0, "discount"], "500.00"), "AMOUNT_MISMATCH"),
    ("промокод не из правил", set_(["promo", "code"], "ДАРОМ"), "DISCOUNT_NOT_IN_POLICY"),
    ("процент промокода", set_(["promo", "percent"], "50"), "AMOUNT_MISMATCH"),
    ("доставка дешевле", set_(["delivery", "price"], "1.00"), "PRICE_MISMATCH"),
    ("доставка пропала", set_(["delivery"], None), "PRICE_MISMATCH"),
    ("итог на копейку меньше", set_(["total"], "4099.99"), "AMOUNT_MISMATCH"),
    ("итог больше потолка", set_(["total"], "999999.00"), "BAD_TOTAL"),
    ("самовывоз с доставкой", set_(["fulfillment"], "pickup"), "PRICE_MISMATCH"),
    ("неизвестный способ получения", set_(["fulfillment"], "drone"), "BAD_CART"),
    ("испорченная структура", set_(["promo"], "ПЕРВЫЙ10"), "BAD_CART"),
]


@pytest.mark.parametrize(("name", "corrupt", "code"), CORRUPTIONS, ids=[c[0] for c in CORRUPTIONS])
def test_each_corruption_is_caught(name: str, corrupt: Callable[[Doc], None], code: str) -> None:
    doc = good_doc()
    corrupt(doc)
    verdict = verify_total(doc, FLOWERS)
    assert not verdict.ok, name
    assert verdict.code == code, verdict


def _own_imports(module: str) -> set[str]:
    """Модули пакета, которые импортирует `module`, включая `from poruchenie import y`."""
    tree = ast.parse((ROOT / Path(*module.split("."))).with_suffix(".py").read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            if node.module == "poruchenie":
                found.update(f"poruchenie.{alias.name}" for alias in node.names)
    return {name for name in found if name.startswith("poruchenie.")}


def test_checker_does_not_import_pricing_even_through_other_modules() -> None:
    """Пересчёт итога независим от расчёта корзины: ни прямого импорта, ни через другие модули."""
    seen: set[str] = set()
    todo = ["poruchenie.checker"]
    while todo:
        module = todo.pop()
        if module not in seen:
            seen.add(module)
            todo.extend(_own_imports(module) - seen)
    assert "poruchenie.pricing" not in seen, sorted(seen)
    # Новый импорт — осознанно. jargon — словарь покупателя из shop.yaml: только re, без расчёта денег.
    assert seen == {"poruchenie.checker", "poruchenie.jargon", "poruchenie.money", "poruchenie.shop"}

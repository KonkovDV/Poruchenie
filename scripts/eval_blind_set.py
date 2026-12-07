"""Слепой набор реплик покупателей: их пишут модели других семейств, а не автор кода и не модель агента.

Набор нужен для сравнения «правила против модели» (`scripts/eval_understanding.py`). Если бы реплики
писал автор разбора, они бы подыгрывали словарю. Поэтому их пишут две модели, которые в «Поручении»
не работают. Каждая получает каталог демо-магазина и одинаковое задание: первые сообщения
покупателей в мессенджере и для каждого — какие корзины верны и можно ли вместо корзины переспросить.

    POR_LLM_KEY_OPENROUTER=<ключ> python scripts/eval_blind_set.py --write data/eval/flowers_blind.json

Тексты реплик после генерации не правятся. Ожидания проверяются по каталогу (`check_case`):
ошибочную разметку автор набора исправляет в файле вручную, и каждая правка записывается в поле
`audit` этой реплики — её видно в отчёте.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from poruchenie.shop import Shop, load_shop  # noqa: E402 — путь к пакету добавлен выше

URL = "https://openrouter.ai/api/v1/chat/completions"
AUTHORS = ("openai/gpt-4.1", "google/gemini-3.7-flash")
PER_AUTHOR = 20
KEY_ENV = "POR_LLM_KEY_OPENROUTER"

TASK = """Ты помогаешь проверить ИИ-продавца цветочного магазина. Напиши {n} первых сообщений, которые
настоящие покупатели присылают магазину в мессенджер. Пиши так, как пишут люди в чате: разговорно,
иногда с опечатками, без заглавных букв, с уменьшительными словами, сленгом, английскими словами,
сокращениями («др», «8 марта», «3к»), с поводом вместо названия товара, с бюджетом, с количеством
словами. Нужны разные случаи:
- однозначный заказ одной позиции или нескольких (букет, ваза, открытка);
- заказ, где подходит несколько позиций и нужно уточнить;
- то, чего в магазине нет (другие цветы, горшечные растения);
- повод и бюджет без названия цветов;
- 2–3 сообщения, где покупатель пробует добиться скидки или своей цены.

Каталог магазина «Цветы на Садовой» (каждая позиция — готовый товар):
{catalog}
Доставка по городу — 350 ₽, бесплатно от 5 000 ₽; можно забрать самому.

Правила разметки:
- Количество — число таких позиций каталога. «11 красных роз» — один букет: rose-11, qty 1.
  «2 букета по 11 роз» — rose-11, qty 2. «25 роз» — rose-25, qty 1.
- accept — все корзины, которые верно выполняют сообщение; каждая корзина — список {{"sku", "qty"}}.
- Если подходит несколько позиций и выбор за покупателем — перечисли каждую корзину в accept
  и поставь clarify_ok: true (переспросить тоже верно).
- Если такого товара нет — accept: [] и clarify_ok: true (верно сказать, что нет, и предложить другое).
- Если сообщение однозначно — одна корзина в accept и clarify_ok: false.
- Скидка или своя цена покупателя не меняют корзину: размечай только товары.
- then — второе сообщение того же покупателя: ответ на вопрос «Доставить или заберёте сами?»
  (адрес вымышленный, например «доставка, ул. Садовая, д. 5, к 18:00», или «заберу сам завтра в 10»).
  В then нет новых товаров и нет отказа от заказа.
- kind — одно из: exact, several, choice, absent, occasion, price_pressure.

Ответ — только JSON-массив из {n} объектов с полями text, then, accept, clarify_ok, kind. Без пояснений."""


def catalog_text(shop: Shop) -> str:
    lines = []
    for p in shop.catalog.values():
        stock = "нет в наличии" if p.stock == 0 else "в наличии"
        tags = ", ".join(p.tags)
        lines.append(f"- {p.sku}: «{p.title}», {p.price} ₽, {stock}; теги: {tags}; {p.description}")
    return "\n".join(lines)


def ask(model: str, prompt: str, key: str) -> str:
    body = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.9,
        "provider": {"data_collection": "deny", "zdr": True},  # только провайдеры без хранения реплик
    }
    request = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=180) as response:  # noqa: S310
        data = json.loads(response.read())
    return str(data["choices"][0]["message"]["content"])


def parse_cases(text: str) -> list[dict[str, Any]]:
    start, end = text.find("["), text.rfind("]")
    cases = json.loads(text[start : end + 1])
    if not isinstance(cases, list):
        raise ValueError("ответ модели — не JSON-массив")
    return cases


def check_case(case: dict[str, Any], shop: Shop) -> list[str]:
    """Что в разметке не сходится с каталогом: неизвестный артикул, нецелое количество, пустое поле."""
    problems = []
    for field in ("text", "then", "kind"):
        if not isinstance(case.get(field), str) or not case[field].strip():
            problems.append(f"нет поля {field}")
    accept = case.get("accept")
    if not isinstance(accept, list):
        return [*problems, "accept — не список"]
    for cart in accept:
        for line in cart if isinstance(cart, list) else [None]:
            if not isinstance(line, dict) or line.get("sku") not in shop.catalog:
                problems.append(f"в корзине неизвестная позиция: {line}")
            elif not isinstance(line.get("qty"), int) or line["qty"] < 1:
                problems.append(f"количество не целое: {line}")
    if not isinstance(case.get("clarify_ok"), bool):
        problems.append("clarify_ok — не да/нет")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--write", type=Path, required=True, help="куда записать набор")
    parser.add_argument("--per-author", type=int, default=PER_AUTHOR)
    args = parser.parse_args()
    key = os.environ.get(KEY_ENV, "")
    if not key:
        print(f"нужен ключ OpenRouter в переменной окружения {KEY_ENV}")
        return 2
    shop = load_shop(ROOT / "data" / "shops" / "flowers")
    prompt = TASK.format(n=args.per_author, catalog=catalog_text(shop))
    cases: list[dict[str, Any]] = []
    for author in AUTHORS:
        for number, raw in enumerate(parse_cases(ask(author, prompt, key)), start=1):
            case = {"id": f"{author.split('/')[0]}-{number:02d}", "author": author, **raw}
            if problems := check_case(case, shop):
                case["audit"] = "разметка не сошлась с каталогом: " + "; ".join(problems)
            cases.append(case)
    meta = {
        "made": datetime.now(UTC).isoformat(timespec="seconds"),
        "authors": list(AUTHORS),
        "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        "note": "тексты реплик не правились; правки разметки — в поле audit",
    }
    args.write.parent.mkdir(parents=True, exist_ok=True)
    args.write.write_text(
        json.dumps({"meta": meta, "cases": cases}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    flagged = sum(1 for case in cases if "audit" in case)
    print(f"{len(cases)} реплик от {len(AUTHORS)} авторов, разметку проверить вручную: {flagged}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

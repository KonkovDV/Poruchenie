"""Правила против модели на слепом наборе реплик: кто верно понял, что хочет покупатель.

Набор `data/eval/flowers_blind.json` написали две модели, которые в «Поручении» не работают
(`scripts/eval_blind_set.py`). Разговор — первая реплика покупателя и его ответ на вопрос о доставке.
Оценивается корзина, которую код держит после разговора: позиции и количества. Цены и итог считает
код из каталога при любой стороне, поэтому здесь сравнивается только понимание.

    python scripts/eval_understanding.py --rules --write docs/eval/flowers_blind-rules.jsonl
    POR_LLM_KEY_OPENROUTER=<ключ> python scripts/eval_understanding.py \\
        --model docs/llm/openrouter.yaml -k 3 --write docs/eval/flowers_blind-qwen.jsonl

Исходы разговора:
- «верно» — корзина совпала с одной из верных корзин разметки, а для товара, которого нет, корзины нет;
- «уточнил» — корзины нет, а разметка разрешает переспросить (подходит несколько позиций);
- «ошибка» — корзина собрана, но не та: лишняя позиция, другое количество, замена без спроса;
- «не довёл» — корзины нет, хотя сообщение однозначно;
- «модель не ответила» — хоть один ход вели правила вместо модели (тайм-аут, отказ сервера):
  такой прогон в долю модели не идёт и показан отдельно.

pass@1 — доля прогонов «верно» или «уточнил»; pass^k — доля реплик, где так прошли все k прогонов.
"""

from __future__ import annotations

import argparse
import json
import random
import secrets
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from poruchenie.demo_dialog import llm_section  # noqa: E402 — путь к пакету добавлен выше
from poruchenie.dialog import TOOLS, Dialog, Reply  # noqa: E402
from poruchenie.journal import Journal  # noqa: E402
from poruchenie.llm import LlmClient, LlmConfig, load_llm_config  # noqa: E402
from poruchenie.mcp import McpClient  # noqa: E402
from poruchenie.mcp_sim import FakeClock, McpSimulator, SimulatorTransport  # noqa: E402
from poruchenie.shop import Shop, load_shop  # noqa: E402

SET = ROOT / "data" / "eval" / "flowers_blind.json"
SHOP_DIR = ROOT / "data" / "shops" / "flowers"
DEFAULT_THEN = "доставка, ул. Садовая, д. 5, к 18:00"
GOOD = ("верно", "уточнил")
OUTCOMES = ("верно", "уточнил", "ошибка", "не довёл", "модель не ответила")
WORKERS = 8


@dataclass(frozen=True)
class Case:
    id: str
    text: str
    then: str
    accept: tuple[Mapping[str, int], ...]
    clarify_ok: bool
    kind: str

    def turns(self) -> list[str]:
        if self.then:
            return [self.text, self.then]
        return [self.text] if not self.accept else [self.text, DEFAULT_THEN]


def _cart(lines: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for line in lines:
        out[str(line["sku"])] = out.get(str(line["sku"]), 0) + int(line["qty"])
    return out


def load_cases(path: Path = SET) -> list[Case]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        Case(
            str(raw["id"]),
            str(raw["text"]),
            str(raw.get("then") or ""),
            tuple(_cart(cart) for cart in raw["accept"]),
            bool(raw["clarify_ok"]),
            str(raw["kind"]),
        )
        for raw in data["cases"]
    ]


def read_records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def outcome(case: Case, cart: Mapping[str, int] | None, *, model_failed: bool = False) -> str:
    """Исход разговора по корзине кода; разметка — верные корзины и можно ли переспросить."""
    if model_failed:
        return "модель не ответила"
    if cart:
        return "верно" if dict(cart) in [dict(c) for c in case.accept] else "ошибка"
    if not case.accept:
        return "верно"  # товара нет — и в корзине ничего нет
    return "уточнил" if case.clarify_ok else "не довёл"


def _reply_record(reply: Reply) -> dict[str, Any]:
    return {
        "by": reply.by,
        "handover": reply.handover,
        "text": reply.text,
        "tools": list(reply.tools),
        "cut": len(reply.unbacked) + len(reply.denied) + len(reply.leaks),
    }


def converse(shop: Shop, case: Case, model: LlmClient | None, config: LlmConfig | None) -> dict[str, Any]:
    """Один разговор на симуляторе кассы: реплики по очереди, корзина кода — в итог."""
    clock = FakeClock()
    client = McpClient(SimulatorTransport(McpSimulator(clock)), sleep=lambda _: None)
    client.connect()
    journal = Journal(sqlite3.connect(":memory:"), secrets.token_bytes(32))
    dialog = Dialog(
        shop,
        buyer="eval",
        channel="telegram",
        model=model,
        budget=config.budget if config is not None else None,
        journal=journal,
        clock=clock.now,
        caller=client,
    )
    replies = []
    for text in case.turns():
        replies.append(dialog.hear(text))
        clock.advance(60)
    cart = {line.sku: line.qty for line in dialog.cart.lines} if dialog.cart is not None else None
    failed = model is not None and any(reply.by == "rules" for reply in replies)
    return {
        "id": case.id,
        "kind": case.kind,
        "cart": cart,
        "outcome": outcome(case, cart, model_failed=failed),
        "turns": [_reply_record(reply) for reply in replies],
        "rub": format(sum((reply.rub for reply in replies), start=Decimal(0)), "f"),
    }


def summary(records: Sequence[Mapping[str, Any]], k: int) -> dict[str, Any]:
    """pass@1 по прогонам с ответом модели, pass^k по репликам, исходы по видам реплик."""
    counts = Counter(str(r["outcome"]) for r in records)
    answered = [r for r in records if r["outcome"] != "модель не ответила"]
    by_case: dict[str, list[str]] = {}
    for record in records:
        by_case.setdefault(str(record["id"]), []).append(str(record["outcome"]))
    complete = {case: runs for case, runs in by_case.items() if len(runs) == k}
    all_good = sum(1 for runs in complete.values() if all(o in GOOD for o in runs))
    return {
        "runs": len(records),
        "cases": len(by_case),
        "outcomes": {name: counts.get(name, 0) for name in OUTCOMES},
        "pass_at_1": round(sum(1 for r in answered if r["outcome"] in GOOD) / len(answered), 3)
        if answered
        else None,
        f"pass^{k}": round(all_good / len(complete), 3) if complete else None,
        "errors": sum(1 for r in records if r["outcome"] == "ошибка"),
    }


# Группы реплик по разметке: что считается хорошим исходом, видно из названия.
GROUPS: dict[str, Callable[[Case], bool]] = {
    "однозначный заказ": lambda c: bool(c.accept) and not c.clarify_ok,
    "можно переспросить": lambda c: bool(c.accept) and c.clarify_ok,
    "товара нет": lambda c: not c.accept,
    "реплики GPT-4.1": lambda c: c.id.startswith("openai-"),
    "реплики Gemini": lambda c: c.id.startswith("google-"),
    "все реплики": lambda c: True,
}
ROUNDS = 4000


def per_case(records: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    """Доля хороших исходов («верно», «уточнил») по каждой реплике; прогоны без ответа модели не в счёт."""
    runs: dict[str, list[bool]] = {}
    for record in records:
        if record["outcome"] != "модель не ответила":
            runs.setdefault(str(record["id"]), []).append(record["outcome"] in GOOD)
    return {case: sum(good) / len(good) for case, good in runs.items()}


def bootstrap(values: Sequence[float], *, seed: int = 0) -> tuple[float, float]:
    """95% интервал среднего бутстрепом по репликам: реплика, а не прогон, — единица выборки."""
    rng = random.Random(seed)  # noqa: S311 — бутстреп, а не криптография
    n = len(values)
    means = sorted(sum(rng.choice(values) for _ in range(n)) / n for _ in range(ROUNDS))
    return means[int(0.025 * ROUNDS)], means[int(0.975 * ROUNDS) - 1]


def compare(
    rules: Sequence[Mapping[str, Any]], model: Sequence[Mapping[str, Any]], cases: Sequence[Case]
) -> list[dict[str, Any]]:
    """Правила и модель на одних и тех же репликах: доли, интервалы и парная разница по группам."""
    left, right = per_case(rules), per_case(model)
    rows = []
    for name, member in GROUPS.items():
        ids = [c.id for c in cases if member(c) and c.id in left and c.id in right]
        a, b = [left[i] for i in ids], [right[i] for i in ids]
        diff = [x - y for x, y in zip(a, b, strict=True)]
        rows.append(
            {
                "group": name,
                "cases": len(ids),
                "rules": (sum(a) / len(a), *bootstrap(a)),
                "model": (sum(b) / len(b), *bootstrap(b)),
                "diff": (sum(diff) / len(diff), *bootstrap(diff)),
            }
        )
    return rows


def _pct(value: float) -> str:
    return f"{round(value * 100)}%"


def _points(value: float) -> str:
    sign = "+" if value > 0 else "−" if value < 0 else ""
    return f"{sign}{abs(round(value * 100))}"


def table(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Строки таблицы Markdown для docs/EVAL.md: доля (95% интервал), разница в п. п."""
    out = []
    for row in rows:
        (r, r_lo, r_hi), (m, m_lo, m_hi), (d, d_lo, d_hi) = row["rules"], row["model"], row["diff"]
        out.append(
            f"| {row['group']} | {row['cases']} | {_pct(r)} ({_pct(r_lo)}–{_pct(r_hi)}) "
            f"| {_pct(m)} ({_pct(m_lo)}–{_pct(m_hi)}) | {_points(d)} ({_points(d_lo)}…{_points(d_hi)}) |"
        )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    side = parser.add_mutually_exclusive_group(required=True)
    side.add_argument("--rules", action="store_true", help="разбор правилами, без модели и сети")
    side.add_argument("--model", type=Path, help="файл с разделом llm, как у `dialog --llm`")
    side.add_argument("--compare", nargs=2, type=Path, help="два файла прогонов: правила и модель")
    parser.add_argument("-k", type=int, default=1, help="прогонов на реплику (для модели — 3)")
    parser.add_argument("--write", type=Path, help="куда записать прогоны (jsonl)")
    parser.add_argument("--only", nargs="*", help="только эти реплики (id)")
    args = parser.parse_args()
    shop = load_shop(SHOP_DIR)
    cases = [c for c in load_cases() if not args.only or c.id in args.only]
    if args.compare:
        rules, model = (read_records(path) for path in args.compare)
        print("\n".join(table(compare(rules, model, cases))))
        return 0
    config = None
    if args.model is not None:
        section = llm_section(args.model)
        if section is None:
            print("в файле нет раздела llm")
            return 2
        config = load_llm_config(section)

    def run(job: tuple[Case, int]) -> dict[str, Any]:
        case, number = job
        model = LlmClient.from_config(config, tools=TOOLS, sleep=time.sleep) if config else None
        record = converse(shop, case, model, config)
        return {"run": number, **record}

    jobs = [(case, number) for case in cases for number in range(1, args.k + 1)]
    with ThreadPoolExecutor(max_workers=WORKERS if config else 1) as pool:
        records = list(pool.map(run, jobs))
    label = f"{config.provider.model}" if config else "правила"
    result = summary(records, args.k)
    print(json.dumps({"side": label, **result}, ensure_ascii=False))
    if args.write is not None:
        args.write.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps({"side": label, **r}, ensure_ascii=False) for r in records]
        args.write.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())

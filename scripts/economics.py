"""Модель оборота: сколько приносят магазину заказы, которые без агента терялись.

Это модель, а не замер. Каждое число ниже — либо допущение команды, либо факт с источником;
допущения собраны в одном месте (`ASSUMPTIONS`), их можно поменять и пересчитать. Подтвердит или
опровергнет модель пилот ([docs/PILOT.md](../docs/PILOT.md)): ночи с агентом и без него на одном магазине.

    python scripts/economics.py             # допущения, базовый расчёт и разброс
    python scripts/economics.py --seed 7    # тот же расчёт с другим посевом разброса

Итог — дополнительная валовая прибыль магазина в месяц на возвращённых заказах: после комиссии
ЮKassa, налога, возвратов и расхода модели, до подписки на агента. Разброс — 10-й и 90-й процентили
по 20 000 выборок: каждое допущение с диапазоном берётся из треугольного распределения.
"""

from __future__ import annotations

import argparse
import random
import statistics
from dataclasses import dataclass

SAMPLES = 20_000
SEED = 2026


@dataclass(frozen=True)
class Assumption:
    key: str
    title: str
    low: float
    base: float
    high: float
    source: str
    share: bool = False  # доля: в таблице — проценты

    def draw(self, rng: random.Random) -> float:
        return self.base if self.low == self.high else rng.triangular(self.low, self.high, self.base)

    def show(self, value: float) -> str:
        if self.share:
            return f"{value * 100:g}%".replace(".", ",")
        return f"{value:,.2f}".rstrip("0").rstrip(".").replace(",", "\u202f").replace(".", ",")


ASSUMPTIONS: tuple[Assumption, ...] = (
    Assumption("links", "Ссылок на оплату в месяц сейчас", 200, 200, 200, "условие примера: магазин цветов"),
    Assumption(
        "check",
        "Средний чек, ₽",
        2500,
        3340,
        4500,
        "база — заказ из демо (букет 2 990 ₽ и доставка 350 ₽); диапазон — допущение",
    ),
    Assumption(
        "late",
        "Доля обращений, на которые магазин отвечает поздно: ночь, вечер, выходные",
        0.15,
        0.25,
        0.35,
        "допущение; ориентир — 9% операций по картам ЮMoney приходятся на 23:00–6:00",
        share=True,
    ),
    Assumption(
        "lost",
        "Доля поздних обращений, которые уходят к другому магазину",
        0.20,
        0.35,
        0.50,
        "допущение; проверит пилот",
        share=True,
    ),
    Assumption(
        "won",
        "Доля таких обращений, которые агент доводит до оплаты",
        0.50,
        0.70,
        0.90,
        "допущение; в живых прогонах с моделью до «Оплачено» дошли 15 разговоров из 16, сценарий один",
        share=True,
    ),
    Assumption("margin", "Валовая маржа магазина цветов", 0.40, 0.50, 0.60, "допущение", share=True),
    Assumption(
        "commission",
        "Комиссия ЮKassa с оборота",
        0.030,
        0.035,
        0.040,
        "допущение: тариф — по договору",
        share=True,
    ),
    Assumption(
        "tax",
        "Налог: УСН «доходы» с оборота",
        0.06,
        0.06,
        0.06,
        "ставка УСН «доходы», НК РФ ст. 346.20",
        share=True,
    ),
    Assumption(
        "refunds", "Доля оборота, которая уходит в возвраты", 0.01, 0.02, 0.04, "допущение", share=True
    ),
    Assumption(
        "model_rub",
        "Расход модели на оплаченный заказ, ₽",
        0.12,
        0.15,
        0.22,
        "оценка кода, Qwen3-235B в живых прогонах 02–16: 0,15–0,26 ₽ и медиана 0,18 ₽ по курсу 100 ₽ "
        "за доллар, здесь — по курсу 83 ₽ на 6.12.2026; docs/LIVE_LLM.md",
    ),
    Assumption(
        "subscription", "Подписка на агента, ₽ в месяц", 1490, 1490, 1490, "цена после пилота, docs/PILOT.md"
    ),
)


@dataclass(frozen=True)
class Month:
    orders: float  # заказов, которые агент вернул
    turnover: float  # оборот на них, ₽
    profit: float  # валовая прибыль после комиссии, налога, возвратов и модели, ₽


def month(values: dict[str, float]) -> Month:
    """Один месяц магазина. Сейчас магазин выдаёт `links` ссылок, а часть поздних обращений теряет."""
    requests = values["links"] / (1 - values["late"] * values["lost"])
    orders = requests * values["late"] * values["lost"] * values["won"]
    turnover = orders * values["check"]
    kept = values["margin"] - values["commission"] - values["tax"] - values["refunds"]
    model = values["model_rub"] * (values["links"] + orders)  # модель ведёт все разговоры, не только ночные
    return Month(orders, turnover, turnover * kept - model)


def base() -> Month:
    return month({a.key: a.base for a in ASSUMPTIONS})


def spread(seed: int = SEED, samples: int = SAMPLES) -> tuple[float, float]:
    """10-й и 90-й процентили прибыли: в 80% исходов модели прибыль лежит между ними."""
    rng = random.Random(seed)  # noqa: S311 — посев для воспроизводимого разброса модели, не для секретов
    profits = [month({a.key: a.draw(rng) for a in ASSUMPTIONS}).profit for _ in range(samples)]
    deciles = statistics.quantiles(profits, n=10)
    return deciles[0], deciles[-1]


def thousands(rub: float) -> str:
    return f"{rub / 1000:.0f} тыс. ₽"


def rubles(value: float) -> str:
    """Цена словами README: «1 490 ₽» — разряды через пробел."""
    return f"{value:,.0f} ₽".replace(",", " ")


def decimal(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def summary(seed: int = SEED) -> str:
    """Строка, которую повторяют README и docs/PILOT.md; тест сверяет её с документами."""
    low, high = spread(seed)
    result = base()
    subscription = next(a.base for a in ASSUMPTIONS if a.key == "subscription")
    return (
        f"около {thousands(result.profit)} в месяц, в 80% исходов модели — от {thousands(low)} "
        f"до {thousands(high)}; это {decimal(result.profit / subscription)} подписки "
        f"по {rubles(subscription)}"
    )


def report(seed: int = SEED) -> str:
    lines = [
        "| Допущение | Мин. | База | Макс. | Источник |",
        "|---|---|---|---|---|",
        *(
            f"| {a.title} | {a.show(a.low)} | {a.show(a.base)} | {a.show(a.high)} | {a.source} |"
            for a in ASSUMPTIONS
        ),
        "",
    ]
    result = base()
    lines += [
        f"Заказов, которые возвращает агент: {decimal(result.orders)} в месяц.",
        f"Оборот на них: {thousands(result.turnover)} в месяц.",
        f"Прибыль магазина: {summary(seed)}.",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--seed", type=int, default=SEED, help="посев для разброса")
    args = parser.parse_args()
    print(report(args.seed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

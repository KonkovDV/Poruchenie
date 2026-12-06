"""Словарь покупателя: как говорят покупатели → как написано в каталоге.

Покупатель пишет «розочки», «хризы», «roses», а в каталоге «розы» и «хризантемы». Разбор правилами
ищет слова каталога, поэтому до него реплика проходит словарь магазина: раздел `jargon` в `shop.yaml`,
пары «шаблон → слова каталога». Замены видны: в журнале (`nlu.jargon`) и на стенде — что услышано и
во что превращено. Словарь пополняет магазин фразами, которые подтвердил сотрудник.

Проверка при загрузке магазина (`check-shop`):
- шаблон — регулярное выражение до 200 знаков, без учёта регистра, срабатывает только на целое слово;
- замена — слова из названий, тегов или состава каталога: иначе разбор её всё равно не найдёт;
- шаблон не задевает слова самого каталога: «роз\\w*» превратил бы «розовых пионов» в «розы пионов».
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

MAX_RULES = 200
MAX_PATTERN = 200
MAX_REPLACEMENT = 60
_WORD = re.compile(r"[a-zа-я0-9]+")


def _norm(text: str) -> str:
    return text.lower().replace("ё", "е")


@dataclass(frozen=True)
class Rule:
    pattern: re.Pattern[str]
    to: str


@dataclass(frozen=True)
class Jargon:
    rules: tuple[Rule, ...] = ()

    def apply(self, text: str) -> str:
        """Реплика словами каталога: каждое совпадение заменено, остальное как было."""
        for rule in self.rules:
            text = rule.pattern.sub(rule.to, text)
        return text

    def found(self, text: str) -> list[tuple[str, str]]:
        """Что заменено: [(как написал покупатель, как в каталоге)] — для журнала и стенда."""
        out: list[tuple[str, str]] = []
        for rule in self.rules:
            out.extend((match.group(0), rule.to) for match in rule.pattern.finditer(text))
            text = rule.pattern.sub(rule.to, text)
        return list(dict.fromkeys(out))


def catalog_words(texts: Iterable[str]) -> frozenset[str]:
    """Слова названий, тегов и состава каталога в нижнем регистре, «ё» как «е»."""
    return frozenset(word for text in texts for word in _WORD.findall(_norm(text)))


def _compile(pattern: str) -> re.Pattern[str]:
    # Только целое слово: «хриз» не задевает «хризантемы», «rose» — «roses» без своего шаблона.
    return re.compile(rf"(?<![\w])(?:{pattern})(?![\w])", re.IGNORECASE)


class _BadRuleError(ValueError):
    """Правило словаря не берётся; текст — что исправить."""


def build(raw: object, vocabulary: frozenset[str]) -> tuple[Jargon, list[tuple[str, str]]]:
    """Раздел `jargon` → словарь и замечания [(где, что не так)]; правило с ошибкой не берётся."""
    if raw in (None, []):
        return Jargon(), []
    if not isinstance(raw, list):
        return Jargon(), [("jargon", "ожидался список пар: - [шаблон, слова каталога]")]
    problems: list[tuple[str, str]] = []
    if len(raw) > MAX_RULES:
        problems.append(("jargon", f"не больше {MAX_RULES} правил"))
    rules: list[Rule] = []
    for number, entry in enumerate(raw[:MAX_RULES], start=1):
        try:
            rules.append(_rule(entry, vocabulary))
        except _BadRuleError as exc:
            problems.append((f"jargon, правило {number}", str(exc)))
    return Jargon(tuple(rules)), problems


def _rule(entry: object, vocabulary: frozenset[str]) -> Rule:
    if not (isinstance(entry, list) and len(entry) == 2 and all(isinstance(x, str) for x in entry)):  # noqa: PLR2004 — пара
        raise _BadRuleError("пара в квадратных скобках: [шаблон, слова каталога]")
    pattern, to = entry[0].strip(), " ".join(entry[1].split())
    if not pattern or len(pattern) > MAX_PATTERN:
        raise _BadRuleError(f"шаблон от 1 до {MAX_PATTERN} знаков")
    try:
        compiled = _compile(pattern)
    except re.error as exc:
        raise _BadRuleError(f"шаблон «{pattern}» не читается: {exc}") from exc
    if not to or len(to) > MAX_REPLACEMENT:
        raise _BadRuleError(f"замена от 1 до {MAX_REPLACEMENT} знаков")
    target = _WORD.findall(_norm(to))
    strangers = [word for word in target if word not in vocabulary]
    if strangers:
        raise _BadRuleError(
            f"«{', '.join(strangers)}» нет в названиях и тегах каталога: разбор такую замену не найдёт"
        )
    hit = sorted(word for word in vocabulary if compiled.fullmatch(word) and word not in target)
    if hit:
        raise _BadRuleError(f"шаблон задевает слова самого каталога: {', '.join(hit[:5])}")
    return Rule(compiled, to)

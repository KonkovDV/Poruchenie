"""Модель по сценарию для тестов и показа без ключа: тот же клиент `LlmClient`, другой провод.

Заглушка подменяет только сетевой вызов. Запрос собирает настоящий клиент: история с метками
вместо персональных данных, инструменты без денег, потолок ответа. Ответ разбирает тоже он:
раскрывает метки только в разрешённых полях, отклоняет денежные и чужие инструменты, считает
токены и рубли по тарифу. Сценарий — список шагов: текст, вызовы инструментов, молчание
(таймаут) или функция, которая читает запрос, как его увидела бы модель, и выбирает шаг.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, override

from poruchenie.llm import FREE, LlmClient, Outcome, Prices, Tool, openai_compatible

CHARS_PER_TOKEN = 3  # кириллица: около трёх символов на токен — оценка для заглушки


@dataclass(frozen=True)
class Use:
    """Вызов инструмента моделью: имя и аргументы, как их прислала бы модель."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Silence:
    """Модель не ответила: таймаут или обрыв — исход unknown, ход ведут правила."""

    code: str = "TIMEOUT"


Step = str | Use | tuple[Use, ...] | Silence
Script = Step | Callable[[dict[str, Any]], Step]


class ScriptedModel(LlmClient):
    """`LlmClient`, у которого вместо HTTP — сценарий. `requests` — что увидела бы модель."""

    def __init__(
        self, script: Iterable[Script], *, tools: Iterable[Tool] = (), prices: Prices = FREE
    ) -> None:
        super().__init__(
            openai_compatible("scripted", base_url="http://127.0.0.1:9/v1", prices=prices), tools=tools
        )
        self.script = list(script)
        self.requests: list[dict[str, Any]] = []

    @override
    def _post(self, body: bytes) -> bytes | Outcome:
        request = json.loads(body)
        self.requests.append(request)
        if not self.script:
            return Outcome("unknown", "TIMEOUT", "сценарий модели кончился", handover="rules")
        planned = self.script.pop(0)
        step = planned(request) if callable(planned) else planned
        if isinstance(step, Silence):
            return Outcome("unknown", step.code, "модель не ответила", handover="rules")
        uses = (step,) if isinstance(step, Use) else step if isinstance(step, tuple) else ()
        message: dict[str, Any] = {"role": "assistant", "content": step if isinstance(step, str) else None}
        if uses:
            message["tool_calls"] = [
                {
                    "id": f"call_{len(self.requests)}_{index}",
                    "type": "function",
                    "function": {
                        "name": use.name,
                        "arguments": json.dumps(use.arguments, ensure_ascii=False),
                    },
                }
                for index, use in enumerate(uses)
            ]
        answer = json.dumps(message, ensure_ascii=False)
        usage = {
            "prompt_tokens": len(body.decode("utf-8")) // CHARS_PER_TOKEN + 1,
            "completion_tokens": len(answer) // CHARS_PER_TOKEN + 1,
        }
        reply = {
            "choices": [{"message": message, "finish_reason": "tool_calls" if uses else "stop"}],
            "usage": usage,
        }
        return json.dumps(reply, ensure_ascii=False).encode("utf-8")

"""Живая схема инструментов MCP ЮKassa: проверка аргументов и закрепление набора инструментов.

Источник правды — снимок `tools/list` тестового сервера MCP ЮKassa, снятый 05.12.2026 без токена
(`data/mcp/tools-2026-12-05.json`), а не документация: документация называет списки
`*_list`, а живой сервер — `get_payments` и `get_refunds`, и страницу он принимает в `cursor`.

Аргументы сверяются с живой `inputSchema` до отправки: обязательные поля, типы, пределы и ни одного
лишнего ключа — `next_cursor` на входе сервер молча игнорирует и снова отдаёт первую страницу.
Перечней значений в живой схеме нет и сервер их не проверяет, поэтому поверх неё код добавляет
пределы из справочника ЮKassa и проверяет суммы через `poruchenie.money`.

Набор инструментов закрепляется хешем SHA-256 канонического JSON (RFC 8785). Пропавший или
изменённый инструмент выключает сценарии, которым он нужен.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from poruchenie.canonical import canonical_json
from poruchenie.money import CURRENCY, MoneyError, format_amount, parse_amount

SNAPSHOT_PATH: Final = Path(__file__).resolve().parents[1] / "data" / "mcp" / "tools-2026-12-05.json"
# Боевой сервер https://mcp.yookassa.ru, живой tools/list 05.12.2026: семь инструментов, у платежа и счёта
# нет чека, списки листаются по next_cursor. Для сверки и подсказки владельцу, не для вызовов.
PRODUCTION_SNAPSHOT_PATH: Final = SNAPSHOT_PATH.with_name("tools-production-2026-12-05.json")
PRODUCTION_HINT: Final = (
    "это боевой сервер MCP ЮKassa: чеков и возвратов в нём нет, платёж без чека 54-ФЗ. "
    "Деньги магазина — через API ЮKassa: раздел api в shop.yaml"
)

ALL_TOOLS: Final = (
    "create_payment",
    "get_payment",
    "get_payments",
    "create_invoice",
    "get_invoice",
    "create_refund",
    "get_refunds",
    "get_refund",
    "get_receipts",
)  # в порядке живого tools/list
MONEY_TOOLS: Final = frozenset({"create_payment", "create_refund", "create_invoice"})
# Боевой сервер https://mcp.yookassa.ru отдаёт семь инструментов: create_refund и get_receipts
# есть только на тестовом. Так говорит документация MCP ЮKassa, и так отвечает живой tools/list.
PRODUCTION_TOOLS: Final = frozenset(ALL_TOOLS) - {"create_refund", "get_receipts"}

# Сценарий работает, только если живы все его инструменты. «Оплачено» — только после чека
# в get_receipts, а неизвестный исход ищется в списке, поэтому списки и чеки входят в сценарии оплаты.
SCENARIOS: Final[Mapping[str, frozenset[str]]] = {
    "checkout": frozenset({"create_payment", "get_payment", "get_payments", "get_receipts"}),
    "autopay": frozenset({"create_payment", "get_payment", "get_payments", "get_receipts"}),
    "invoice": frozenset({"create_invoice", "get_invoice", "get_payment", "get_receipts"}),
    "refund": frozenset({"create_refund", "get_refund", "get_refunds", "get_receipts"}),
    "reconcile": frozenset({"get_payments", "get_refunds", "get_receipts", "get_invoice"}),
}

# Пределы справочника ЮKassa, которых нет в живой схеме: сервер их не проверяет, проверяем мы.
_RECEIPT_RULES: Final[Mapping[tuple[str, ...], Mapping[str, Any]]] = {
    ("receipt", "items"): {"minItems": 1},
    ("receipt", "items", "[]", "description"): {"minLength": 1, "maxLength": 128},
    ("receipt", "items", "[]", "measure"): {"enum": ["piece"]},
    ("receipt", "items", "[]", "mark_mode"): {"enum": ["0"]},
    ("receipt", "customer", "full_name"): {"maxLength": 256},
}
DOC_RULES: Final[Mapping[str, Mapping[tuple[str, ...], Mapping[str, Any]]]] = {
    "create_payment": {
        **_RECEIPT_RULES,
        ("save_payment_method",): {"enum": ["required", "optional", "none"]},
    },
    "create_invoice": _RECEIPT_RULES,
    "create_refund": _RECEIPT_RULES,
    "get_receipts": {("status",): {"enum": ["pending", "succeeded", "canceled"]}},
}

Tool = Mapping[str, Any]


def load_snapshot(path: Path = SNAPSHOT_PATH) -> list[dict[str, Any]]:
    """Инструменты из сохранённого ответа `tools/list` (JSON-RPC целиком или только `result`)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    result = data.get("result", data) if isinstance(data, dict) else None
    tools = result.get("tools") if isinstance(result, dict) else None
    if not isinstance(tools, list) or not all(isinstance(t, dict) and "name" in t for t in tools):
        raise ValueError(f"{path.name}: это не снимок tools/list")
    return tools


@dataclass(frozen=True)
class SchemaIssue:
    """Нарушение схемы: путь в формате JSON Pointer, правило и его предел."""

    path: str
    rule: str
    limit: str = ""

    def explain(self) -> str:
        """Объяснение для модели и человека: что исправить в аргументах."""
        where = self.path or "/"
        if self.rule == "unknown" and self.path == "/next_cursor":
            return "/next_cursor: такого параметра нет — следующую страницу запрашивают через cursor"
        texts = {
            "required": f"нет обязательного поля {self.limit}",
            "unknown": "такого параметра нет в живой схеме инструмента",
            "type": f"нужен тип {self.limit}",
            "enum": f"допустимые значения: {self.limit}",
            "minimum": f"не меньше {self.limit}",
            "maximum": f"не больше {self.limit}",
            "minLength": f"не короче {self.limit} знаков",
            "maxLength": f"не длиннее {self.limit} знаков",
            "minItems": f"не меньше {self.limit} элементов",
            "maxItems": f"не больше {self.limit} элементов",
            "format": "дата и время по ISO 8601 с часовым поясом",
            "amount": f"сумма строкой вида 1234.50 в {CURRENCY}{self.limit}",
        }
        return f"{where}: {texts.get(self.rule, self.rule)}"

    def server_text(self) -> str:
        """Текст в стиле живого сервера: «/description: must be at most 128 characters long»."""
        texts = {
            "required": f"required property '{self.limit}' not found",
            "unknown": "is not defined in the schema and the schema does not allow additional properties",
            "type": f"{self.limit} expected",
            "enum": f"does not have a value in the enumeration [{self.limit}]",
            "minimum": f"must have a minimum value of {self.limit}",
            "maximum": f"must have a maximum value of {self.limit}",
            "minLength": f"must be at least {self.limit} characters long",
            "maxLength": f"must be at most {self.limit} characters long",
            "minItems": f"must have at least {self.limit} items",
            "maxItems": f"must have at most {self.limit} items",
            "format": "does not match the date-time pattern",
        }
        return f"{self.path or '/'}: {texts.get(self.rule, self.rule)}"


def _type_ok(kind: str, value: Any) -> bool:
    if kind == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if kind == "number":
        number = isinstance(value, int | float) and not isinstance(value, bool)
        return number and math.isfinite(value)
    expected = {"object": dict, "array": list, "string": str, "boolean": bool}.get(kind)
    return value is None if kind == "null" else expected is not None and isinstance(value, expected)


def _is_datetime(text: str) -> bool:
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return False
    return moment.tzinfo is not None


def _check_value(schema: Mapping[str, Any], value: Any, path: str, out: list[SchemaIssue]) -> None:
    if "enum" in schema and value not in schema["enum"]:
        out.append(SchemaIssue(path, "enum", ", ".join(map(str, schema["enum"]))))
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            out.append(SchemaIssue(path, "minLength", str(schema["minLength"])))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            out.append(SchemaIssue(path, "maxLength", str(schema["maxLength"])))
        if schema.get("format") == "date-time" and not _is_datetime(value):
            out.append(SchemaIssue(path, "format"))
    elif isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            out.append(SchemaIssue(path, "minimum", str(schema["minimum"])))
        if "maximum" in schema and value > schema["maximum"]:
            out.append(SchemaIssue(path, "maximum", str(schema["maximum"])))
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            out.append(SchemaIssue(path, "minItems", str(schema["minItems"])))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            out.append(SchemaIssue(path, "maxItems", str(schema["maxItems"])))


def _walk(schema: Mapping[str, Any], value: Any, path: str, out: list[SchemaIssue], strict: bool) -> None:
    kind = schema.get("type")
    if isinstance(kind, str) and not _type_ok(kind, value):
        out.append(SchemaIssue(path, "type", kind))
        return
    _check_value(schema, value, path, out)
    if isinstance(value, list) and isinstance(schema.get("items"), Mapping):
        for i, item in enumerate(value):
            _walk(schema["items"], item, f"{path}/{i}", out, strict)
    if not isinstance(value, dict):
        return
    properties: Mapping[str, Any] = schema.get("properties") or {}
    out.extend(
        SchemaIssue(path, "required", name) for name in schema.get("required", ()) if name not in value
    )
    for key, item in value.items():
        if key in properties:
            _walk(properties[key], item, f"{path}/{key}", out, strict)
        elif strict:
            out.append(SchemaIssue(f"{path}/{key}", "unknown"))


def validate_arguments(
    schema: Mapping[str, Any], arguments: Any, *, strict: bool = True
) -> list[SchemaIssue]:
    """Сверка аргументов с `inputSchema`; `strict` — лишние ключи считаются ошибкой."""
    issues: list[SchemaIssue] = []
    _walk(schema, arguments, "", issues, strict)
    return issues


def with_doc_rules(tool: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    """Копия живой схемы с пределами справочника ЮKassa; отсутствующие узлы пропускаются."""
    patched: dict[str, Any] = copy.deepcopy(dict(schema))
    for path, rule in DOC_RULES.get(tool, {}).items():
        node: Any = patched
        for step in path:
            node = node.get("items") if step == "[]" else (node.get("properties") or {}).get(step)
            if not isinstance(node, dict):
                break
        else:
            node.update(copy.deepcopy(dict(rule)))
    return patched


def _amount_issues(schema: Mapping[str, Any], value: Any, path: str, out: list[SchemaIssue]) -> None:
    """Суммы — строкой с копейками и в рублях: «10» сервер молча приводит к «10.00», мы так не шлём."""
    properties = schema.get("properties") or {}
    if isinstance(value, dict) and {"currency", "value"} <= properties.keys():
        raw, top = value.get("value"), path == "/amount"
        try:
            good = isinstance(raw, str) and format_amount(parse_amount(raw, allow_zero=not top)) == raw
        except MoneyError:
            good = False
        if not good or value.get("currency") != CURRENCY:
            out.append(SchemaIssue(path, "amount", ", больше нуля" if top else ""))
        return
    items = schema.get("items")
    if isinstance(value, list) and isinstance(items, Mapping):
        for i, item in enumerate(value):
            _amount_issues(items, item, f"{path}/{i}", out)
    if isinstance(value, dict):
        for key, item in value.items():
            if key in properties:
                _amount_issues(properties[key], item, f"{path}/{key}", out)


def check_call(tool: str, schema: Mapping[str, Any], arguments: Any) -> list[SchemaIssue]:
    """Проверка клиента перед отправкой: живая схема без лишних ключей, справочник и суммы."""
    full = with_doc_rules(tool, schema)
    issues = validate_arguments(full, arguments, strict=True)
    _amount_issues(full, arguments, "", issues)
    return issues


def tool_digest(tool: Tool) -> str | None:
    """SHA-256 канонического JSON описания инструмента; None — описание не сводится к JSON без float."""
    try:
        return hashlib.sha256(canonical_json(tool)).hexdigest()
    except (TypeError, ValueError):
        return None


def set_digest(tools: Sequence[Tool]) -> str | None:
    """Хеш набора: инструменты по имени, каждый — целиком (имя, описания, схемы)."""
    try:
        ordered = sorted(tools, key=lambda tool: str(tool.get("name")))
        return hashlib.sha256(canonical_json(ordered)).hexdigest()
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class ToolsReport:
    """Итог сверки живого `tools/list` с закреплённым снимком."""

    pinned_digest: str | None
    live_digest: str | None
    missing: tuple[str, ...]
    changed: tuple[str, ...]
    added: tuple[str, ...]
    disabled_scenarios: tuple[str, ...]
    live_names: tuple[str, ...] = ()

    @property
    def matches(self) -> bool:
        return self.pinned_digest is not None and self.pinned_digest == self.live_digest

    @property
    def money_tools_touched(self) -> tuple[str, ...]:
        """Денежные инструменты, которые пропали или изменились: оплаты стоят до решения человека."""
        return tuple(sorted(MONEY_TOOLS.intersection(self.missing + self.changed)))

    @property
    def production_server(self) -> bool:
        """Живой набор — боевой сервер MCP ЮKassa: семь инструментов, без чеков и возвратов."""
        return frozenset(self.live_names) == frozenset(PRODUCTION_TOOLS)


def compare_tools(pinned: Sequence[Tool], live: Sequence[Tool]) -> ToolsReport:
    """Сверяет живой набор с закреплённым: что пропало, изменилось, появилось и что выключено."""
    pinned_by_name = {str(tool.get("name")): tool for tool in pinned}
    live_by_name: dict[str, Tool] = {}
    duplicated: set[str] = set()
    for tool in live:
        name = str(tool.get("name"))
        if name in live_by_name:
            duplicated.add(name)
        live_by_name[name] = tool
    missing = tuple(sorted(pinned_by_name.keys() - live_by_name.keys()))
    changed = tuple(
        sorted(
            name
            for name in pinned_by_name.keys() & live_by_name.keys()
            if name in duplicated
            or tool_digest(live_by_name[name]) is None
            or tool_digest(live_by_name[name]) != tool_digest(pinned_by_name[name])
        )
    )
    broken = set(changed) | (frozenset(ALL_TOOLS) - live_by_name.keys())
    disabled = tuple(name for name, needs in SCENARIOS.items() if needs & broken)
    return ToolsReport(
        pinned_digest=set_digest(pinned),
        live_digest=set_digest(live),
        missing=missing,
        changed=changed,
        added=tuple(sorted(live_by_name.keys() - pinned_by_name.keys())),
        disabled_scenarios=disabled,
        live_names=tuple(sorted(live_by_name)),
    )

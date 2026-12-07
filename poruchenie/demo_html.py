"""Протокол разговора страницей: слева чат покупателя и агента, справа — что в этот ход сделал код.

Страницу пишет тот же прогон, что печатает протокол в консоль (`dialog --html FILE`): это запись
разговора, а не макет. Ссылки, CSS-файлы и скрипты не нужны — страница открывается из файла.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from html import escape

Who = str  # buyer, model, rules, revoke, code, watch

WHO_LABELS: dict[Who, str] = {
    "buyer": "Покупатель",
    "model": "Агент · модель",
    "rules": "Агент · правила",
    "revoke": "Агент · словарь отказа",
    "code": "Агент · код",
    "watch": "Агент · наблюдение за оплатой",
}


@dataclass(frozen=True)
class Bubble:
    """Сообщение в чате; `event` — служебная строка вместо сообщения (нажатие, оплата)."""

    who: Who
    text: str
    meta: str = ""
    card: str | None = None
    card_caption: str = ""
    buttons: tuple[str, ...] = ()
    event: bool = False


@dataclass
class Step:
    """Один ход: сообщения в чате и пояснения, что сделал код."""

    bubbles: list[Bubble] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


CSS = """
:root { --bg:#f4f5f7; --ink:#1d2129; --muted:#5f6673; --line:#dfe3ea; --buyer:#dcebff;
  --accent:#2563eb; --code:#2f855a; --model:#6b46c1; --rules:#4a5568; --revoke:#b7791f;
  --watch:#2c7a7b; }
* { box-sizing: border-box; }
body { margin:0; background:var(--bg); color:var(--ink);
  font: 15px/1.45 system-ui, -apple-system, "Segoe UI", Roboto, "DejaVu Sans", sans-serif; }
.page { max-width:1180px; margin:0 auto; padding:28px 32px 32px; }
header h1 { font-size:22px; margin:0 0 6px; }
header p { margin:0; color:var(--muted); font-size:13.5px; }
.grid { display:grid; grid-template-columns:minmax(0,660px) minmax(0,1fr); column-gap:28px;
  margin-top:18px; }
.head { font-size:12px; text-transform:uppercase; letter-spacing:.06em; color:var(--muted);
  padding-bottom:6px; border-bottom:1px solid var(--line); }
.chat, .notes { padding:10px 0 12px; border-bottom:1px dashed var(--line); }
.notes ul { margin:4px 0 0; padding-left:18px; font-size:13px; color:#2d3748; }
.notes li { margin:0 0 6px; }
.bubble { max-width:560px; padding:9px 13px; border-radius:14px; margin:6px 0; background:#fff;
  box-shadow:0 1px 1px rgba(0,0,0,.07); overflow-wrap:anywhere; }
.bubble.buyer { background:var(--buyer); margin-left:auto; border-bottom-right-radius:4px; }
.bubble.agent { border-bottom-left-radius:4px; }
.who { font-size:11.5px; font-weight:600; margin-bottom:3px; color:var(--muted); }
.who.model { color:var(--model); } .who.code { color:var(--code); } .who.rules { color:var(--rules); }
.who.revoke { color:var(--revoke); } .who.watch { color:var(--watch); }
.meta { font-weight:400; color:var(--muted); }
.card { max-width:560px; border:1.5px solid var(--code); border-radius:12px; background:#f0fff4;
  padding:10px 13px; margin:6px 0; }
.card .cap { font-size:11.5px; color:var(--code); font-weight:600; margin-bottom:4px; }
.btn { display:inline-block; margin:8px 6px 0 0; padding:6px 14px; border-radius:8px;
  background:var(--accent); color:#fff; font-weight:600; font-size:13.5px; }
.event { text-align:center; font-size:12.5px; color:var(--muted); margin:8px 0; }
.event span { background:#e7eaf0; padding:3px 10px; border-radius:10px; }
footer { margin-top:16px; font-size:13px; color:var(--muted); }
footer li { margin-bottom:3px; }
@media (max-width: 900px) {
  .page { padding:16px 12px 24px; }
  .grid { grid-template-columns:minmax(0,1fr); }
  .head { display:none; }
  .chat { border-bottom:none; padding-bottom:4px; }
  .notes { border-left:3px solid var(--line); padding:2px 0 8px 10px; margin-bottom:10px; }
  .notes::before { content:"Что сделал код"; font-size:11px; text-transform:uppercase;
    letter-spacing:.06em; color:var(--muted); }
  .notes:has(> ul:empty) { display:none; }
  .bubble, .card { max-width:92%; }
}
"""


def _bubble(bubble: Bubble) -> str:
    if bubble.event:
        return f'<div class="event"><span>{escape(bubble.text)}</span></div>'
    side = "buyer" if bubble.who == "buyer" else "agent"
    meta = f' <span class="meta">· {escape(bubble.meta)}</span>' if bubble.meta else ""
    parts = [
        f'<div class="bubble {side}"><div class="who {escape(bubble.who)}">'
        f"{escape(WHO_LABELS.get(bubble.who, bubble.who))}{meta}</div>{escape(bubble.text)}</div>"
    ]
    if bubble.card is not None:
        buttons = "".join(f'<span class="btn">{escape(b)}</span>' for b in bubble.buttons)
        parts.append(
            f'<div class="card"><div class="cap">{escape(bubble.card_caption)}</div>'
            f"{escape(bubble.card)}<div>{buttons}</div></div>"
        )
    elif bubble.buttons:
        buttons = "".join(f'<span class="btn">{escape(b)}</span>' for b in bubble.buttons)
        parts.append(f"<div>{buttons}</div>")
    return "".join(parts)


def render(title: str, subtitle: str, steps: Iterable[Step], totals: Iterable[str]) -> str:
    """Страница протокола: заголовок, ходы в две колонки, итоги разговора."""
    rows = []
    for step in steps:
        chat = "".join(_bubble(b) for b in step.bubbles)
        notes = "".join(f"<li>{escape(note)}</li>" for note in step.notes)
        rows.append(f'<div class="chat">{chat}</div><div class="notes"><ul>{notes}</ul></div>')
    summary = "".join(f"<li>{escape(line)}</li>" for line in totals)
    return (
        '<!DOCTYPE html>\n<html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{escape(title)}</title><style>{CSS}</style></head><body><div class="page">'
        f"<header><h1>{escape(title)}</h1><p>{escape(subtitle)}</p></header>"
        '<div class="grid"><div class="head">Разговор в канале</div>'
        '<div class="head">Что в этот ход сделал код</div>'
        f"{''.join(rows)}</div><footer><ul>{summary}</ul></footer></div></body></html>\n"
    )

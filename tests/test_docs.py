"""Документы не обещают больше, чем код: ссылки, тесты и цифры в README и docs/ сверяются с репозиторием.

- Каждая ссылка на тест (`tests/файл.py::тест`) указывает на тест, который есть в этом файле.
- Каждый путь в «ёлочках» кода и каждая относительная ссылка Markdown ведут на файл, который есть.
- Формулировки, которые код не подтверждает, запрещены списком `BANNED` с причиной — в документах
  и в модулях `poruchenie/`, `scripts/`: так однажды исправленное преувеличение не возвращается
  в текст или в докстроку при следующей правке.
- Строка модели оборота в README — та же, что печатает `scripts/economics.py`.
- Итог статусов требований считается по таблицам docs/REQUIREMENTS.md, а README повторяет их статусы.
"""

from __future__ import annotations

import base64
import re
from collections import Counter
from pathlib import Path

import pytest
from economics import summary

ROOT = Path(__file__).resolve().parents[1]
DOCS = sorted([ROOT / "README.md", ROOT / "SECURITY.md", *(ROOT / "docs").glob("*.md")])
# Код тоже читают: докстроки и строки для покупателя проверяются тем же списком.
CODE = sorted([*(ROOT / "poruchenie").glob("*.py"), *(ROOT / "scripts").glob("*.py")])
TEST_REF = re.compile(r"(tests/[\w/]+\.py)(?:::(\w+))?")
TEST_NAME = re.compile(r"`(test_\w+)`")  # имя теста без файла: `test_paid_only_after_registered_receipt`
PATH_REF = re.compile(r"`((?:poruchenie|tests|scripts|docs|data)/[^`\s<>*]+?)(?:::\w+)?`")
LINK = re.compile(r"\]\(((?!https?://|mailto:|#)[^)\s]+)\)")
# Файлы, которые документы называют планом. Появился файл — строку отсюда нужно убрать.
PLANNED = frozenset(
    {
        "data/presets",
        "docs/DEPLOY.md",
        "docs/PILOT_REPORT.md",
        "docs/TEST_DAY.md",
        "docs/THREAT_MODEL.md",
        "scripts/test_day.py",
        "tests/live",
    }
)

# Конфигурации тоже читают: комментарий со ссылкой на документ должен вести на файл, который есть.
CONFIGS = sorted([*(ROOT / "docs" / "llm").glob("*.yaml"), *(ROOT / "data" / "shops").glob("*/shop.yaml")])
DOC_FILE = re.compile(r"\bdocs/[\w/.-]+\.md\b")

# Формулировка → почему её нет в документах. Причина — то, что на самом деле делает код.
BANNED: dict[str, str] = {
    "любым словом": "отказ от списаний распознаёт словарь частых формулировок, а не любое слово",
    "любой фразой": "отказ от списаний распознаёт словарь частых формулировок, а не любую фразу",
    "любым сообщением": "отказ от списаний распознаёт словарь частых формулировок, а не любое сообщение",
    "опирается на каждый": "в сценариях работают шесть инструментов MCP из девяти, все девять — в пробе",
    "доказательство в споре": "журнал — запись самого магазина, ключ HMAC у него же",
    "не может соврать": "проверка ответа модели — словари: пропуски возможны, см. tests/test_live_drafts.py",
    "работает на кассе юkassa уже сейчас": "касса поручения не видит, его проверяет код магазина",
    "заменит новой": "истёкшую ссылку агент не заменяет сам, а предлагает новую",
    "60 из 61": "статусы требований пересчитаны, см. docs/REQUIREMENTS.md",
    "565 тестов": "число тестов устарело",
    "киллер": "тон: документы описывают, что сделано и где граница",
    "вау": "тон: документы описывают, что сделано и где граница",
}


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _where(path: Path) -> str:
    return str(path.relative_to(ROOT))


def test_every_test_named_in_the_docs_exists() -> None:
    missing = []
    for doc in DOCS:
        for file, name in TEST_REF.findall(_text(doc)):
            target = ROOT / file
            if not target.is_file():
                missing.append(f"{_where(doc)}: нет файла {file}")
            elif name and not re.search(rf"^\s*(?:async\s+)?def {name}\(", _text(target), re.MULTILINE):
                missing.append(f"{_where(doc)}: в {file} нет теста {name}")
    assert not missing, "\n".join(missing)


def test_every_bare_test_name_in_the_docs_exists() -> None:
    """Имя теста без файла (`test_…`) тоже сверяется: такой тест или модуль тестов есть в tests/."""
    files = sorted((ROOT / "tests").glob("test_*.py"))
    known = {path.stem for path in files} | {
        name
        for path in files
        for name in re.findall(r"^\s*(?:async\s+)?def (test_\w+)\(", _text(path), re.MULTILINE)
    }
    missing = [
        f"{_where(doc)}: {name}"
        for doc in DOCS
        for name in TEST_NAME.findall(_text(doc))
        if name not in known
    ]
    assert not missing, "\n".join(missing)


def test_every_path_in_the_docs_exists() -> None:
    missing = [
        f"{_where(doc)}: {path}"
        for doc in DOCS
        for path in PATH_REF.findall(_text(doc))
        if not (ROOT / path.rstrip("/")).exists() and path.rstrip("/") not in PLANNED
    ]
    assert not missing, "\n".join(missing)


def test_documents_named_in_code_and_configs_exist() -> None:
    """Докстроки, комментарии и настройки моделей ссылаются только на документы, которые есть."""
    missing = [
        f"{_where(path)}: {name}"
        for path in (*CODE, *CONFIGS)
        for name in DOC_FILE.findall(_text(path))
        if not (ROOT / name).exists() and name not in PLANNED
    ]
    assert not missing, "\n".join(missing)


ANCHOR_LINK = re.compile(r"\]\(([^)\s#]*)#([^)\s]+)\)")
HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
FENCE = re.compile(r"^```.*?^```", re.MULTILINE | re.DOTALL)


def _slug(heading: str) -> str:
    """Якорь заголовка, как его строит GitHub: строчные буквы, без знаков препинания, пробел — дефис."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "").lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    seen: Counter[str] = Counter()
    found = set()
    for heading in HEADING.findall(FENCE.sub("", _text(path))):
        slug = _slug(heading)
        found.add(f"{slug}-{seen[slug]}" if seen[slug] else slug)
        seen[slug] += 1
    return found


def test_every_anchor_in_the_docs_leads_to_a_heading() -> None:
    """Ссылка на раздел ведёт на заголовок, который есть: переименовали раздел — поправьте ссылки."""
    broken = []
    for doc in DOCS:
        for target, anchor in ANCHOR_LINK.findall(FENCE.sub("", _text(doc))):
            page = (doc.parent / target).resolve() if target else doc
            if page.suffix == ".md" and page.is_file() and anchor not in _anchors(page):
                broken.append(f"{_where(doc)} → {target}#{anchor}")
    assert not broken, "\n".join(broken)


def test_planned_files_are_still_only_planned() -> None:
    built = sorted(path for path in PLANNED if (ROOT / path).exists())
    assert not built, f"уже есть, уберите из PLANNED и из плана в документах: {built}"


def test_every_relative_link_in_the_docs_exists() -> None:
    missing = []
    for doc in DOCS:
        for link in LINK.findall(_text(doc)):
            target = (doc.parent / link.split("#", 1)[0]).resolve()
            if not target.exists():
                missing.append(f"{_where(doc)}: {link}")
    assert not missing, "\n".join(missing)


@pytest.mark.parametrize("phrase", sorted(BANNED))
def test_banned_claims_stay_out_of_the_docs(phrase: str) -> None:
    pattern = re.compile(rf"(?<!\w){re.escape(phrase)}", re.IGNORECASE)
    found = [_where(doc) for doc in (*DOCS, *CODE) if pattern.search(_text(doc))]
    assert not found, f"«{phrase}» в {', '.join(found)}: {BANNED[phrase]}"


# Слова из ранних черновиков проекта не возвращаются ни в код, ни в документы, ни в записи прогонов.
# Список хранится в base64, чтобы файл не находил сам себя.
RETIRED_WORDS = tuple(
    base64.b64decode(word).decode()
    for word in (
        "0YXQsNC60LDRgtC+0L0=",
        "aGFja2F0aG9u",
        "0LbRjtGA0Lg=",
        "0LrQvtC90LrRg9GA0YE=",
        "Y29kZW5yb2Nr",
        "0L/RgNC10YfQtdC6",
        "0YHQvtGA0LXQstC90L7QstCw0L3QuA==",
    )
)
VISIBLE_DOT_DIRS = {".github", ".githooks"}  # остальные скрытые папки — кеши и окружения, не исходники
NOT_SOURCE = {"private", "node_modules", "__pycache__"}
BINARY = {".png", ".jpg", ".pyc", ".db", ".sqlite"}


def test_retired_words_stay_out_of_the_repository() -> None:
    found = []
    for path in sorted(ROOT.rglob("*")):
        parts = path.relative_to(ROOT).parts
        hidden = any(part.startswith(".") and part not in VISIBLE_DOT_DIRS for part in parts[:-1])
        if not path.is_file() or path.suffix in BINARY or hidden or set(parts) & NOT_SOURCE:
            continue
        if any(part.endswith(".egg-info") for part in parts):
            continue
        text = path.read_bytes().decode("utf-8", errors="ignore").lower()
        found += [f"{_where(path)}: слово № {n}" for n, word in enumerate(RETIRED_WORDS, 1) if word in text]
    assert not found, "\n".join(found)


def test_turnover_model_line_is_what_the_script_prints() -> None:
    """Цифру окупаемости в README печатает скрипт с допущениями, а не текст."""
    line = summary()
    assert line in _text(ROOT / "README.md"), line


STATUSES = ("готово", "частично", "план", "вне кода")


def _statuses(path: Path) -> dict[int, str]:
    """Номер требования → статус из каждой таблицы, в заголовке которой есть колонка «Статус»."""
    found: dict[int, str] = {}
    column: int | None = None
    for line in _text(path).splitlines():
        if not line.startswith("|"):
            column = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if column is None:
            column = cells.index("Статус") if "Статус" in cells else -1
        elif column >= 0 and cells[0].isdigit() and column < len(cells):
            found[int(cells[0])] = cells[column]
    return found


def test_requirement_totals_are_counted_from_the_tables() -> None:
    statuses = _statuses(ROOT / "docs" / "REQUIREMENTS.md")
    assert sorted(statuses) == list(range(1, len(statuses) + 1)), "номера требований идут подряд"
    unknown = {number: status for number, status in statuses.items() if status not in STATUSES}
    assert not unknown, unknown
    counts = Counter(statuses.values())
    total = len(statuses)
    points = "пункту" if total % 10 == 1 and total % 100 != 11 else "пунктам"
    readme = f"Итог по {total} {points}: " + ", ".join(f"{s} — {counts[s]}" for s in STATUSES) + "."
    assert readme in _text(ROOT / "README.md"), readme
    found = re.search(
        r"Итог: из (\d+) требовани[яй] \*\*(\d+)\*\* — «готово».*?\*\*(\d+)\*\* — «частично».*?"
        r"\*\*(\d+)\*\* — «план».*?\*\*(\d+)\*\* — «вне кода»",
        _text(ROOT / "docs" / "REQUIREMENTS.md"),
    )
    assert found, "в docs/REQUIREMENTS.md нет строки «Итог: из N требований …»"
    assert [int(n) for n in found.groups()] == [total, *(counts[s] for s in STATUSES)]


def test_readme_repeats_the_requirement_statuses() -> None:
    readme = _statuses(ROOT / "README.md")
    requirements = _statuses(ROOT / "docs" / "REQUIREMENTS.md")
    assert readme, "в README нет таблицы требований со статусами"
    assert {number: requirements.get(number) for number in readme} == readme


def test_test_count_in_the_docs_is_the_collected_count(request: pytest.FixtureRequest) -> None:
    """Число тестов в README и docs/REQUIREMENTS.md — то, что собирает pytest при полном прогоне."""
    option = request.config.option
    files = {Path(str(item.path)).name for item in request.session.items}
    every = {path.name for path in (ROOT / "tests").glob("test_*.py")}
    if files != every or option.keyword or option.markexpr or getattr(option, "lf", False):
        pytest.skip("число тестов сверяется только при полном прогоне")
    count = len(request.session.items)
    readme = _text(ROOT / "README.md")
    said = {int(n) for n in re.findall(r"tests-(\d+)-", readme)}
    said |= {
        int(n)
        for doc in (readme, _text(ROOT / "docs" / "REQUIREMENTS.md"))
        for n in re.findall(r"(\d+) тест", doc)
    }
    assert said == {count}, f"в документах {sorted(said)}, pytest собрал {count}"

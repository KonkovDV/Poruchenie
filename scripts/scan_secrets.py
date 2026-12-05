"""Поиск секретов в файлах репозитория до того, как они уйдут на GitHub.

    python scripts/scan_secrets.py             все файлы под контролем git
    python scripts/scan_secrets.py --staged    только то, что сейчас в индексе (для pre-commit)
    python scripts/scan_secrets.py --history   все добавленные строки всей истории git

В режиме --staged читается содержимое индекса (`git show :путь`), а не рабочей копии: в коммит
уходит именно индекс, и секрет, убранный из файла, но оставшийся в индексе, должен быть найден.

Строку с опубликованным тестовым вектором (RFC, W3C) можно пометить комментарием
`secret-scan: allow` — сканер её пропустит. Код выхода: 0 — чисто, 1 — найдено.
"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

ALLOW_MARK = "secret-scan: allow"

PATTERNS: dict[str, re.Pattern[str]] = {
    "закрытый ключ": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"),
    "токен GitHub": re.compile(
        r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"
    ),
    "ключ AWS": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "ключ OpenAI-совместимого API": re.compile(r"\bsk-[A-Za-z0-9_-]{32,}\b"),
    "токен бота Telegram": re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}\b"),
    "заголовок Bearer с токеном": re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]{32,}=*"),
    # Секретный ключ магазина ЮKassa: live_… или test_… — длинная строка с заглавными и цифрами.
    "секретный ключ ЮKassa": re.compile(
        r"\b(?:live|test)_(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{40,}\b"
    ),
    "токен JWT": re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    "секрет в присваивании": re.compile(
        r"(?i)\b(?:token|secret|password|api_key|apikey)\b\s*[:=]\s*['\"][^'\"\s]{16,}['\"]"
    ),
}

FORBIDDEN_FILES = re.compile(r"(^|/)(\.env(\..+)?|.+\.(db|sqlite3|pem|key))$")


def tracked_files(staged: bool) -> list[str]:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git не найден")
    args = [git, "diff", "--cached", "--name-only", "--diff-filter=ACM"] if staged else [git, "ls-files"]
    out = subprocess.run(args, check=True, capture_output=True, text=True).stdout  # noqa: S603 — фиксированные аргументы
    return [line for line in out.splitlines() if line]


def scan_text(path: str, text: str) -> list[str]:
    findings: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if ALLOW_MARK in line:
            continue
        findings.extend(f"{path}:{number}: {kind}" for kind, rx in PATTERNS.items() if rx.search(line))
    return findings


def _git(*args: str) -> bytes:
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git не найден")
    return subprocess.run([git, *args], check=True, capture_output=True).stdout  # noqa: S603 — фиксированные аргументы


def _working_copy(path: str) -> bytes | None:
    file = Path(path)
    return file.read_bytes() if file.is_file() else None


def _index(path: str) -> bytes | None:
    try:
        return _git("show", f":{path}")
    except subprocess.CalledProcessError:
        return None


def scan(paths: list[str], read: Callable[[str], bytes | None] = _working_copy) -> list[str]:
    findings: list[str] = []
    for path in paths:
        if FORBIDDEN_FILES.search(path) and not path.endswith(".env.example"):
            findings.append(f"{path}: такой файл не должен попадать в репозиторий")
            continue
        raw = read(path)
        if raw is None:
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue  # двоичные файлы не проверяем
        findings.extend(scan_text(path, text))
    return findings


def scan_history() -> list[str]:
    """Добавленные строки всех коммитов: секрет, удалённый потом, в истории всё равно виден."""
    log = _git("log", "-p", "--all", "--no-color", "--format=commit %H").decode("utf-8", "replace")
    findings: list[str] = []
    commit, path = "", ""
    for raw in log.splitlines():
        if raw.startswith("commit "):
            commit = raw.removeprefix("commit ")[:9]
        elif raw.startswith("+++ "):
            path = raw.removeprefix("+++ ").removeprefix("b/")
            if FORBIDDEN_FILES.search(path) and not path.endswith(".env.example"):
                findings.append(f"{commit}:{path}: такой файл не должен попадать в репозиторий")
        elif raw.startswith("+"):
            findings.extend(f"{commit}:{found}" for found in scan_text(path, raw[1:]))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--staged", action="store_true", help="проверять только индекс")
    parser.add_argument("--history", action="store_true", help="проверить добавленные строки всей истории")
    args = parser.parse_args(argv)
    if args.history:
        findings = scan_history()
    elif args.staged:
        findings = scan(tracked_files(staged=True), _index)
    else:
        findings = scan(tracked_files(staged=False))
    for finding in findings:
        print(f"СЕКРЕТ? {finding}")
    if findings:
        print("Коммит остановлен. Уберите секрет, а если он уже ушёл — перевыпустите его.")
        return 1
    print("Секретов не найдено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

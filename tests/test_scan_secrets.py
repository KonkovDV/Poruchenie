import os
import shutil
import subprocess
from pathlib import Path

import pytest
from scan_secrets import ALLOW_MARK, main, scan_text

# Склеены из частей, чтобы сам этот файл не ловился сканером.
FAKE_GITHUB = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FAKE_BOT = "123456789:" + "AA" + "x" * 33
FAKE_YOOKASSA = "live_" + "Fk9" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dE3fG5hJ7kL9"
FAKE_JWT = ".".join(
    [
        "eyJ" + "hbGciOiJIUzI1NiJ9",
        "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0",
        "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    ]
)


@pytest.mark.parametrize(
    "line",
    [
        "-----BEGIN PRIVATE KEY-----",  # secret-scan: allow — проверка сканера
        f"token = '{FAKE_GITHUB}'",
        f"TELEGRAM={FAKE_BOT}",
        "Authorization: Bearer " + "q" * 40,
        "api_key: 'abcdefghijklmnopqrstuvwxyz'",  # secret-scan: allow — проверка сканера
        f"YOOKASSA_SECRET_KEY={FAKE_YOOKASSA}",
        f"curl -u 123456:{FAKE_YOOKASSA} https://api.yookassa.ru/v3/payments",
        f"Cookie: session={FAKE_JWT}",
    ],
)
def test_secrets_are_found(line: str) -> None:
    assert scan_text("f.py", line)


@pytest.mark.parametrize(
    "line",
    [
        "token = os.environ['POR_MCP_TOKEN']",
        "Authorization: Bearer <токен из окружения>",
        "password = ''",
        f"vector = '{FAKE_GITHUB}'  # {ALLOW_MARK} — опубликованный тестовый вектор",
        # Имена тестов начинаются с test_ и бывают длинными — это не ключ ЮKassa.
        "def test_token_is_never_sent_to_a_foreign_host_even_through_userinfo_tricks() -> None:",
        "def test_live_llm_run_is_recorded_in_docs_with_model_and_date() -> None:",
    ],
)
def test_clean_lines_pass(line: str) -> None:
    assert scan_text("f.py", line) == []


def test_finding_names_file_and_line() -> None:
    key_header = "-----BEGIN " + "PRIVATE KEY-----"
    assert scan_text("cfg.yaml", f"a: 1\n{key_header}") == ["cfg.yaml:2: закрытый ключ"]


def _git(repo: Path, *args: str) -> None:
    git = shutil.which("git")
    assert git is not None
    command = [git, "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args]
    subprocess.run(command, check=True, capture_output=True)  # noqa: S603 — фиксированные аргументы


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if shutil.which("git") is None:
        pytest.skip("нет git")
    # Из хука pre-commit git передаёт GIT_DIR и GIT_INDEX_FILE: без чистки тест писал бы
    # в индекс настоящего репозитория, а не во временный.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "scan@example.invalid")
    _git(tmp_path, "config", "user.name", "scan")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_staged_mode_reads_the_index_not_the_working_copy(repo: Path) -> None:
    config = repo / "cfg.py"
    config.write_text(f"token = '{FAKE_GITHUB}'\n", encoding="utf-8")
    _git(repo, "add", "cfg.py")
    # В файле секрета уже нет, а в индексе — есть: в коммит уйдёт индекс.
    config.write_text("token = os.environ['POR_MCP_TOKEN']\n", encoding="utf-8")
    assert main(["--staged"]) == 1


def test_history_mode_finds_a_secret_removed_later(repo: Path) -> None:
    config = repo / "cfg.py"
    config.write_text(f"token = '{FAKE_GITHUB}'\n", encoding="utf-8")
    _git(repo, "add", "cfg.py")
    _git(repo, "commit", "-qm", "секрет")
    config.write_text("token = os.environ['POR_MCP_TOKEN']\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "убрали")
    assert main([]) == 0  # в текущих файлах секрета нет
    assert main(["--history"]) == 1  # а в истории он остался — ключ надо перевыпускать


def test_history_mode_flags_a_forbidden_file(repo: Path) -> None:
    (repo / ".env").write_text("X=1\n", encoding="utf-8")
    _git(repo, "add", ".env")
    _git(repo, "commit", "-qm", "env")
    _git(repo, "rm", "-q", ".env")
    _git(repo, "commit", "-qm", "rm env")
    assert main(["--history"]) == 1

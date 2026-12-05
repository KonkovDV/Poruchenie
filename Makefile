PY ?= python3

.PHONY: check lint fmt types test secrets secrets-history audit hooks

## Всё, что должно быть зелёным перед коммитом
check: lint types test secrets

lint:
	$(PY) -m ruff check .
	$(PY) -m ruff format --check .

fmt:
	$(PY) -m ruff format .
	$(PY) -m ruff check --fix .

types:
	$(PY) -m mypy poruchenie scripts

test:
	$(PY) -m pytest

secrets:
	$(PY) scripts/scan_secrets.py

## Секреты во всей истории git: удалённый из файла ключ в истории всё равно виден
secrets-history:
	$(PY) scripts/scan_secrets.py --history

## Известные уязвимости в установленных зависимостях (нужен pip-audit и доступ к PyPI)
audit:
	$(PY) -m pip_audit

## Включить git-хуки в этой копии репозитория
hooks:
	git config core.hooksPath .githooks

PY ?= python3

.PHONY: check lint fmt types test cov lock secrets secrets-history audit hooks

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

## Тесты с покрытием ветвей: ниже порога из pyproject.toml — провал (так проверяет CI)
cov:
	$(PY) -m pytest --cov --cov-report=term

## Пересобрать requirements/*.lock с хешами после правки зависимостей в pyproject.toml (нужен uv)
lock:
	uv pip compile pyproject.toml --universal --python-version 3.12 --generate-hashes -o requirements/runtime.lock
	uv pip compile pyproject.toml --extra dev --universal --python-version 3.12 --generate-hashes -o requirements/dev.lock
	uv pip compile requirements/build.in --universal --python-version 3.12 --generate-hashes -o requirements/build.lock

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

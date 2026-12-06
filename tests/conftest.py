"""Общие правила прогона: пропущенный тест — провал, а не зелёная галочка.

Документы ссылаются на тесты как на доказательства (`test_docs.py`). Тест, пропущенный из-за
отсутствующей зависимости или условия `skipif`, такого доказательства не даёт, а прогон остаётся
зелёным. Поэтому любой пропуск роняет прогон; осознанный пропуск — только явным `-o allow_skips=true`.
"""

from __future__ import annotations

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addini("allow_skips", "не считать пропущенные тесты провалом", type="bool", default=False)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is None or exitstatus != pytest.ExitCode.OK or session.config.getini("allow_skips"):
        return
    skipped = [report.nodeid for report in reporter.stats.get("skipped", [])]
    if skipped:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
        reporter.write_line(f"Пропущено тестов: {len(skipped)} — это не доказательство: {skipped[:5]}")

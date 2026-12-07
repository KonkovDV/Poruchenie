from pathlib import Path

import pytest

from poruchenie.__main__ import main

SHOPS = Path(__file__).resolve().parents[1] / "data" / "shops"


def test_check_shop_reports_trial_order(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("POR_MCP_TOKEN_FLOWERS", raising=False)
    assert main(["check-shop", str(SHOPS / "flowers")]) == 0
    out = capsys.readouterr().out
    assert "настройка в порядке" in out
    assert "токен в переменной POR_MCP_TOKEN_FLOWERS — не задана" in out
    assert "модель: cloud.ru" in out
    assert "дневной лимит 300\u00a0₽" in out
    assert "сходится" in out
    assert "промокоды: ПЕРВЫЙ10 (один раз на покупателя)" in out
    assert "субаккаунт (gateway_id): не задан" in out and "приветствие: «Здравствуйте! Я бот-продавец" in out
    assert "состав: указан у всех 10 поз. — «без лилий» бот сверяет с ним" in out


def test_check_shop_never_prints_token(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "not-a-real-value-" + "1234"
    monkeypatch.setenv("POR_MCP_TOKEN_FLOWERS", marker)
    assert main(["check-shop", str(SHOPS / "flowers")]) == 0
    out = capsys.readouterr().out
    assert "— задана" in out
    assert marker not in out


def test_check_shop_lists_problems(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shop = tmp_path / "broken"
    shop.mkdir()
    source = (SHOPS / "flowers" / "shop.yaml").read_text(encoding="utf-8")
    (shop / "shop.yaml").write_text(
        source.replace("max_qty_per_item: 10", "max_qty_per_item: 500"), encoding="utf-8"
    )
    (shop / "catalog.csv").write_text(
        (SHOPS / "flowers" / "catalog.csv").read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert main(["check-shop", str(shop)]) == 1
    out = capsys.readouterr().out
    assert "нужно исправить" in out


def test_check_shop_names_a_broken_model_section(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    shop = tmp_path / "broken-llm"
    shop.mkdir()
    source = (SHOPS / "flowers" / "shop.yaml").read_text(encoding="utf-8")
    (shop / "shop.yaml").write_text(source.replace('daily_rub: "300.00"', 'daily_rub: "0"'), encoding="utf-8")
    (shop / "catalog.csv").write_text(
        (SHOPS / "flowers" / "catalog.csv").read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert main(["check-shop", str(shop)]) == 1
    assert "llm.daily_rub" in capsys.readouterr().out


def test_check_shop_shows_refund_approval_and_daily_caps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["check-shop", str(SHOPS / "flowers")]) == 0
    out = capsys.readouterr().out
    assert "с 10\u00a0000\u00a0₽ по заказу — двое; одобрение — 15 мин и на один возврат" in out
    assert (
        "потолки возвратов агента за день: 10 шт. и 30\u00a0000\u00a0₽ на магазин, 3 шт. на покупателя" in out
    )
    assert "(платформа 100 шт., 300\u00a0000\u00a0₽, 10 шт.); сверх — только в кабинете ЮKassa" in out
    shop = tmp_path / "loose-refunds"
    shop.mkdir()
    source = (SHOPS / "flowers" / "shop.yaml").read_text(encoding="utf-8")
    (shop / "shop.yaml").write_text(source.replace("daily_count: 10 ", "daily_count: 500 "), encoding="utf-8")
    (shop / "catalog.csv").write_text(
        (SHOPS / "flowers" / "catalog.csv").read_text(encoding="utf-8"), encoding="utf-8"
    )
    assert main(["check-shop", str(shop)]) == 1
    assert "policy.refund.daily_count: нужно число от 1 до 100, а не 500" in capsys.readouterr().out


def test_both_demo_shops_pass() -> None:
    assert main(["check-shop", str(SHOPS / "flowers"), str(SHOPS / "bakery")]) == 0


def test_demo_keeps_a_file_journal_and_its_anchor_catches_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3

    monkeypatch.setenv("POR_JOURNAL_KEY", "ab" * 32)
    path = tmp_path / "journal.db"
    assert main(["demo", "--journal", str(path)]) == 0
    anchor = capsys.readouterr().out.split("Отпечаток журнала: ")[1].split(".")[0]
    assert main(["journal", "verify", str(path), "--anchor", anchor]) == 0
    db = sqlite3.connect(path)
    db.execute("DELETE FROM journal WHERE seq = (SELECT MAX(seq) FROM journal)")
    db.commit()
    db.close()
    assert main(["journal", "verify", str(path)]) == 0  # без отпечатка обрезку не видно
    assert main(["journal", "verify", str(path), "--anchor", anchor]) == 1
    assert "журнал обрезан" in capsys.readouterr().out


def test_file_journal_needs_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("POR_JOURNAL_KEY", raising=False)
    assert main(["demo", "--journal", str(tmp_path / "journal.db")]) == 2
    assert "POR_JOURNAL_KEY" in capsys.readouterr().out


@pytest.mark.parametrize(
    "command", [["demo"], ["dialog"], ["chaos", "--orders", "1"], ["owner-report"], ["probe"]]
)
def test_commands_without_the_data_folder_say_where_to_run_them(
    command: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Колесо пакета не несёт data/: вместо трассировки — где запускать демо.
    monkeypatch.setattr("poruchenie.__main__.DEMO_SHOP", tmp_path / "missing")
    assert main(command) == 2
    assert "pip install -e ." in capsys.readouterr().out

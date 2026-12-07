from datetime import time
from decimal import Decimal
from pathlib import Path

import pytest

from poruchenie.shop import (
    DEFAULT_MCP_URL,
    PLATFORM,
    ShopConfigError,
    inn_ok,
    load_shop,
    load_shops,
    mcp_url_problem,
    ogrn_ok,
    token_env_for,
)

SHOPS = Path(__file__).resolve().parents[1] / "data" / "shops"


def write_shop(tmp_path: Path, yaml_text: str, csv_text: str) -> Path:
    (tmp_path / "shop.yaml").write_text(yaml_text, encoding="utf-8")
    (tmp_path / "catalog.csv").write_text(csv_text, encoding="utf-8")
    return tmp_path


GOOD_YAML = """
id: test-shop
name: Тест
seller: {name: ИП Тест, tax_system_code: 2}
delivery: {price: "300.00", free_from: "3000.00", vat_code: 1}
policy:
  promos: [{code: test5, percent: 5}]
mcp: {token_env: POR_MCP_TOKEN_TEST_SHOP}
"""
GOOD_CSV = "sku,title,price,kind,vat_code,stock,tags,description\nitem-1,Товар,100.00,commodity,1,5,a,b\n"


def test_demo_shops_load() -> None:
    shops = load_shops(SHOPS)
    assert set(shops) == {"flowers", "bakery"}
    flowers = shops["flowers"]
    peony = flowers.product("peony-7")
    assert peony is not None
    assert peony.price == Decimal("2990.00")
    assert flowers.product("card-text") is not None
    assert flowers.catalog["card-text"].stock is None
    assert flowers.policy.promos["ПЕРВЫЙ10"].percent == Decimal(10)
    assert flowers.policy.promos["ПЕРВЫЙ10"].once  # «на первый заказ» — один раз на покупателя
    assert flowers.mcp.url == "https://mcp.yookassa.ru"


def test_good_minimal_shop_and_defaults(tmp_path: Path) -> None:
    shop = load_shop(write_shop(tmp_path, GOOD_YAML, GOOD_CSV))
    assert shop.policy.promos["TEST5"].percent == Decimal(5)
    assert shop.policy.reminder_after_minutes == 30
    assert shop.policy.in_quiet_hours(time(23, 30))
    assert shop.policy.in_quiet_hours(time(8, 59))
    assert not shop.policy.in_quiet_hours(time(9, 0))


def test_promo_once_is_a_yes_or_no(tmp_path: Path) -> None:
    assert not load_shop(write_shop(tmp_path, GOOD_YAML, GOOD_CSV)).policy.promos["TEST5"].once
    vague = GOOD_YAML.replace("percent: 5}", 'percent: 5, once: "да"}')
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, vague, GOOD_CSV))
    assert "policy.promos[0].once" in " | ".join(err.value.problems)


def test_all_problems_are_reported_at_once(tmp_path: Path) -> None:
    bad_csv = (
        "sku,title,price,kind,vat_code,stock,tags,description\n"
        "Bad SKU,Товар,100,commodity,1,,,\n"
        "ok-1,Товар,12,5,commodity,1,,,\n"
        "ok-2,,100.00,gift,99,,,\n"
        "ok-2,Дубль,100.00,commodity,1,,,\n"
    )
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, GOOD_YAML, bad_csv))
    text = " | ".join(err.value.problems)
    assert "строка 2: артикул «Bad SKU»" in text
    assert "строка 3" in text
    assert "строка 4: вид «gift»" in text
    assert "нет названия" in text
    assert "код ставки" in text or "нужно число от 1 до 12" in text
    assert "строка 5: артикул «ok-2» уже есть выше" in text


def test_policy_can_only_tighten_platform_limits(tmp_path: Path) -> None:
    loose = GOOD_YAML.replace(
        "policy:\n",
        f'policy:\n  max_qty_per_item: {PLATFORM.max_qty_per_item + 1}\n  max_order_total: "500000.00"\n'
        '  price_floor_ratio: "0.10"\n  reminder_after_minutes: 70\n',
    )
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, loose, GOOD_CSV))
    text = " | ".join(err.value.problems)
    for field in ("max_qty_per_item", "max_order_total", "price_floor_ratio", "reminder_after_minutes"):
        assert field in text


def test_token_must_not_live_in_config(tmp_path: Path) -> None:
    leaky = GOOD_YAML.replace(
        "mcp: {token_env: POR_MCP_TOKEN_TEST_SHOP}", "mcp: {token_env: POR_MCP_TOKEN_TEST_SHOP, token: abc}"
    )
    with pytest.raises(ShopConfigError, match="токен в файле хранить нельзя"):
        load_shop(write_shop(tmp_path, leaky, GOOD_CSV))


def test_only_yookassa_mcp_hosts(tmp_path: Path) -> None:
    evil = GOOD_YAML.replace(
        "mcp: {token_env: POR_MCP_TOKEN_TEST_SHOP}",
        "mcp: {token_env: POR_MCP_TOKEN_TEST_SHOP, url: 'https://evil.example/mcp'}",
    )
    with pytest.raises(ShopConfigError, match=r"mcp\.url"):
        load_shop(write_shop(tmp_path, evil, GOOD_CSV))


def test_catalog_outside_shop_folder_is_refused(tmp_path: Path) -> None:
    shop_dir = tmp_path / "shop"
    shop_dir.mkdir()
    (tmp_path / "other.csv").write_text(GOOD_CSV, encoding="utf-8")
    (shop_dir / "shop.yaml").write_text(GOOD_YAML + "catalog: ../other.csv\n", encoding="utf-8")
    with pytest.raises(ShopConfigError, match="в папке магазина"):
        load_shop(shop_dir)


def test_composition_column_is_optional_and_empty_means_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Состав — по желанию: без столбца или с пустой клеткой он не указан (None), а не «ничего нет».

    Пустой состав check-shop называет поимённо: на «без лилий» бот такие позиции не предлагает.
    """
    from poruchenie.__main__ import main

    assert load_shop(write_shop(tmp_path, GOOD_YAML, GOOD_CSV)).catalog["item-1"].composition is None
    csv_text = (
        "sku,title,price,kind,vat_code,stock,tags,description,composition\n"
        'item-1,Товар,100.00,commodity,1,5,a,b," Пионы ,  эвкалипт "\n'
        "item-2,Другой,100.00,commodity,1,5,a,b,\n"
    )
    shop = load_shop(write_shop(tmp_path, GOOD_YAML, csv_text))
    assert shop.catalog["item-1"].composition == ("пионы", "эвкалипт")
    assert shop.catalog["item-2"].composition is None
    assert main(["check-shop", str(tmp_path)]) == 0
    assert "состав: не указан у 1 из 2 поз. («Другой»)" in capsys.readouterr().out


def test_missing_columns_are_named(tmp_path: Path) -> None:
    with pytest.raises(ShopConfigError, match="нет столбцов price"):
        load_shop(write_shop(tmp_path, GOOD_YAML, "sku,title\nitem,Товар\n"))


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.yookassa.ru.evil.example/mcp",
        "https://mcp.yookassa.ru@evil.example/mcp",
        "https://mcp.yookassa.ru:8443@evil.example/x",
        "https://mcp.yookassa.ru:8443/mcp",
        "http://mcp.yookassa.ru/mcp",
        "https://mcp.yookassa.ru/mcp?redirect=https://evil.example",
        "https://mcp.yookassa.ru/a/b",
        "https://mcp.yookassa.ru/../evil",
        "https://mcp.yookassa.ru/%2e%2e",
        "https://evil.example/mcp.yookassa.ru",
    ],
)
def test_mcp_url_is_checked_by_parsed_host_not_prefix(tmp_path: Path, url: str) -> None:
    evil = GOOD_YAML.replace(
        "mcp: {token_env: POR_MCP_TOKEN_TEST_SHOP}",
        f"mcp: {{token_env: POR_MCP_TOKEN_TEST_SHOP, url: '{url}'}}",
    )
    with pytest.raises(ShopConfigError, match=r"mcp\.url"):
        load_shop(write_shop(tmp_path, evil, GOOD_CSV))


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.yookassa.ru",
        "https://mcp.yookassa.ru/",
        "https://mcp.yookassa.ru/test-shop",
        DEFAULT_MCP_URL,
    ],
)
def test_official_mcp_urls_pass(url: str) -> None:
    assert mcp_url_problem(url) is None


def test_token_env_is_bound_to_the_shop(tmp_path: Path) -> None:
    foreign = GOOD_YAML.replace("POR_MCP_TOKEN_TEST_SHOP", "POR_MCP_TOKEN_FLOWERS")
    with pytest.raises(ShopConfigError, match="POR_MCP_TOKEN_TEST_SHOP"):
        load_shop(write_shop(tmp_path, foreign, GOOD_CSV))
    assert token_env_for("test-shop") == "POR_MCP_TOKEN_TEST_SHOP"


def test_seller_requisites_and_terms_reach_the_buyer(tmp_path: Path) -> None:
    flowers = load_shop(SHOPS / "flowers").seller
    assert flowers.missing() == []
    assert (
        flowers.requisites()
        == "ИП Садовая А. В., ОГРНИП 000000000000000, ИНН 000000000000, г. Москва, ул. Садовая, д. 1, "
        "hello@flowers.example"
    )
    assert (
        load_shop(SHOPS / "bakery")
        .seller.requisites()
        .startswith("ООО «Утро», ОГРН 0000000000000, ИНН 0000000000")
    )
    minimal = load_shop(write_shop(tmp_path, GOOD_YAML, GOOD_CSV)).seller
    assert minimal.requisites() == "ИП Тест"  # реквизиты не обязательны для загрузки, check-shop предупредит
    assert minimal.missing() == ["ogrn", "inn", "address", "contact", "terms_url", "privacy_url"]
    assert flowers.placeholders() == ["ogrn", "inn"]  # нули — заглушка: check-shop предупредит


def test_real_shaped_requisites_load() -> None:
    """Номера с верными контрольными цифрами проходят: и у организации, и у ИП."""
    assert ogrn_ok("1027700123450") and ogrn_ok("312774600123451")
    assert inn_ok("7701234560") and inn_ok("770123456703")


@pytest.mark.parametrize(
    ("seller", "problem"),
    [
        ('{ogrn: "12345", inn: "000000000000"}', "seller.ogrn: ОГРН — 13 цифр, ОГРНИП — 15 цифр"),
        ('{ogrn: "000000000000000", inn: "123"}', "seller.inn: ИНН — 10 цифр у организации, 12 у ИП"),
        ('{ogrn: "000000000000000", inn: "0000000000"}', "seller.inn: у организации ОГРН и ИНН из 10 цифр"),
        ('{ogrn: "1027700123451", inn: "7701234560"}', "seller.ogrn: контрольная цифра не сходится"),
        ('{ogrn: "312774600123452", inn: "770123456703"}', "seller.ogrn: контрольная цифра не сходится"),
        ('{ogrn: "1027700123450", inn: "7701234561"}', "seller.inn: контрольные цифры не сходятся"),
        ('{ogrn: "312774600123451", inn: "770123456704"}', "seller.inn: контрольные цифры не сходятся"),
        ('{terms_url: "http://shop.example/terms"}', "seller.terms_url: нужен адрес https"),
        (
            '{privacy_url: "https://user:pw@shop.example/p"}',
            "seller.privacy_url: в адресе не должно быть логина",
        ),
    ],
)
def test_bad_requisites_are_named(tmp_path: Path, seller: str, problem: str) -> None:
    fields = seller.strip("{}")
    text = GOOD_YAML.replace(
        "seller: {name: ИП Тест, tax_system_code: 2}", f"seller: {{name: ИП Тест, {fields}}}"
    )
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, text, GOOD_CSV))
    assert any(p.startswith(problem) for p in err.value.problems), err.value.problems


def test_refund_approval_and_daily_caps_have_sensible_defaults(tmp_path: Path) -> None:
    refund = load_shop(write_shop(tmp_path, GOOD_YAML, GOOD_CSV)).policy.refund
    assert (refund.approval_minutes, refund.daily_count, refund.daily_per_buyer) == (15, 10, 3)
    assert refund.daily_total == Decimal("30000.00")  # по умолчанию — потолок одного заказа
    flowers, bakery = (load_shop(SHOPS / name).policy.refund for name in ("flowers", "bakery"))
    assert (flowers.approval_minutes, flowers.daily_count, flowers.daily_per_buyer) == (15, 10, 3)
    assert (flowers.daily_total, bakery.daily_total, bakery.daily_count) == (
        Decimal("30000.00"),
        Decimal("15000.00"),
        20,
    )


def test_refund_caps_can_only_tighten_platform_limits(tmp_path: Path) -> None:
    minutes = PLATFORM.max_refund_approval_minutes + 1
    count, per_buyer = PLATFORM.max_daily_refunds + 1, PLATFORM.max_daily_refunds_per_buyer + 1
    loose = GOOD_YAML.replace(
        "policy:\n",
        f'policy:\n  refund: {{approval_minutes: {minutes}, daily_total: "300000.01", '
        f"daily_count: {count}, daily_per_buyer: {per_buyer}}}\n",
    )
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, loose, GOOD_CSV))
    text = " | ".join(err.value.problems)
    assert "policy.refund.approval_minutes: нужно число от 1 до 60" in text
    assert "policy.refund.daily_total: больше потолка платформы 300000.00" in text
    assert "policy.refund.daily_count: нужно число от 1 до 100" in text
    assert "policy.refund.daily_per_buyer: нужно число от 1 до 10" in text


@pytest.mark.parametrize(
    ("refund", "problem"),
    [
        ("{daily_count: 2, daily_per_buyer: 3}", "policy.refund.daily_per_buyer: не больше daily_count (2)"),
        ('{daily_total: "0"}', "policy.refund.daily_total:"),
        ("{approval_minutes: 0}", "policy.refund.approval_minutes: нужно число от 1 до 60"),
        ("{daily_count: много}", "policy.refund.daily_count: нужно целое число"),
    ],
)
def test_bad_refund_caps_are_named(tmp_path: Path, refund: str, problem: str) -> None:
    text = GOOD_YAML.replace("policy:\n", f"policy:\n  refund: {refund}\n")
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, text, GOOD_CSV))
    assert any(p.startswith(problem) for p in err.value.problems), err.value.problems


@pytest.mark.parametrize(
    ("old", "new", "problem"),
    [
        ("tax_system_code: 2}", "tax_system_code: 4}", "seller.tax_system_code: 4 — ЕНВД"),
        (", tax_system_code: 2}", "}", "seller.tax_system_code: укажите систему налогообложения"),
        ("vat_code: 1}", "vat_code: 12}", "delivery.vat_code: код 12 — расчётная ставка"),
        ("vat_code: 1}", "vat_code: 4}", "delivery.vat_code: код 4 — НДС 20%"),
        (", vat_code: 1}", "}", "delivery.vat_code: укажите код ставки НДС"),
    ],
)
def test_tax_system_and_vat_rate_are_explicit_and_current(
    tmp_path: Path, old: str, new: str, problem: str
) -> None:
    text = GOOD_YAML.replace(old, new)
    assert text != GOOD_YAML
    with pytest.raises(ShopConfigError) as err:
        load_shop(write_shop(tmp_path, text, GOOD_CSV))
    assert any(p.startswith(problem) for p in err.value.problems), err.value.problems

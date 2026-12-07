"""Магазин как данные: каталог, доставка, правила и подключение к кассе ЮKassa (MCP и API).

Новый магазин подключается файлами, а не программистом: `shop.yaml` с правилами и каталог
в CSV. Ошибки конфигурации собираются все сразу, с файлом и строкой, — владелец видит
список того, что исправить. Правила магазина могут только ужесточать потолки платформы.
"""

from __future__ import annotations

import csv
import re
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import yaml

from poruchenie.jargon import Jargon, catalog_words
from poruchenie.jargon import build as build_jargon
from poruchenie.money import MoneyError, parse_amount

Kind = Literal["commodity", "service"]
KINDS: tuple[Kind, ...] = ("commodity", "service")
# Коды ставок НДС из справочника ЮKassa для чека (vat_code).
VAT_CODES = frozenset(range(1, 13))
# Расчётные ставки 10/110, 20/120, 5/105, 7/107, 22/122: их ставит сам чек предоплаты, в каталоге — обычная.
CALCULATED_VAT = frozenset({5, 6, 9, 10, 12})
# Системы налогообложения для чека: 4 — ЕНВД, отменён с 2021 года, чек с ним не пробить.
TAX_SYSTEMS = {1: "ОСН", 2: "УСН «доходы»", 3: "УСН «доходы минус расходы»", 5: "ЕСХН", 6: "патент"}
SKU_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,47}$")
SHOP_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
# Боевой сервер: семь инструментов, без create_refund и get_receipts.
DEFAULT_MCP_URL = "https://mcp.yookassa.ru"
MCP_HOST = "mcp.yookassa.ru"
# Путь — пусто, «/» или одно слово: тестовый адрес сервера ЮKassa выдаёт магазину сама.
MCP_PATH_RE = re.compile(r"(?:/[a-z0-9-]{1,32})?/?")
# API ЮKassa: на боевом пути через него идут платёж с чеком, возврат и чеки.
API_URL = "https://api.yookassa.ru/v3"
API_HOST = "api.yookassa.ru"
API_SHOP_RE = re.compile(r"[1-9][0-9]{3,11}")  # shopId из личного кабинета ЮKassa
# Bot API Telegram: токен бота уходит только на этот хост, адрес в shop.yaml не настраивается.
TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_KEYS = frozenset({"token_env", "staff_chat_id"})
CHAT_ID_RE = re.compile(r"-?[1-9][0-9]{0,15}")  # id чата Telegram: у групп отрицательный
CATALOG_COLUMNS = ("sku", "title", "price", "kind", "vat_code", "stock", "tags", "description", "composition")


def token_env_for(shop_id: str) -> str:
    """Имя переменной с токеном MCP магазина: POR_MCP_TOKEN_ и id магазина, flowers → …_FLOWERS."""
    return "POR_MCP_TOKEN_" + shop_id.upper().replace("-", "_")


def api_key_env_for(shop_id: str) -> str:
    """Имя переменной с секретным ключом API ЮKassa: POR_API_KEY_ и id магазина."""
    return "POR_API_KEY_" + shop_id.upper().replace("-", "_")


def telegram_token_env_for(shop_id: str) -> str:
    """Имя переменной с токеном бота Telegram: POR_TG_TOKEN_ и id магазина."""
    return "POR_TG_TOKEN_" + shop_id.upper().replace("-", "_")


OGRN_DIGITS = 13
OGRNIP_DIGITS = 15
INN10_WEIGHTS = (2, 4, 10, 3, 5, 9, 4, 6, 8)
INN12_WEIGHTS = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)  # без первого веса — для 11-й цифры
INN_DIGITS = {OGRN_DIGITS: 10, OGRNIP_DIGITS: 12}  # у организации ИНН из 10 цифр, у ИП — из 12


def return_url_problem(url: str) -> str | None:
    """Почему адрес возврата после оплаты не годится; None — годится: https, хост, без логина."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "адрес не разбирается"
    if parts.scheme != "https" or not parts.hostname:
        return "нужен адрес https, например https://t.me/имя_бота"
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return "в адресе не должно быть логина и пароля"
    if len(url) > 2048 or any(ch.isspace() for ch in url):  # noqa: PLR2004 — предел длины адреса у ЮKassa
        return "адрес длиннее 2048 знаков или с пробелами"
    return None


def mcp_url_problem(url: str) -> str | None:
    """Почему адрес не годится для токена MCP ЮKassa; None — годится.

    Сравнивается разобранный хост, а не начало строки: `https://mcp.yookassa.ru.evil.example`
    и `https://mcp.yookassa.ru@evil.example` начинаются «правильно», но токен ушёл бы чужому
    серверу. Допустим ровно хост `mcp.yookassa.ru` по https, без логина, порта, запроса и якоря;
    путь — корень или одно слово (так устроен тестовый адрес, который выдаёт ЮKassa).
    """
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "адрес не разбирается"
    login = parts.username is not None or parts.password is not None or "@" in parts.netloc
    checks = (
        (parts.scheme != "https", "только https"),
        (login, "в адресе не должно быть логина и пароля"),
        (parts.hostname != MCP_HOST, f"хост должен быть ровно {MCP_HOST}, а не {parts.hostname or 'пусто'}"),
        (port is not None, "порт указывать нельзя"),
        (
            not MCP_PATH_RE.fullmatch(parts.path) or bool(parts.query) or bool(parts.fragment),
            "путь — / или одно слово из латиницы, цифр и дефиса, без параметров",
        ),
    )
    return next((why for bad, why in checks if bad), None)


@dataclass(frozen=True)
class PlatformLimits:
    """Потолки платформы. Магазин может их только ужесточить (правило P10)."""

    max_qty_per_item: int = 20
    max_order_total: Decimal = Decimal("100000.00")
    min_price_floor_ratio: Decimal = Decimal("0.50")
    max_promo_percent: Decimal = Decimal(50)
    min_reminder_minutes: int = 10
    max_reminder_minutes: int = 55  # неоплаченный платёж сервер отменяет примерно через 62 минуты
    max_refund_approval_minutes: int = 60  # одобрение возврата живёт не дольше часа
    max_daily_refund_total: Decimal = Decimal("300000.00")  # возвраты агента за день магазина, рублей
    max_daily_refunds: int = 100  # возвратов агента за день магазина, штук
    max_daily_refunds_per_buyer: int = 10  # возвратов агента одному покупателю за день


PLATFORM = PlatformLimits()


class ShopConfigError(ValueError):
    """Конфигурация магазина не прошла проверку; `problems` — что исправить, по пунктам."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("конфигурация магазина: " + "; ".join(problems))


@dataclass(frozen=True)
class Product:
    sku: str
    title: str
    price: Decimal
    kind: Kind
    vat_code: int
    stock: int | None  # None — без учёта остатков
    tags: tuple[str, ...] = ()
    description: str = ""
    # Состав через запятую: «пионы, эвкалипт», «мука пшеничная, глютен, молоко». None — не указан:
    # на «без лилий» по такой позиции бот ничего не обещает (`nlu.exclude`).
    composition: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Delivery:
    title: str
    price: Decimal
    free_from: Decimal | None
    vat_code: int


@dataclass(frozen=True)
class Promo:
    code: str
    percent: Decimal
    once: bool = False  # один раз на покупателя: после оплаченного заказа с ним скидки нет


@dataclass(frozen=True)
class RefundPolicy:
    """Правила возврата из `policy.refund`. Суточные потолки — на возвраты агента, не кабинета ЮKassa."""

    days: int
    second_approver_from: Decimal  # с этой суммы возврат подтверждают двое
    approval_minutes: int = 15  # одобрение возврата годится столько минут и на один возврат
    daily_total: Decimal = Decimal("30000.00")  # за день магазина агент возвращает не больше этой суммы
    daily_count: int = 10  # и не больше стольких возвратов
    daily_per_buyer: int = 3  # одному покупателю — не больше стольких возвратов за день


@dataclass(frozen=True)
class Policy:
    max_qty_per_item: int
    max_order_total: Decimal
    price_floor_ratio: Decimal
    promos: Mapping[str, Promo]
    refund: RefundPolicy
    quiet_start: time
    quiet_end: time
    reminder_after_minutes: int

    def in_quiet_hours(self, moment: time) -> bool:
        if self.quiet_start <= self.quiet_end:
            return self.quiet_start <= moment < self.quiet_end
        return moment >= self.quiet_start or moment < self.quiet_end


@dataclass(frozen=True)
class Seller:
    """Продавец. Реквизиты и условия покупатель видит на карточке до оплаты (ст. 26.1 ЗоЗПП)."""

    name: str
    tax_system_code: int  # система налогообложения для чека (1–6 по справочнику ЮKassa)
    ogrn: str = ""  # ОГРН организации (13 цифр) или ОГРНИП (15 цифр)
    inn: str = ""  # ИНН: 10 цифр у организации, 12 у ИП
    address: str = ""  # адрес места нахождения
    terms_url: str = ""  # условия: доставка, оплата, возврат и обмен
    privacy_url: str = ""  # политика обработки персональных данных (152-ФЗ, ст. 18.1)
    contact: str = ""  # телефон или почта для вопросов и претензий покупателя

    def requisites(self) -> str:
        """«ИП Садовая А. В., ОГРНИП …, ИНН …, адрес, контакт» — что есть; пустое не пишется."""
        kind = "ОГРНИП" if len(self.ogrn) == OGRNIP_DIGITS else "ОГРН"
        parts = [
            self.name,
            f"{kind} {self.ogrn}" if self.ogrn else "",
            f"ИНН {self.inn}" if self.inn else "",
            self.address,
            self.contact,
        ]
        return ", ".join(part for part in parts if part)

    def placeholders(self) -> list[str]:
        """Реквизиты из одних нулей — заглушка демо-магазина: контрольные цифры у нулей сходятся."""
        return [
            name for name, value in (("ogrn", self.ogrn), ("inn", self.inn)) if value and not value.strip("0")
        ]

    def missing(self) -> list[str]:
        """Чего не хватает покупателю до оплаты: названия полей `seller` в shop.yaml."""
        fields = {
            "ogrn": self.ogrn,
            "inn": self.inn,
            "address": self.address,
            "contact": self.contact,
            "terms_url": self.terms_url,
            "privacy_url": self.privacy_url,
        }
        return [name for name, value in fields.items() if not value]


@dataclass(frozen=True)
class McpSettings:
    url: str
    token_env: str  # имя переменной окружения; сам токен в конфигурации не хранится
    gateway_id: str | None = None


@dataclass(frozen=True)
class ApiSettings:
    """API ЮKassa магазина. Секретный ключ — только в переменной окружения `key_env`."""

    shop_id: str  # shopId из личного кабинета — не секрет
    key_env: str
    return_url: str  # куда ЮKassa вернёт покупателя после оплаты: обычно ссылка на чат
    url: str = API_URL


@dataclass(frozen=True)
class TelegramSettings:
    """Бот магазина в Telegram. Токен — только в переменной окружения `token_env`."""

    token_env: str
    staff_chat_id: int | None = None  # чат сотрудников: «позовите человека», тревоги оплаты, /resume


@dataclass(frozen=True)
class Shop:
    id: str
    name: str
    utc_offset_hours: int
    seller: Seller
    catalog: Mapping[str, Product]
    delivery: Delivery
    policy: Policy
    mcp: McpSettings
    greeting: str = ""
    extra: Mapping[str, Any] = field(default_factory=dict)
    llm: Mapping[str, Any] = field(default_factory=dict)  # раздел llm: провайдер, тариф, бюджет; ключа нет
    api: ApiSettings | None = None  # нет раздела api — касса только через сервер MCP
    jargon: Jargon = field(default_factory=Jargon)  # словарь покупателя: «розочки» → «розы»
    telegram: TelegramSettings | None = None  # нет раздела telegram — бота у магазина нет

    def product(self, sku: str) -> Product | None:
        return self.catalog.get(sku)


class _Problems:
    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, where: str, what: str) -> None:
        self.items.append(f"{where}: {what}")


def _amount(raw: object, where: str, problems: _Problems, *, allow_zero: bool = False) -> Decimal:
    try:
        return parse_amount(str(raw), allow_zero=allow_zero)
    except MoneyError as exc:
        problems.add(where, f"{exc}; пишите сумму с точкой, например 1990.00")
        return Decimal("0.00")


def _int(raw: object, where: str, problems: _Problems, lo: int, hi: int) -> int:
    try:
        value = int(str(raw))
    except ValueError:
        problems.add(where, f"нужно целое число от {lo} до {hi}, а не «{raw}»")
        return lo
    if not lo <= value <= hi:
        problems.add(where, f"нужно число от {lo} до {hi}, а не {value}")
    return value


def _time(raw: object, where: str, problems: _Problems) -> time:
    try:
        return time.fromisoformat(str(raw))
    except ValueError:
        problems.add(where, f"время пишется как ЧЧ:ММ, а не «{raw}»")
        return time(0, 0)


def load_catalog(path: Path, problems: _Problems) -> dict[str, Product]:
    products: dict[str, Product] = {}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [c for c in CATALOG_COLUMNS[:5] if c not in (reader.fieldnames or [])]
        if missing:
            problems.add(path.name, f"нет столбцов {', '.join(missing)}; нужны: {', '.join(CATALOG_COLUMNS)}")
            return products
        for number, row in enumerate(reader, start=2):
            where = f"{path.name}, строка {number}"
            sku = (row.get("sku") or "").strip()
            if not SKU_RE.match(sku):
                problems.add(where, f"артикул «{sku}»: латиница в нижнем регистре, цифры и дефис")
                continue
            if sku in products:
                problems.add(where, f"артикул «{sku}» уже есть выше")
                continue
            kind = (row.get("kind") or "").strip()
            if kind not in KINDS:
                problems.add(where, f"вид «{kind}»: commodity — товар, service — услуга")
            stock_raw = (row.get("stock") or "").strip()
            title = (row.get("title") or "").strip()
            if not title:
                problems.add(where, "нет названия")
            products[sku] = Product(
                sku=sku,
                title=title,
                price=_amount(row.get("price"), where, problems),
                kind="service" if kind == "service" else "commodity",
                vat_code=_vat(row.get("vat_code"), where, problems),
                stock=None if stock_raw == "" else _int(stock_raw, where, problems, 0, 1_000_000),
                tags=tuple(t.strip().lower() for t in (row.get("tags") or "").split(",") if t.strip()),
                description=(row.get("description") or "").strip(),
                composition=_composition(row.get("composition")),
            )
    if not products and not problems.items:
        problems.add(path.name, "в каталоге нет ни одной позиции")
    return products


def _composition(raw: str | None) -> tuple[str, ...] | None:
    """Столбец composition: пусто — состав не указан (None), а не «ничего нет»."""
    parts = tuple(" ".join(part.split()).lower() for part in (raw or "").split(","))
    return tuple(part for part in parts if part) or None


def _vat(raw: object, where: str, problems: _Problems) -> int:
    if raw is None or raw == "":
        problems.add(where, "укажите код ставки НДС: 1 — без НДС, 2 — 0%, 3 — 10%, 7 — 5%, 8 — 7%, 11 — 22%")
        return 1
    code = _int(raw, where, problems, 1, 12)
    if code not in VAT_CODES:
        problems.add(where, f"код ставки НДС {code} не из справочника ЮKassa (1–12)")
    elif code in CALCULATED_VAT:
        problems.add(
            where, f"код {code} — расчётная ставка: укажите обычную, расчётную чек предоплаты ставит сам"
        )
    elif code == 4:  # noqa: PLR2004 — код 20% из справочника ЮKassa
        problems.add(where, "код 4 — НДС 20%: с 1 января 2026 года основная ставка 22%, её код — 11")
    return code


def _tax_system(raw: object, problems: _Problems) -> int:
    where = "seller.tax_system_code"
    if raw is None or raw == "":
        known = ", ".join(f"{code} — {name}" for code, name in TAX_SYSTEMS.items())
        problems.add(where, f"укажите систему налогообложения для чека: {known}")
        return 1
    code = _int(raw, where, problems, 1, 6)
    if code not in TAX_SYSTEMS:
        problems.add(where, f"{code} — ЕНВД, его отменили с 2021 года: укажите действующую систему")
    return code


def _ratio(raw: object, where: str, problems: _Problems) -> Decimal:
    try:
        value = Decimal(str(raw))
    except InvalidOperation:
        problems.add(where, f"нужна доля от 0 до 1, например 0.70, а не «{raw}»")
        return Decimal(1)
    return value


def build_shop(data: Mapping[str, Any], catalog: dict[str, Product], problems: _Problems) -> Shop:
    shop_id = str(data.get("id", ""))
    if not SHOP_ID_RE.match(shop_id):
        problems.add("shop.yaml, id", f"«{shop_id}»: латиница в нижнем регистре, цифры и дефис, с буквы")
    policy_raw = data.get("policy") or {}
    delivery_raw = data.get("delivery") or {}
    seller_raw = data.get("seller") or {}
    mcp_raw = data.get("mcp") or {}
    refund_raw = policy_raw.get("refund") or {}
    quiet_raw = policy_raw.get("quiet_hours") or {"start": "22:00", "end": "09:00"}

    max_qty = _int(
        policy_raw.get("max_qty_per_item", 10),
        "policy.max_qty_per_item",
        problems,
        1,
        PLATFORM.max_qty_per_item,
    )
    max_total = _amount(policy_raw.get("max_order_total", "30000.00"), "policy.max_order_total", problems)
    if max_total > PLATFORM.max_order_total:
        problems.add("policy.max_order_total", f"больше потолка платформы {PLATFORM.max_order_total}")
    floor = _ratio(policy_raw.get("price_floor_ratio", "0.70"), "policy.price_floor_ratio", problems)
    if not PLATFORM.min_price_floor_ratio <= floor <= 1:
        problems.add("policy.price_floor_ratio", f"доля от {PLATFORM.min_price_floor_ratio} до 1")

    promos: dict[str, Promo] = {}
    for i, promo in enumerate(policy_raw.get("promos") or []):
        where = f"policy.promos[{i}]"
        code = str(promo.get("code", "")).strip().upper()
        percent = _ratio(promo.get("percent", 0), where, problems)
        if not code:
            problems.add(where, "нет кода промокода")
        if not Decimal(0) < percent <= PLATFORM.max_promo_percent:
            problems.add(where, f"скидка от 1 до {PLATFORM.max_promo_percent} процентов")
        if code in promos:
            problems.add(where, f"промокод {code} уже есть выше")
        once = promo.get("once", False)
        if not isinstance(once, bool):
            problems.add(f"{where}.once", "true или false")
        promos[code] = Promo(code, percent, once is True)

    reminder = _int(
        policy_raw.get("reminder_after_minutes", 30),
        "policy.reminder_after_minutes",
        problems,
        PLATFORM.min_reminder_minutes,
        PLATFORM.max_reminder_minutes,
    )
    policy = Policy(
        max_qty_per_item=max_qty,
        max_order_total=max_total,
        price_floor_ratio=floor,
        promos=promos,
        refund=_refund_policy(refund_raw, max_total, problems),
        quiet_start=_time(quiet_raw.get("start"), "policy.quiet_hours.start", problems),
        quiet_end=_time(quiet_raw.get("end"), "policy.quiet_hours.end", problems),
        reminder_after_minutes=reminder,
    )
    free_from_raw = delivery_raw.get("free_from")
    delivery = Delivery(
        title=str(delivery_raw.get("title", "Доставка")),
        price=_amount(delivery_raw.get("price", "0.00"), "delivery.price", problems, allow_zero=True),
        free_from=None
        if free_from_raw in (None, "")
        else _amount(free_from_raw, "delivery.free_from", problems),
        vat_code=_vat(delivery_raw.get("vat_code"), "delivery.vat_code", problems),
    )
    token_env = str(mcp_raw.get("token_env", ""))
    own_env = token_env_for(shop_id)
    if not ENV_NAME_RE.match(token_env):
        problems.add("mcp.token_env", f"имя переменной окружения с токеном магазина: {own_env}")
    elif SHOP_ID_RE.match(shop_id) and token_env != own_env:
        problems.add(
            "mcp.token_env",
            f"токен этого магазина — только в {own_env}: у интегратора на одной машине много магазинов, "
            "и чужой shop.yaml не должен брать чужой токен",
        )
    url = str(mcp_raw.get("url", DEFAULT_MCP_URL))
    if (why := mcp_url_problem(url)) is not None:
        problems.add(
            "mcp.url",
            f"сервер MCP ЮKassa: https://mcp.yookassa.ru или тестовый адрес на том же хосте ({why})",
        )
    if "token" in mcp_raw:
        problems.add(
            "mcp.token", "токен в файле хранить нельзя: только в переменной окружения из mcp.token_env"
        )
    gateway = mcp_raw.get("gateway_id")
    api = _api(data.get("api"), shop_id, problems)
    jargon = _jargon(data.get("jargon"), catalog, problems)
    telegram = _telegram(data.get("telegram"), shop_id, problems)
    return Shop(
        id=shop_id,
        name=str(data.get("name", shop_id)),
        utc_offset_hours=_int(data.get("utc_offset_hours", 3), "utc_offset_hours", problems, -12, 14),
        seller=_seller(seller_raw, problems),
        catalog=catalog,
        delivery=delivery,
        policy=policy,
        mcp=McpSettings(
            url=url, token_env=token_env, gateway_id=None if gateway in (None, "") else str(gateway)
        ),
        greeting=str(data.get("greeting", "")),
        llm=dict(data.get("llm") or {}),
        api=api,
        jargon=jargon,
        telegram=telegram,
    )


def _refund_policy(raw: Mapping[str, Any], max_total: Decimal, problems: _Problems) -> RefundPolicy:
    """Раздел `policy.refund`: срок кнопки, второй человек, срок одобрения и суточные потолки агента.

    Потолки по умолчанию: за день магазина — сумма самого крупного заказа (`max_order_total`),
    10 возвратов, 3 одному покупателю. Магазин может их только ужесточить: выше платформы нельзя.
    """
    where = "policy.refund."
    count = _int(raw.get("daily_count", 10), where + "daily_count", problems, 1, PLATFORM.max_daily_refunds)
    most = PLATFORM.max_daily_refunds_per_buyer
    per_buyer = _int(raw.get("daily_per_buyer", 3), where + "daily_per_buyer", problems, 1, most)
    if per_buyer > count:
        problems.add(where + "daily_per_buyer", f"не больше daily_count ({count})")
    total = max_total  # ошибку в max_order_total уже назвали: второй раз её не повторяем
    if "daily_total" in raw:
        total = _amount(raw["daily_total"], where + "daily_total", problems)
        if total > PLATFORM.max_daily_refund_total:
            problems.add(where + "daily_total", f"больше потолка платформы {PLATFORM.max_daily_refund_total}")
    return RefundPolicy(
        days=_int(raw.get("days", 14), where + "days", problems, 0, 365),
        second_approver_from=_amount(
            raw.get("second_approver_from", "10000.00"), where + "second_approver_from", problems
        ),
        approval_minutes=_int(
            raw.get("approval_minutes", 15),
            where + "approval_minutes",
            problems,
            1,
            PLATFORM.max_refund_approval_minutes,
        ),
        daily_total=total,
        daily_count=count,
        daily_per_buyer=per_buyer,
    )


def _seller(raw: Mapping[str, Any], problems: _Problems) -> Seller:
    """Раздел `seller`: название, система налогообложения, реквизиты и ссылки на условия.

    Реквизиты необязательны для загрузки, но без них check-shop предупреждает: покупатель должен
    видеть их до оплаты. Заданные проверяются: ОГРН — 13 цифр, ОГРНИП — 15, ИНН им под пару.
    """
    ogrn, inn = str(raw.get("ogrn") or "").strip(), str(raw.get("inn") or "").strip()
    if ogrn and not (ogrn.isdigit() and len(ogrn) in INN_DIGITS):
        problems.add("seller.ogrn", "ОГРН — 13 цифр, ОГРНИП — 15 цифр")
    elif ogrn and not ogrn_ok(ogrn):
        problems.add(
            "seller.ogrn", "контрольная цифра не сходится — проверьте номер по выписке ЕГРЮЛ или ЕГРИП"
        )
    if inn and not (inn.isdigit() and len(inn) in INN_DIGITS.values()):
        problems.add("seller.inn", "ИНН — 10 цифр у организации, 12 у ИП")
    elif ogrn and inn and INN_DIGITS.get(len(ogrn)) != len(inn):
        problems.add("seller.inn", "у организации ОГРН и ИНН из 10 цифр, у ИП ОГРНИП и ИНН из 12")
    elif inn and not inn_ok(inn):
        problems.add("seller.inn", "контрольные цифры не сходятся — проверьте номер")
    urls = {}
    for name in ("terms_url", "privacy_url"):
        url = str(raw.get(name) or "").strip()
        if url and (why := return_url_problem(url)) is not None:
            problems.add(f"seller.{name}", why.replace("https://t.me/имя_бота", "https://магазин.рф/условия"))
        urls[name] = url
    return Seller(
        name=str(raw.get("name", "")),
        tax_system_code=_tax_system(raw.get("tax_system_code"), problems),
        ogrn=ogrn,
        inn=inn,
        address=" ".join(str(raw.get("address") or "").split()),
        terms_url=urls["terms_url"],
        privacy_url=urls["privacy_url"],
        contact=" ".join(str(raw.get("contact") or "").split()),
    )


def ogrn_ok(ogrn: str) -> bool:
    """Контрольная цифра ОГРН (остаток от деления на 11) или ОГРНИП (на 13) — последняя цифра остатка."""
    body, check = int(ogrn[:-1]), int(ogrn[-1])
    return body % (11 if len(ogrn) == OGRN_DIGITS else 13) % 10 == check


def inn_ok(inn: str) -> bool:
    """Контрольные цифры ИНН: одна у организации, две у ИП; веса — из порядка присвоения ИНН ФНС."""
    digits = [int(c) for c in inn]

    def check(weights: tuple[int, ...]) -> int:
        return sum(w * d for w, d in zip(weights, digits, strict=False)) % 11 % 10

    if len(inn) == INN_DIGITS[OGRN_DIGITS]:
        return check(INN10_WEIGHTS) == digits[9]
    return check(INN12_WEIGHTS[1:]) == digits[10] and check(INN12_WEIGHTS) == digits[11]


def _jargon(raw: object, catalog: Mapping[str, Product], problems: _Problems) -> Jargon:
    """Раздел `jargon`: словарь покупателя. Замены — только слова названий, тегов и состава каталога."""
    vocabulary = catalog_words(
        text for p in catalog.values() for text in (p.title, *p.tags, *(p.composition or ()))
    )
    jargon, notes = build_jargon(raw, vocabulary)
    for where, what in notes:
        problems.add(where, what)
    return jargon


def _api(raw: object, shop_id: str, problems: _Problems) -> ApiSettings | None:
    """Раздел `api`: магазин в API ЮKassa. Адрес API не настраивается: ключ уходит только туда."""
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        problems.add("api", "ожидался раздел с shop_id, key_env и return_url")
        return None
    for secret in sorted({"secret_key", "key", "password", "token"} & raw.keys()):
        problems.add(
            f"api.{secret}",
            "секретный ключ в файле хранить нельзя: только в переменной окружения из api.key_env",
        )
    if "url" in raw:
        problems.add("api.url", f"адрес API не настраивается: ключ уходит только на {API_URL}")
    number = str(raw.get("shop_id", ""))
    if not API_SHOP_RE.fullmatch(number):
        problems.add("api.shop_id", "shopId из личного кабинета ЮKassa: только цифры, например 1234567")
    key_env = str(raw.get("key_env", ""))
    own_env = api_key_env_for(shop_id)
    if not ENV_NAME_RE.match(key_env):
        problems.add("api.key_env", f"имя переменной окружения с секретным ключом: {own_env}")
    elif SHOP_ID_RE.match(shop_id) and key_env != own_env:
        problems.add("api.key_env", f"секретный ключ этого магазина — только в {own_env}")
    return_url = str(raw.get("return_url", ""))
    if (why := return_url_problem(return_url)) is not None:
        problems.add("api.return_url", f"куда ЮKassa вернёт покупателя после оплаты: {why}")
    return ApiSettings(shop_id=number, key_env=key_env, return_url=return_url)


def _telegram(raw: object, shop_id: str, problems: _Problems) -> TelegramSettings | None:
    """Раздел `telegram`: бот магазина. Адрес Bot API не настраивается: токен уходит только туда."""
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        problems.add("telegram", "ожидался раздел с token_env и, по желанию, staff_chat_id")
        return None
    for key in sorted(str(key) for key in raw.keys() - TELEGRAM_KEYS):
        if key in {"token", "bot_token", "secret", "password"}:
            why = "токен бота в файле хранить нельзя: только в переменной окружения из telegram.token_env"
        elif key in {"url", "api_url"}:
            why = f"адрес Bot API не настраивается: токен уходит только на https://{TELEGRAM_HOST}"
        else:
            why = "неизвестный ключ: в разделе telegram только token_env и staff_chat_id"
        problems.add(f"telegram.{key}", why)
    token_env = str(raw.get("token_env", ""))
    own_env = telegram_token_env_for(shop_id)
    if not ENV_NAME_RE.match(token_env):
        problems.add("telegram.token_env", f"имя переменной окружения с токеном бота: {own_env}")
    elif SHOP_ID_RE.match(shop_id) and token_env != own_env:
        problems.add("telegram.token_env", f"токен бота этого магазина — только в {own_env}")
    staff = raw.get("staff_chat_id")
    if staff in (None, ""):
        return TelegramSettings(token_env=token_env)
    if isinstance(staff, bool) or not CHAT_ID_RE.fullmatch(str(staff)):
        problems.add(
            "telegram.staff_chat_id", "id чата сотрудников — целое число, у группы с минусом: -1001234567890"
        )
        return TelegramSettings(token_env=token_env)
    return TelegramSettings(token_env=token_env, staff_chat_id=int(str(staff)))


def load_shop(directory: Path) -> Shop:
    """Загружает магазин из папки с `shop.yaml` и каталогом. Все ошибки — одним исключением."""
    problems = _Problems()
    config_path = directory / "shop.yaml"
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ShopConfigError([f"{config_path.name}: не читается ({exc.__class__.__name__})"]) from exc
    if not isinstance(data, dict):
        raise ShopConfigError([f"{config_path.name}: ожидался словарь настроек"])
    catalog_path = directory / str(data.get("catalog", "catalog.csv"))
    if catalog_path.resolve().parent != directory.resolve():
        raise ShopConfigError(["shop.yaml, catalog: каталог должен лежать в папке магазина"])
    catalog = load_catalog(catalog_path, problems) if catalog_path.is_file() else {}
    if not catalog_path.is_file():
        problems.add("shop.yaml, catalog", f"файл {catalog_path.name} не найден")
    shop = build_shop(data, catalog, problems)
    if problems.items:
        raise ShopConfigError(problems.items)
    return shop


def load_shops(root: Path) -> dict[str, Shop]:
    shops = {}
    for directory in sorted(p for p in root.iterdir() if (p / "shop.yaml").is_file()):
        shop = load_shop(directory)
        shops[shop.id] = shop
    return shops

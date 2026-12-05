"""Ссылка на оплату — покупателю, только если она ведёт на страницу ЮKassa или ЮMoney.

Ссылку присылает сервер в `confirmation_url`. Если адрес MCP подменили или ответ испортили по
дороге, покупатель получил бы чужую страницу оплаты — фишинг от имени магазина. Поэтому ссылка
проверяется так же строго, как адрес, на который уходит токен: https, хост ЮKassa или ЮMoney
(или их поддомен), без логина и порта. Не прошла — покупателю не уходит, а в журнал пишется
тревога `payment.link_rejected`: её показывает сводка владельцу (`owner.alarms`).

Модуль без сети и без часов.
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Final

PAYMENT_HOSTS: Final = ("yoomoney.ru", "yookassa.ru")


_HOST = re.compile(r"[a-z0-9.-]+")


def payment_link_problem(url: object) -> str | None:
    """Почему ссылку нельзя показать покупателю; None — можно."""
    if not isinstance(url, str) or not url.strip():
        return "сервер не прислал ссылку на оплату"
    url = url.strip()
    # Браузер читает «\» как «/», а urlsplit — как часть хоста: «https://evil.example\.yoomoney.ru»
    # выглядело бы для проверки как поддомен ЮMoney. Такие знаки в ссылке на оплату не нужны вовсе.
    if "\\" in url or any(char.isspace() or not char.isprintable() for char in url):
        return "в ссылке обратная косая черта, пробел или служебный знак — так маскируют чужой адрес"
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return "ссылка не разбирается"
    login = parts.username is not None or parts.password is not None or "@" in parts.netloc
    host = (parts.hostname or "").rstrip(".")
    ascii_host = _HOST.fullmatch(host) is not None  # «。» и другие точки-двойники браузер читает как «.»
    own = ascii_host and any(host == known or host.endswith("." + known) for known in PAYMENT_HOSTS)
    checks = (
        (parts.scheme != "https", "ссылка не https"),
        (login, "в ссылке есть логин — так маскируют чужой адрес"),
        (not own, f"ссылка ведёт на {host or 'пустой хост'}, а не на ЮKassa или ЮMoney"),
        (port not in (None, 443), "у ссылки нестандартный порт"),
    )
    return next((why for bad, why in checks if bad), None)


def is_payment_link(url: object) -> bool:
    return payment_link_problem(url) is None

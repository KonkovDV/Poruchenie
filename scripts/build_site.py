"""Сайт «Поручения» без сервера: главная страница и стенд «Попробуйте сломать» с Python в браузере.

    python scripts/build_site.py                    собрать в _site/
    python scripts/build_site.py --out DIR          собрать в другую папку
    python scripts/build_site.py --base-url URL     адрес сайта для превью ссылки: og:url, og:image

Главная — `site/index.html` и `site/site.css`. Стенд — та же страница и тот же код, что у
`python -m poruchenie stand`: страница из `poruchenie/stand_static/`, а вместо сервера Python работает
в браузере через Pyodide с jsDelivr. Пакет `poruchenie` и данные, которые открывает стенд, едут архивом
`try/poruchenie.zip` и распаковываются в файловую систему Pyodide. Разговор ведут правила, без модели:
ключ модели в браузер не отдать. Касса — симулятор ЮKassa.

Сборка детерминирована: те же файлы дают те же байты, времени сборки в сайте нет. Пакет `poruchenie`
скрипт не импортирует, а только читает файлы репозитория, поэтому зависимости для сборки не нужны.
Публикация на GitHub Pages, свой домен и ограничения стенда без сервера — docs/SITE.md.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import shutil
import sys
import zipfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"
STAND = ROOT / "poruchenie" / "stand_static"

PYODIDE_VERSION: Final = "314.0.8"  # Python 3.14; sqlite3 уже в стандартной библиотеке Pyodide
PYODIDE: Final = f"https://cdn.jsdelivr.net/pyodide/v{PYODIDE_VERSION}/full/"
# Пакеты Pyodide, которые нужны коду: PyYAML читает shop.yaml, cryptography подписывает поручение.
PACKAGES: Final = ("pyyaml", "cryptography")
# Данные, которые открывает покупка на стенде, и только они: магазин и снимок инструментов MCP,
# с которым сверяется касса. `tests/test_site.py` сверяет список с тем, что читает покупка.
DATA: Final = (
    "data/mcp/tools-2026-12-05.json",
    "data/shops/flowers/catalog.csv",
    "data/shops/flowers/shop.yaml",
)
BUNDLE: Final = "try/poruchenie.zip"
HEAD_MARK: Final = "<!-- build_site: head -->"
ZIP_TIME: Final = (1980, 1, 1, 0, 0, 0)  # одно время у всех файлов архива — одни и те же байты
OG_IMAGE: Final = "og.jpg"  # 1200 × 630

# CSP — в meta: GitHub Pages заголовков не настраивает. Разрешены свой сайт и закреплённая версия
# Pyodide; 'wasm-unsafe-eval' нужен WebAssembly. На главной скриптов нет совсем.
_CLOSED: Final = "base-uri 'none'; form-action 'none'; object-src 'none'"
STAND_CSP: Final = (
    f"default-src 'self'; script-src 'self' {PYODIDE} 'wasm-unsafe-eval'; connect-src 'self' {PYODIDE}; "
    + _CLOSED
)
LANDING_CSP: Final = f"default-src 'self'; script-src 'none'; {_CLOSED}"


class SiteError(ValueError):
    """Сайт не собрать: шаблон без нужного места, чужая папка, неверный адрес сайта."""


def bundle_names() -> list[str]:
    """Что едет в архиве стенда: модули пакета и данные — пути от корня репозитория."""
    modules = [path.relative_to(ROOT).as_posix() for path in (ROOT / "poruchenie").glob("*.py")]
    return sorted([*modules, *DATA])


def make_bundle() -> bytes:
    """Архив для Pyodide: те же файлы — те же байты, независимо от времени и прав файлов на диске."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in bundle_names():
            info = zipfile.ZipInfo(name, date_time=ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3  # Unix: права ниже читаются одинаково на любой машине
            info.external_attr = 0o644 << 16
            archive.writestr(info, (ROOT / name).read_bytes(), compresslevel=9)
    return buffer.getvalue()


def _version(data: bytes) -> str:
    """Метка версии файла для адреса: после обновления браузер не возьмёт старый файл из кэша."""
    return hashlib.sha256(data).hexdigest()[:12]


def _once(page: str, old: str, new: str) -> str:
    """Замена ровно в одном месте: если шаблон изменился и места нет, сборка падает, а не молчит."""
    if page.count(old) != 1:
        raise SiteError(f"в шаблоне должно быть ровно одно «{old}»")
    return page.replace(old, new)


def _base_url(url: str) -> str:
    """Адрес сайта без косой черты в конце; пустой — ссылок для превью не будет."""
    url = url.strip().rstrip("/")
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme not in {"https", "http"} or not parts.netloc or parts.query or parts.fragment:
        raise SiteError(f"--base-url: нужен адрес вида https://example.org/путь, а не «{url}»")
    return url


def _links(base_url: str, path: str) -> list[str]:
    """Адрес страницы и картинки превью: соцсети берут только полный адрес, поэтому без base_url их нет."""
    if not base_url:
        return []
    page, image = html.escape(f"{base_url}/{path}"), html.escape(f"{base_url}/{OG_IMAGE}")
    return [
        f'<link rel="canonical" href="{page}">',
        f'<meta property="og:url" content="{page}">',
        f'<meta property="og:image" content="{image}">',
        '<meta property="og:image:width" content="1200">',
        '<meta property="og:image:height" content="630">',
        '<meta name="twitter:card" content="summary_large_image">',
    ]


def landing_page(template: str, *, css: bytes, base_url: str) -> str:
    head = [f'<meta http-equiv="Content-Security-Policy" content="{LANDING_CSP}">', *_links(base_url, "")]
    page = _once(template, HEAD_MARK, "\n".join(head))
    return _once(page, 'href="site.css"', f'href="site.css?v={_version(css)}"')


def stand_page(template: str, *, css: bytes, script: bytes, bundle: bytes, base_url: str) -> str:
    """Страница стенда для сайта: та же, что у сервера, плюс CSP и адреса Pyodide и архива."""
    head = [
        f'<meta http-equiv="Content-Security-Policy" content="{STAND_CSP}">',
        f'<meta name="poruchenie-pyodide" content="{PYODIDE}">',
        f'<meta name="poruchenie-packages" content="{" ".join(PACKAGES)}">',
        f'<meta name="poruchenie-bundle" content="poruchenie.zip?v={_version(bundle)}">',
        '<link rel="preconnect" href="https://cdn.jsdelivr.net" crossorigin>',
        f'<link rel="preload" href="{PYODIDE}pyodide.js" as="script" crossorigin>',
        '<link rel="icon" href="../favicon.svg" type="image/svg+xml">',
        *_links(base_url, "try/"),
    ]
    page = _once(template, HEAD_MARK, "\n".join(head))
    page = _once(page, 'href="stand.css"', f'href="stand.css?v={_version(css)}"')
    return _once(page, 'src="stand.js"', f'src="stand.js?v={_version(script)}"')


def site_files(base_url: str = "") -> dict[str, bytes]:
    """Файлы сайта: путь на сайте → байты."""
    base = _base_url(base_url)
    site_css = (SITE / "site.css").read_bytes()
    stand_css = (STAND / "stand.css").read_bytes()
    stand_js = (STAND / "stand.js").read_bytes()
    bundle = make_bundle()
    landing = landing_page((SITE / "index.html").read_text(encoding="utf-8"), css=site_css, base_url=base)
    stand = stand_page(
        (STAND / "index.html").read_text(encoding="utf-8"),
        css=stand_css,
        script=stand_js,
        bundle=bundle,
        base_url=base,
    )
    return {
        "index.html": landing.encode("utf-8"),
        "site.css": site_css,
        "favicon.svg": (SITE / "favicon.svg").read_bytes(),
        OG_IMAGE: (SITE / OG_IMAGE).read_bytes(),
        "try/index.html": stand.encode("utf-8"),
        "try/stand.css": stand_css,
        "try/stand.js": stand_js,
        BUNDLE: bundle,
    }


def _clear(out: Path) -> None:
    """Прежнюю сборку убирает целиком, чтобы на сайт не попали старые файлы; чужую папку не трогает."""
    if not out.exists():
        return
    if not out.is_dir() or (any(out.iterdir()) and not (out / BUNDLE).is_file()):
        raise SiteError(f"{out}: здесь не сборка сайта — выберите пустую или новую папку")
    shutil.rmtree(out)


def build(out: Path, base_url: str = "") -> list[Path]:
    """Собирает сайт в `out` и возвращает пути его файлов."""
    files = site_files(base_url)
    _clear(out)
    written = []
    for name, data in files.items():
        target = out / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        written.append(target)
    return written


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", type=Path, default=ROOT / "_site", help="папка сайта, по умолчанию _site/")
    parser.add_argument(
        "--base-url",
        default="",
        help="адрес сайта для превью ссылки, например https://konkovdv.github.io/Poruchenie",
    )
    args = parser.parse_args(argv)
    try:
        written = build(args.out, args.base_url)
    except SiteError as exc:
        print(f"Сайт не собран: {exc}")
        return 2
    size = sum(path.stat().st_size for path in written)
    print(f"Сайт собран в {args.out}: файлов {len(written)}, {size / 1024:.0f} КБ.")
    print(f"Стенд загружает Pyodide {PYODIDE_VERSION} с jsDelivr: {PYODIDE}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

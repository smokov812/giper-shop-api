#!/usr/bin/env python3
"""
Update root assortment.txt by reading the rendered G1PER SHOP catalog page.

The script intentionally fails closed:
- every configured category URL must be found on /catalog;
- every category must expose a current price;
- account/service categories must also expose a current count;
- assortment.txt is written only after all checks pass.

This prevents a temporary site/layout failure from replacing a good file
with an empty or stale assortment.
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config" / "categories.json"
OUTPUT = ROOT / "assortment.txt"
CATALOG_URL = "https://giper.cc/catalog"
TIMEZONE = ZoneInfo("Europe/Moscow")

PRICE_RE = re.compile(
    r"(?:от\s*)?\d[\d\s\u00a0\u202f]*(?:₽|руб(?:\.|лей)?)",
    re.IGNORECASE,
)
COUNT_RE = re.compile(
    r"\d[\d\s\u00a0\u202f]*(?:аккаунт\w*|предложени\w*)",
    re.IGNORECASE,
)

GROUP_ORDER = [
    ("games", "ИГРОВЫЕ АККАУНТЫ"),
    ("services", "НЕЙРОСЕТИ И ПОДПИСКИ"),
    ("topups", "ПОПОЛНЕНИЕ ИГР"),
    ("giftcards", "ПОДАРОЧНЫЕ КАРТЫ И КОДЫ"),
]


def normalized_path(url: str) -> str:
    path = urlsplit(url).path.rstrip("/")
    return path or "/"


def clean_text(value: str) -> str:
    value = value.replace("\xa0", " ").replace("\u202f", " ")
    value = re.sub(r"\s+", " ", value)
    return value.strip(" \t\r\n•|")


def get_candidates_from_catalog(page):
    # Collect visible anchor text and text from a few parent levels.
    # This supports cards where price/count labels sit beside the link title.
    return page.locator("a[href]").evaluate_all(
        """anchors => anchors.map(a => {
            const candidates = [];
            let node = a;
            for (let depth = 0; depth < 6 && node; depth++, node = node.parentElement) {
                const text = (node.innerText || node.textContent || '').trim();
                if (text) candidates.push(text);
            }
            const extras = [
                a.getAttribute('aria-label'),
                a.getAttribute('title'),
                a.getAttribute('data-title')
            ].filter(Boolean);
            return {
                href: a.href,
                anchorText: (a.innerText || a.textContent || '').trim(),
                candidates: [...extras, ...candidates]
            };
        })"""
    )


def choose_card_text(record: dict, group: str) -> str | None:
    candidates = []
    for raw in record.get("candidates", []):
        text = clean_text(raw)
        if not text or len(text) > 500:
            continue
        if not PRICE_RE.search(text):
            continue
        if group in ("games", "services") and not COUNT_RE.search(text):
            continue
        candidates.append(text)

    # Prefer the smallest matching text block to avoid swallowing neighboring cards.
    if candidates:
        return min(candidates, key=len)

    # Keep anchor text in diagnostics even when dynamic metadata was not found.
    return None


def scrape_catalog(categories: list[dict]) -> dict[str, str]:
    expected = {normalized_path(item["url"]): item for item in categories}
    found: dict[str, list[str]] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1440, "height": 1000},
            locale="ru-RU",
        )
        try:
            response = page.goto(
                CATALOG_URL,
                wait_until="domcontentloaded",
                timeout=60000,
            )
            if response and response.status >= 400:
                raise RuntimeError(f"Каталог вернул HTTP {response.status}")

            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except PlaywrightTimeoutError:
                # Some storefronts keep analytics connections open.
                pass

            # Trigger lazy-loaded catalog cards before reading links.
            page.evaluate(
                """async () => {
                    const step = Math.max(400, Math.floor(window.innerHeight * 0.8));
                    for (let y = 0; y < document.body.scrollHeight; y += step) {
                        window.scrollTo(0, y);
                        await new Promise(resolve => setTimeout(resolve, 120));
                    }
                    window.scrollTo(0, 0);
                }"""
            )
            page.wait_for_timeout(1200)

            records = get_candidates_from_catalog(page)
            for record in records:
                path = normalized_path(record.get("href", ""))
                if path not in expected:
                    continue
                group = expected[path]["group"]
                text = choose_card_text(record, group)
                found.setdefault(path, [])
                if text and text not in found[path]:
                    found[path].append(text)

        finally:
            browser.close()

    missing = []
    result = {}
    for path, item in expected.items():
        candidates = found.get(path, [])
        if not candidates:
            missing.append(
                f"{item['name']} ({item['url']}): не найден актуальный текст "
                "карточки с ценой/количеством"
            )
            continue
        # If duplicated links point to the same category, prefer the shortest card text.
        result[path] = min(candidates, key=len)

    if missing:
        detail = "\n".join(f" - {line}" for line in missing[:15])
        more = "" if len(missing) <= 15 else f"\n - ... и ещё {len(missing) - 15}"
        raise RuntimeError(
            "Не удалось получить достоверные данные для всех категорий. "
            "assortment.txt не изменён.\n" + detail + more
        )

    if len(result) != len(categories):
        raise RuntimeError(
            f"Получено {len(result)} из {len(categories)} категорий; "
            "assortment.txt не изменён."
        )

    return result


def build_assortment(categories: list[dict], scraped: dict[str, str]) -> str:
    blocks = []
    for group_key, heading in GROUP_ORDER:
        rows = [f"★ {heading}", ""]
        group_items = [item for item in categories if item["group"] == group_key]
        for item in group_items:
            rows.append(scraped[normalized_path(item["url"])])
        blocks.append("\n".join(rows))

    now = datetime.now(TIMEZONE)
    footer = (
        f"Обновлено: {now:%d.%m.%Y %H:%M} МСК"
    )
    return "\n\n\n".join(blocks + [footer]) + "\n"


def main() -> int:
    if not CONFIG.exists():
        print(f"Не найден файл конфигурации: {CONFIG}", file=sys.stderr)
        return 2

    categories = json.loads(CONFIG.read_text(encoding="utf-8"))
    if not categories:
        print("Список категорий пуст.", file=sys.stderr)
        return 2

    print(f"Загружаю каталог: {CATALOG_URL}")
    print(f"Категорий в конфигурации: {len(categories)}")

    try:
        scraped = scrape_catalog(categories)
        content = build_assortment(categories, scraped)
    except Exception as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1

    OUTPUT.write_text(content, encoding="utf-8")
    print(f"Готово: обновлён {OUTPUT} ({len(categories)} категорий).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
Клиент budget.okmot.kg — казначейские платежи для ЮЛ (ООО).

API: GET /api/income/tin?tin=TIN&year=YEAR&startMonth=1&endMonth=12
Ответ: {"Sum": "1 234 567.89", "List": [{Date, Amount, Description, ...}], ...}

Категоризирует платежи из поля Description.
"""
from __future__ import annotations
import asyncio
import aiohttp
import logging
from datetime import date
from collections import defaultdict
from typing import List, Optional

log = logging.getLogger(__name__)

BASE_URL    = "https://budget.okmot.kg/api/income/tin"
CONCURRENCY = 40
DELAY       = 0.05
RETRIES     = 3
HEADERS     = {
    "User-Agent": "Mozilla/5.0 (compatible; ooo-sync/1.0)",
    "Accept":     "application/json",
}

# ── Категоризация платежей ────────────────────────────────────────────────────

_CATEGORIES = [
    ("НДС",                ["ндс", "налог на добавленную"]),
    ("Налог на доход",     ["налог на доход", "налог на прибыль", "валовой доход",
                            "подоходн", "корпоратив", "гросс"]),
    ("Налог с продаж",     ["налог с продаж"]),
    ("Таможня",            ["таможн", "сборы за таможен"]),
    ("Пенсионный фонд",    ["пенсионн", "фрсс"]),
    ("Мед. страхование",   ["мед. страхован", "омс", "фонд мед"]),
    ("Фонд оздоровления",  ["оздоровл"]),
    ("Налог на имущество", ["налог на имуществ"]),
    ("Земельный налог",    ["земельн"]),
    ("Акциз",              ["акциз"]),
    ("Госпошлина/Лицензии",["пошлин", "лицензи"]),
    ("Патент",             ["патент"]),
    ("Соц. страхование",   ["страхов", "социальн"]),
]


CATEGORY_GROUPS: dict[str, str] = {
    "НДС":                 "Налоговые",
    "Налог на доход":      "Налоговые",
    "Налог с продаж":      "Налоговые",
    "Акциз":               "Налоговые",
    "Налог на имущество":  "Налоговые",
    "Земельный налог":     "Налоговые",
    "Патент":              "Налоговые",
    "Таможня":             "Налоговые",
    "Пенсионный фонд":     "Соц. отчисления",
    "Мед. страхование":    "Соц. отчисления",
    "Фонд оздоровления":   "Соц. отчисления",
    "Соц. страхование":    "Соц. отчисления",
    "Госпошлина/Лицензии": "Неналоговые",
    "Прочее":              "Неналоговые",
}

GROUP_ORDER = ["Налоговые", "Соц. отчисления", "Неналоговые"]

GROUP_ICONS = {
    "Налоговые":       "🧾",
    "Соц. отчисления": "👥",
    "Неналоговые":     "📋",
}


def categorize(description: str) -> str:
    d = description.lower()
    for cat, keywords in _CATEGORIES:
        if any(k in d for k in keywords):
            return cat
    return "Прочее"


def group_categories(cats: list[dict]) -> dict[str, dict]:
    """
    Группирует список категорий по группам.
    cats — [{category, total_som, ...}]
    Возвращает {group_name: {total, items: [...]}}
    """
    result: dict[str, dict] = {}
    for cat in cats:
        g = CATEGORY_GROUPS.get(cat["category"], "Неналоговые")
        if g not in result:
            result[g] = {"total": 0.0, "items": []}
        result[g]["total"] += float(cat.get("total_som", 0))
        result[g]["items"].append(cat)
    for g in result.values():
        g["items"].sort(key=lambda x: -float(x.get("total_som", 0)))
    return result


# ── HTTP запросы ──────────────────────────────────────────────────────────────

def _parse_sum(raw_sum) -> float:
    if not raw_sum:
        return 0.0
    s = str(raw_sum).replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


async def _fetch_one(
    session: aiohttp.ClientSession,
    sem: asyncio.Semaphore,
    tin: str,
    year: int,
) -> Optional[dict]:
    """
    Возвращает dict с ключами:
      tin, year, total_som, transaction_count, categories
    где categories = {category_name: {"sum": float, "count": int}}
    """
    url = f"{BASE_URL}?tin={tin}&year={year}&startMonth=1&endMonth=12"
    async with sem:
        for attempt in range(RETRIES):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        total = _parse_sum(data.get("Sum"))
                        items = data.get("List") or []
                        if total <= 0:
                            return None

                        # Категоризируем транзакции
                        cats: dict = defaultdict(lambda: {"sum": 0.0, "count": 0})
                        for item in items:
                            cat = categorize(item.get("Description") or "")
                            amt = _parse_sum(item.get("Amount"))
                            cats[cat]["sum"]   += amt
                            cats[cat]["count"] += 1

                        return {
                            "tin":               tin,
                            "year":              year,
                            "total_som":         total,
                            "transaction_count": len(items),
                            "categories":        dict(cats),
                        }
                    if resp.status in (404, 400):
                        return None
                    log.debug("Budget %s/%d → HTTP %d", tin, year, resp.status)
            except asyncio.TimeoutError:
                log.debug("Budget %s/%d: timeout (попытка %d)", tin, year, attempt + 1)
            except Exception as e:
                log.debug("Budget %s/%d: %s", tin, year, e)

            if attempt < RETRIES - 1:
                await asyncio.sleep(0.5 * (attempt + 1))

        return None


async def fetch_tax_batch(
    tins: List[str],
    years: Optional[List[int]] = None,
    concurrency: int = CONCURRENCY,
    progress_cb=None,
) -> List[dict]:
    """
    Запрашивает платежи для списка ИНН × список лет.
    Каждая запись содержит total_som, transaction_count, categories.
    """
    if years is None:
        current_year = date.today().year
        years = list(range(2020, current_year + 1))

    tasks_args = [(tin, year) for tin in tins for year in years]
    total      = len(tasks_args)
    results    = []

    sem       = asyncio.Semaphore(concurrency)
    connector = aiohttp.TCPConnector(limit=concurrency, ssl=False)

    async with aiohttp.ClientSession(headers=HEADERS, connector=connector) as session:
        batch_size = concurrency * 5
        done = 0

        for i in range(0, total, batch_size):
            batch        = tasks_args[i : i + batch_size]
            batch_results = await asyncio.gather(
                *[_fetch_one(session, sem, tin, year) for tin, year in batch]
            )
            for rec in batch_results:
                if rec:
                    results.append(rec)

            done += len(batch)
            if progress_cb:
                progress_cb(done, total)

            await asyncio.sleep(DELAY)

    return results


async def fetch_tax_for_tins(
    tins: List[str],
    year: Optional[int] = None,
    concurrency: int = CONCURRENCY,
) -> List[dict]:
    years = [year] if year else [date.today().year]
    return await fetch_tax_batch(tins, years=years, concurrency=concurrency)

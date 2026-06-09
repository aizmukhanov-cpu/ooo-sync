"""
Клиент budget.okmot.kg — казначейские платежи для ЮЛ (ООО).

API: GET /api/income/tin?tin=TIN&year=YEAR&startMonth=1&endMonth=12
Ответ: {"Sum": "1 234 567.89", "List": [...], ...}

Работает асинхронно с ограничением concurrency.
"""
from __future__ import annotations
import asyncio
import aiohttp
import logging
from datetime import date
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


def _parse_sum(raw_sum) -> float:
    """'1 234 567,89' → 1234567.89"""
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
    url = f"{BASE_URL}?tin={tin}&year={year}&startMonth=1&endMonth=12"
    async with sem:
        for attempt in range(RETRIES):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        total = _parse_sum(data.get("Sum"))
                        count = len(data.get("List") or [])
                        if total > 0:
                            return {"tin": tin, "year": year, "total_som": total, "transaction_count": count}
                        return None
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
    tins: list[str],
    years: list[int] | None = None,
    concurrency: int = CONCURRENCY,
    progress_cb=None,
) -> list[dict]:
    """
    Запрашивает налоговые данные для списка ИНН × список лет.
    Возвращает список dict только для строк с total_som > 0.

    progress_cb(done, total) — необязательный коллбэк прогресса.
    """
    if years is None:
        current_year = date.today().year
        years = list(range(2020, current_year + 1))

    tasks_args = [(tin, year) for tin in tins for year in years]
    total = len(tasks_args)
    results = []

    sem = asyncio.Semaphore(concurrency)
    connector = aiohttp.TCPConnector(limit=concurrency, ssl=False)

    async with aiohttp.ClientSession(headers=HEADERS, connector=connector) as session:
        # Разбиваем на батчи чтобы не создавать 100k задач разом
        batch_size = concurrency * 5
        done = 0

        for i in range(0, total, batch_size):
            batch = tasks_args[i : i + batch_size]
            coros = [_fetch_one(session, sem, tin, year) for tin, year in batch]
            batch_results = await asyncio.gather(*coros)

            for rec in batch_results:
                if rec:
                    results.append(rec)

            done += len(batch)
            if progress_cb:
                progress_cb(done, total)

            await asyncio.sleep(DELAY)

    return results


async def fetch_tax_for_tins(
    tins: list[str],
    year: int | None = None,
    concurrency: int = CONCURRENCY,
) -> list[dict]:
    """
    Удобная обёртка — запрашивает один год (по умолчанию текущий).
    """
    years = [year] if year else [date.today().year]
    return await fetch_tax_batch(tins, years=years, concurrency=concurrency)

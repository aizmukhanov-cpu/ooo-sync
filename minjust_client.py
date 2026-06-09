"""
Клиент Minjust API (online.minjust.gov.kg).
Инкрементальная выгрузка по дате регистрации.

API: GET /register/api/v1/record?tin=TIN&page=PAGE&pageSize=SIZE
TIN для поиска по дате: "0" + DD + MM + YYYY
"""
from __future__ import annotations
import asyncio
import aiohttp
import logging
from datetime import date, timedelta
from typing import AsyncIterator, List, Optional

log = logging.getLogger(__name__)

BASE_URL  = "https://online.minjust.gov.kg/register/api/v1/record"
PAGE_SIZE = 10
DELAY     = 0.2
RETRIES   = 3
HEADERS   = {
    "User-Agent": "Mozilla/5.0 (compatible; ooo-sync/1.0)",
    "Accept":     "application/json",
}


def tin_for_date(d: date) -> str:
    """Формирует ИНН-префикс для поиска по дате регистрации."""
    return f"0{d.day:02d}{d.month:02d}{d.year:04d}"


def parse_record(raw: dict) -> dict:
    """Нормализует сырую запись из Minjust в плоский dict."""
    return {
        "tin":                 raw.get("tin", "").strip(),
        "registration_date":   raw.get("registrationDate"),
        "registration_number": raw.get("registrationNumber"),
        "legal_form":          raw.get("legalForm"),
        "name_ru":             raw.get("nameRu"),
        "name_ky":             raw.get("nameKy"),
        "name_en":             raw.get("nameEn"),
        "executive":           raw.get("executive"),
        "state":               raw.get("state"),
        "stat_no":             raw.get("statNo"),
    }


async def _fetch_page(session: aiohttp.ClientSession, tin: str, page: int) -> Optional[dict]:
    url = f"{BASE_URL}?tin={tin}&page={page}&pageSize={PAGE_SIZE}"
    for attempt in range(RETRIES):
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
                if resp.status == 404:
                    return None
                log.warning("Minjust %s стр.%d → HTTP %d", tin, page, resp.status)
        except Exception as e:
            log.warning("Minjust %s стр.%d попытка %d: %s", tin, page, attempt + 1, e)
            if attempt < RETRIES - 1:
                await asyncio.sleep(1.0 * (attempt + 1))
    return None


async def fetch_date(session: aiohttp.ClientSession, d: date) -> List[dict]:
    """Выгружает все компании, зарегистрированные в дату d."""
    tin = tin_for_date(d)
    records = []
    page = 1

    while True:
        data = await _fetch_page(session, tin, page)
        if data is None:
            break

        content = data if isinstance(data, list) else data.get("content") or []
        if not content:
            break

        for raw in content:
            rec = parse_record(raw)
            if rec["tin"]:
                records.append(rec)

        # Пагинация
        if isinstance(data, list) or len(content) < PAGE_SIZE:
            break

        total_pages = data.get("totalPages")
        if total_pages and page >= total_pages:
            break

        page += 1
        await asyncio.sleep(DELAY)

    return records


async def fetch_date_range(
    date_from: date, date_to: date
) -> AsyncIterator:
    """
    Асинхронный генератор — перебирает дни от date_from до date_to,
    для каждого дня yield (d, [records]).
    """
    connector = aiohttp.TCPConnector(limit=5, ssl=False)
    async with aiohttp.ClientSession(headers=HEADERS, connector=connector) as session:
        d = date_from
        while d <= date_to:
            records = await fetch_date(session, d)
            yield d, records
            if records:
                log.debug("Minjust %s: %d записей", d, len(records))
            await asyncio.sleep(DELAY)
            d += timedelta(days=1)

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

def _parse_date(s) -> Optional[date]:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None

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
    full_name = raw.get("fullName") or {}
    number    = raw.get("number", "")
    executive = (raw.get("executive") or "").rstrip(" -").strip()
    # Извлекаем орг-форму из конца рег. номера (напр. "329789-3301-ООО" → "ООО")
    parts = number.rsplit("-", 1)
    legal_form = parts[-1].strip() if len(parts) > 1 else ""
    return {
        "tin":                 (raw.get("tin") or "").strip(),
        "registration_date":   _parse_date(raw.get("orderDate")),
        "registration_number": number,
        "legal_form":          legal_form,
        "name_ru":             full_name.get("ru") or "",
        "name_ky":             full_name.get("ky") or "",
        "name_en":             full_name.get("en") or "",
        "executive":           executive,
        "state":               raw.get("state") or "",
        "stat_no":             raw.get("statNo") or "",
    }


async def _fetch_page(session: aiohttp.ClientSession, tin: str, page: int) -> Optional[dict]:
    url = f"{BASE_URL}?tin={tin}&operator=AND&page={page}&size={PAGE_SIZE}"
    for attempt in range(RETRIES):
        wait = 1.0 * (attempt + 1)
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status == 200:
                    return await resp.json(content_type=None)
                if resp.status == 404:
                    return None
                error = f"HTTP {resp.status}"
                if resp.status == 403:
                    break
                if resp.status == 429:
                    retry_after = resp.headers.get("Retry-After", "")
                    wait = int(retry_after) if retry_after.isdigit() else 120.0 * (attempt + 1)
                    log.warning("Minjust просит подождать: %s с", wait)
        except Exception as e:
            error = repr(e)
        log.warning("Minjust %s стр.%d попытка %d: %s", tin, page, attempt + 1, error)
        if attempt < RETRIES - 1:
            await asyncio.sleep(wait)
    # Пустой ответ вместо ошибки выглядел бы как «новых компаний нет»
    raise RuntimeError(f"Minjust недоступен: {tin} стр.{page}: {error}")


async def fetch_date(session: aiohttp.ClientSession, d: date) -> List[dict]:
    """Выгружает все компании, зарегистрированные в дату d."""
    tin = tin_for_date(d)
    records = []
    page = 0

    while True:
        data = await _fetch_page(session, tin, page)
        if data is None:
            break

        content = data.get("content") or []
        if not content:
            break

        for raw in content:
            rec = parse_record(raw)
            if rec["tin"]:
                records.append(rec)

        total_pages = data.get("totalPages", 1)
        if page + 1 >= total_pages:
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

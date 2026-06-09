"""
Основная логика синхронизации:
  - fetch_new_companies()   — новые ООО за диапазон дат
  - refresh_tax_current()   — налоги текущего года для всех компаний
  - check_company_statuses() — полная проверка изменений статусов
"""
import asyncio
import logging
import time
from datetime import date, timedelta

import db
import minjust_client as minjust
import budget_client  as budget
import config

log = logging.getLogger(__name__)


# ── Вспомогательное ──────────────────────────────────────────────────────────

def _today_str() -> str:
    return date.today().isoformat()


async def _get_last_sync_date() -> date:
    """Возвращает дату последней успешной синхронизации Minjust."""
    val = await db.get_checkpoint("last_minjust_date")
    if val:
        try:
            return date.fromisoformat(val)
        except ValueError:
            pass
    return config.MINJUST_INITIAL_DATE


# ── Ежедневная: новые компании ────────────────────────────────────────────────

async def fetch_new_companies(
    date_from: date | None = None,
    date_to:   date | None = None,
) -> dict:
    """
    Выгружает компании за период [date_from, date_to].
    Если не указаны — с последней синхронизации до вчера.
    """
    if date_from is None:
        last = await _get_last_sync_date()
        date_from = last + timedelta(days=1)
    if date_to is None:
        date_to = date.today() - timedelta(days=1)

    if date_from > date_to:
        log.info("Нет новых дат для синхронизации (%s .. %s)", date_from, date_to)
        return {"new": 0, "updated": 0, "days": 0}

    log.info("Minjust: синхронизация %s .. %s", date_from, date_to)
    log_id = await db.start_sync_log("daily", date_from, date_to)

    t0 = time.monotonic()
    total_new = total_upd = days_with_data = 0

    try:
        async for d, records in minjust.fetch_date_range(date_from, date_to):
            if records:
                new_c, upd_c = await db.upsert_companies(records)
                total_new += new_c
                total_upd += upd_c
                days_with_data += 1
                log.info("  %s: %d новых, %d обновлено", d, new_c, upd_c)

        # Обновляем checkpoint
        await db.set_checkpoint("last_minjust_date", date_to.isoformat())

        dur = time.monotonic() - t0
        await db.finish_sync_log(
            log_id,
            new_companies=total_new, updated_companies=total_upd,
            status="ok", duration_sec=dur,
        )
        log.info("Minjust готово: %d новых, %d обновлено за %.1f с", total_new, total_upd, dur)

    except Exception as e:
        dur = time.monotonic() - t0
        await db.finish_sync_log(log_id, status="error", error_message=str(e), duration_sec=dur)
        log.error("Minjust ошибка: %s", e, exc_info=True)
        raise

    return {"new": total_new, "updated": total_upd, "days": days_with_data}


# ── Еженедельная: налоги текущего года ───────────────────────────────────────

async def refresh_tax_current(year: int | None = None) -> dict:
    """
    Обновляет налоговые данные текущего года для всех активных компаний.
    """
    if year is None:
        year = date.today().year

    log.info("Budget: обновление налогов за %d", year)
    log_id = await db.start_sync_log("weekly")
    t0 = time.monotonic()

    try:
        tins = await db.get_all_tins(state_filter=None)
        log.info("  Компаний в БД: %d", len(tins))

        total_new = total_upd = 0
        batch_size = 5_000

        def progress(done, total):
            pct = done / total * 100
            log.info("  Налоги: %.1f%% (%d/%d)", pct, done, total)

        for i in range(0, len(tins), batch_size):
            chunk = tins[i : i + batch_size]
            records = await budget.fetch_tax_batch(
                chunk, years=[year],
                concurrency=config.BUDGET_CONCURRENCY,
                progress_cb=progress if i == 0 else None,
            )
            n, u = await db.upsert_tax_payments(records)
            await db.upsert_payment_categories(records)
            total_new += n
            total_upd += u

        dur = time.monotonic() - t0
        await db.finish_sync_log(
            log_id,
            new_tax=total_new, updated_tax=total_upd,
            status="ok", duration_sec=dur,
        )
        log.info("Budget готово: %d новых, %d обновлено за %.1f с", total_new, total_upd, dur)

    except Exception as e:
        dur = time.monotonic() - t0
        await db.finish_sync_log(log_id, status="error", error_message=str(e), duration_sec=dur)
        log.error("Budget ошибка: %s", e, exc_info=True)
        raise

    return {"new_tax": total_new, "updated_tax": total_upd}


# ── Ежемесячная: полная проверка налогов всех лет ────────────────────────────

async def full_tax_refresh() -> dict:
    """
    Обновляет налоги за ВСЕ годы (2020..текущий) для всех компаний.
    Запускается ежемесячно.
    """
    years = config.BUDGET_YEARS
    log.info("Budget: ПОЛНОЕ обновление налогов за %s", years)
    log_id = await db.start_sync_log("monthly")
    t0 = time.monotonic()

    try:
        tins = await db.get_all_tins()
        log.info("  Компаний: %d, лет: %d, задач: %d", len(tins), len(years), len(tins)*len(years))

        total_new = total_upd = 0
        batch_size = 2_000

        for i in range(0, len(tins), batch_size):
            chunk = tins[i : i + batch_size]
            records = await budget.fetch_tax_batch(
                chunk, years=years,
                concurrency=config.BUDGET_CONCURRENCY,
            )
            n, u = await db.upsert_tax_payments(records)
            await db.upsert_payment_categories(records)
            total_new += n
            total_upd += u
            log.info("  Батч %d/%d: +%d новых, ~%d обновлено", i//batch_size+1, -(-len(tins)//batch_size), n, u)

        dur = time.monotonic() - t0
        await db.finish_sync_log(
            log_id,
            new_tax=total_new, updated_tax=total_upd,
            status="ok", duration_sec=dur,
        )
        log.info("Полное обновление готово: %d новых, %d обновлено за %.1f с", total_new, total_upd, dur)

    except Exception as e:
        dur = time.monotonic() - t0
        await db.finish_sync_log(log_id, status="error", error_message=str(e), duration_sec=dur)
        log.error("Полное обновление ошибка: %s", e, exc_info=True)
        raise

    return {"new_tax": total_new, "updated_tax": total_upd}


# ── Первоначальная загрузка (bootstrap) ──────────────────────────────────────

async def initial_load(date_from: date | None = None) -> dict:
    """
    Загружает всё с нуля: компании 2020..вчера + налоги всех лет.
    Используется при первом запуске или полном сбросе.
    """
    log.info("=== ПЕРВОНАЧАЛЬНАЯ ЗАГРУЗКА ===")
    companies_result = await fetch_new_companies(
        date_from=date_from or config.MINJUST_INITIAL_DATE,
        date_to=date.today() - timedelta(days=1),
    )
    tax_result = await full_tax_refresh()
    return {**companies_result, **tax_result}

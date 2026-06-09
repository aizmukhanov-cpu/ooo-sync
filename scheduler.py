"""
APScheduler-обёртка. Настраивает три cron-задания:
  - daily   03:00  — новые компании за последние 2 дня
  - sunday  04:00  — налоги текущего года
  - monthly 1st    — полное обновление налогов всех лет
"""
import asyncio
import logging
import signal
from datetime import date

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron     import CronTrigger

import config
import db
import sync
import telegram_notify as tg

log = logging.getLogger(__name__)


# ── Задания ───────────────────────────────────────────────────────────────────

async def job_daily():
    log.info("[DAILY] Запуск ежедневной синхронизации...")
    try:
        result = await sync.fetch_new_companies()
        log.info("[DAILY] Готово: %s", result)
        # Отправляем дайджест в Telegram
        await tg.send_daily_digest(config.DATABASE_URL)
    except Exception as e:
        log.error("[DAILY] Ошибка: %s", e, exc_info=True)


async def job_weekly():
    log.info("[WEEKLY] Запуск еженедельного обновления налогов...")
    try:
        result = await sync.refresh_tax_current()
        log.info("[WEEKLY] Готово: %s", result)
    except Exception as e:
        log.error("[WEEKLY] Ошибка: %s", e, exc_info=True)


async def job_monthly():
    log.info("[MONTHLY] Запуск ежемесячного полного обновления...")
    try:
        result = await sync.full_tax_refresh()
        log.info("[MONTHLY] Готово: %s", result)
    except Exception as e:
        log.error("[MONTHLY] Ошибка: %s", e, exc_info=True)


# ── Планировщик ───────────────────────────────────────────────────────────────

def build_scheduler() -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler(timezone="Asia/Bishkek")

    # Ежедневно в 03:00
    scheduler.add_job(
        job_daily,
        CronTrigger(**config.SCHEDULE_COMPANIES),
        id="daily_companies",
        name="Новые ООО (Minjust)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # Каждое воскресенье в 04:00
    scheduler.add_job(
        job_weekly,
        CronTrigger(**config.SCHEDULE_TAX_WEEKLY),
        id="weekly_tax",
        name="Налоги текущего года (Budget)",
        replace_existing=True,
        misfire_grace_time=3600,
    )

    # 1-го числа каждого месяца в 05:00
    scheduler.add_job(
        job_monthly,
        CronTrigger(**config.SCHEDULE_CHANGES),
        id="monthly_full",
        name="Полное обновление налогов",
        replace_existing=True,
        misfire_grace_time=7200,
    )

    return scheduler


async def run_scheduler():
    """Запускает планировщик и ждёт сигнала завершения."""
    await db.init_pool(config.DATABASE_URL)
    scheduler = build_scheduler()
    scheduler.start()

    total = await db.count_companies()
    log.info("Планировщик запущен. Компаний в БД: %d", total)
    log.info("Расписание:")
    for job in scheduler.get_jobs():
        log.info("  - %s: следующий запуск %s", job.name, job.next_run_time)

    # Ждём SIGINT/SIGTERM
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    await stop_event.wait()
    log.info("Остановка планировщика...")
    scheduler.shutdown(wait=False)
    await db.close_pool()

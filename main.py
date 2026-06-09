#!/usr/bin/env python3
import sys, os
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
"""
Точка входа сервиса синхронизации ООО.

Использование:
  python main.py schedule           — запустить планировщик (daemon)
  python main.py run companies      — разовый запуск: новые компании
  python main.py run tax            — разовый запуск: налоги текущего года
  python main.py run full-tax       — разовый запуск: все налоги (все годы)
  python main.py run bootstrap      — первоначальная загрузка с нуля
  python main.py status             — статус БД и последние синхронизации
  python main.py setup              — создать таблицы (setup.sql)
"""
import argparse
import asyncio
import logging
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import config
import db
import sync
import scheduler as sched_module

# ── Логирование ───────────────────────────────────────────────────────────────

def setup_logging(level: str = "INFO"):
    fmt = "%(asctime)s  %(levelname)-8s  %(name)s  %(message)s"
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=fmt,
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(config.LOG_FILE, encoding="utf-8"),
        ],
    )
    # Приглушить апшедулер
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


# ── Команды ───────────────────────────────────────────────────────────────────

async def cmd_setup():
    """Создаёт таблицы в БД."""
    import asyncpg
    sql_path = Path(__file__).parent / "setup.sql"
    sql = sql_path.read_text(encoding="utf-8")

    conn = await asyncpg.connect(config.DATABASE_URL)
    try:
        await conn.execute(sql)
        print("Таблицы созданы (или уже существуют).")
    finally:
        await conn.close()


async def cmd_status():
    """Выводит статус БД."""
    await db.init_pool(config.DATABASE_URL)
    try:
        count = await db.count_companies()
        last_date = await db.get_checkpoint("last_minjust_date")
        logs = await db.get_last_sync_logs(5)

        print(f"\n{'='*60}")
        print(f"  ООО в БД:           {count:,}")
        print(f"  Последняя дата:     {last_date or 'нет'}")
        print(f"\n  Последние синхронизации:")
        for lg in logs:
            print(
                f"    [{lg['id']:4d}] {lg['created_at'].strftime('%Y-%m-%d %H:%M')}"
                f"  {lg['sync_type']:8s}  {lg['status']:7s}"
                f"  +{lg['new_companies']} cmp  +{lg['new_tax_records']} tax"
                f"  {lg['duration_seconds']:.1f}s"
            )
        print(f"{'='*60}\n")
    finally:
        await db.close_pool()


async def cmd_run(what: str, date_from_str: str | None, date_to_str: str | None):
    await db.init_pool(config.DATABASE_URL)
    try:
        if what == "companies":
            df = date.fromisoformat(date_from_str) if date_from_str else None
            dt = date.fromisoformat(date_to_str)   if date_to_str   else None
            result = await sync.fetch_new_companies(df, dt)
            print(f"Готово: {result}")

        elif what == "tax":
            year = int(date_from_str) if date_from_str and date_from_str.isdigit() else None
            result = await sync.refresh_tax_current(year)
            print(f"Готово: {result}")

        elif what == "full-tax":
            result = await sync.full_tax_refresh()
            print(f"Готово: {result}")

        elif what == "bootstrap":
            df = date.fromisoformat(date_from_str) if date_from_str else None
            result = await sync.initial_load(df)
            print(f"Готово: {result}")

        else:
            print(f"Неизвестная команда: {what}")
            print("Доступно: companies | tax | full-tax | bootstrap")
            sys.exit(1)
    finally:
        await db.close_pool()


async def cmd_schedule():
    await sched_module.run_scheduler()


# ── main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Сервис синхронизации ООО (Minjust + Budget)"
    )
    parser.add_argument(
        "command",
        choices=["schedule", "run", "status", "setup"],
        help="Что запустить",
    )
    parser.add_argument(
        "subcommand",
        nargs="?",
        help="Для 'run': companies | tax | full-tax | bootstrap",
    )
    parser.add_argument("--from", dest="date_from", help="Дата начала (YYYY-MM-DD или год)")
    parser.add_argument("--to",   dest="date_to",   help="Дата конца  (YYYY-MM-DD)")
    parser.add_argument("--db",   dest="db_url",    help="DATABASE_URL (переопределить config)")
    parser.add_argument("--log",  dest="log_level",  default=config.LOG_LEVEL)

    args = parser.parse_args()
    setup_logging(args.log_level)

    if args.db_url:
        config.DATABASE_URL = args.db_url

    if args.command == "setup":
        asyncio.run(cmd_setup())
    elif args.command == "status":
        asyncio.run(cmd_status())
    elif args.command == "schedule":
        asyncio.run(cmd_schedule())
    elif args.command == "run":
        if not args.subcommand:
            parser.error("Укажите подкоманду: companies | tax | full-tax | bootstrap")
        asyncio.run(cmd_run(args.subcommand, args.date_from, args.date_to))


if __name__ == "__main__":
    main()

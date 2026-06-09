"""
Конфигурация сервиса синхронизации ООО.
Все настройки берутся из переменных окружения.

Для локального запуска создай .env файл или задай переменные вручную.
"""
import os
from datetime import date

# ── Database ─────────────────────────────────────────────────────────────────
DATABASE_URL = os.environ["DATABASE_URL"]

# ── Telegram ──────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")

# ── Minjust API ───────────────────────────────────────────────────────────────
MINJUST_BASE_URL  = "https://online.minjust.gov.kg/register/api/v1/record"
MINJUST_PAGE_SIZE = 10
MINJUST_DELAY     = 0.2
MINJUST_RETRIES   = 3

MINJUST_INITIAL_DATE = date(2020, 1, 1)

# ── Budget API ────────────────────────────────────────────────────────────────
BUDGET_BASE_URL    = "https://budget.okmot.kg/api/income/tin"
BUDGET_YEARS       = list(range(2020, date.today().year + 1))
BUDGET_CONCURRENCY = 40
BUDGET_DELAY       = 0.05

# ── Расписание ────────────────────────────────────────────────────────────────
SCHEDULE_COMPANIES  = {"hour": 10, "minute": 0}
SCHEDULE_TAX_WEEKLY = {"day_of_week": "sun", "hour": 4, "minute": 0}
SCHEDULE_CHANGES    = {"day": 1, "hour": 5, "minute": 0}

# ── Логирование ───────────────────────────────────────────────────────────────
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FILE  = os.getenv("LOG_FILE", "ooo_sync.log")

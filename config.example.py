"""
Пример конфига. Скопируй в config.py и заполни значения.
  cp config.example.py config.py
"""
import os
from datetime import date

DATABASE_URL       = os.environ.get("DATABASE_URL", "postgresql://user:pass@host/dbname?sslmode=require")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")

MINJUST_BASE_URL  = "https://online.minjust.gov.kg/register/api/v1/record"
MINJUST_PAGE_SIZE = 10
MINJUST_DELAY     = 0.2
MINJUST_RETRIES   = 3
MINJUST_INITIAL_DATE = date(2020, 1, 1)

BUDGET_BASE_URL    = "https://budget.okmot.kg/api/income/tin"
BUDGET_YEARS       = list(range(2020, date.today().year + 1))
BUDGET_CONCURRENCY = 40
BUDGET_DELAY       = 0.05

SCHEDULE_COMPANIES  = {"hour": 10, "minute": 0}
SCHEDULE_TAX_WEEKLY = {"day_of_week": "sun", "hour": 4, "minute": 0}
SCHEDULE_CHANGES    = {"day": 1, "hour": 5, "minute": 0}

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FILE  = os.getenv("LOG_FILE", "ooo_sync.log")

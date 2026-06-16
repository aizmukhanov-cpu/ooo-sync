"""
PythonAnywhere WSGI entry point.
Содержимое этого файла копируется в /var/www/ExchangeRate_pythonanywhere_com_wsgi.py
(или вставляется через панель Web Apps → WSGI configuration file).
"""
import sys
import os

sys.path.insert(0, "/home/ExchangeRate/osoo/ooo_sync")

os.environ.setdefault("DATABASE_URL", "")       # задаётся в панели PA → Web → Environment variables
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "")
os.environ.setdefault("TELEGRAM_CHAT_ID", "")

from web_app import app as application  # noqa: E402  (PythonAnywhere ищет переменную "application")

#!/usr/bin/env python3
"""
Ночное обновление (PythonAnywhere Scheduled Task, 20:00 UTC = 02:00 Бишкек):
  1. компании, зарегистрированные за вчера (и два дня перед ним);
  2. понемногу пропущенные дни с конца июня 2026;
  3. порция платежей в бюджет (седьмая часть компаний за ночь);
  4. по понедельникам — новые компании с сайта коллеги (import_new.py).
Telegram не используется. С ключом --payments-only Минюст не запрашивается. Ответы 403/429 останавливают запросы к Минюсту до следующей ночи.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg2

import config
from minjust_client import BASE_URL, HEADERS, PAGE_SIZE, parse_record, tin_for_date

PAUSE = 10                              # секунд между запросами к Минюсту
GAP_START = date(2026, 6, 26)
GAP_END = date(2026, 12, 19)
GAP_DAYS_PER_NIGHT = 15
PAYMENTS_FROM = date(2026, 12, 27)      # раньше идёт разовая полная загрузка

FIELDS = ["tin", "registration_date", "registration_number", "legal_form",
          "name_ru", "name_ky", "name_en", "executive", "state", "stat_no"]


def get_page(tin, page):
    url = f"{BASE_URL}?tin={tin}&operator=AND&page={page}&size={PAGE_SIZE}"
    for attempt in range(3):
        time.sleep(PAUSE)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429, 451) or attempt == 2:
                raise
        except Exception:
            if attempt == 2:
                raise


def fetch_day(d):
    records, page = [], 0
    while True:
        data = get_page(tin_for_date(d), page)
        records += [r for r in map(parse_record, data.get("content") or []) if r["tin"]]
        page += 1
        if page >= data.get("totalPages", 1):
            return records


def save_companies(conn, records):
    new = updated = 0
    with conn, conn.cursor() as cur:
        for rec in records:
            cur.execute("SELECT state, executive, name_ru FROM ooo_companies WHERE tin=%s", (rec["tin"],))
            old = cur.fetchone()
            if old is None:
                cur.execute(f"INSERT INTO ooo_companies ({', '.join(FIELDS)}) "
                            f"VALUES ({', '.join(['%s'] * len(FIELDS))}) ON CONFLICT (tin) DO NOTHING",
                            [rec[f] for f in FIELDS])
                new += 1
                continue
            changes = [(f, o, rec[f]) for f, o in zip(("state", "executive", "name_ru"), old)
                       if rec[f] and rec[f] != o]
            if not changes:
                continue
            sets = ", ".join(f"{f}=%s" for f, _, _ in changes)
            cur.execute(f"UPDATE ooo_companies SET {sets}, last_updated_at=now() WHERE tin=%s",
                        [v for _, _, v in changes] + [rec["tin"]])
            for f, o, v in changes:
                cur.execute("INSERT INTO ooo_company_changes (tin, field_changed, old_value, new_value) "
                            "VALUES (%s,%s,%s,%s)", (rec["tin"], f, o, v))
            updated += 1
    return new, updated


def get_state(conn, key, default):
    with conn, conn.cursor() as cur:
        cur.execute("SELECT value FROM ooo_sync_state WHERE key=%s", (key,))
        row = cur.fetchone()
    return date.fromisoformat(row[0]) if row else default


def set_state(conn, key, value):
    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ooo_sync_state (key, value) VALUES (%s,%s) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value, updated_at=now()",
                    (key, value.isoformat()))


def sync_companies(conn, yesterday):
    last = get_state(conn, "last_minjust_date", GAP_END)
    fresh_from = max(last - timedelta(days=2), GAP_END + timedelta(days=1))
    fresh = [fresh_from + timedelta(days=i) for i in range((yesterday - fresh_from).days + 1)][:20]
    gap_from = get_state(conn, "gap_next_date", GAP_START)
    gap = [gap_from + timedelta(days=i) for i in range(GAP_DAYS_PER_NIGHT)]
    gap = [d for d in gap if d <= GAP_END]

    new = updated = 0
    status, error = "ok", None
    started = time.monotonic()
    try:
        for key, days in (("last_minjust_date", fresh), ("gap_next_date", gap)):
            for d in days:
                n, u = save_companies(conn, fetch_day(d))
                new, updated = new + n, updated + u
                set_state(conn, key, d if key == "last_minjust_date" else d + timedelta(days=1))
                print(f"{d}: новых {n}, изменено {u}", flush=True)
    except Exception as e:
        status, error = "error", str(e)[:500]
        print("Минюст, остановлено:", error, flush=True)

    with conn, conn.cursor() as cur:
        cur.execute("INSERT INTO ooo_sync_log (sync_type, date_from, date_to, new_companies, updated_companies, "
                    "status, error_message, duration_seconds) VALUES ('daily',%s,%s,%s,%s,%s,%s,%s)",
                    (min(fresh, default=None), max(fresh, default=None), new, updated, status, error,
                     round(time.monotonic() - started, 2)))
    print(f"компании: новых {new}, изменено {updated}, статус {status}", flush=True)
    return status == "ok"


def main():
    today = datetime.now(ZoneInfo("Asia/Bishkek")).date()
    ok = True
    if "--payments-only" not in sys.argv:       # PythonAnywhere: Минюст отвечает ему 451
        conn = psycopg2.connect(config.DATABASE_URL)
        ok = sync_companies(conn, today - timedelta(days=1))
        conn.close()

    if today.weekday() == 0:
        script = Path(__file__).with_name("import_new.py")
        ok = subprocess.run([sys.executable, "-u", str(script)]).returncode == 0 and ok

    # До PAYMENTS_FROM задача продолжает разовую полную загрузку с места остановки
    mode = "--slice" if today >= PAYMENTS_FROM else "--new-first"
    script = Path(__file__).with_name("refresh_tax.py")
    env = {**os.environ, "DATABASE_URL": config.DATABASE_URL}
    ok = subprocess.run([sys.executable, "-u", str(script), mode], env=env).returncode == 0 and ok
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

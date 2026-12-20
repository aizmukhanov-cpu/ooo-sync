#!/usr/bin/env python3
"""
Щадящее обновление платежей в бюджет за год: сначала крупнейшие плательщики
(по 2025 г.), затем компании, зарегистрированные с --new-since.

  DATABASE_URL=... python refresh_tax.py --check          сверить с базой, ничего не писать
  DATABASE_URL=... python refresh_tax.py                  обновить
  DATABASE_URL=... python refresh_tax.py --slice          седьмая часть компаний (по дню недели)
Повторный запуск продолжает с места остановки (tax_progress_<год>.txt).
"""
import argparse, json, os, sys, time, urllib.error, urllib.request, zlib
from collections import defaultdict
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

import psycopg2
import psycopg2.extras

from budget_client import BASE_URL, HEADERS, _parse_sum, categorize

INTERVAL = 0.5   # не чаще 2 запросов в секунду


def fetch(tin, year):
    url = f"{BASE_URL}?tin={tin}&year={year}&startMonth=1&endMonth=12"
    with urllib.request.urlopen(urllib.request.Request(url, headers=HEADERS), timeout=30) as r:
        data = json.load(r)
    if "Sum" not in data:
        raise ValueError(f"неожиданный ответ: {str(data)[:100]}")
    items = data.get("List") or []
    cats = defaultdict(lambda: [0.0, 0])
    for item in items:
        c = cats[categorize(item.get("Description") or "")]
        c[0] += _parse_sum(item.get("Amount"))
        c[1] += 1
    return _parse_sum(data.get("Sum")), len(items), cats


def save(conn, year, batch):
    taxes = [(t, year, total, n) for t, total, n, _ in batch if total > 0]
    cats = [(t, year, name, s, n) for t, total, _, c in batch if total > 0 for name, (s, n) in c.items()]
    with conn, conn.cursor() as cur:
        if taxes:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO ooo_tax_payments AS p (tin, year, total_som, transaction_count) VALUES %s
                ON CONFLICT (tin, year) DO UPDATE SET total_som=EXCLUDED.total_som,
                  transaction_count=EXCLUDED.transaction_count, last_updated_at=now()""", taxes)
        if cats:
            psycopg2.extras.execute_values(cur, """
                INSERT INTO ooo_payment_categories (tin, year, category, total_som, transaction_count) VALUES %s
                ON CONFLICT (tin, year, category) DO UPDATE SET total_som=EXCLUDED.total_som,
                  transaction_count=EXCLUDED.transaction_count, last_updated_at=now()""", cats)


def queue(conn, year, new_since, new_first=False):
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT tin FROM ooo_tax_payments WHERE year IN (%s, %s) AND total_som > 0
                       GROUP BY tin ORDER BY coalesce(sum(total_som) FILTER (WHERE year=%s), 0) DESC, tin""",
                    (year - 1, year, year - 1))
        payers = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT tin FROM ooo_companies WHERE registration_date >= %s ORDER BY registration_date DESC", (new_since,))
        known = set(payers)
        new = [r[0] for r in cur.fetchall() if r[0] not in known]
        return new + payers if new_first else payers + new


def check(conn, year):
    with conn, conn.cursor() as cur:
        cur.execute("""SELECT tin, total_som FROM ooo_tax_payments WHERE year=%s AND total_som > 0
                       ORDER BY total_som DESC OFFSET 20 LIMIT 5""", (year,))
        for tin, stored in cur.fetchall():
            total, n, _ = fetch(tin, year)
            print(f"{tin} {year}: в базе {float(stored):,.0f}, сейчас {total:,.0f}, платежей {n}")
            time.sleep(INTERVAL)


def age(path):
    return time.time() - path.stat().st_mtime if path.exists() else float("inf")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--year", type=int, default=date.today().year)
    p.add_argument("--new-since", default=str(date.today() - timedelta(days=365)))
    p.add_argument("--slice", action="store_true")
    p.add_argument("--new-first", action="store_true")
    p.add_argument("--check", action="store_true")
    args = p.parse_args()
    conn = psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=30)
    if args.check:
        return check(conn, args.year - 1)

    progress = Path(__file__).with_name(f"tax_progress_{args.year}.txt")
    # Чтобы две копии не шли одновременно (в т.ч. на разных серверах с общими файлами)
    alive = progress.with_name(f"tax_alive_{args.year}")
    if not args.slice and (age(alive) < 600 or age(progress) < 1800):
        print("загрузка уже идёт в другом процессе, выхожу", flush=True)
        return
    done = set(progress.read_text().split()) if progress.exists() and not args.slice else set()
    tins = [t for t in queue(conn, args.year, args.new_since, args.new_first) if t not in done]
    if args.slice:
        tins = [t for t in tins if zlib.crc32(t.encode()) % 7 == date.today().weekday()]
    print(f"в очереди {len(tins)}, уже сделано {len(done)}", flush=True)

    batch, errors_in_row, limited, ok, failed, paid, stop = [], 0, 0, 0, 0, 0, None

    def flush():
        nonlocal batch
        if not batch:
            return
        for attempt in range(3):
            try:
                # Neon закрывает простаивающие соединения, поэтому на каждую порцию новое
                with closing(psycopg2.connect(os.environ["DATABASE_URL"], connect_timeout=30)) as db:
                    save(db, args.year, batch)
                break
            except (psycopg2.OperationalError, psycopg2.InterfaceError) as e:
                if attempt == 2:
                    raise
                print(f"база: {e!r}, повторяю"[:200], flush=True)
                time.sleep(30)
        if not args.slice:
            with progress.open("a") as f:
                f.write("".join(f"{b[0]}\n" for b in batch))
        batch = []

    try:
        for i, tin in enumerate(tins, 1):
            started = time.monotonic()
            if not args.slice:
                alive.touch()
            try:
                total, n, cats = fetch(tin, args.year)
                batch.append((tin, total, n, cats))
                ok, paid, errors_in_row, limited = ok + 1, paid + (total > 0), 0, 0
            except urllib.error.HTTPError as e:
                failed, errors_in_row = failed + 1, errors_in_row + 1
                if e.code == 403:
                    stop = "HTTP 403: доступ закрыт"
                elif e.code == 429:
                    limited += 1
                    if limited >= 3:
                        stop = "HTTP 429 три раза подряд"
                    else:
                        wait = e.headers.get("Retry-After", "")
                        time.sleep(int(wait) if wait.isdigit() else 180 * limited)
                else:
                    print(f"{tin}: HTTP {e.code}", flush=True)
            except Exception as e:
                failed, errors_in_row = failed + 1, errors_in_row + 1
                print(f"{tin}: {e!r}"[:200], flush=True)
                time.sleep(5)
            if errors_in_row >= 10:
                stop = "10 ошибок подряд"
            if stop:
                print("остановлено:", stop, flush=True)
                break
            if len(batch) >= 100:
                flush()
            if i % 500 == 0:
                print(f"{time.strftime('%H:%M')} {i}/{len(tins)} с платежами {paid}, ошибок {failed}", flush=True)
            time.sleep(max(0, INTERVAL - (time.monotonic() - started)))
    finally:
        flush()
    print(f"итог: обработано {ok}, с платежами за {args.year} {paid}, ошибок {failed}", flush=True)
    sys.exit(1 if stop else 0)


if __name__ == "__main__":
    main()

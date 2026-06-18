#!/usr/bin/env python3
"""
Scraper: ГКЭД коды из открытого API online.minjust.gov.kg
Итерирует по ~808 кодам, собирает TIN → (ГКЭД, UUID) и пишет в ooo_gked_codes.
UUID нужен для последующего on-demand скачивания PDF из /public/record/{uuid}/report.
Запуск: python gked_scraper.py [--resume]
"""
import os, sys, time, logging, argparse
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import requests
import psycopg2
import psycopg2.extras
import config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("/tmp/gked_scraper.log")],
)
log = logging.getLogger(__name__)

BASE      = "https://online.minjust.gov.kg/register/api/v1"
HEADERS   = {
    "Accept": "application/json",
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
}
PAGE_SIZE   = 50
SLEEP_SEC   = 0.6
RETRY_SLEEP = 5


def get_gked_codes(session):
    r = session.get(f"{BASE}/gked", headers=HEADERS, timeout=10)
    r.raise_for_status()
    return [(item["id"], item["title"]["ru"]) for item in r.json()]


def fetch_page(session, code, page, retries=3):
    for attempt in range(retries):
        try:
            r = session.get(
                f"{BASE}/record",
                params={"operator": "AND", "page": page, "size": PAGE_SIZE, "activity": code},
                headers=HEADERS,
                timeout=15,
            )
            r.raise_for_status()
            data = r.json()
            # Each content item has: id (UUID), tin, fullName, executive, state, ...
            rows = [(c["tin"], c["id"]) for c in data.get("content", [])]
            total_pages = data.get("totalPages", 1)
            return rows, total_pages
        except Exception as e:
            if attempt < retries - 1:
                log.warning(f"  Попытка {attempt+1}/{retries} для {code} p{page}: {e}")
                time.sleep(RETRY_SLEEP)
            else:
                raise


def upsert_batch(conn, records, gked_code, gked_name):
    """records = list of (tin, uuid_str)"""
    rows = [(tin, gked_code, gked_name, uuid_str) for tin, uuid_str in records]
    with conn.cursor() as cur:
        psycopg2.extras.execute_values(cur, """
            INSERT INTO ooo_gked_codes (tin, gked_code, gked_name, minjust_id)
            VALUES %s
            ON CONFLICT (tin) DO UPDATE SET
                gked_code  = EXCLUDED.gked_code,
                gked_name  = EXCLUDED.gked_name,
                minjust_id = EXCLUDED.minjust_id,
                fetched_at = NOW()
        """, rows)
    conn.commit()


def get_already_processed_codes(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT DISTINCT gked_code FROM ooo_gked_codes")
        return {row[0] for row in cur.fetchall()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", action="store_true", help="Пропустить уже обработанные коды")
    args = parser.parse_args()

    conn = psycopg2.connect(config.DATABASE_URL)
    log.info("Подключились к БД")

    done_codes = get_already_processed_codes(conn) if args.resume else set()
    if done_codes:
        log.info(f"Режим --resume: пропускаем {len(done_codes)} уже обработанных кодов")

    session = requests.Session()

    log.info("Получаем список ГКЭД кодов...")
    codes = get_gked_codes(session)
    log.info(f"Всего кодов: {len(codes)}")

    total_inserted = 0
    for i, (code, name) in enumerate(codes):
        if args.resume and code in done_codes:
            continue

        page       = 0
        code_count = 0

        while True:
            try:
                records, total_pages = fetch_page(session, code, page)
            except Exception as e:
                log.error(f"[{code}] Страница {page} — пропускаем: {e}")
                break

            if records:
                upsert_batch(conn, records, code, name)
                code_count    += len(records)
                total_inserted += len(records)

            if page + 1 >= total_pages:
                break

            page += 1
            time.sleep(SLEEP_SEC)

        if code_count > 0:
            log.info(f"[{i+1}/{len(codes)}] {code} — {name[:40]}: {code_count} | Итого: {total_inserted}")
        time.sleep(SLEEP_SEC)

    log.info(f"Готово! Записей TIN→ГКЭД: {total_inserted}")
    conn.close()


if __name__ == "__main__":
    main()

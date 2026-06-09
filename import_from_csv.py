#!/usr/bin/env python3
"""
Быстрый импорт первоначальной базы из уже собранных CSV-файлов.

Источники:
  minjust_all.csv          — 66k компаний 2020-2026
  minjust_pre2020_final.csv — 97k компаний 1991-2019
  tax_payments.csv          — 265k строк налоговых платежей

Запуск:
  python import_from_csv.py
  python import_from_csv.py --db postgresql://user:pass@host/clm_db
  python import_from_csv.py --only companies   # только компании
  python import_from_csv.py --only tax         # только налоги
"""
import argparse
import asyncio
import csv
import logging
import sys
import time
from datetime import date
from pathlib import Path

import config

import asyncpg

# ── Пути к файлам ─────────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).parent.parent   # /Users/adal/Desktop/CLM/

CSV_COMPANIES = [
    BASE_DIR / "minjust_all.csv",
    BASE_DIR / "minjust_pre2020_final.csv",
]
CSV_TAX = BASE_DIR / "tax_payments.csv"

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

BATCH = 2_000   # строк за одну транзакцию


# ── Компании ─────────────────────────────────────────────────────────────────

def parse_date(s: str):
    """'2020-01-08' → date, или None."""
    if not s:
        return None
    try:
        return date.fromisoformat(s.strip())
    except ValueError:
        return None


def read_companies_csv(path: Path) -> list[tuple]:
    """
    Читает CSV компаний. Возвращает list of tuples:
    (tin, reg_date, reg_num, legal_form, name_ru, name_ky, name_en, executive, state, stat_no)
    """
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            tin = (row.get("tin") or "").strip()
            if not tin or not tin.startswith("0"):
                continue   # пропускаем ИП и пустые
            rows.append((
                tin,
                parse_date(row.get("registrationDate")),
                (row.get("registrationNumber") or "")[:50],
                (row.get("legalForm") or "")[:100],
                (row.get("nameRu") or "")[:500],
                (row.get("nameKy") or "")[:500],
                (row.get("nameEn") or "")[:500],
                (row.get("executive") or "")[:200],
                (row.get("state") or "")[:50],
                (row.get("statNo") or "")[:50],
            ))
    return rows


async def import_companies(conn: asyncpg.Connection) -> int:
    """Bulk-вставка компаний из CSV. Возвращает кол-во вставленных строк."""
    # Собираем все строки, дедупликация по TIN (последняя запись побеждает)
    all_rows: dict[str, tuple] = {}

    for path in CSV_COMPANIES:
        if not path.exists():
            log.warning("Файл не найден: %s", path)
            continue
        rows = read_companies_csv(path)
        for row in rows:
            all_rows[row[0]] = row   # tin → tuple
        log.info("  %s: %d строк прочитано", path.name, len(rows))

    unique = list(all_rows.values())
    log.info("Компаний уникальных (по ИНН): %d", len(unique))

    inserted = 0
    t0 = time.monotonic()

    for i in range(0, len(unique), BATCH):
        batch = unique[i : i + BATCH]
        await conn.executemany(
            """
            INSERT INTO ooo_companies
                (tin, registration_date, registration_number, legal_form,
                 name_ru, name_ky, name_en, executive, state, stat_no)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
            ON CONFLICT (tin) DO UPDATE SET
                state           = EXCLUDED.state,
                executive       = EXCLUDED.executive,
                name_ru         = EXCLUDED.name_ru,
                name_ky         = EXCLUDED.name_ky,
                name_en         = EXCLUDED.name_en,
                legal_form      = EXCLUDED.legal_form,
                stat_no         = EXCLUDED.stat_no,
                last_updated_at = now()
            """,
            batch,
        )
        inserted += len(batch)
        pct = inserted / len(unique) * 100
        elapsed = time.monotonic() - t0
        log.info("  Компании: %d/%d (%.1f%%)  %.1f с", inserted, len(unique), pct, elapsed)

    # Обновляем checkpoint — последняя дата из данных
    max_date = max((r[1] for r in unique if r[1]), default=None)
    if max_date:
        await conn.execute(
            """
            INSERT INTO ooo_sync_state (key, value, updated_at)
            VALUES ('last_minjust_date', $1, now())
            ON CONFLICT (key) DO UPDATE SET value=$1, updated_at=now()
            """,
            max_date.isoformat(),
        )
        log.info("Checkpoint: last_minjust_date = %s", max_date)

    return inserted


# ── Налоги ────────────────────────────────────────────────────────────────────

def read_tax_csv(path: Path) -> list[tuple]:
    """
    Читает tax_payments.csv. Возвращает list of tuples:
    (tin, year, total_som, transaction_count)
    """
    rows = []
    with open(path, encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            tin = (row.get("tin") or "").strip()
            if not tin:
                continue
            try:
                year = int(row.get("year", 0))
                total = float(row.get("total_som", 0) or 0)
                count = int(row.get("count", 0) or 0)
            except (ValueError, TypeError):
                continue
            if year < 2000 or year > 2030 or total <= 0:
                continue
            rows.append((tin, year, total, count))
    return rows


async def import_tax(conn: asyncpg.Connection) -> int:
    """Bulk-вставка налогов из CSV."""
    if not CSV_TAX.exists():
        log.warning("Файл не найден: %s", CSV_TAX)
        return 0

    rows = read_tax_csv(CSV_TAX)
    log.info("Налоговых строк: %d", len(rows))

    inserted = 0
    t0 = time.monotonic()

    for i in range(0, len(rows), BATCH):
        batch = rows[i : i + BATCH]
        await conn.executemany(
            """
            INSERT INTO ooo_tax_payments (tin, year, total_som, transaction_count)
            VALUES ($1,$2,$3,$4)
            ON CONFLICT (tin, year) DO UPDATE SET
                total_som         = EXCLUDED.total_som,
                transaction_count = EXCLUDED.transaction_count,
                last_updated_at   = now()
            """,
            batch,
        )
        inserted += len(batch)
        pct = inserted / len(rows) * 100
        elapsed = time.monotonic() - t0
        log.info("  Налоги:    %d/%d (%.1f%%)  %.1f с", inserted, len(rows), pct, elapsed)

    return inserted


# ── Итоговая статистика ────────────────────────────────────────────────────────

async def print_stats(conn: asyncpg.Connection):
    n_comp = await conn.fetchval("SELECT COUNT(*) FROM ooo_companies")
    n_tax  = await conn.fetchval("SELECT COUNT(*) FROM ooo_tax_payments")
    n_with = await conn.fetchval(
        "SELECT COUNT(DISTINCT tin) FROM ooo_tax_payments WHERE total_som > 0"
    )
    max_dt = await conn.fetchval("SELECT MAX(registration_date) FROM ooo_companies")
    log.info("\n%s", "="*50)
    log.info("  ooo_companies:    %d компаний", n_comp)
    log.info("  ooo_tax_payments: %d строк (%d уникальных ИНН)", n_tax, n_with)
    log.info("  Последняя дата регистрации: %s", max_dt)
    log.info("%s\n", "="*50)


# ── main ──────────────────────────────────────────────────────────────────────

async def run(db_url: str, only: str | None):
    conn = await asyncpg.connect(db_url)
    try:
        t0 = time.monotonic()
        log.info("=== Импорт первоначальной базы ===")

        if only in (None, "companies"):
            n = await import_companies(conn)
            log.info("Компании: вставлено/обновлено %d строк", n)

        if only in (None, "tax"):
            n = await import_tax(conn)
            log.info("Налоги: вставлено/обновлено %d строк", n)

        log.info("Итого времени: %.1f с", time.monotonic() - t0)
        await print_stats(conn)
    finally:
        await conn.close()


def main():
    parser = argparse.ArgumentParser(description="Импорт CSV → PostgreSQL")
    parser.add_argument(
        "--db",
        default=config.DATABASE_URL,
        help="DATABASE_URL",
    )
    parser.add_argument(
        "--only",
        choices=["companies", "tax"],
        default=None,
        help="Импортировать только companies или только tax",
    )
    args = parser.parse_args()
    asyncio.run(run(args.db, args.only))


if __name__ == "__main__":
    main()

"""
Работа с PostgreSQL через asyncpg.
Содержит: инициализация пула, CRUD для всех 4 таблиц.
"""
from __future__ import annotations
import asyncpg
import logging
from datetime import date, datetime
from typing import Optional, List

log = logging.getLogger(__name__)


# ── Пул соединений ────────────────────────────────────────────────────────────

_pool: Optional[asyncpg.Pool] = None


async def init_pool(dsn: str) -> asyncpg.Pool:
    global _pool
    _pool = await asyncpg.create_pool(dsn, min_size=2, max_size=10)
    log.info("БД: пул создан")
    return _pool


async def close_pool():
    global _pool
    if _pool:
        await _pool.close()
        log.info("БД: пул закрыт")


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Пул не инициализирован — вызовите init_pool() сначала")
    return _pool


# ── Checkpoint ────────────────────────────────────────────────────────────────

async def get_checkpoint(key: str) -> Optional[str]:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT value FROM ooo_sync_state WHERE key = $1", key
        )
        return row["value"] if row else None


async def set_checkpoint(key: str, value: str):
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO ooo_sync_state (key, value, updated_at)
            VALUES ($1, $2, now())
            ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = now()
            """,
            key, value,
        )


# ── Companies ─────────────────────────────────────────────────────────────────

async def upsert_companies(records: List[dict]) -> tuple:
    """
    Вставляет/обновляет компании. Возвращает (new_count, updated_count).
    """
    if not records:
        return 0, 0

    pool = get_pool()
    new_count = updated_count = 0

    async with pool.acquire() as conn:
        for rec in records:
            tin = rec.get("tin", "").strip()
            if not tin:
                continue

            existing = await conn.fetchrow(
                "SELECT tin, state, executive, name_ru FROM ooo_companies WHERE tin = $1", tin
            )

            if existing:
                # Детектируем изменения
                changes = []
                for field in ("state", "executive", "name_ru"):
                    old_val = existing[field]
                    new_val = rec.get(field)
                    if new_val and old_val != new_val:
                        changes.append((field, old_val, new_val))

                if changes:
                    await conn.execute(
                        """
                        UPDATE ooo_companies SET
                            state           = COALESCE($2, state),
                            executive       = COALESCE($3, executive),
                            name_ru         = COALESCE($4, name_ru),
                            name_ky         = COALESCE($5, name_ky),
                            name_en         = COALESCE($6, name_en),
                            legal_form      = COALESCE($7, legal_form),
                            stat_no         = COALESCE($8, stat_no),
                            last_updated_at = now()
                        WHERE tin = $1
                        """,
                        tin,
                        rec.get("state"), rec.get("executive"), rec.get("name_ru"),
                        rec.get("name_ky"), rec.get("name_en"), rec.get("legal_form"),
                        rec.get("stat_no"),
                    )
                    # Записываем изменения
                    for field, old_val, new_val in changes:
                        await conn.execute(
                            """
                            INSERT INTO ooo_company_changes (tin, field_changed, old_value, new_value)
                            VALUES ($1, $2, $3, $4)
                            """,
                            tin, field, old_val, new_val,
                        )
                    updated_count += 1
            else:
                await conn.execute(
                    """
                    INSERT INTO ooo_companies
                        (tin, registration_date, registration_number, legal_form,
                         name_ru, name_ky, name_en, executive, state, stat_no)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                    ON CONFLICT (tin) DO NOTHING
                    """,
                    tin,
                    rec.get("registration_date"),
                    rec.get("registration_number"),
                    rec.get("legal_form"),
                    rec.get("name_ru"),
                    rec.get("name_ky"),
                    rec.get("name_en"),
                    rec.get("executive"),
                    rec.get("state"),
                    rec.get("stat_no"),
                )
                new_count += 1

    return new_count, updated_count


async def get_all_tins(state_filter: Optional[str] = None) -> List[str]:
    """Возвращает все ИНН из БД (или только с заданным state)."""
    pool = get_pool()
    async with pool.acquire() as conn:
        if state_filter:
            rows = await conn.fetch(
                "SELECT tin FROM ooo_companies WHERE state = $1 ORDER BY tin", state_filter
            )
        else:
            rows = await conn.fetch("SELECT tin FROM ooo_companies ORDER BY tin")
        return [r["tin"] for r in rows]


async def count_companies() -> int:
    pool = get_pool()
    async with pool.acquire() as conn:
        return await conn.fetchval("SELECT COUNT(*) FROM ooo_companies")


# ── Tax payments ──────────────────────────────────────────────────────────────

async def upsert_tax_payments(records: List[dict]) -> tuple:
    """
    records — список dict(tin, year, total_som, transaction_count).
    Возвращает (new_count, updated_count).
    """
    if not records:
        return 0, 0

    pool = get_pool()
    new_count = updated_count = 0

    async with pool.acquire() as conn:
        for rec in records:
            tin  = rec["tin"]
            year = rec["year"]
            som  = rec.get("total_som", 0.0)
            cnt  = rec.get("transaction_count", 0)

            existing = await conn.fetchrow(
                "SELECT total_som FROM ooo_tax_payments WHERE tin=$1 AND year=$2", tin, year
            )
            if existing:
                if abs(float(existing["total_som"]) - som) > 0.01:
                    await conn.execute(
                        """
                        UPDATE ooo_tax_payments
                        SET total_som=$3, transaction_count=$4, last_updated_at=now()
                        WHERE tin=$1 AND year=$2
                        """,
                        tin, year, som, cnt,
                    )
                    updated_count += 1
            else:
                await conn.execute(
                    """
                    INSERT INTO ooo_tax_payments (tin, year, total_som, transaction_count)
                    VALUES ($1,$2,$3,$4) ON CONFLICT DO NOTHING
                    """,
                    tin, year, som, cnt,
                )
                new_count += 1

    return new_count, updated_count


# ── Payment categories ────────────────────────────────────────────────────────

async def upsert_payment_categories(records: List[dict]) -> int:
    """
    records — список dict(tin, year, total_som, categories).
    categories = {cat_name: {"sum": float, "count": int}}
    Возвращает кол-во строк записанных в ooo_payment_categories.
    """
    if not records:
        return 0

    pool  = get_pool()
    count = 0

    async with pool.acquire() as conn:
        for rec in records:
            cats = rec.get("categories") or {}
            if not cats:
                continue
            for cat_name, agg in cats.items():
                await conn.execute(
                    """
                    INSERT INTO ooo_payment_categories
                        (tin, year, category, total_som, transaction_count)
                    VALUES ($1,$2,$3,$4,$5)
                    ON CONFLICT (tin, year, category) DO UPDATE SET
                        total_som         = EXCLUDED.total_som,
                        transaction_count = EXCLUDED.transaction_count,
                        last_updated_at   = now()
                    """,
                    rec["tin"], rec["year"], cat_name,
                    float(agg["sum"]), int(agg["count"]),
                )
                count += 1

    return count


async def get_category_totals(year: int) -> List[dict]:
    """Суммарные платежи по категориям за год."""
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT category,
                   SUM(total_som)         AS total_som,
                   SUM(transaction_count) AS tx_count,
                   COUNT(DISTINCT tin)    AS company_count
            FROM ooo_payment_categories
            WHERE year = $1
            GROUP BY category
            ORDER BY total_som DESC
            """,
            year,
        )
        return [dict(r) for r in rows]


# ── Sync log ──────────────────────────────────────────────────────────────────

async def start_sync_log(sync_type: str, date_from=None, date_to=None) -> int:
    pool = get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO ooo_sync_log (sync_type, date_from, date_to, status)
            VALUES ($1, $2, $3, 'running')
            RETURNING id
            """,
            sync_type, date_from, date_to,
        )
        return row["id"]


async def finish_sync_log(
    log_id: int,
    *,
    new_companies=0, updated_companies=0,
    new_tax=0, updated_tax=0,
    status="ok", error_message=None, duration_sec=0.0,
):
    pool = get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            """
            UPDATE ooo_sync_log SET
                new_companies       = $2,
                updated_companies   = $3,
                new_tax_records     = $4,
                updated_tax_records = $5,
                status              = $6,
                error_message       = $7,
                duration_seconds    = $8
            WHERE id = $1
            """,
            log_id,
            new_companies, updated_companies,
            new_tax, updated_tax,
            status, error_message, duration_sec,
        )


async def get_last_sync_logs(limit=10) -> List[dict]:
    pool = get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT * FROM ooo_sync_log ORDER BY id DESC LIMIT $1", limit
        )
        return [dict(r) for r in rows]

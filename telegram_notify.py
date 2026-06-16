"""
Telegram-уведомления для сервиса синхронизации ООО.

Ежедневный дайджест: новые компании за вчера.
"""
from __future__ import annotations
import asyncio
import aiohttp
import logging
from datetime import date, timedelta
from typing import List, Optional

import asyncpg
from zoneinfo import ZoneInfo
import config
from budget_client import CATEGORY_GROUPS, GROUP_ORDER, GROUP_ICONS, group_categories

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"


def _fmt_mlrd(n) -> str:
    n = float(n or 0)
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.1f} млрд"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.0f} млн"
    return f"{n:,.0f}"
MAX_MESSAGE_LEN = 4096   # лимит Telegram

_BISHKEK = ZoneInfo("Asia/Bishkek")


def _today_bishkek() -> date:
    from datetime import datetime
    return datetime.now(_BISHKEK).date()


# ── Отправка сообщения ────────────────────────────────────────────────────────

async def send_message(text: str, token: str = "", chat_id: str = "") -> bool:
    token   = token   or config.TELEGRAM_BOT_TOKEN
    chat_id = chat_id or config.TELEGRAM_CHAT_ID

    if not token or not chat_id:
        log.warning("Telegram: не задан BOT_TOKEN или CHAT_ID — пропускаем")
        return False

    url = TELEGRAM_API.format(token=token)
    payload = {
        "chat_id":    chat_id,
        "text":       text[:MAX_MESSAGE_LEN],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                if resp.status == 200:
                    log.info("Telegram: сообщение отправлено (%d симв.)", len(text))
                    return True
                body = await resp.text()
                log.error("Telegram: HTTP %d — %s", resp.status, body[:200])
    except Exception as e:
        log.error("Telegram: ошибка отправки — %s", e)

    return False


async def send_long(text: str, token: str = "", chat_id: str = ""):
    """Разбивает длинное сообщение на части по MAX_MESSAGE_LEN символов."""
    parts = [text[i:i+MAX_MESSAGE_LEN] for i in range(0, len(text), MAX_MESSAGE_LEN)]
    for part in parts:
        await send_message(part, token, chat_id)
        if len(parts) > 1:
            await asyncio.sleep(0.5)


# ── Запрос данных из БД ───────────────────────────────────────────────────────

async def _get_new_companies_summary(conn: asyncpg.Connection, target_date: date) -> dict:
    """Сводка по новым компаниям за target_date."""
    total = await conn.fetchval(
        "SELECT COUNT(*) FROM ooo_companies WHERE registration_date = $1", target_date
    )
    by_form = await conn.fetch(
        """
        SELECT COALESCE(NULLIF(TRIM(legal_form), ''), 'Прочие') AS lf, COUNT(*) AS cnt
        FROM ooo_companies
        WHERE registration_date = $1
        GROUP BY lf ORDER BY cnt DESC LIMIT 8
        """,
        target_date,
    )
    return {"total": total, "by_form": by_form}


async def _get_db_stats(conn: asyncpg.Connection) -> dict:
    """Общая статистика по БД."""
    total     = await conn.fetchval("SELECT COUNT(*) FROM ooo_companies")
    registered    = await conn.fetchval("SELECT COUNT(*) FROM ooo_companies WHERE state = 'REGISTERED'")
    reregistered  = await conn.fetchval("SELECT COUNT(*) FROM ooo_companies WHERE state = 'REREGISTERED'")
    liquidated    = await conn.fetchval("SELECT COUNT(*) FROM ooo_companies WHERE state = 'LIQUIDATED'")
    with_tax      = await conn.fetchval(
        "SELECT COUNT(DISTINCT tin) FROM ooo_tax_payments WHERE total_som > 0"
    )
    tax_total_cur = await conn.fetchval(
        "SELECT COALESCE(SUM(total_som), 0) FROM ooo_tax_payments WHERE year = EXTRACT(YEAR FROM CURRENT_DATE)::int"
    )

    cur_year = _today_bishkek().year
    cat_rows = await conn.fetch(
        """
        SELECT category,
               SUM(total_som)         AS total_som,
               SUM(transaction_count) AS tx_count,
               COUNT(DISTINCT tin)    AS company_count
        FROM ooo_payment_categories
        WHERE year = $1
        GROUP BY category
        ORDER BY total_som DESC
        LIMIT 15
        """,
        cur_year,
    )

    return {
        "total":         total,
        "registered":    registered,
        "reregistered":  reregistered,
        "liquidated":    liquidated,
        "with_tax":      with_tax,
        "tax_total_cur": float(tax_total_cur),
        "categories":    [dict(r) for r in cat_rows],
    }


async def _get_sync_result(conn: asyncpg.Connection) -> Optional[dict]:
    """Последний лог синхронизации."""
    row = await conn.fetchrow(
        """
        SELECT new_companies, updated_companies, new_tax_records,
               updated_tax_records, duration_seconds, status
        FROM ooo_sync_log
        WHERE sync_type = 'daily'
        ORDER BY id DESC
        LIMIT 1
        """
    )
    return dict(row) if row else None


# ── Форматирование дайджеста ──────────────────────────────────────────────────

LEGAL_FORM_NAMES = {
    "ООО":  "ООО",
    "е":    "Учреждение",
    "ОО":   "Общественное объединение",
    "ОФ":   "Общественный фонд",
    "КК":   "Кооператив",
    "КХ":   "Крестьянское хозяйство",
    "ТСЖ":  "ТСЖ",
    "л":    "Филиал",
    "ОДО":  "ОДО",
    "ТОС":  "ТОС",
    "МП":   "Муниципальное предприятие",
    "ОЮЛ":  "Объединение юр. лиц",
    "о":    "Организация",
    "ЗАО":  "ЗАО",
    "ОАО":  "ОАО",
    "НК":   "Некоммерческий кооператив",
    "ПС":   "Потребительский союз",
    "РО":   "Религиозная организация",
    "ПП":   "Представительство",
    "ГП":   "Государственное предприятие",
    "АВ":   "Ассоциация владельцев",
    "КС":   "Кредитный союз",
    "а":    "Ассоциация",
    "ППО":  "Профсоюзная организация",
    "СП":   "Совместное предприятие",
    "ПТ":   "Полное товарищество",
    "КА":   "Кооперативное объединение",
    "ОПС":  "Объединение предпринимателей",
    "ОПО":  "Общественная организация",
}


def build_digest(
    target_date: date,
    new: dict,
    stats: dict,
    sync_result: Optional[dict],
) -> str:
    lines = []

    # ── Заголовок
    lines.append(f"📊 <b>Дайджест ООО — {target_date.strftime('%d.%m.%Y')}</b>")
    lines.append("")

    # ── Новые регистрации
    if new["total"] == 0:
        lines.append("📭 Новых регистраций нет.")
    else:
        lines.append(f"🆕 <b>Новых регистраций: {new['total']}</b>")
        for row in new["by_form"]:
            name = LEGAL_FORM_NAMES.get(row["lf"], row["lf"])
            lines.append(f"   • {name}: {row['cnt']}")

    lines.append("")

    # ── Общая статистика базы
    cur_year = _today_bishkek().year
    lines.append("📈 <b>База данных:</b>")
    lines.append(f"   Всего: <b>{stats['total']:,}</b> компаний")
    lines.append(f"   🟢 Действующих: <b>{stats['registered']:,}</b>")
    lines.append(f"   🔄 Перерегистрированных: <b>{stats['reregistered']:,}</b>")
    lines.append(f"   🔴 Ликвидированных: <b>{stats['liquidated']:,}</b>")
    lines.append("")
    total_cur = stats["tax_total_cur"]
    lines.append(f"💰 <b>Платежи в бюджет {cur_year}:</b>")
    lines.append(f"   Компаний: <b>{stats['with_tax']:,}</b>  |  Итого: <b>{_fmt_mlrd(total_cur)}</b>")

    categories = stats.get("categories") or []
    if categories and total_cur > 0:
        grouped = group_categories(categories)
        lines.append("")
        for gname in GROUP_ORDER:
            if gname not in grouped:
                continue
            gdata = grouped[gname]
            icon  = GROUP_ICONS.get(gname, "📋")
            gpct  = gdata["total"] / total_cur * 100
            lines.append(
                f"   {icon} <b>{gname}: {_fmt_mlrd(gdata['total'])}</b> ({gpct:.1f}%)"
            )
            for cat in gdata["items"]:
                cpct = float(cat["total_som"]) / total_cur * 100
                lines.append(
                    f"      • {cat['category']}: {_fmt_mlrd(cat['total_som'])} ({cpct:.1f}%)"
                )

    # ── Итоги синхронизации (мелким)
    if sync_result:
        dur = sync_result.get("duration_seconds") or 0
        lines.append("")
        lines.append(
            f"<i>🔄 Синх: +{sync_result['new_companies']} новых, "
            f"{sync_result['updated_companies']} обновлено, {dur:.0f}с</i>"
        )

    return "\n".join(lines)


# ── Публичный интерфейс ───────────────────────────────────────────────────────

async def send_daily_digest(
    dsn: str,
    target_date: Optional[date] = None,
    token: str = "",
    chat_id: str = "",
):
    """
    Формирует и отправляет ежедневный дайджест в Telegram.
    target_date — дата регистраций (по умолчанию вчера).
    """
    if target_date is None:
        target_date = _today_bishkek() - timedelta(days=1)

    conn = await asyncpg.connect(dsn)
    try:
        new         = await _get_new_companies_summary(conn, target_date)
        stats       = await _get_db_stats(conn)
        sync_result = await _get_sync_result(conn)
    finally:
        await conn.close()

    text = build_digest(target_date, new, stats, sync_result)
    await send_long(text, token, chat_id)


# ── Быстрый тест из командной строки ─────────────────────────────────────────

if __name__ == "__main__":
    import argparse, sys

    p = argparse.ArgumentParser(description="Тест Telegram дайджеста")
    p.add_argument("--token",   required=True, help="Bot token")
    p.add_argument("--chat",    required=True, help="Chat ID канала")
    p.add_argument("--db",      default=config.DATABASE_URL)
    p.add_argument("--date",    default=None,  help="YYYY-MM-DD (по умолчанию вчера)")
    args = p.parse_args()

    target = date.fromisoformat(args.date) if args.date else None
    asyncio.run(send_daily_digest(args.db, target, args.token, args.chat))

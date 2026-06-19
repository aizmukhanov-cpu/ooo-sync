#!/usr/bin/env python3
"""
Bulk PDF scraper: скачивает выписки из Минюста для всех компаний с UUID,
парсит и сохраняет в ooo_registration_details.
Запуск: python pdf_bulk_scraper.py [--limit N] [--workers N]
Возобновление: перезапуск автоматически пропускает уже обработанные TIN.
"""
import io, os, re, sys, time, logging, argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from pypdf import PdfReader
import requests
import psycopg2
import psycopg2.extras
import config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("/tmp/pdf_bulk.log")],
)
log = logging.getLogger(__name__)

BASE    = "https://online.minjust.gov.kg/register/api/v1"
HEADERS = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}
SLEEP   = 1.0   # секунд между запросами в одном потоке
EMPTY   = "== не заполнено =="

SETUP_SQL = """
ALTER TABLE ooo_registration_details
    ADD COLUMN IF NOT EXISTS region   VARCHAR(100),
    ADD COLUMN IF NOT EXISTS district VARCHAR(100);
CREATE INDEX IF NOT EXISTS idx_ooo_reg_region ON ooo_registration_details (region);
"""


# ── Парсер PDF-текста ─────────────────────────────────────────────────────────

def _get_field(text: str, num: int) -> str | None:
    """Извлекает значение пронумерованного поля из текста выписки."""
    pat = rf'(?<!\d){num}\.\s+[^\n]+\n \n(.*?)(?=\n\s*\d{{1,2}}\.\s|\n[IVXLC]{{1,4}}\.\s|\Z)'
    m = re.search(pat, text, re.DOTALL)
    if not m:
        return None
    v = ' '.join(m.group(1).split()).strip()
    return None if (not v or v == EMPTY) else v


def parse_pdf_text(text: str) -> dict:
    res: dict = {}

    # ГКЭД (поле 26)
    gked = _get_field(text, 26)
    if gked and re.match(r'\d{2}\.', gked):
        res["oked_code"] = gked

    # Основной вид деятельности (поле 25)
    act = _get_field(text, 25)
    if act:
        res["main_activity"] = act

    # Иностранное участие (поле 6)
    foreign = _get_field(text, 6)
    if foreign is not None:
        res["has_foreign_participation"] = "да" in foreign.lower()

    # Регион (поле 10) и район (поле 11)
    res["region"]   = _get_field(text, 10)
    res["district"] = _get_field(text, 11)

    # Адрес (поля 10-14 объединяем)
    addr_parts = [_get_field(text, n) for n in range(10, 15)]
    addr = ", ".join(p for p in addr_parts if p)
    if addr:
        res["address"] = addr

    # Телефон / Email
    res["phone"] = _get_field(text, 17)
    res["email"] = _get_field(text, 19)

    # Форма собственности (поле 23)
    res["ownership_form"] = _get_field(text, 23)

    # Учредители (поле 30 — блок с sub-полями)
    m30 = re.search(
        r'30\.\s+[^\n]+\n(.*?)(?=\nXI\.|\nСведения о бенефи|\Z)',
        text, re.DOTALL,
    )
    if m30:
        founders = []
        for fv in re.finditer(
            r'(?:Ф\.И\.О\.|[Нн]аименование)\s*\n \n(.*?)(?=\nУчредитель|XI\.|\Z)',
            m30.group(1), re.DOTALL,
        ):
            name = ' '.join(fv.group(1).split()).strip()
            if name and name != EMPTY:
                founders.append(name)
        if founders:
            res["founders"] = founders

    return res


# ── Скачивание и парсинг ──────────────────────────────────────────────────────

def fetch_and_parse(session: requests.Session, minjust_id: str) -> dict | None:
    url = f"{BASE}/public/record/{minjust_id}/report"
    try:
        r = session.get(url, headers=HEADERS, timeout=15)
        if r.status_code != 200 or "pdf" not in r.headers.get("content-type", ""):
            return None
        reader = PdfReader(io.BytesIO(r.content))
        text = "\n".join(p.extract_text() or "" for p in reader.pages)
        return parse_pdf_text(text) or None
    except Exception as e:
        log.warning(f"  {minjust_id[:8]} ошибка: {e}")
        return None


# ── БД ────────────────────────────────────────────────────────────────────────

def upsert_details(conn, tin: str, d: dict):
    import json
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO ooo_registration_details
              (tin, oked_code, main_activity, address, phone, email,
               ownership_form, has_foreign_participation, founders_json,
               region, district)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (tin) DO UPDATE SET
              oked_code=EXCLUDED.oked_code,
              main_activity=EXCLUDED.main_activity,
              address=EXCLUDED.address,
              phone=EXCLUDED.phone,
              email=EXCLUDED.email,
              ownership_form=EXCLUDED.ownership_form,
              has_foreign_participation=EXCLUDED.has_foreign_participation,
              founders_json=EXCLUDED.founders_json,
              region=EXCLUDED.region,
              district=EXCLUDED.district,
              fetched_at=NOW()
        """, (
            tin,
            d.get("oked_code"), d.get("main_activity"),
            d.get("address"), d.get("phone"), d.get("email"),
            d.get("ownership_form"), d.get("has_foreign_participation"),
            json.dumps(d.get("founders") or [], ensure_ascii=False),
            d.get("region"), d.get("district"),
        ))
    conn.commit()


def get_work_queue(conn, limit: int | None) -> list[tuple[str, str]]:
    """TINs у которых есть UUID но ещё нет записи в registration_details.
    Самые свежие компании идут первыми."""
    with conn.cursor() as cur:
        cur.execute(f"""
            SELECT g.tin, g.minjust_id::text
            FROM ooo_gked_codes g
            LEFT JOIN ooo_registration_details r ON g.tin = r.tin
            LEFT JOIN ooo_companies c ON g.tin = c.tin
            WHERE g.minjust_id IS NOT NULL
              AND r.tin IS NULL
            ORDER BY c.registration_date DESC NULLS LAST
            {"LIMIT %s" if limit else ""}
        """, (limit,) if limit else ())
        return cur.fetchall()


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit",   type=int, help="Обработать только N компаний")
    parser.add_argument("--workers", type=int, default=3, help="Параллельных потоков (default 3)")
    args = parser.parse_args()

    conn = psycopg2.connect(config.DATABASE_URL)

    # Добавляем колонки если их нет
    with conn.cursor() as cur:
        cur.execute(SETUP_SQL)
    conn.commit()
    log.info("Схема БД обновлена")

    queue = get_work_queue(conn, args.limit)
    total = len(queue)
    log.info(f"Компаний в очереди: {total}")
    if not total:
        log.info("Очередь пуста — всё уже обработано")
        conn.close()
        return

    done = 0
    errors = 0

    def process_one(item):
        tin, mid = item
        session = requests.Session()
        time.sleep(SLEEP)
        return tin, fetch_and_parse(session, mid)

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(process_one, item): item for item in queue}
        for fut in as_completed(futures):
            tin, details = fut.result()
            if details:
                try:
                    upsert_details(conn, tin, details)
                    done += 1
                except Exception as e:
                    log.error(f"  DB ошибка {tin}: {e}")
                    conn.rollback()
                    errors += 1
            else:
                errors += 1

            if (done + errors) % 500 == 0:
                log.info(f"Прогресс: {done+errors}/{total} | OK: {done} | Ошибок: {errors}")

    log.info(f"Готово! OK: {done} | Ошибок: {errors} | Всего: {total}")
    conn.close()


if __name__ == "__main__":
    main()

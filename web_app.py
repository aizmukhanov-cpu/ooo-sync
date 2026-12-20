"""
Flask web-сервис для поиска реестра ООО.
Локально: python web_app.py
PythonAnywhere: wsgi.py импортирует app из этого файла.
"""
import io
import json
import os
import re
import sys
import time
from datetime import date
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, jsonify, render_template, request, send_file
import psycopg2
import psycopg2.extras
import openpyxl
import requests as http_req
from openpyxl.styles import Alignment, Font, PatternFill
import config
from budget_client import CATEGORY_GROUPS, GROUP_ORDER, GROUP_ICONS
import analytics
from names import short_name, strip_form_prefix

app = Flask(__name__)
app.register_blueprint(analytics.bp)   # закрытый дашборд, только по прямой ссылке
app.config["JSON_SORT_KEYS"] = False

PAGE_SIZE = 50

LEGAL_FORM_NAMES = {"ООО": "ОсОО", "е": "Учр.", "ОО": "ОО", "ОФ": "ОФ", "КК": "СКК", "КХ": "КХ", "ТСЖ": "ТСЖ", "л": "Филиал", "о": "Предст.", "а": "Община", "ОДО": "ОДО", "ТОС": "ТОС", "МП": "МП", "ОЮЛ": "ОЮЛ", "ЗАО": "ЗАО", "ОАО": "ОАО", "НК": "НК", "ПС": "Профсоюз", "РО": "РО", "ПП": "ПП", "ГП": "ГП", "СП": "СП", "АВ": "АВП", "КС": "КС"}

STATE_NAMES = {
    "REGISTERED":   "Действующая",
    "REREGISTERED": "Перерегистрирована",
    "LIQUIDATED":   "Ликвидирована",
}


def get_conn():
    return psycopg2.connect(config.DATABASE_URL)


def _clean(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, date):
        return str(v)
    return v


def clean_row(row: dict) -> dict:
    return {k: _clean(v) for k, v in row.items()}


def build_where(q, state, form, tax_min, tax_max):
    conditions, params = [], []

    if q:
        conditions.append(
            "(c.name_ru ILIKE %s OR c.tin LIKE %s OR c.executive ILIKE %s)"
        )
        name_like = f"%{strip_form_prefix(q) or q}%"
        params += [name_like, f"{q}%", f"%{q}%"]

    if state:
        conditions.append("c.state = %s")
        params.append(state)

    if form:
        conditions.append("c.legal_form = %s")
        params.append(form)

    if tax_min:
        try:
            conditions.append("COALESCE(t.total_som, 0) >= %s")
            params.append(float(tax_min))
        except ValueError:
            pass

    if tax_max:
        try:
            conditions.append("COALESCE(t.total_som, 0) <= %s")
            params.append(float(tax_max))
        except ValueError:
            pass

    where = " AND ".join(conditions) if conditions else "TRUE"
    return where, params


LEGAL_KG_API      = "https://legal.forexkg.info/api/v1"
LEGAL_KG_TIMEOUT  = 4
MINJUST_API       = "https://online.minjust.gov.kg/register/api/v1"
MINJUST_TIMEOUT   = 8
MINJUST_HEADERS   = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
}

_EMPTY_FIELD = "== не заполнено =="


def _parse_minjust_pdf_text(text: str) -> dict | None:
    """
    Парсим текст из PDF-выписки Минюста (поля 1-31).
    Структура: "{N}. Название поля\\n \\n{значение}"
    """
    EMPTY = _EMPTY_FIELD

    def get_field(num: int) -> str | None:
        # Ищем "{num}. ...\n \n{value}" до следующего поля или секции
        pat = rf'(?<!\d){num}\.\s+[^\n]+\n\s\n(.*?)(?=\n\s*\n\s*\d+\.\s|\n\s*[IVXLC]+\.\s|\Z)'
        m = re.search(pat, text, re.DOTALL)
        if not m:
            return None
        v = ' '.join(m.group(1).split()).strip()
        return None if (not v or v == EMPTY) else v

    res: dict = {}

    # ГКЭД (поле 26) — Код экономической деятельности
    gked = get_field(26)
    if gked and re.match(r'\d{2}\.', gked):
        res["oked_code"] = gked

    # Основной вид деятельности (поле 25)
    act = get_field(25)
    if act:
        res["main_activity"] = act

    # Иностранное участие (поле 6)
    foreign = get_field(6)
    if foreign is not None:
        res["has_foreign_participation"] = "да" in foreign.lower()

    # Адрес (поля 10-14)
    addr_parts = [get_field(n) for n in range(10, 15)]
    addr = ", ".join(p for p in addr_parts if p)
    if addr:
        res["address"] = addr

    # Телефон (поле 17)
    phone = get_field(17)
    if phone:
        res["phone"] = phone

    # Email (поле 19)
    email = get_field(19)
    if email:
        res["email"] = email

    # Форма собственности (поле 23)
    own = get_field(23)
    if own:
        res["ownership_form"] = own

    # Учредители (поле 30 — блок с sub-элементами)
    m30 = re.search(
        r'30\.\s+[^\n]+\n(.*?)(?=\nXI\.|\nСведения о бенефи|\Z)',
        text, re.DOTALL
    )
    if m30:
        block = m30.group(1)
        founders = []
        for fv in re.finditer(
            r'(?:Ф\.И\.О\.|[Нн]аименование)\s*\n\s*\n\s*(.*?)(?=\n\s*(?:Учредитель|XI\.|\Z))',
            block, re.DOTALL
        ):
            name = ' '.join(fv.group(1).split()).strip()
            if name and name != EMPTY:
                founders.append(name)
        if founders:
            res["founders"] = founders

    return res if res else None


def _fetch_minjust_details(minjust_id: str) -> dict | None:
    """
    Скачиваем PDF-выписку из публичного эндпоинта Минюста и парсим текст.
    Эндпоинт: /register/api/v1/public/record/{uuid}/report
    """
    try:
        import pdfplumber
        url = f"{MINJUST_API}/public/record/{minjust_id}/report"
        r = http_req.get(url, timeout=MINJUST_TIMEOUT,
                         headers={"User-Agent": MINJUST_HEADERS["User-Agent"]})
        if r.status_code != 200 or "pdf" not in r.headers.get("content-type", ""):
            return None
        with pdfplumber.open(io.BytesIO(r.content)) as pdf:
            text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        return _parse_minjust_pdf_text(text)
    except Exception:
        return None


def _fetch_legal_details(tin: str) -> dict | None:
    """Fetch enriched registration data from legal.forexkg.info (2 API calls)."""
    try:
        r = http_req.get(
            f"{LEGAL_KG_API}/organizations",
            params={"search": tin, "page": 1, "size": 1},
            timeout=LEGAL_KG_TIMEOUT,
        )
        if r.status_code != 200:
            return None
        items = r.json().get("items", [])
        if not items or items[0].get("tin") != tin:
            return None

        org_id = items[0]["id"]
        r2 = http_req.get(f"{LEGAL_KG_API}/organizations/{org_id}", timeout=LEGAL_KG_TIMEOUT)
        if r2.status_code != 200:
            return None

        rec = r2.json()
        d   = rec.get("details") or {}
        founders = []
        for f in (rec.get("founders") or []):
            name = f.get("name", "")
            if not name or "Сведения о бенефициарном" in name:
                continue
            name = (name
                    .replace("Учредитель Ф.И.О. ", "")
                    .replace("Учредитель юридического лица ", "")
                    .strip())
            if name:
                founders.append(name)

        return {
            "oked_code":              d.get("oked_code"),
            "main_activity":          d.get("main_activity"),
            "address":                d.get("address_full"),
            "phone":                  d.get("phone"),
            "email":                  d.get("email"),
            "ownership_form":         d.get("ownership_form"),
            "has_foreign_participation": d.get("has_foreign_participation"),
            "founders":               founders,
        }
    except Exception:
        return None


def _get_or_cache_legal(conn, tin: str) -> dict | None:
    """
    Возвращает регистрационные данные компании.
    1. Кэш в ooo_registration_details
    2. PDF из Минюста (если есть minjust_id в ooo_gked_codes)
    3. Fallback: legal.forexkg.info
    """
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT oked_code, main_activity, address, phone, email, "
        "ownership_form, has_foreign_participation, founders_json "
        "FROM ooo_registration_details WHERE tin = %s",
        (tin,),
    )
    row = cur.fetchone()
    if row:
        d = dict(row)
        fj = d.pop("founders_json", None)
        d["founders"] = fj if isinstance(fj, list) else (json.loads(fj) if fj else [])
        return d

    # Ищем UUID из ГКЭД-скрапера
    cur.execute(
        "SELECT gked_code, gked_name, minjust_id::text "
        "FROM ooo_gked_codes WHERE tin = %s",
        (tin,),
    )
    gked_row = cur.fetchone()

    details = None

    # Пробуем PDF из Минюста (публичный, без авторизации)
    if gked_row and gked_row["minjust_id"]:
        details = _fetch_minjust_details(gked_row["minjust_id"])
        if details:
            # ГКЭД уже есть из таблицы — добавляем если PDF не вернул
            details.setdefault("oked_code", gked_row["gked_code"])
            details.setdefault("main_activity", gked_row["gked_name"])

    # Fallback: legal.forexkg.info (парсинг PDF Минюста через сторонний сервис)
    if not details:
        details = _fetch_legal_details(tin)

    # Если есть хоть ГКЭД из ooo_gked_codes — добавляем его
    if not details and gked_row:
        details = {
            "oked_code": gked_row["gked_code"],
            "main_activity": gked_row["gked_name"],
        }

    if details:
        try:
            cur.execute("""
                INSERT INTO ooo_registration_details
                  (tin, oked_code, main_activity, address, phone, email,
                   ownership_form, has_foreign_participation, founders_json)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (tin) DO UPDATE SET
                  oked_code=EXCLUDED.oked_code, main_activity=EXCLUDED.main_activity,
                  address=EXCLUDED.address, phone=EXCLUDED.phone, email=EXCLUDED.email,
                  ownership_form=EXCLUDED.ownership_form,
                  has_foreign_participation=EXCLUDED.has_foreign_participation,
                  founders_json=EXCLUDED.founders_json, fetched_at=NOW()
            """, (
                tin,
                details.get("oked_code"), details.get("main_activity"),
                details.get("address"), details.get("phone"), details.get("email"),
                details.get("ownership_form"), details.get("has_foreign_participation"),
                json.dumps(details.get("founders") or [], ensure_ascii=False),
            ))
            conn.commit()
        except Exception:
            conn.rollback()
        details.setdefault("founders", [])

    return details


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/search")
def search():
    q       = request.args.get("q", "").strip()
    state   = request.args.get("state", "").strip()
    form    = request.args.get("form", "").strip()
    tax_min = request.args.get("tax_min", "").strip()
    tax_max = request.args.get("tax_max", "").strip()
    sort    = request.args.get("sort", "tax")
    page    = max(1, int(request.args.get("page", 1) or 1))
    cur_year = date.today().year

    where, params = build_where(q, state, form, tax_min, tax_max)

    order_map = {
        "tax":  "COALESCE(t.total_som, 0) DESC NULLS LAST, c.name_ru",
        "date": "c.registration_date DESC",
        "name": "c.name_ru ASC",
    }
    order  = order_map.get(sort, order_map["tax"])
    offset = (page - 1) * PAGE_SIZE

    conn = get_conn()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        base = f"""
            FROM ooo_companies c
            LEFT JOIN ooo_tax_payments t
              ON c.tin = t.tin AND t.year = {cur_year}
            WHERE {where}
        """
        cur.execute(f"SELECT COUNT(*) AS cnt {base}", params)
        total = cur.fetchone()["cnt"]

        cur.execute(f"""
            SELECT c.tin, c.name_ru, c.legal_form, c.state, c.executive,
                   c.registration_date,
                   COALESCE(t.total_som, 0)         AS tax_cur,
                   COALESCE(t.transaction_count, 0) AS tx_count,
                   to_char(t.last_updated_at AT TIME ZONE 'Asia/Bishkek', 'DD.MM.YYYY') AS tax_updated
            {base}
            ORDER BY {order}
            LIMIT {PAGE_SIZE} OFFSET {offset}
        """, params)
        rows = [clean_row(dict(r)) for r in cur.fetchall()]
        for r in rows:
            r["short_name"] = short_name(r["name_ru"])

        return jsonify({
            "total": total,
            "page":  page,
            "pages": max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE),
            "year":  cur_year,
            "results": rows,
        })
    finally:
        conn.close()


@app.route("/api/company/<tin>")
def company_detail(tin):
    conn = get_conn()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

        cur.execute("SELECT * FROM ooo_companies WHERE tin = %s", (tin,))
        comp = cur.fetchone()
        if not comp:
            return jsonify({"error": "Не найдено"}), 404

        cur.execute(
            "SELECT year, total_som, transaction_count "
            "FROM ooo_tax_payments WHERE tin = %s ORDER BY year DESC",
            (tin,),
        )
        taxes = [clean_row(dict(r)) for r in cur.fetchall()]

        cur.execute(
            "SELECT year, category, total_som, transaction_count "
            "FROM ooo_payment_categories WHERE tin = %s "
            "ORDER BY year DESC, total_som DESC",
            (tin,),
        )
        cats = [clean_row(dict(r)) for r in cur.fetchall()]

        cur.execute(
            "SELECT change_date, field_changed, old_value, new_value "
            "FROM ooo_company_changes WHERE tin = %s ORDER BY id DESC LIMIT 20",
            (tin,),
        )
        history = [clean_row(dict(r)) for r in cur.fetchall()]

        # Добавляем группу к каждой категории
        for cat in cats:
            cat["group"] = CATEGORY_GROUPS.get(cat["category"], "Неналоговые")

        # Обогащённые регистрационные данные: Минюст PDF → legal.forexkg.info → ГКЭД
        legal = _get_or_cache_legal(conn, tin)

        # Ссылка на выписку Минюста
        cur.execute(
            "SELECT minjust_id::text FROM ooo_gked_codes WHERE tin = %s AND minjust_id IS NOT NULL",
            (tin,),
        )
        mid_row = cur.fetchone()
        minjust_url = (
            f"https://online.minjust.gov.kg/user/view-search-result/{mid_row['minjust_id']}"
            if mid_row else None
        )

        # Когда последний раз обновлялись данные (пустые выписки не считаются)
        cur.execute(
            """
            SELECT to_char((SELECT last_updated_at FROM ooo_companies WHERE tin = %s)
                           AT TIME ZONE 'Asia/Bishkek', 'DD.MM.YYYY') AS registry,
                   to_char((SELECT max(last_updated_at) FROM ooo_tax_payments WHERE tin = %s)
                           AT TIME ZONE 'Asia/Bishkek', 'DD.MM.YYYY') AS taxes,
                   to_char((SELECT fetched_at FROM ooo_registration_details WHERE tin = %s
                              AND coalesce(address, ownership_form, oked_code) IS NOT NULL)
                           AT TIME ZONE 'Asia/Bishkek', 'DD.MM.YYYY') AS extract
            """,
            (tin, tin, tin),
        )
        updated = dict(cur.fetchone())

        return jsonify({
            "updated":      updated,
            "company":      {**clean_row(dict(comp)), "short_name": short_name(comp["name_ru"])},
            "taxes":        taxes,
            "categories":   cats,
            "history":      history,
            "group_order":  GROUP_ORDER,
            "group_icons":  GROUP_ICONS,
            "legal":        legal,
            "minjust_url":  minjust_url,
        })
    finally:
        conn.close()


_MONTHS_CACHE: dict = {}   # (tin, year) -> (когда получено, ответ)


def _som(value) -> float:
    try:
        return float(re.sub(r"\s", "", str(value or 0)).replace(",", "."))
    except ValueError:
        return 0.0


@app.route("/api/company/<tin>/months/<int:year>")
def company_months(tin, year):
    """Платежи по месяцам. В базе только годовые суммы, поэтому спрашиваем источник."""
    if not re.fullmatch(r"\d{1,14}", tin) or not 2020 <= year <= date.today().year:
        return jsonify({"error": "Неверный запрос"}), 400

    cached = _MONTHS_CACHE.get((tin, year))
    if cached and time.time() - cached[0] < 3600:
        return jsonify(cached[1])

    try:
        r = http_req.get(
            "https://budget.okmot.kg/api/income/tin",
            params={"tin": tin, "year": year, "startMonth": 1, "endMonth": 12},
            headers={"User-Agent": "Mozilla/5.0 (compatible; ooo-sync/1.0)"},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        months = [{"month": m, "total_som": 0.0, "count": 0} for m in range(1, 13)]
        for item in data.get("List") or []:
            m = months[int(str(item["Date"])[5:7]) - 1]
            m["total_som"] += _som(item.get("Amount"))
            m["count"] += 1
    except Exception:
        return jsonify({"error": "Источник budget.okmot.kg не ответил"}), 502

    result = {"year": year, "total_som": _som(data.get("Sum")), "months": months}
    if len(_MONTHS_CACHE) > 500:
        _MONTHS_CACHE.clear()
    _MONTHS_CACHE[(tin, year)] = (time.time(), result)
    return jsonify(result)


@app.route("/api/filters")
def filters():
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT DISTINCT legal_form FROM ooo_companies "
            "WHERE legal_form IS NOT NULL AND legal_form != '' "
            "ORDER BY legal_form"
        )
        forms = [r[0] for r in cur.fetchall()]
        return jsonify({"forms": forms})
    finally:
        conn.close()


@app.route("/export")
def export():
    q       = request.args.get("q", "").strip()
    state   = request.args.get("state", "").strip()
    form    = request.args.get("form", "").strip()
    tax_min = request.args.get("tax_min", "").strip()
    tax_max = request.args.get("tax_max", "").strip()
    cur_year = date.today().year

    where, params = build_where(q, state, form, tax_min, tax_max)

    conn = get_conn()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(f"""
            SELECT c.tin, c.name_ru, c.legal_form, c.state, c.executive,
                   c.registration_date, c.registration_number, c.stat_no,
                   COALESCE(t.total_som, 0)         AS tax_cur,
                   COALESCE(t.transaction_count, 0) AS tx_count
            FROM ooo_companies c
            LEFT JOIN ooo_tax_payments t ON c.tin = t.tin AND t.year = {cur_year}
            WHERE {where}
            ORDER BY COALESCE(t.total_som, 0) DESC NULLS LAST
            LIMIT 10000
        """, params)
        rows = cur.fetchall()
    finally:
        conn.close()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Компании"

    headers = [
        "ИНН", "Название", "Орг.форма", "Статус", "Руководитель",
        "Дата рег.", "Рег.номер", "Статномер",
        f"Налоги {cur_year} (сом)", "Транзакций",
    ]
    ws.append(headers)

    hfill = PatternFill("solid", fgColor="1A56DB")
    for cell in ws[1]:
        cell.font      = Font(bold=True, color="FFFFFF")
        cell.fill      = hfill
        cell.alignment = Alignment(horizontal="center")

    for i, w in enumerate([14, 52, 14, 20, 32, 12, 24, 14, 22, 12], 1):
        ws.column_dimensions[openpyxl.utils.get_column_letter(i)].width = w

    for row in rows:
        ws.append([
            row["tin"],
            short_name(row["name_ru"]),
            LEGAL_FORM_NAMES.get(row["legal_form"] or "", row["legal_form"] or ""),
            STATE_NAMES.get(row["state"] or "", row["state"] or ""),
            row["executive"],
            str(row["registration_date"] or ""),
            row["registration_number"],
            row["stat_no"],
            float(row["tax_cur"]),
            int(row["tx_count"]),
        ])

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    return send_file(
        buf,
        mimetype=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        as_attachment=True,
        download_name=f"ooo_{date.today().isoformat()}.xlsx",
    )


if __name__ == "__main__":
    app.run(debug=True, port=5001)

"""
Закрытый дашборд: /a/<ключ>. Ссылок на него на сайте нет.
Ключ берётся из файла analytics_key.txt (в git не попадает) или переменной ANALYTICS_KEY;
без ключа страница отвечает 404.
"""
import hmac
import os
import time
from datetime import date
from pathlib import Path

import psycopg2
import psycopg2.extras
from flask import Blueprint, abort, jsonify, render_template, request

import config
from names import short_name

bp = Blueprint("analytics", __name__)
_CACHE: dict = {}   # (год, форма) -> (когда посчитано, результат)

# Разделы ГКЭД по первым двум цифрам кода
SECTIONS = [
    (1, 3, "Сельское и лесное хозяйство, рыболовство"), (5, 9, "Добыча полезных ископаемых"),
    (10, 33, "Обрабатывающие производства"), (35, 35, "Электроэнергия, газ, пар"),
    (36, 39, "Водоснабжение и отходы"), (41, 43, "Строительство"), (45, 47, "Торговля и ремонт автомобилей"),
    (49, 53, "Транспорт и хранение"), (55, 56, "Гостиницы и общепит"), (58, 63, "Информация и связь"),
    (64, 66, "Финансы и страхование"), (68, 68, "Операции с недвижимостью"),
    (69, 75, "Профессиональные и научные услуги"), (77, 82, "Административные услуги"),
    (84, 84, "Госуправление и оборона"), (85, 85, "Образование"), (86, 88, "Здравоохранение и соцуслуги"),
    (90, 93, "Искусство и развлечения"), (94, 96, "Прочие услуги"),
]

REGION_SQL = """CASE
  WHEN r.region ILIKE '%%бишкек%%' THEN 'г. Бишкек'
  WHEN r.region IN ('Ош', 'г.Ош', 'г. Ош', 'город Ош') THEN 'г. Ош'
  ELSE r.region END"""


# Одна буква в legal_form — обрезанное название формы (осталась последняя буква слова)
FORM_SQL = """CASE
  WHEN c.legal_form = 'ООО' THEN 'ОсОО'
  WHEN c.legal_form = 'е' THEN 'Учреждения'
  WHEN c.legal_form = 'л' THEN 'Филиалы'
  WHEN c.legal_form = 'о' THEN 'Представительства'
  WHEN c.legal_form = 'а' THEN 'Общины'
  WHEN length(coalesce(c.legal_form, '')) < 2 THEN 'не указана'
  ELSE c.legal_form END"""


def _section(division):
    n = int(division) if division and division.isdigit() else 0
    return next((name for lo, hi, name in SECTIONS if lo <= n <= hi), "Отрасль не указана")


def _require_key(key):
    expected = os.getenv("ANALYTICS_KEY", "")
    path = Path(__file__).with_name("analytics_key.txt")
    if not expected and path.exists():
        expected = path.read_text().strip()
    if len(expected) < 16 or not hmac.compare_digest(key.encode(), expected.encode()):
        abort(404)


@bp.after_request
def _private_headers(response):
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "private, no-store"
    return response


def _collect(cur, year, only_ooo):
    # only_ooo выбирается из двух фиксированных строк, пользовательский текст в SQL не попадает
    f = "AND c.legal_form = 'ООО'" if only_ooo else ""
    base = f"""FROM ooo_tax_payments t JOIN ooo_companies c USING (tin)
               WHERE t.total_som > 0 {f}"""

    def rows(sql, params=()):
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    out = {"year": year, "current_year": date.today().year}
    out["companies"] = rows(f"""SELECT count(*) AS total,
        count(*) FILTER (WHERE c.state IN ('REGISTERED','REREGISTERED')) AS active,
        count(*) FILTER (WHERE c.state = 'LIQUIDATED') AS liquidated
        FROM ooo_companies c WHERE true {f}""")[0]
    out["by_year"] = rows(f"SELECT t.year, sum(t.total_som) AS som, count(*) AS payers {base} GROUP BY 1 ORDER BY 1")
    out["registrations"] = rows(f"""SELECT extract(year FROM c.registration_date)::int AS year, count(*) AS n
        FROM ooo_companies c WHERE c.registration_date >= '2015-01-01' {f} GROUP BY 1 ORDER BY 1""")

    divisions = rows(f"""SELECT left(g.gked_code, 2) AS division,
            sum(t.total_som) FILTER (WHERE t.year = %s) AS som,
            sum(t.total_som) FILTER (WHERE t.year = %s) AS prev,
            count(*) FILTER (WHERE t.year = %s) AS payers
        FROM ooo_tax_payments t JOIN ooo_companies c USING (tin) LEFT JOIN ooo_gked_codes g USING (tin)
        WHERE t.total_som > 0 AND t.year IN (%s, %s) {f} GROUP BY 1""",
        (year, year - 1, year, year, year - 1))
    sections: dict = {}
    for d in divisions:
        s = sections.setdefault(_section(d["division"]), {"som": 0.0, "prev": 0.0, "payers": 0})
        s["som"] += float(d["som"] or 0)
        s["prev"] += float(d["prev"] or 0)
        s["payers"] += d["payers"]
    out["sections"] = sorted(({"name": k, **v} for k, v in sections.items()), key=lambda x: -x["som"])

    out["activities"] = rows("""SELECT g.gked_code AS code, max(g.gked_name) AS name,
            sum(t.total_som) AS som, count(*) AS payers
        FROM ooo_tax_payments t JOIN ooo_companies c USING (tin) JOIN ooo_gked_codes g USING (tin)
        WHERE t.total_som > 0 AND t.year = %s """ + f + " GROUP BY 1 ORDER BY 3 DESC LIMIT 20", (year,))
    out["categories"] = rows(f"""SELECT p.category AS name, sum(p.total_som) AS som, count(DISTINCT p.tin) AS payers
        FROM ooo_payment_categories p JOIN ooo_companies c USING (tin)
        WHERE p.year = %s {f} GROUP BY 1 ORDER BY 2 DESC""", (year,))
    out["forms"] = rows(f"""SELECT {FORM_SQL} AS name,
            sum(t.total_som) AS som, count(*) AS payers
        FROM ooo_tax_payments t JOIN ooo_companies c USING (tin)
        WHERE t.total_som > 0 AND t.year = %s GROUP BY 1 ORDER BY 2 DESC LIMIT 10""", (year,))

    extract = f"""FROM ooo_registration_details r JOIN ooo_companies c USING (tin)
                  LEFT JOIN ooo_tax_payments t ON t.tin = r.tin AND t.year = %s WHERE true {f}"""
    out["regions"] = rows(f"""SELECT {REGION_SQL} AS name, count(*) AS n, coalesce(sum(t.total_som), 0) AS som
        {extract} AND r.region IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""", (year,))
    out["ownership"] = rows(f"""SELECT r.ownership_form AS name, count(*) AS n
        {extract} AND r.ownership_form IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""", (year,))
    out["foreign"] = rows(f"""SELECT CASE WHEN r.has_foreign_participation THEN 'С иностранным участием'
        ELSE 'Без иностранного участия' END AS name, count(*) AS n
        {extract} AND r.has_foreign_participation IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""", (year,))

    out["top"] = rows(f"""SELECT c.tin, c.name_ru AS name, g.gked_code AS code, t.total_som AS som, p.total_som AS prev
        FROM ooo_tax_payments t JOIN ooo_companies c USING (tin)
        LEFT JOIN ooo_gked_codes g USING (tin)
        LEFT JOIN ooo_tax_payments p ON p.tin = t.tin AND p.year = t.year - 1
        WHERE t.year = %s AND t.total_som > 0 {f} ORDER BY t.total_som DESC LIMIT 20""", (year,))
    for r in out["top"]:
        r["name"] = short_name(r["name"])
    for key in ("by_year", "activities", "categories", "forms", "regions", "top"):
        for r in out[key]:
            for k in ("som", "prev"):
                if r.get(k) is not None:
                    r[k] = float(r[k])
    return out


@bp.route("/a/<key>")
def page(key):
    _require_key(key)
    return render_template("analytics.html", current_year=date.today().year)


@bp.route("/a/<key>/data")
def data(key):
    _require_key(key)
    current = date.today().year
    try:
        year = int(request.args.get("year", current - 1))
    except ValueError:
        year = current - 1
    year = min(max(year, 2020), current)
    only_ooo = request.args.get("form") == "ooo"

    cached = _CACHE.get((year, only_ooo))
    if not cached or time.time() - cached[0] > 3600:
        conn = psycopg2.connect(config.DATABASE_URL)
        try:
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cached = _CACHE[(year, only_ooo)] = (time.time(), _collect(cur, year, only_ooo))
        finally:
            conn.close()
    return jsonify(cached[1])

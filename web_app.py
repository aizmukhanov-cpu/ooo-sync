"""
Flask web-сервис для поиска реестра ООО.
Локально: python web_app.py
PythonAnywhere: wsgi.py импортирует app из этого файла.
"""
import io
import os
import sys
from datetime import date
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from flask import Flask, jsonify, render_template, request, send_file
import psycopg2
import psycopg2.extras
import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
import config
from budget_client import CATEGORY_GROUPS, GROUP_ORDER, GROUP_ICONS

app = Flask(__name__)
app.config["JSON_SORT_KEYS"] = False

PAGE_SIZE = 50

LEGAL_FORM_NAMES = {
    "ООО": "ООО", "е": "Учреждение", "ОО": "Общ. объединение",
    "ОФ": "Общ. фонд", "КК": "Кооператив", "КХ": "Крест. хоз.",
    "ТСЖ": "ТСЖ", "л": "Филиал", "ОДО": "ОДО", "ТОС": "ТОС",
    "МП": "Мун. предприятие", "ОЮЛ": "Объед. юр. лиц", "о": "Организация",
    "ЗАО": "ЗАО", "ОАО": "ОАО", "НК": "Некомм. кооп.", "ПС": "Потр. союз",
    "РО": "Религ. орг.", "ПП": "Представительство", "ГП": "Гос. предприятие",
    "СП": "Совм. предприятие", "ПТ": "Полн. товарищество",
}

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
        like = f"%{q}%"
        params += [like, f"{q}%", like]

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
                   COALESCE(t.transaction_count, 0) AS tx_count
            {base}
            ORDER BY {order}
            LIMIT {PAGE_SIZE} OFFSET {offset}
        """, params)
        rows = [clean_row(dict(r)) for r in cur.fetchall()]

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

        return jsonify({
            "company":      clean_row(dict(comp)),
            "taxes":        taxes,
            "categories":   cats,
            "history":      history,
            "group_order":  GROUP_ORDER,
            "group_icons":  GROUP_ICONS,
        })
    finally:
        conn.close()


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
            row["name_ru"],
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

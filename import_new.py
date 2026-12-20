#!/usr/bin/env python3
"""
Новые компании с legal.forexkg.info (сайт коллеги). Только добавляет отсутствующие ИНН,
существующие записи не меняет. На 403/429 останавливается.

  python import_new.py --all    просмотреть весь список
  python import_new.py          только свежие: остановиться после двух страниц без новых
"""
import json
import re
import sys
import time
import urllib.error
import urllib.request

import psycopg2
import psycopg2.extras

import config
from minjust_client import parse_record

API = "https://legal.forexkg.info/api/v1"
PAUSE = 0.3
COMPANY = ["tin", "registration_date", "registration_number", "legal_form",
           "name_ru", "name_ky", "name_en", "executive", "state", "stat_no"]
DETAILS = ["tin", "oked_code", "main_activity", "address", "region", "district", "phone", "email",
           "ownership_form", "has_foreign_participation", "founders_json", "fetched_at"]
LIMITS = {"oked_code": 20, "region": 100, "district": 100, "phone": 50, "email": 200, "ownership_form": 100}


def get(path):
    for attempt in range(3):
        time.sleep(PAUSE)
        try:
            with urllib.request.urlopen(API + path, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) or attempt == 2:
                raise
        except Exception:
            if attempt == 2:
                raise
        time.sleep(5 * (attempt + 1))


def company_row(item):
    rec = parse_record({
        "tin": item.get("tin"), "number": item.get("registration_number") or "",
        "orderDate": item.get("order_date"), "executive": item.get("executive"),
        "state": item.get("state"), "statNo": item.get("stat_no"),
        "fullName": {k: item.get(f"full_name_{k}") for k in ("ru", "ky", "en")},
    })
    # дата обновления — когда данные собрал источник, а не когда мы их скопировали
    return [rec[f] for f in COMPANY] + [item.get("updated_at")]


def details_row(org_id):
    rec = get(f"/organizations/{org_id}")
    d = rec.get("details") or {}
    if not d or not rec.get("tin"):
        return None
    founders = []
    for f in rec.get("founders") or []:
        name = (f.get("name") or "").replace("Учредитель Ф.И.О. ", "").replace("Учредитель юридического лица ", "").strip()
        if name and "Сведения о бенефициарном" not in name:
            founders.append(name)
    v = {"tin": rec["tin"], "address": d.get("address_full"), "region": d.get("address_region"),
         "district": d.get("address_district")}
    for c in ("oked_code", "main_activity", "phone", "email", "ownership_form"):
        v[c] = d.get(c)
    for c in list(v):
        if isinstance(v[c], str):
            v[c] = v[c].replace("\x00", "").strip()[:LIMITS.get(c)] or None
    v["has_foreign_participation"] = d.get("has_foreign_participation")
    v["founders_json"] = json.dumps(founders, ensure_ascii=False)
    v["fetched_at"] = d.get("parsed_at") or rec.get("updated_at")
    return [v[c] for c in DETAILS]


def main():
    scan_all = "--all" in sys.argv
    conn = psycopg2.connect(config.DATABASE_URL, connect_timeout=30)
    with conn, conn.cursor() as cur:
        cur.execute("SELECT tin FROM ooo_companies")
        known = {r[0] for r in cur.fetchall()}

    new, page, quiet = {}, 1, 0
    while True:
        data = get(f"/organizations?page={page}&size=100")
        found = [i for i in data["items"]
                 if re.fullmatch(r"\d{14}", (i.get("tin") or "").strip()) and i["tin"].strip() not in known]
        for i in found:
            new[i["tin"].strip()] = i
        quiet = 0 if found else quiet + 1
        if page >= data["pages"] or (quiet >= 2 and not scan_all):
            break
        page += 1
    print(f"просмотрено страниц {page}, новых компаний {len(new)}", flush=True)
    if not new:
        return

    with conn, conn.cursor() as cur:
        added = psycopg2.extras.execute_values(cur,
            f"INSERT INTO ooo_companies ({', '.join(COMPANY)}, last_updated_at) VALUES %s "
            "ON CONFLICT (tin) DO NOTHING RETURNING tin",
            [company_row(i) for i in new.values()],
            template="(" + "%s," * len(COMPANY) + "coalesce(%s::timestamptz, now()))", fetch=True)
    print(f"добавлено в реестр: {len(added)}", flush=True)

    with conn, conn.cursor() as cur:
        cur.execute("SELECT tin FROM ooo_registration_details WHERE tin = ANY(%s)", (list(new),))
        have = {r[0] for r in cur.fetchall()}
    saved = 0
    for tin, item in new.items():
        if tin in have:
            continue
        row = details_row(item["id"])
        if row:
            with conn, conn.cursor() as cur:
                cur.execute(f"INSERT INTO ooo_registration_details ({', '.join(DETAILS)}) "
                            f"VALUES ({', '.join(['%s'] * len(DETAILS))}) ON CONFLICT (tin) DO NOTHING", row)
            saved += 1
    print(f"выписки: уже были {len(have)}, добавлено {saved}", flush=True)


if __name__ == "__main__":
    main()

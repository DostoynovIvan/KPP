# -*- coding: utf-8 -*-
"""Импорт базы номеров LegacyDB.CARS -> KPP_CARS (idempotent).

Схема (аддитивные таблицы KPP_*, старые таблицы не трогаются).
ВНИМАНИЕ: сервер Firebird 2.x (нет identity-колонок, нет inline DEFAULT в
CREATE TABLE — проверено 2026-12-03) — ID выдаются генератором + триггером:
  KPP_CARS(PLATE PK, DRIVER, CAR_MODEL, PASSPORT_NO, REGION, ALLOWED, NOTES,
           CREATED_TS, UPDATED_TS)
  KPP_VISITS(ID, PLATE, CAR_ID, SOURCE, ENTRY_TS, EXIT_TS, ENTRY_CP, EXIT_CP,
             CONFIDENCE, RECT, STATUS)   ID <- GEN_ID(GEN_KPP_VISITS_ID, 1)
  KPP_EVENTS(ID, TS, KIND, CP, ACTOR, PLATE, DETAIL)  ID <- GEN_ID(GEN_KPP_EVENTS_ID, 1)

Использование:
  python3.14 scripts/import_db.py [--config config.json]
По умолчанию читает креды Firebird из config.json (backend firebird).
"""
from __future__ import annotations

import argparse
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

SCHEMA = [
    ("KPP_CARS",
     "create table KPP_CARS (\n"
     "  PLATE varchar(32) character set UTF8 not null primary key,\n"
     "  DRIVER varchar(128) character set UTF8,\n"
     "  CAR_MODEL varchar(64) character set UTF8,\n"
     "  PASSPORT_NO varchar(64) character set UTF8,\n"
     "  REGION varchar(8) character set UTF8,\n"
     "  ALLOWED smallint not null,\n"
     "  NOTES varchar(256) character set UTF8,\n"
     "  CREATED_TS bigint not null,\n"
     "  UPDATED_TS bigint not null\n"
     ")"),
    ("KPP_VISITS",
     "create table KPP_VISITS (\n"
     "  ID bigint not null primary key,\n"
     "  PLATE varchar(32) character set UTF8 not null,\n"
     "  CAR_ID bigint,\n"
     "  SOURCE varchar(64) character set UTF8,\n"
     "  ENTRY_TS bigint not null,\n"
     "  EXIT_TS bigint,\n"
     "  ENTRY_CP varchar(16) character set UTF8,\n"
     "  EXIT_CP varchar(16) character set UTF8,\n"
     "  CONFIDENCE double precision,\n"
     "  RECT varchar(32) character set UTF8,\n"
     "  STATUS varchar(16) character set UTF8 not null\n"
     ")"),
    ("KPP_EVENTS",
     "create table KPP_EVENTS (\n"
     "  ID bigint not null primary key,\n"
     "  TS bigint not null,\n"
     "  KIND varchar(48) character set UTF8 not null,\n"
     "  CP varchar(16) character set UTF8,\n"
     "  ACTOR varchar(64) character set UTF8,\n"
     "  PLATE varchar(32) character set UTF8,\n"
     "  DETAIL varchar(512) character set UTF8\n"
     ")"),
]

# FB2: identity нет — генераторы; ID выдаёт Python (gen_id) при вставке.
# (Тело BEFORE-триггера FB2 не проходит через динамический SQL py-драйвера — проверено.)
FB2_SEQUENCES = [
    "GEN_KPP_VISITS_ID",
    "GEN_KPP_EVENTS_ID",
]

INDEXES = [
    "create index IDX_KPP_VISITS_PLATE on KPP_VISITS (PLATE)",
    "create index IDX_KPP_VISITS_ENTRY on KPP_VISITS (ENTRY_TS)",
    "create index IDX_KPP_EVENTS_TS on KPP_EVENTS (TS)",
]


def _table_exists(cur, name: str) -> bool:
    cur.execute("select count(*) from rdb$relations where rdb$relation_name=?",
                [name])
    return cur.fetchone()[0] > 0


def _gen_exists(cur, name: str) -> bool:
    cur.execute("select count(*) from rdb$generators where rdb$generator_name=?",
                [name])
    return cur.fetchone()[0] > 0


def ensure_schema(conn):
    cur = conn.cursor()
    for name, ddl in SCHEMA:
        if not _table_exists(cur, name):
            cur.execute(ddl)
            print(f"  + таблица {name}")
        else:
            print(f"  = таблица {name} (уже есть)")
    for gen in FB2_SEQUENCES:
        if not _gen_exists(cur, gen):
            cur.execute(f"create generator {gen}")
            print(f"  + генератор {gen}")
    for ddl in INDEXES:
        idx = ddl.split()[2]
        cur.execute("select count(*) from rdb$indices where rdb$index_name=?", [idx])
        if cur.fetchone()[0] == 0:
            cur.execute(ddl)
            print(f"  + индекс {idx}")
    conn.commit()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    args = ap.parse_args()

    import json
    cfg_path = args.config if os.path.exists(args.config) \
        else os.path.join(BASE, "config.example.json")
    cfg = json.load(open(cfg_path))
    fb = cfg["repo"]

    from kpp.plate import normalize_plate
    import firebirdsql

    conn = firebirdsql.connect(
        host=fb["host"], port=fb["port"], database=fb["database"],
        user=fb["user"], password=fb["password"],
        page_size=fb.get("page_size", 8192), timeout=30)
    try:
        print("== схема KPP_* ==")
        ensure_schema(conn)
        cur = conn.cursor()

        # справочник стран
        cur.execute("select ID, ISO_3166_2 from COUNTRIES")
        country = {r[0]: r[1] for r in cur.fetchall()}

        cur.execute("select ID, NUMBER, OWNER, CAR_MODEL, CASE_NO, "
                    "REF_COUNTRY, ACCESS, NOTES from CARS")
        rows = cur.fetchall()
        print(f"== импорт CARS -> KPP_CARS ({len(rows)} машин) ==")

        now_ms = int(time.time() * 1000)
        inserted = updated = skipped = 0
        fill = {"owner": 0, "case_no": 0, "car_model": 0}
        allowed_n = 0
        for (cid, number, owner, car_model, case_no,
             ref_country, access, notes) in rows:
            plate = normalize_plate(number)
            if not plate:
                skipped += 1
                continue
            if owner and owner not in ("", "Неизвестный"):
                fill["owner"] += 1
            if case_no:
                fill["case_no"] += 1
            if car_model:
                fill["car_model"] += 1
            region = country.get(ref_country, "?")
            cur.execute("select PLATE from KPP_CARS where PLATE=?", [plate])
            if cur.fetchone():
                cur.execute(
                    "update KPP_CARS set DRIVER=?, CAR_MODEL=?, PASSPORT_NO=?, "
                    "REGION=?, ALLOWED=?, UPDATED_TS=? where PLATE=?",
                    [owner, car_model, case_no, region, 1 if access else 0,
                     now_ms, plate])
                updated += 1
            else:
                cur.execute(
                    "insert into KPP_CARS (PLATE, DRIVER, CAR_MODEL, "
                    "PASSPORT_NO, REGION, ALLOWED, NOTES, CREATED_TS, "
                    "UPDATED_TS) values (?,?,?,?,?,?,?,?,?)",
                    [plate, owner, car_model, case_no, region,
                     1 if access else 0, notes, now_ms, now_ms])
                inserted += 1
            if access:
                allowed_n += 1
        conn.commit()
        print(f"  вставлено: {inserted}, обновлено: {updated}, "
              f"пропущено (пустой номер): {skipped}")
        print(f"  заполненность CARS: OWNER={fill['owner']}/{len(rows)}, "
              f"CASE_NO={fill['case_no']}/{len(rows)}, "
              f"CAR_MODEL={fill['car_model']}/{len(rows)}, "
              f"ACCESS=1: {allowed_n}")
        cur.execute("select count(*) from KPP_CARS")
        print(f"  KPP_CARS итого: {cur.fetchone()[0]}")
    finally:
        conn.close()
    print("Готово.")


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""Бэкап истории DI0–3 из shadow/di_log.csv в KPP_DI_EVENTS (idempotent).

Детектит фронты (изменение бита) по DI0–3 и вставляет в KPP_DI_EVENTS
ОДНИМ соединением, коммит батчами. Повторный запуск безопасен: строки
с ts <= max(TS) в таблице не дают событий (prev для них всё равно
отслеживается, чтобы граница была корректна).
"""
import csv
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    from kpp.db import FirebirdRepo, ensure_kpp_di_events
    cfg = json.load(open(os.path.join(ROOT, "config.json")))
    rc = cfg["repo"]
    repo = FirebirdRepo(rc["host"], rc.get("port", 3050), rc["database"],
                        rc["user"], rc["password"],
                        page_size=rc.get("page_size", 8192))
    ensure_kpp_di_events(repo)

    with repo._conn() as conn:
        cur = conn.cursor()
        cur.execute("select max(TS) from KPP_DI_EVENTS")
        row = cur.fetchone()
        last_ts = (row[0] or 0) // 1000
        cur.execute("select count(*) from KPP_DI_EVENTS")
        n_before = cur.fetchone()[0]
    print(f"до: {n_before} строк, max TS = {last_ts}")

    path = os.path.join(ROOT, "shadow", "di_log.csv")
    prev = None
    rows = 0
    n_ins = 0
    with repo._conn() as conn:
        cur = conn.cursor()
        with open(path) as f:
            for row in csv.DictReader(f):
                ts = int(row["ts"])
                rows += 1
                cbits = [int(row[f"di{i}"]) for i in range(4)]
                if (prev is not None and ts > last_ts
                        and cbits != prev):
                    for di in range(4):
                        if prev[di] != cbits[di]:
                            cur.execute(
                                "select gen_id(GEN_KPP_DI_EVENTS_ID, 1) "
                                "from rdb$database")
                            eid = cur.fetchone()[0]
                            cur.execute(
                                "insert into KPP_DI_EVENTS (ID, TS, DI, STATE) "
                                "values (?,?,?,?)",
                                [eid, ts * 1000, di, cbits[di]])
                            n_ins += 1
                    if n_ins % 200 == 0:
                        conn.commit()
                        print(f"  ...{n_ins}", end="\r")
                prev = cbits
        conn.commit()
    print(f"\nстрок CSV: {rows}, вставлено: {n_ins}")


if __name__ == "__main__":
    main()

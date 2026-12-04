# -*- coding: utf-8 -*-
"""Конструктор отчётов КПП (CLI) — на СОБСТВЕННЫХ данных KPP_CROSSINGS.

Примеры:
  python3.14 scripts/report_build.py --days 1
  python3.14 scripts/report_build.py --days 7 --cp entry --fmt xlsx
  python3.14 scripts/report_build.py --days 30 --in-db unknown --fmt docx,pdf
  python3.14 scripts/report_build.py --days 1 --plate А123ВВ196
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

from kpp.plate import normalize_plate  # noqa: E402
from kpp.report_builder import ReportFilter, build  # noqa: E402


def _repo(cfg):
    from kpp.db import FirebirdRepo, InMemoryRepo, ensure_kpp_crossings
    fb = cfg.get("repo", {})
    if fb.get("backend") == "firebird" and fb.get("host"):
        r = FirebirdRepo(fb["host"], fb.get("port", 3050), fb["database"],
                         fb["user"], fb["password"],
                         fb.get("page_size", 8192))
    else:
        r = InMemoryRepo()
    ensure_kpp_crossings(r)
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=1)
    ap.add_argument("--since", help="ISO дата (вместо --days), напр. 2026-12-01")
    ap.add_argument("--cp", choices=["entry", "exit", "all"], default="all",
                    help="entry=въезд(.60), exit=выезд(.64)")
    ap.add_argument("--plate", action="append", default=[],
                    help="фильтр по номеру (можно многократно)")
    ap.add_argument("--in-db", choices=["all", "known", "unknown"],
                    default="all")
    ap.add_argument("--fmt", default="docx,pdf,xlsx",
                    help="docx,pdf,xlsx,csv (через запятую)")
    ap.add_argument("--limit", type=int, default=5000)
    ap.add_argument("--out", default=os.path.join(BASE, "reports"))
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    args = ap.parse_args()

    cfg_path = args.config if os.path.exists(args.config) \
        else os.path.join(BASE, "config.example.json")
    cfg = json.load(open(cfg_path))

    t1 = time.time()
    if args.since:
        t0 = time.mktime(time.strptime(args.since, "%Y-%m-%d"))
    else:
        t0 = t1 - args.days * 86400

    f = ReportFilter(
        t0=t0, t1=t1,
        cp=None if args.cp == "all" else args.cp,
        plates=[normalize_plate(p) for p in args.plate if normalize_plate(p)],
        in_db=None if args.in_db == "all" else args.in_db,
        limit=args.limit)
    out = build(_repo(cfg), f, args.out, fmts=args.fmt.split(","))
    s = out["summary"]
    print(f"Проездов: {s['total']} · в базе: {s['known']} "
          f"({s['known_pct']:.1f}%) · не в базе: {s['unknown']} · "
          f"машин: {len(s['cars'])}")
    for k, p in out.items():
        if k != "summary":
            print(f"{k}: {p} ({os.path.getsize(p)} байт)")


if __name__ == "__main__":
    main()

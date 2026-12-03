# -*- coding: utf-8 -*-
"""Конструктор отчётов КПП (CLI).

Примеры:
  python3.14 scripts/report_build.py --days 1
  python3.14 scripts/report_build.py --days 7 --vc 0 --fmt xlsx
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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=1)
    ap.add_argument("--since", help="ISO дата (вместо --days), напр. 2026-12-01")
    ap.add_argument("--vc", choices=["0", "1", "all"], default="all",
                    help="0=въезд(.60), 1=выезд(.64)")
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
        vc=None if args.vc == "all" else int(args.vc),
        plates=[normalize_plate(p) for p in args.plate if normalize_plate(p)],
        in_db=None if args.in_db == "all" else args.in_db,
        limit=args.limit)
    out = build(cfg["repo"], f, args.out, fmts=args.fmt.split(","))
    s = out["summary"]
    print(f"Событий: {s['total']} · в базе: {s['known']} "
          f"({s['known_pct']:.1f}%) · не в базе: {s['unknown']} · "
          f"машин: {len(s['cars'])}")
    for k, p in out.items():
        if k != "summary":
            print(f"{k}: {p} ({os.path.getsize(p)} байт)")


if __name__ == "__main__":
    main()

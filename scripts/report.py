# -*- coding: utf-8 -*-
"""Управленческий отчёт КПП за N дней: docx + pdf в reports/.

python3.14 scripts/report.py [дней, по умолчанию 1] [--out DIR]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("days", type=int, nargs="?", default=1)
    ap.add_argument("--out", default=os.path.join(BASE, "reports"))
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    args = ap.parse_args()

    from kpp.main import build
    from kpp.reports import write_report

    cfg_path = args.config if os.path.exists(args.config) \
        else os.path.join(BASE, "config.example.json")
    config = json.load(open(cfg_path))
    app, _ui, _rec, repo = build(config)

    t1 = time.time()
    t0 = t1 - args.days * 86400
    out = write_report(repo, t0, t1, args.out,
                       title=f"Отчёт КПП за {args.days} дн. (до "
                             f"{time.strftime('%d.%m.%Y %H:%M', time.localtime(t1))})")
    for k, p in out.items():
        print(f"{k}: {p} ({os.path.getsize(p)} байт)")


if __name__ == "__main__":
    main()

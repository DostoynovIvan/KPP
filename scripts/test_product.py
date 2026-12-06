#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Единая точка запуска тестов продукта KPP (БЕЗ LLM).

Слои (.docs/test-strategy.md):
  A unit  — чистая логика (pytest -m unit)
  B mock  — интеграция с fakes (pytest -m mock)
  C e2e   — headless UI (playwright)
  D lpr   — ONNX-инференс anpr-pipeline, НЕ LLM   [--full | --lpr]
  E feed  — anpr_feed: mock-WS + mock-MJPEG        [--full | --feed]

Запуск:
  python3.14 scripts/test_product.py             # --quick: A+B+C
  python3.14 scripts/test_product.py --full      # A+B+C+D+E
  python3.14 scripts/test_product.py --lpr       # quick + D
Отчёт: stdout + tests/report-<ts>.txt. Exit code: 1 = есть RED.
"""
from __future__ import annotations

import argparse
import datetime
import os
import re
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MINIPY = sys.executable if "miniforge" in sys.executable \
    else "/home/ivan/.miniforge/bin/python3.14"
ANPR_PY = os.path.join(ROOT, "envs", "anpr", "bin", "python")


def _parse_pytest(out: str):
    tail = " ".join(out.strip().splitlines()[-4:]) if out.strip() else ""
    def n(pat: str) -> int:
        m = re.search(pat, tail)
        return int(m.group(1)) if m else 0
    return (n(r"(\d+) passed"), n(r"(\d+) failed"),
            n(r"(\d+) error"), n(r"(\d+) skipped"))


def run_layer(name: str, python: str, argv: list[str]) -> dict:
    cmd = [python, *argv]
    t0 = time.time()
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, cwd=ROOT,
                           timeout=1500)
        out = (p.stdout or "") + ("\n" + p.stderr if p.stderr else "")
        code = p.returncode
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or b"").decode(errors="replace")
               + "\nTIMEOUT (1500s)")
        code = 124
    dur = time.time() - t0
    passed, failed, errors, skipped = _parse_pytest(out)
    if code == 5:                      # нет собранных тестов
        status = "SKIPPED"
    elif code == 0 and failed == 0 and errors == 0:
        status = "GREEN"
    else:
        status = "RED"
    return {"name": name, "cmd": " ".join(cmd), "status": status,
            "passed": passed, "failed": failed, "errors": errors,
            "skipped": skipped, "dur": dur, "code": code, "out": out}


def fmt_row(r: dict) -> str:
    body = (f"{r['passed']}/{r['failed']}/{r['errors']}"
            if r["status"] in ("GREEN", "RED") else "—")
    note = ""
    if r["status"] == "RED":
        # tail трейса
        lines = [l for l in r["out"].splitlines() if l.strip()][-3:]
        note = "  <- " + " | ".join(l.strip()[:90] for l in lines)
    return (f"{r['name']:<22} {r['status']:<8} {body:<14} "
            f"{r['dur']:>7.1f}s{note}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--quick", action="store_true",
                    help="A+B+C (по умолчанию)")
    ap.add_argument("--full", action="store_true", help="A+B+C+D+E")
    ap.add_argument("--lpr", action="store_true",
                    help="добавить слой D (ONNX, НЕ LLM)")
    ap.add_argument("--feed", action="store_true",
                    help="добавить слой E (anpr_feed E2E)")
    ap.add_argument("--report-dir", default=os.path.join(ROOT, "tests"))
    args = ap.parse_args()

    results = [
        run_layer("A+B unit+mock", MINIPY,
                  ["-m", "pytest", "tests", "-q", "-m", "unit or mock",
                   "--ignore=tests/e2e", "--ignore=tests/test_lpr.py",
                   "--ignore=tests/test_feed.py"]),
        run_layer("C e2e UI", MINIPY,
                  ["-m", "pytest", "tests/e2e", "-q", "-m", "e2e"]),
    ]
    if args.full or args.lpr:
        results.append(run_layer("D lpr (ONNX)", ANPR_PY,
                                 ["-m", "pytest", "tests/test_lpr.py",
                                  "-q", "-m", "lpr"]))
    if args.full or args.feed:
        results.append(run_layer("E feed", ANPR_PY,
                                 ["-m", "pytest", "tests/test_feed.py",
                                  "-q", "-m", "feed"]))

    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    lines = [f"test_product {stamp}  quick={args.quick or not (args.full or args.lpr or args.feed)}  "
             f"full={args.full}  lpr={args.full or args.lpr}  feed={args.full or args.feed}",
             "=" * 78]
    lines.append(f"{'Слой':<22} {'Статус':<8} {'Пройд/Пров/Err':<14} Время")
    lines += ["-" * 78]
    for r in results:
        lines.append(fmt_row(r))
    red = [r for r in results if r["status"] == "RED"]
    lines += ["-" * 78,
              f"ИТОГ: {'RED (' + str(len(red)) + ')' if red else 'GREEN'}"
              + (f" — {', '.join(r['name'] for r in red)}" if red else "")]
    report = "\n".join(lines)
    print(report)

    os.makedirs(args.report_dir, exist_ok=True)
    rpath = os.path.join(args.report_dir, f"report-{stamp}.txt")
    with open(rpath, "w") as f:
        f.write(report + "\n\n")
        for r in results:
            f.write(f"----- {r['name']} (exit={r['code']}) -----\n")
            f.write(r["out"][-20000:] + "\n")
    print(f"отчёт: {rpath}")
    return 1 if red else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Применяет KZ/BY-патч к anpr-pipeline в живом venv (идемпотентно).

Запуск (корень репозитория, python venv):
    envs/anpr/bin/python deploy/anpr-format-patch/apply_format_patch.py [--venv PATH]

Поведение:
  - уже применено  -> ничего не меняет, self-test, exit 0;
  - ещё не применено -> бэкап formats.py (formats.py.bak-kzby-<ts>),
    `patch -p1` на formats_kz_by.diff, self-test, exit 0;
  - self-test: kz/by в FORMATS + парсинг B777B / 1234AA / A123BC196.

.env НЕ трогается: форматы становятся ДОСТУПНЫ в FORMATS, но активны только
после обновления ANPR_PLATE_FORMATS заказчиком (+ рестарт anpr-web.service).
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DIFF = os.path.join(HERE, "formats_kz_by.diff")
MARKER = 'PlateFormat("kz"'


def find_formats(venv: str) -> str:
    pat = os.path.join(venv, "lib", "python*", "site-packages",
                       "anpr", "postprocess", "formats.py")
    hits = sorted(glob.glob(pat))
    if len(hits) != 1:
        sys.exit(f"formats.py: ожидался ровно один, найдено {len(hits)}: {hits}")
    return hits[0]


def site_packages(target: str) -> str:
    d = os.path.dirname(target)
    while os.path.basename(d) != "site-packages":
        d = os.path.dirname(d)
    return d


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--venv",
                    default=os.path.abspath(os.path.join(HERE, "..", "..",
                                                         "envs", "anpr")))
    a = ap.parse_args()
    target = find_formats(a.venv)
    with open(target, encoding="utf-8") as f:
        src = f.read()

    if MARKER in src:
        print(f"[patch] уже применено, файл не трогаю: {target}")
    else:
        bak = f"{target}.bak-kzby-{int(time.time())}"
        shutil.copy2(target, bak)
        print(f"[patch] бэкап: {bak}")
        r = subprocess.run(
            ["patch", "-p1", "-f"],
            cwd=site_packages(target),
            input=open(DIFF, "rb").read(), capture_output=True)
        if r.returncode != 0:
            sys.exit("patch failed:\n" + r.stdout.decode() + r.stderr.decode())
        print(f"[patch] применено: {target}")

    # self-test: импортируем fresh (только под python'ом этого же venv)
    for m in [k for k in list(sys.modules) if k.startswith("anpr")]:
        del sys.modules[m]
    from anpr.postprocess.formats import FORMATS, parse_plate
    assert "kz" in FORMATS and "by" in FORMATS, "kz/by отсутствуют после патча"
    p, _ = parse_plate("B777B", (FORMATS["kz"],))
    assert p is not None and p.canonical == "B777B", f"kz: {p}"
    p, _ = parse_plate("1234AA", (FORMATS["by"],))
    assert p is not None and p.canonical == "1234AA", f"by: {p}"
    p, _ = parse_plate("A123BC196", (FORMATS["ru"],))
    assert p is not None and p.country == "ru", f"ru: {p}"
    print("[patch] self-test OK: kz/by в FORMATS, парсинг B777B/1234AA/A123BC196")


if __name__ == "__main__":
    main()

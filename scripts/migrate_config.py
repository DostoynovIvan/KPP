# -*- coding: utf-8 -*-
"""Миграция config КПП v1 -> v2 (design.md §2). ИДЕМПОТЕНТ, с бэкапом.

python3.14 scripts/migrate_config.py [--path config.json] [--dry-run]

Правила переноса:
  * "schema": 2 (отсутствие/меньше — перенос; 2 — ничего не меняем);
  * cameras.<n>: строка URL -> объект {url, source, snap_width, quality,
    osd_mask{...}} (source из схемы URL: http* -> http, иначе rtsp);
  * верхнеуровневый osd_mask (фаза 2) -> cameras.<n>.osd_mask (если у камеры
    его ещё нет);
  * глобальный auto_open -> checkpoints.<n>.auto_open;
  * checkpoints.<n>.pulse_ms -> modbus.pulse_ms (максимум по cp);
  * modbus.di_count, anpr{formats (из .env ANPR_PLATE_FORMATS, если есть;
    иначе "ru"), detector_conf_threshold, feed{...}, kpp_cam_urls},
    shadow.{motion_check_s, motion_thresh, lpr_dedup_s, car_session_gap_s,
    lpr_scale, crossings_source}, rtsp_creds_file — создаются с дефолтами;
  * неизвестные ключи (recognizer и т.п.) сохраняются как есть.

Запись: бэкап config.json.bak-<ts> (и .bak-phase3 при первом переносе),
атомарная tmp+rename, права 0600 сохраняются.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kpp.config_schema import validate_config  # noqa: E402
from kpp.osd_mask import DEFAULTS as OSD_DEFAULTS  # noqa: E402

SCHEMA = 2


def _cam_obj(url: str, width: int = 1280, quality: int = 80) -> dict:
    source = "http" if url.lower().startswith(("http://", "https://")) else "rtsp"
    return {"url": url, "source": source, "snap_width": width,
            "quality": quality,
            "osd_mask": {k: v for k, v in OSD_DEFAULTS.items()}}


def _anpr_section(env_path: str) -> dict:
    formats = "ru"
    try:
        for line in open(env_path, encoding="utf-8"):
            line = line.strip()
            if line.startswith("ANPR_PLATE_FORMATS="):
                formats = line.split("=", 1)[1].strip()
    except OSError:
        pass
    return {
        "formats": formats,
        "detector_conf_threshold": 0.4,
        "feed": {"ws_url": "ws://127.0.0.1:8310/ws/stream",
                 "view_url": "http://127.0.0.1:8320",
                 "decimate": 2},
        "kpp_cam_urls": {"entry": "http://127.0.0.1:8780/cam/entry/stream",
                         "exit": "http://127.0.0.1:8780/cam/exit/stream"},
    }


def migrate(cfg: dict, env_path: str | None = None) -> tuple[dict, list[str]]:
    """Чистая функция: config (v1 или v2) -> (config v2, список изменений).

    Идемпотентна: для v2 возвращает копию без изменений (список пуст).
    """
    out = json.loads(json.dumps(cfg))   # глубокая копия
    changes: list[str] = []
    if out.get("schema") == SCHEMA:
        return out, []

    out["schema"] = SCHEMA
    changes.append("schema=2")

    # --- cameras: строка -> объект
    cams = out.get("cameras", {})
    if isinstance(cams, dict):
        new_cams = {}
        for name, v in cams.items():
            if isinstance(v, str):
                new_cams[name] = _cam_obj(v)
                changes.append(f"cameras.{name}: строка -> объект")
            elif isinstance(v, dict):
                c = dict(v)
                c.setdefault("source", "http" if str(c.get("url", "")).lower()
                             .startswith("http") else "rtsp")
                c.setdefault("snap_width", 1280)
                c.setdefault("quality", 80)
                c.setdefault("osd_mask",
                             {k: v2 for k, v2 in OSD_DEFAULTS.items()})
                new_cams[name] = c
            else:
                new_cams[name] = v
        out["cameras"] = new_cams

    # --- глобальный osd_mask (фаза 2) -> per-camera
    gmask = out.pop("osd_mask", None)
    if isinstance(gmask, dict):
        for name, c in out.get("cameras", {}).items():
            if isinstance(c, dict) and not c.get("osd_mask"):
                c["osd_mask"] = dict(gmask)
                changes.append(f"cameras.{name}.osd_mask: из верхнего уровня")
        if not any(".osd_mask" in ch for ch in changes):
            changes.append("osd_mask: перенесён (per-camera уже был)")

    # --- auto_open: глобальный -> per-checkpoint
    ao = out.pop("auto_open", False)
    for name, c in out.get("checkpoints", {}).items():
        if isinstance(c, dict) and "auto_open" not in c:
            c["auto_open"] = bool(ao)
    changes.append("auto_open: per-checkpoint")

    # --- pulse_ms: per-cp -> modbus
    pulse = None
    for c in out.get("checkpoints", {}).values():
        if isinstance(c, dict) and "pulse_ms" in c:
            v = c.pop("pulse_ms")
            pulse = v if pulse is None else max(pulse, v)
    if pulse is not None:
        mb = out.setdefault("modbus", {})
        if not isinstance(mb, dict):
            mb = out["modbus"] = {}
        mb.setdefault("pulse_ms", pulse)
        changes.append("modbus.pulse_ms: из checkpoints")
    if isinstance(out.get("modbus"), dict):
        out["modbus"].setdefault("di_count", 4)

    # --- anpr
    if "anpr" not in out:
        out["anpr"] = _anpr_section(env_path or os.path.join(ROOT, ".env"))
        changes.append("anpr: секция создана")

    # --- shadow-дефолты
    sh = out.setdefault("shadow", {})
    if isinstance(sh, dict):
        for k, d in (("motion_check_s", 5.0), ("motion_thresh", 0.012),
                     ("lpr_dedup_s", 300.0), ("car_session_gap_s", 60.0),
                     ("lpr_scale", 1.0), ("crossings_source", "shadow")):
            sh.setdefault(k, d)
        changes.append("shadow: дефолты motion/session")

    out.setdefault("rtsp_creds_file", "rtsp-creds.txt")
    return out, changes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--path", default=os.path.join(ROOT, "config.json"))
    ap.add_argument("--dry-run", action="store_true",
                    help="показать результат, не записывать")
    args = ap.parse_args()

    with open(args.path, encoding="utf-8") as f:
        cfg = json.load(f)
    out, changes = migrate(cfg,
                           env_path=os.path.join(ROOT, ".env"))
    ok, errors = validate_config(out)
    if not ok:
        print("ОШИБКА: результат миграции невалиден:", *errors, sep="\n  ")
        return 1
    print(f"миграция v1->v2: {len(changes)} изменений:")
    for c in changes:
        print(f"  - {c}")
    if args.dry_run:
        print("--dry-run: файл не записан")
        return 0

    ts = int(time.time())
    bak = f"{args.path}.bak-{ts}"
    shutil.copy2(args.path, bak)
    print(f"бэкап: {os.path.basename(bak)}")
    if not os.path.exists(f"{args.path}.bak-phase3"):
        shutil.copy2(args.path, f"{args.path}.bak-phase3")
        print("бэкап: config.json.bak-phase3 (до миграции фазы 3)")
    mode = os.stat(args.path).st_mode
    tmp = f"{args.path}.tmp-{ts}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, mode & 0o777 or 0o600)
    os.replace(tmp, args.path)
    print(f"записано: {args.path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

# -*- coding: utf-8 -*-
"""Запуск shadow-монитора КПП (read-only): DI .58 × камеры × LPR.

python3.14 scripts/shadow_run.py [--config config.json]
Лог: kpp/shadow/ (di_log.csv, events.jsonl, snaps/, daily/).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(BASE, "config.json"))
    ap.add_argument("--poll", type=float, help="DI poll, с (из config shadow.poll_s)")
    ap.add_argument("--lpr-poll", type=float, help="LPR poll, с")
    args = ap.parse_args()

    cfg_path = args.config if os.path.exists(args.config) \
        else os.path.join(BASE, "config.example.json")
    cfg = json.load(open(cfg_path))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    from kpp.cameras import MockSource, RTSPSource
    from kpp.shadow import ShadowMonitor

    mb = cfg.get("modbus", {})
    sh = cfg.get("shadow", {})
    use_mock = bool(cfg.get("dev_cams", False))
    cams = {}
    for name, url in cfg.get("cameras", {}).items():
        if use_mock or not url:
            cams[name] = MockSource(name.upper())
        else:
            cams[name] = RTSPSource(url)

    mon = ShadowMonitor(
        fb_cfg=cfg["repo"],
        mb_host=mb.get("host", "192.0.2.58"),
        mb_port=mb.get("port", 502),
        mb_unit=mb.get("unit", 1),
        cams=cams,
        log_dir=os.path.join(BASE, "shadow"),
        poll_s=args.poll or sh.get("poll_s", 1.0),
        lpr_poll_s=args.lpr_poll or sh.get("lpr_poll_s", 15.0),
        max_snaps_day=sh.get("max_snaps_day", 300),
        log=lambda *a: logging.getLogger("shadow").info(" ".join(str(x) for x in a)))
    mon.run()


if __name__ == "__main__":
    main()

# -*- coding: utf-8 -*-
"""KPP shadow-монитор: DI .58 × свои камеры × СВОЙ LPR (read-only).

Автономная система (решение Ивана 2026-12-04): LPR «Автосшал» НЕ
используется. Запись проездов — в СВОЮ таблицу KPP_CROSSINGS.
Автономно от web-UI: python3 scripts/shadow_run.py
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    import logging
    from kpp.cameras import MockSource, RTSPSource
    from kpp.db import (FirebirdRepo, InMemoryRepo, ensure_kpp_crossings,
                    ensure_kpp_di_events)
    from kpp.shadow import ShadowMonitor

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    cfg_path = os.environ.get("KPP_CONFIG", os.path.join(ROOT, "config.json"))
    cfg = json.load(open(cfg_path))
    log_dir = os.path.join(ROOT, "shadow")
    os.makedirs(log_dir, exist_ok=True)
    sh = cfg.get("shadow", {})

    # repo: своя таблица KPP_CROSSINGS (additive)
    repo_cfg = cfg.get("repo", {})
    if repo_cfg.get("backend") == "firebird" and repo_cfg.get("host"):
        repo = FirebirdRepo(repo_cfg["host"], repo_cfg.get("port", 3050),
                            repo_cfg["database"], repo_cfg["user"],
                            repo_cfg["password"],
                            repo_cfg.get("page_size", 8192))
    else:
        repo = InMemoryRepo()
    ensure_kpp_crossings(repo)
    ensure_kpp_di_events(repo)

    # камеры: медiamtx :8554 (собственные сессии)
    # RTSP-креды per-камера из rtsp-creds.txt (0600, формат фазы 6):
    # в конфиге — без пароля (rtsp://@host:554/...), инъекция in-process
    from kpp.creds import creds_for, read_file as _creds_read
    _creds_parsed = _creds_read(os.path.join(ROOT, "rtsp-creds.txt"))
    cams = {}
    for name, url in cfg.get("cameras", {}).items():
        rtsp_creds = creds_for(name, _creds_parsed)
        if rtsp_creds and "://" in url:
            scheme, _, rest = url.partition("://")
            if rest.startswith("@"):
                url = scheme + "://" + rtsp_creds + rest
        snap_width = int(sh.get("snap_width", 1280))
        if not url:
            cams[name] = MockSource(name.upper())
        else:
            # 1280px: номер в кадре >=~200px -> детектор anpr-pipeline видит
            cams[name] = RTSPSource(url, width=snap_width, quality=80)

    mb = cfg.get("modbus", {})
    mon = ShadowMonitor(mb["host"], mb.get("port", 502),
                        mb.get("unit", 3), cams, log_dir, repo=repo,
                        poll_s=sh.get("poll_s", 1.0),
                        max_snaps_day=sh.get("max_snaps_day", 800),
                        crossings_source=sh.get("crossings_source", "shadow"),
                        ab_share=ab_share({"lpr": mon_lpr}),
                        active_reader=active_reader({"lpr": mon_lpr}),
                        lpr_stats=lpr_stats)

    # hot-reload shadow.* (config v2, design §2): mtime 10 c -> validate -> reload
    logging.getLogger("kpp.shadow").info("shadow: hot-reload включён")
    from kpp.config_reload import ConfigWatcher
    from kpp.lpr import LPRStats, ab_share, active_reader
    lpr_stats = LPRStats()
    mon_lpr = cfg.get("lpr") if isinstance(cfg.get("lpr"), dict) else {}
    watch = ConfigWatcher(
        cfg_path,
        lambda c: mon.reload_cfg(c.get("shadow", {}),
                                 lpr=c.get("lpr") if isinstance(
                                     c.get("lpr"), dict) else None),
        repo=repo,
        log=lambda *a: logging.getLogger("kpp.shadow").info(*a))
    watch.start()
    mon.run()


if __name__ == "__main__":
    main()

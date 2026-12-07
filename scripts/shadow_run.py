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
    from kpp.cameras import (HTTPSource, HttpSnapshotSource, MockSource,
                             RTSPSource)
    import re
    from kpp.db import (FirebirdRepo, InMemoryRepo, ensure_kpp_crossings,
                    ensure_kpp_di_events)
    from kpp.shadow import ShadowMonitor

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    log = logging.getLogger("kpp.shadow")
    cfg_path = os.environ.get("KPP_CONFIG", os.path.join(ROOT, "config.json"))
    cfg = json.load(open(cfg_path))
    # config v3 → lossless v2-взгляд (как в kpp.main): камеры entry/exit
    # (dict-формат), modbus-секция из devices.con; lpr/shadow/anpr — pass-through.
    from kpp.config_v3 import v3_to_v2_view, v3_creds_engine_keys
    if cfg.get("schema") == 3:
        cfg = v3_to_v2_view(cfg)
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

    # Камеры (собственные сессии RTSP/MJPEG). Креды — единая точка, как в
    # kpp.main: vault (secrets.db, Fernet) → legacy rtsp-creds.txt.
    # v3-файл: креды под v3-ключами (cam1/cam2) — re-key к engine-именам.
    from kpp.creds import creds_for, read_file as _creds_read
    from kpp.vault import (Vault, creds_from_vault,
                           import_legacy_creds, vault_enabled)
    creds_file = os.path.join(ROOT, "rtsp-creds.txt")
    _creds_parsed = _creds_read(creds_file)
    if json.load(open(cfg_path)).get("schema") == 3:
        _rekey = v3_creds_engine_keys(json.load(open(cfg_path)))
        _creds_parsed = {_rekey.get(k, k): v for k, v in _creds_parsed.items()}
    _boot_vault = None
    if vault_enabled():
        try:
            _boot_vault = Vault(os.path.join(ROOT, "secrets.db"))
            # one-time импорт legacy (idempotent; файл остаётся fallback)
            import_legacy_creds(_boot_vault, creds_file,
                                log_line=lambda m:
                                    logging.getLogger("kpp.shadow").info(m))
        except Exception as e:  # noqa: BLE001 — не роняем shadow
            logging.getLogger("kpp.shadow").warning(
                "vault: недоступен (%s: %s) — legacy-режим",
                type(e).__name__, str(e)[:80])
            _boot_vault = None

    def _cred_for(name: str) -> str:
        # vault → legacy-файл (re-keyed) → default-строка
        if _boot_vault is not None and _boot_vault.available:
            v = creds_from_vault(_boot_vault, name)
            if v:
                return v
        return creds_for(name, _creds_parsed) or ""

    from kpp.lpr import LPRStats, ab_share, active_reader
    lpr_stats = LPRStats()

    def _isapi_snap_candidates(url: str) -> list:
        """rtsp://…@host:554/Streaming/Channels/101 → ISAPI /picture URIs.
        Каналы Hikvision: DS-2CD — 101/102, iDS-TCM — 1/2: пробуем оба
        варианта (101→1, 102→2)."""
        import urllib.parse
        p = urllib.parse.urlsplit(url)
        m = re.search(r"/Streaming/Channels/(\d+)", p.path)
        if not (p.hostname and m):
            return []
        ch = m.group(1)
        auth = ""
        if p.username:
            pw = f":{p.password}" if p.password else ""
            auth = urllib.parse.quote(p.username, safe="") + pw + "@"
        cands = [ch]
        if len(ch) == 3:
            alt = ch[0] if ch.endswith("1") else (ch[-1] if ch.endswith("2")
                                                  else None)
            if alt and alt != ch:
                cands.append(alt)
        return [f"http://{auth}{p.hostname}/ISAPI/Streaming/channels/"
                f"{c}/picture" for c in cands]

    def _cam_source(name: str, url: str, snap_width: int) -> "FrameSource":
        """RTSP как основной; если камера не принимает новую сессию
        (SETUP 500 — на лимите потоков), fallback на HTTP-снапшоты
        (ISAPI /picture — не consumes RTSP-слот)."""
        if not url:
            return MockSource(name.upper())
        if not url.lower().startswith("rtsp://"):
            return HTTPSource(url, interval=sh.get("poll_s", 1.0))
        src = RTSPSource(url, width=snap_width, quality=80)
        for _ in range(20):  # 10 c
            if src.ok():
                return src
            time.sleep(0.5)
        log.warning(
            "%s: RTSP не отдал кадр (камера, вероятно, на лимите потоков, "
            "SETUP 500) — пробую HTTP-снапшоты", name)
        for snap_url in _isapi_snap_candidates(url):
            snap_src = HttpSnapshotSource(
                snap_url, interval=sh.get("poll_s", 1.0))
            for _ in range(5):
                if snap_src.ok():
                    masked = re.sub(r"://[^@/]+@", "://<cred>@", snap_url)
                    log.info("%s: fallback — HTTP-снапшоты %s", name, masked)
                    return snap_src
                time.sleep(0.5)
            snap_src.stop()
        return src  # RTSP продолжает ретраить (слот могут высвободить)

    cams = {}
    for name, v in cfg.get("cameras", {}).items():
        cam = v if isinstance(v, dict) else {"url": str(v)}
        url = cam.get("url", "")
        rtsp_creds = _cred_for(name)
        if rtsp_creds and "://" in url:
            scheme, _, rest = url.partition("://")
            if rest.startswith("@"):
                url = scheme + "://" + rtsp_creds + rest
        snap_width = int(cam.get("snap_width", sh.get("snap_width", 1280)))
        cams[name] = _cam_source(name, url, snap_width)

    mb = cfg.get("modbus") or {}
    if not mb.get("host"):
        raise SystemExit("shadow: нет modbus-секции в конфиге — "
                         "config.json (v2: modbus / v3: devices.<id>)")
    mon = ShadowMonitor(mb["host"], mb.get("port", 502),
                        mb.get("unit", 1), cams, log_dir, repo=repo,
                        poll_s=sh.get("poll_s", 1.0),
                        max_snaps_day=sh.get("max_snaps_day", 800),
                        crossings_source=sh.get("crossings_source", "shadow"),
                        ab_share=ab_share(cfg),
                        active_reader=active_reader(cfg),
                        lpr_stats=lpr_stats)

    # hot-reload shadow.*/lpr.* (config v2/v3, design §2): mtime 10 c
    # -> validate -> reload. Контракт ConfigWatcher: callback(cfg, raw=None)
    # (v3-путь передаёт raw= — lambda обязан принимать keyword-аргумент).
    logging.getLogger("kpp.shadow").info("shadow: hot-reload включён")
    from kpp.config_reload import ConfigWatcher
    watch = ConfigWatcher(
        cfg_path,
        lambda c, raw=None: mon.reload_cfg(c.get("shadow", {}),
                                           lpr=c.get("lpr") if isinstance(
                                               c.get("lpr"), dict) else None),
        repo=repo,
        log=lambda *a: logging.getLogger("kpp.shadow").info(*a))
    watch.start()
    mon.run()


if __name__ == "__main__":
    main()

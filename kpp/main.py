# -*- coding: utf-8 -*-
"""Сборка и запуск сервиса КПП.

python3.14 -m kpp.main [config.json]
По умолчанию: config.json в корне репо; dev-режим (mock камеры, dry-run).
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_cfg(path: str) -> dict:
    with open(path) as f:
        return json.load(f)


def build(config: dict):
    from .cameras import HTTPSource, MockSource, RTSPSource
    from .db import FirebirdRepo, InMemoryRepo
    from .events import CPCfg, EventEngine
    from .plate import MockRecognizer
    from .relay import RelayManager
    from .webui import AppState, make_app

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s")

    # --- репозиторий
    repo_cfg = config.get("repo", {})
    if repo_cfg.get("backend") == "firebird":
        repo = FirebirdRepo(
            host=repo_cfg["host"], port=repo_cfg["port"],
            database=repo_cfg["database"], user=repo_cfg["user"],
            password=repo_cfg["password"],
            page_size=repo_cfg.get("page_size", 8192))
    else:
        repo = InMemoryRepo()
        for car in config.get("dev_cars", []):
            repo.upsert_car(car["plate"], driver=car.get("driver", ""),
                            allowed=car.get("allowed", True))

    # --- движок
    cfgs = {}
    for name, c in config["checkpoints"].items():
        cfgs[name] = CPCfg(
            name=name, kind=c["kind"], open_relay=c["open_relay"],
            close_relay=c["close_relay"], di_before=c["di_before"],
            di_after=c["di_after"], max_open_s=c.get("max_open_s", 120.0),
            dedupe_s=c.get("dedupe_s", 2.0), capture_ttl_s=c.get("capture_ttl_s", 30.0))

    dry_run = config.get("dry_run", True)
    auto_open = config.get("auto_open", False)
    mb = config.get("modbus", {})

    # --- реле
    device = None
    if mb.get("enabled") and not dry_run:
        from .modbus import ModbusDevice
        device = ModbusDevice(host=mb["host"], port=mb.get("port", 502),
                              unit=mb.get("unit", 1))
    allowed = set()
    for c in config["checkpoints"].values():
        allowed |= {c["open_relay"], c["close_relay"]}
    relay = RelayManager(device=device, dry_run=dry_run, allowed_coils=allowed,
                         on_audit=lambda a, cp, pl, d: repo.add_event(
                             "relay", cp=cp, actor=a, plate=pl, detail=d),
                         pulse_ms=mb.get("pulse_ms", 1000))

    def _on_action(act):
        if act.kind in ("open", "close"):
            relay.command(act.relay, act.on, actor=act.actor, cp=act.cp,
                          plate=act.plate, reason=act.reason)
        elif act.kind == "alarm":
            repo.add_event("alarm", cp=act.cp, actor=act.actor,
                           plate=act.plate, detail=act.reason)

    engine = EventEngine(repo=repo, cfgs=cfgs, auto_open=auto_open,
                         on_action=_on_action)

    # --- камеры (dev_cams=true — mock-камеры без сети)
    use_mock = bool(config.get("dev_cams", False))
    # RTSP-креды из rtsp-creds.txt (0600): в конфиге — без пароля (rtsp://@host:554/...)
    rtsp_creds = ""
    try:
        rtsp_creds = open(os.path.join(os.path.dirname(__file__), "..",
                                       "rtsp-creds.txt")).read().strip()
    except OSError:
        pass
    cams = {}
    for name, url in config.get("cameras", {}).items():
        if rtsp_creds and "://" in url:
            scheme, _, rest = url.partition("://")
            if rest.startswith("@"):
                url = scheme + "://" + rtsp_creds + rest
        if use_mock or not url:
            cams[name] = MockSource(name.upper())
        elif url.startswith("http"):
            cams[name] = HTTPSource(url)
        else:
            cams[name] = RTSPSource(url, width=1280, quality=82)

    # --- распознаватель (фаза 1: mock; DI пока не подключены)
    recognizer = MockRecognizer()

    # --- живое чтение DI для вкладки DI в UI (read-only FC2)
    di_device = None
    if mb.get("enabled") and not use_mock:
        from .modbus import ModbusDevice
        di_device = ModbusDevice(host=mb["host"], port=mb.get("port", 502),
                                 unit=mb.get("unit", 1))

    # --- DI-поллер (фаза 2: живой Modbus .58; включается явным di_poll=true
    #     после монтажа датчиков; shadow-монитор отдельно логирует DI)
    if mb.get("enabled") and mb.get("poll_s") and not use_mock and config.get("di_poll", False):
        from .modbus import ModbusDevice
        dev = ModbusDevice(host=mb["host"], port=mb.get("port", 502),
                           unit=mb.get("unit", 1))
        dip = DIPoller(dev, cfgs, engine, mb.get("poll_s", 1.0))
        threading.Thread(target=dip.run, daemon=True).start()

    # --- watchdog-тикер
    def _tick():
        while True:
            engine.tick()
            time.sleep(2)

    threading.Thread(target=_tick, daemon=True).start()

    ui = config.get("ui", {})
    # UI строит URL /media/{crops|snaps}/имя.jpg -> корень shadow/
    media_dirs = [os.path.join(BASE, "shadow")]
    app = make_app(AppState(engine=engine, repo=repo, cams=cams,
                            user=ui.get("user", "kpp"),
                            password=ui.get("pass", "kpp-dev"),
                            dry_run=dry_run,
                            di_device=di_device,
                            di_count=mb.get("di_count", 4),
                            media_dirs=media_dirs))
    return app, ui, recognizer, repo


class DIPoller:
    """Edge-detection на DI контроллера (фаза 2). Read-only по Modbus;
    команды — только через engine -> relay."""

    def __init__(self, dev, cfgs: dict, engine, poll_s: float):
        self.dev = dev
        self.cfgs = cfgs
        self.engine = engine
        self.poll_s = poll_s
        self._last: dict[int, int] = {}
        self._log = logging.getLogger("kpp.di")

    def run(self):
        addrs = sorted({c.di_before for c in self.cfgs.values()}
                       | {c.di_after for c in self.cfgs.values()})
        count = max(addrs) + 1 if addrs else 4
        self._log.info("DI poller start, count=%d", count)
        while True:
            try:
                bits = self.dev.read_bits(2, 0, count)  # discrete inputs
                if bits:
                    for c in self.cfgs.values():
                        for di, handler in ((c.di_before, "before"),
                                            (c.di_after, "after")):
                            val = bits[di] if di < len(bits) else 0
                            prev = self._last.get(di, 0)
                            if val and not prev:
                                if handler == "before":
                                    self.engine.di_before(c.name)
                                else:
                                    self.engine.di_after(c.name)
                            self._last[di] = val
            except Exception as e:  # noqa: BLE001
                self._log.warning("DI poll: %r", e)
            time.sleep(self.poll_s)


def main():
    cfg_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(BASE, "config.json")
    if not os.path.exists(cfg_path):
        cfg_path = os.path.join(BASE, "config.example.json")
        print(f"[kpp] config не найден — dev-режим (example config): {cfg_path}")
    config = load_cfg(cfg_path)
    ui_cfg = config.get("ui", {})
    app, _ui, _rec, _repo = build(config)
    import uvicorn
    uvicorn.run(app, host=ui_cfg.get("host", "0.0.0.0"),
                port=ui_cfg.get("port", 8780), log_level="info")


if __name__ == "__main__":
    main()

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


def _cam_url_width_quality(name: str, v, rtsp_creds: str,
                           default_width: int = 1280, default_quality: int = 82):
    """config v1 (строка URL) / v2 (объект {url, source, snap_width, quality})."""
    if isinstance(v, dict):
        url = v.get("url", "")
        width = int(v.get("snap_width", default_width))
        quality = int(v.get("quality", default_quality))
    else:
        url, width, quality = str(v), default_width, default_quality
    if rtsp_creds and "://" in url:
        scheme, _, rest = url.partition("://")
        if rest.startswith("@"):
            url = scheme + "://" + rtsp_creds + rest
    return name, url, width, quality


def _build_cfgs(config: dict, auto_open_global: bool):
    from .events import CPCfg
    cfgs = {}
    for name, c in config["checkpoints"].items():
        cfgs[name] = CPCfg(
            name=name, kind=c["kind"], open_relay=c["open_relay"],
            close_relay=c["close_relay"], di_before=c["di_before"],
            di_after=c["di_after"], max_open_s=c.get("max_open_s", 120.0),
            dedupe_s=c.get("dedupe_s", 2.0), capture_ttl_s=c.get("capture_ttl_s", 30.0),
            auto_open=bool(c.get("auto_open", auto_open_global)),
            open_on=c.get("open_on", "plate"),
            stray_after=c.get("stray_after", "alarm"),
            second_before=c.get("second_before", "ignore"),
            exit_without_entry=c.get("exit_without_entry", "alarm"),
            entry_no_plate=c.get("entry_no_plate", "log"),
            cooldown_s=float(c.get("cooldown_s", 5.0)),
            do_action=c.get("do_action", "device"))
    return cfgs


def build(config: dict, cfg_path: str | None = None,
          auto_migrate: bool = True):
    from .cameras import HTTPSource, MockSource, RTSPSource
    from .db import FirebirdRepo, InMemoryRepo
    from .events import CPCfg, EventEngine
    from .plate import MockRecognizer
    from .relay import RelayManager
    from .webui import AppState, make_app
    from .config_v3 import (SCHEMA_V3, ensure_v3_file, v3_creds_engine_keys,
                            v3_to_v2_view)
    from .drivers import DriverError, build_driver, discover_plugins

    # фАЗА 7.1c: плагины ДО миграции/валидации — валидатор знает kinds.
    # Сломанный плагин — только log + status-card, сервис стартует.
    plugin_status = discover_plugins(
        os.path.join(os.path.dirname(os.path.abspath(cfg_path)), "plugins")) \
        if cfg_path else []

    # фАЗА 7.1b: авто-миграция при старте (решение заказчика): disk v2 →
    # идемпотентный v3 + бэкап .bak-v2 (первый раз) + лог-строка.
    # CLI --dry-run/--migrate/--restore остаётся для явного контроля/отката.
    if cfg_path and auto_migrate and os.path.exists(cfg_path):
        creds_file = os.path.join(os.path.dirname(cfg_path),
                                  (config.get("rtsp_creds_file")
                                   if isinstance(config, dict) else None) or
                                  "rtsp-creds.txt")
        if ensure_v3_file(cfg_path, creds_path=creds_file,
                          log=lambda m: logging.getLogger("kpp").info(m)):
            with open(cfg_path, encoding="utf-8") as f:
                config = json.load(f)

    # движок в переходном режиме работает через v2-view; UI/API — v3-нативные
    raw_config = config
    config = v3_to_v2_view(config) if config.get("schema") == SCHEMA_V3 \
        else config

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
    cfgs = _build_cfgs(config, auto_open_global=config.get("auto_open", False))

    dry_run = config.get("dry_run", True)
    auto_open = config.get("auto_open", False)
    mb = config.get("modbus", {})

    # --- Driver-слой (7.1c): устройство актуатора
    # v3-нативный выбор: devices.<id> (первое «актуаторное»: modbus/dry/
    # webhook/rtu, кроме onvif); v2/live: секция modbus → ipcon-modbus.
    _ACT_KINDS = ("ipcon-modbus", "modbus-rtu", "dry", "webhook")
    dev_cfg = None
    if raw_config.get("schema") == SCHEMA_V3:
        for did in sorted((raw_config.get("devices") or {})):
            d = raw_config["devices"].get(did) or {}
            if str(d.get("kind") or "") in _ACT_KINDS:
                dev_cfg = {**d, "id": did}
                break
    if dev_cfg is None and mb:
        dev_cfg = {"kind": "ipcon-modbus", **mb}
    driver_obj = None
    if dev_cfg and dev_cfg.get("enabled") and not dry_run:
        try:
            driver_obj = build_driver(dev_cfg, config)
        except DriverError as e:
            logging.getLogger("kpp").error(
                "driver: %s — актуатор отключён, сервис стартует без него", e)
    allowed = set()
    for c in config["checkpoints"].values():
        allowed |= {c["open_relay"], c["close_relay"]}
    relay = RelayManager(driver=driver_obj, dry_run=dry_run,
                         allowed_coils=allowed,
                         on_audit=lambda a, cp, pl, d: repo.add_event(
                             "relay", cp=cp, actor=a, plate=pl, detail=d),
                         pulse_ms=mb.get("pulse_ms", 1000))

    def _on_action(act):
        if act.kind in ("open", "close"):
            relay.command(act.relay, act.on, actor=act.actor, cp=act.cp,
                          plate=act.plate, reason=act.reason,
                          action=act.kind)
        elif act.kind == "alarm":
            repo.add_event("alarm", cp=act.cp, actor=act.actor,
                           plate=act.plate, detail=act.reason)

    engine = EventEngine(repo=repo, cfgs=cfgs, auto_open=auto_open,
                         on_action=_on_action,
                         crossings_source=config.get("shadow", {}).get(
                             "crossings_source", "shadow"),
                         # фАЗА 7.4: dwell (hot; 0 — выкл)
                         dwell_overstay_s=float((config.get("dwell") or {}).get(
                             "overstay_minutes", 480)) * 60.0,
                         dwell_policy=(config.get("dwell") or {}).get(
                             "policy", "last"))

    # --- ФАЗА 7.8: камеры-плагины (ICameraPlugin): DI/ANPR события + DO
    from .cam_plugins import discover_camera_plugins as _disc_cams
    if cfg_path:
        for e in _disc_cams(os.path.join(
                os.path.dirname(os.path.abspath(cfg_path)), "plugins")):
            if not e["ok"] and e["error"]:
                logging.getLogger("kpp.cams").info(
                    "camera plugin %s: %s", e["slug"], e["error"])

    # --- камеры (dev_cams=true — mock-камеры без сети)
    use_mock = bool(config.get("dev_cams", False))
    # RTSP-креды per-камера (инъекция in-process; в конфиге — без пароля
    # rtsp://@host/...). фАЗА VAULT: приоритет vault (secrets.db, Fernet);
    # vault пуст/выключен (KPP_VAULT=off) — legacy rtsp-creds.txt 1-в-1.
    from .creds import creds_for, read_file as _creds_read
    from .vault import (Vault as _Vault, creds_from_vault,
                        import_legacy_creds as _vault_import,
                        vault_enabled as _vault_on)
    _creds_parsed = _creds_read(os.path.join(os.path.dirname(__file__), "..",
                                             "rtsp-creds.txt"))
    if raw_config.get("schema") == SCHEMA_V3:
        # движок работает на v2-view-именах (entry/exit); в файле v3-ключи
        # (cam1/cam2) — re-key (default-строка без префикса не трогается)
        _rekey = v3_creds_engine_keys(raw_config)
        _creds_parsed = {_rekey.get(k, k): v for k, v in _creds_parsed.items()}
    _boot_vault = None
    if _vault_on() and cfg_path:
        try:
            _boot_vault = _Vault(
                os.path.join(os.path.dirname(os.path.abspath(cfg_path)),
                             "secrets.db"))
            # one-time импорт legacy (idempotent; файл остаётся fallback)
            _vault_import(_boot_vault,
                          os.path.join(os.path.dirname(__file__), "..",
                                       "rtsp-creds.txt"),
                          log_line=lambda m:
                          logging.getLogger("kpp").info(m))
        except Exception as e:  # noqa: BLE001 — не роняем сервис
            logging.getLogger("kpp").warning(
                "vault: недоступен (%s: %s) — legacy-режим",
                type(e).__name__, str(e)[:80])
            _boot_vault = None

    def _cred_for(name: str) -> str:
        # единая точка: vault → legacy-файл (re-keyed) → default-строка
        if _boot_vault is not None and _boot_vault.available:
            v = creds_from_vault(_boot_vault, name)
            if v:
                return v
        return creds_for(name, _creds_parsed)

    # ФАЗА 7.8: CamService — плагинные камеры (DI/ANPR/DO). Креды — те
    # же, что у RTSP-источника (vault/legacy, per-cam id v3).
    from .camservice import CamService as _CamSvc

    def _cam_creds(cid: str) -> tuple:
        s = _cred_for(cid) or ""
        u, p = (s.split(":", 1) + [""])[:2] if ":" in s else (s, "")
        return u, p

    _camsvc = _CamSvc(repo=repo, engine=engine, cred_for=_cam_creds)
    engine.on_do = _camsvc.do_open_for_cp
    try:
        _camsvc.rebuild(raw_config if (raw_config or {}).get("schema")
                        == 3 else config)
    except Exception as e:  # noqa: BLE001 — сервис стартует и без камер
        logging.getLogger("kpp.cams").warning("camsvc rebuild: %r", e)

    cams = {}
    for name, v in config.get("cameras", {}).items():
        name, url, width, quality = _cam_url_width_quality(
            name, v, _cred_for(name))
        if use_mock or not url:
            cams[name] = MockSource(name.upper())
        elif url.lower().startswith(("http://", "https://")):
            cams[name] = HTTPSource(url)
        else:
            cams[name] = RTSPSource(url, width=width, quality=quality)

    # --- распознаватель (фаза 1: mock; DI пока не подключены)
    recognizer = MockRecognizer()

    # --- живое чтение DI для вкладки DI в UI (read-only FC2)
    di_device = None
    if mb.get("enabled") and mb.get("host") and not use_mock:
        from .modbus import ModbusDevice
        di_device = ModbusDevice(host=mb["host"], port=mb.get("port", 502),
                                 unit=mb.get("unit", 1))

    # --- DI-поллер (фаза 4: DI0–3 из config, hot-reload мапы, count ≤ 4)
    dip = None
    if (driver_obj is not None and getattr(driver_obj, "supports_di", False)
            and mb.get("poll_s") and not use_mock
            and config.get("di_poll", False)):
        # DI-поллер через драйвер (ipcon-modbus/modbus-rtu: read_bits FC2)
        dip = DIPoller(driver_obj, cfgs, engine, float(mb.get("poll_s", 1.0)))
        threading.Thread(target=dip.run, daemon=True).start()
    else:
        dip = None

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
                            media_dirs=media_dirs,
                            cfg_path=cfg_path, config=raw_config,
                            raw_config=raw_config))
    # фАЗА VAULT: UI пишет/читает креды через тот же vault (in-process)
    app.state.app.vault = _boot_vault
    app.di_poller = dip
    app.state.app.driver = driver_obj
    app.state.app.camsvc = _camsvc      # ФАЗА 7.8
    app.state.app.plugin_status = plugin_status
    return app, ui, recognizer, repo


class DIPoller:
    """Edge-detection на DI контроллера (фаза 4). Read-only по Modbus (FC2);
    команды — только через engine -> relay.

    Мапа di→(cp, role) строится из config (checkpoints.*.di_before/di_after)
    и перестраивается на hot-reload (rebuild()); count ≤ 4 — DI4–5 не читаем
    (hands-off). Эддж 0→1 — срабатывание; 1→0 — состояние (DI_EVENTS)."""

    MAX_DI = 4  # DI0–3 (DI4–5 — hands-off)

    def __init__(self, dev, cfgs: dict, engine, poll_s: float):
        self.dev = dev
        self.cfgs = cfgs
        self.engine = engine
        self.poll_s = poll_s
        self._last: dict[int, int] = {}
        self._log = logging.getLogger("kpp.di")
        self.rebuild()

    def rebuild(self):
        """Пересчёт мапы di→(cp, role) и count из текущего config (hot)."""
        mapping: list[tuple[int, str, str]] = []
        for c in self.cfgs.values():
            mapping.append((c.di_before, c.name, "before"))
            mapping.append((c.di_after, c.name, "after"))
        self._map = [(di, cp, role) for di, cp, role in mapping if di < self.MAX_DI]
        addrs = [di for di, _cp, _r in self._map]
        self._count = min((max(addrs) + 1) if addrs else self.MAX_DI, self.MAX_DI)
        self._log.info("DI poller map rebuilt: %s count=%d",
                       self._map, self._count)

    def poll_once(self):
        """Один цикл опроса (run() — цикл; тесты вызывают poll_once)."""
        try:
            bits = self.dev.read_bits(2, 0, self._count)  # discrete inputs
            if bits:
                for di, cp, role in self._map:
                    val = bits[di] if di < len(bits) else 0
                    prev = self._last.get(di, 0)
                    if val and not prev:
                        if role == "before":
                            self.engine.di_before(cp)
                        else:
                            self.engine.di_after(cp)
                    if val != prev:
                        try:
                            self.engine.repo.add_di_event(
                                self.engine.clock(), di, val)
                        except Exception:  # noqa: BLE001
                            pass
                    self._last[di] = val
        except Exception as e:  # noqa: BLE001
            self._log.warning("DI poll: %r", e)

    def run(self):
        self._log.info("DI poller start")
        while True:
            self.poll_once()
            time.sleep(self.poll_s)


def _cli(args: list[str]) -> None:
    """CLI-подкоманды 7.7: init / backup / restore."""
    import argparse
    p = argparse.ArgumentParser(prog="kpp", description="KPP комплекс")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("init", help="создать config.json v3 (первый запуск)")
    pi.add_argument("--wizardless", action="store_true",
                    help="без браузера (по умолчанию и так)")
    g = pi.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", dest="mode", action="store_const",
                   const="dry", help="dry-режим (без Modbus, всё в памяти)")
    g.add_argument("--live", dest="mode", action="store_const",
                   const="live", help="live-данные (нужен --modbus-host)")
    pi.add_argument("--site", default="Мой объект", help="имя объекта")
    pi.add_argument("--user", required=True, help="admin-логин")
    pi.add_argument("--pass", required=True, dest="password", help="admin-пароль")
    pi.add_argument("--port", type=int, default=8780)
    pi.add_argument("--host", default="0.0.0.0")
    pi.add_argument("--modbus-host", default="", help="live: IP контроллера")
    pi.add_argument("--modbus-port", type=int, default=502)
    pi.add_argument("--modbus-unit", type=int, default=1)
    pi.add_argument("--cfg", default=os.path.join(BASE, "config.json"),
                    help="путь config.json (деф. каталог проекта)")

    pb = sub.add_parser("backup", help="бэкап (config+vault+tokens → zip 0600)")
    pb.add_argument("path", nargs="?", default="",
                    help="путь zip (деф. kpp-backup-<ts>.zip рядом с config)")
    pb.add_argument("--dir", default=BASE, help="каталог с config.json")

    pr = sub.add_parser("restore", help="восстановление из бэкап-zip")
    pr.add_argument("zip", help="файл бэкапа")
    pr.add_argument("--dir", default=BASE, help="каталог восстановления")

    a = p.parse_args(args)
    from .bootstrap import wizardless_init
    from .backup import make_backup, restore as b_restore
    if a.cmd == "init":
        modbus = ({"host": a.modbus_host, "port": a.modbus_port,
                   "unit": a.modbus_unit} if a.mode == "live" else None)
        cfg = wizardless_init(a.cfg, a.site, a.user, a.password,
                              mode=a.mode, modbus=modbus,
                              port=a.port, host=a.host)
        print(f"[kpp] config создан: {a.cfg} (0600) — режим: "
              f"{'dry-run' if a.mode == 'dry' else 'live'}; "
              f"чекпоинтов: {len(cfg['checkpoints'])}; vault: инициализирован")
        print("[kpp] запуск: python -m kpp.main")
    elif a.cmd == "backup":
        z = make_backup(a.dir, a.path or None)
        print(f"[kpp] бэкап: {z} (0600)")
    else:
        files = b_restore(a.zip, a.dir)
        print(f"[kpp] восстановлено ({', '.join(files)}): каталог {a.dir}")
        print("[kpp] перезапустите сервис (systemctl restart kpp)")


def main():
    argv = sys.argv[1:]
    if argv and argv[0] in ("init", "backup", "restore"):
        _cli(argv)
        return
    cfg_path = argv[0] if argv else os.path.join(BASE, "config.json")
    wizard_mode = False
    if not os.path.exists(cfg_path):
        if "--example" in argv:  # dev-откат (7.7): пример вместо wizard
            cfg_path = os.path.join(BASE, "config.example.json")
            print(f"[kpp] config не найден — dev-режим (example config): {cfg_path}")
        else:
            # ФАЗА 7.7: первый запуск — web-wizard (bootstrap-режим, 127.0.0.1)
            from .bootstrap import bootstrap_config
            config = bootstrap_config()
            wizard_mode = True
            print("[kpp] config не найден — мастер первого запуска: "
                  "http://127.0.0.1:8780 (dry, только 127.0.0.1, "
                  "CLI: python -m kpp.main init --wizardless --dry-run "
                  "--user U --pass P)")
    if not wizard_mode:
        config = load_cfg(cfg_path)
    ui_cfg = config.get("ui", {})
    app, _ui, _rec, _repo = build(config, cfg_path=cfg_path)
    state = app.state.app   # AppState
    state.wizard_mode = wizard_mode
    # hot-reload: watch (10 c) -> validate -> engine.reload_cfgs + UI-креды
    from .config_reload import ConfigWatcher
    watcher = ConfigWatcher(cfg_path, state.on_config_reload, repo=_repo,
                            log=lambda *a, **k: logging.getLogger("kpp.cfg").info(*a, **k))
    state.watcher = watcher
    watcher.start()
    import uvicorn
    uvicorn.run(app, host=ui_cfg.get("host", "0.0.0.0"),
                port=ui_cfg.get("port", 8780), log_level="info")


if __name__ == "__main__":
    main()

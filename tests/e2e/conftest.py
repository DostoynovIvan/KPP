# -*- coding: utf-8 -*-
"""E2E-фикстуры: настоящий kpp-сервис (dev-конфиг) на 127.0.0.1:порт.

НИЧЕГО живого: InMemoryRepo, MockSource-камеры, dry_run, modbus disabled.
Живые системы (Firebird/Modbus/RTSP) не подключаются.
"""
import base64
import os
import socket
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

USER, PASS = "e2e", "e2e-pass-12345"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def dev_config(port: int) -> dict:
    return {
        "schema": 2,
        "dry_run": True,
        "dev_cams": True,
        "dev_cars": [{"plate": "A123BB196", "driver": "Тест Т.Т.",
                      "allowed": True}],
        "modbus": {"enabled": False, "host": "127.0.0.1", "port": 502,
                   "unit": 1, "poll_s": 1.0, "pulse_ms": 1000, "di_count": 4},
        "checkpoints": {
            "entry": {"kind": "entry", "open_relay": 1, "close_relay": 0,
                      "di_before": 0, "di_after": 1, "max_open_s": 120,
                      "dedupe_s": 2, "capture_ttl_s": 30, "auto_open": False},
            "exit": {"kind": "exit", "open_relay": 2, "close_relay": 3,
                     "di_before": 2, "di_after": 3, "max_open_s": 120,
                     "dedupe_s": 2, "capture_ttl_s": 30, "auto_open": False},
        },
        "cameras": {},
        "ui": {"host": "127.0.0.1", "port": port, "user": USER, "pass": PASS},
        "anpr": {"formats": "ru", "detector_conf_threshold": 0.4,
                 "feed": {"ws_url": "ws://127.0.0.1:8310/ws/stream",
                          "view_url": "http://127.0.0.1:8320",
                          "decimate": 2}},
        "shadow": {"poll_s": 1.0, "motion_check_s": 5.0,
                   "motion_thresh": 0.012, "lpr_dedup_s": 300.0,
                   "car_session_gap_s": 60.0, "max_snaps_day": 300,
                   "snap_width": 1280, "lpr_scale": 1.0,
                   "crossings_source": "shadow"},
    }


@pytest.fixture(scope="session")
def kpp_server():
    import tempfile

    from kpp.main import build
    import uvicorn

    # фАЗА VAULT: e2e-сервер — legacy-режим (KPP_VAULT=off), статус-кво
    # фазы 6 (rtsp-creds.txt): старые тесты проверяют файл 1-в-1.
    # vault покрывают unit-тесты + отдельные e2e-прогоны (test_vault.py).
    import os as _os
    _os.environ["KPP_VAULT"] = "off"

    port = _free_port()
    cfg = dev_config(port)
    # фАЗА 7.1a: dev-сервер e2e — на config v3 (UI работает через v2-view)
    from kpp.config_v3 import migrate_v2_to_v3
    cfg = migrate_v2_to_v3(cfg)
    # config на диске (0600, tmp) — /api/config POST работает как в live
    cfg_dir = tempfile.mkdtemp(prefix="kpp-e2e-")
    # ФАЗА 7.8: плагины (камеры/notifier) — те же, что в проекте (symlink;
    # discover_camera_plugins/discover_plugins — из dirname(cfg_path)/plugins)
    _plugins_src = os.path.join(ROOT, "plugins")
    if os.path.isdir(_plugins_src):
        os.symlink(_plugins_src, os.path.join(cfg_dir, "plugins"))
    cfg_path = os.path.join(cfg_dir, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        import json as _json
        _json.dump(cfg, f, indent=1)
    os.chmod(cfg_path, 0o600)
    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(cfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    base_url = f"http://127.0.0.1:{port}"
    # ждём готовности (TCP)
    for _ in range(100):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError("kpp e2e server не поднялся")
    yield {"base_url": base_url,
           "auth": "Basic " + base64.b64encode(
               f"{USER}:{PASS}".encode()).decode(),
           # фАЗА 7.4: доступ к движку/repo для seed (dwell-тесты)
           "app": app.state.app, "repo": _repo,
           "engine": app.state.app.engine}
    server.should_exit = True
    th.join(timeout=10)


@pytest.fixture(scope="module")
def pw():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        yield p


@pytest.fixture()
def page(pw, kpp_server):
    """Browser page с inject-аутом (Basic) на все запросы и сбором pageerror."""
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    auth = kpp_server["auth"]
    ctx.route("**/*", lambda route: route.continue_(
        headers={**route.request.headers, "Authorization": auth}))
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda err: errors.append(str(err)))
    pg._test_errors = errors  # noqa: SLF001 — доступ тестам
    yield pg
    ctx.close()
    browser.close()


def api_get(ctx, url: str, headers: dict | None = None):
    return ctx.request.get(url, headers=headers or {})

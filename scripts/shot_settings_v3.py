# -*- coding: utf-8 -*-
"""Скриншоты v3-настроек (7.1b): чекпоинты + устройства -> .docs/shots/."""
import base64
import json
import os
import socket
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "kpp", ".."))
sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))

from conftest import USER, PASS, dev_config  # noqa: E402
from kpp.config_v3 import migrate_v2_to_v3  # noqa: E402
from kpp.main import build  # noqa: E402
from kpp.config_reload import ConfigWatcher  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
import uvicorn  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    port = free_port()
    cfg = dev_config(port)
    cfg["repo"] = {"backend": "memory", "password": "e2e-secret-123"}
    cfg["cameras"] = {
        "entry": {"url": "rtsp://@192.0.2.60:554/entry", "source": "rtsp",
                  "snap_width": 1280, "quality": 80,
                  "osd_mask": {"enabled": True, "tl_w": 0.62, "tl_h": 0.085,
                               "br_x": 0.65, "br_y": 0.915}},
        "exit": {"url": "rtsp://@192.0.2.64:554/exit", "source": "rtsp",
                 "snap_width": 1280, "quality": 80,
                 "osd_mask": {"enabled": False}},
    }
    cfg = migrate_v2_to_v3(cfg)
    d = tempfile.mkdtemp(prefix="kpp-shots-")
    p = os.path.join(d, "config.json")
    json.dump(cfg, open(p, "w"), ensure_ascii=False)
    app, _u, _r, _repo = build(cfg, cfg_path=p)
    state = app.state.app
    w = ConfigWatcher(p, state.on_config_reload, repo=state.repo,
                      interval=0.3, log=lambda *a: None)
    state.watcher = w
    w.start()
    ucfg = uvicorn.Config(app, host="127.0.0.1", port=port,
                          log_level="warning")
    srv = uvicorn.Server(ucfg)
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    auth = "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()
    shots_dir = os.path.join(ROOT, ".docs", "shots")
    os.makedirs(shots_dir, exist_ok=True)
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        ctx = b.new_context(viewport={"width": 1440, "height": 2000},
                            device_scale_factor=1)
        ctx.route("**/*", lambda r: r.continue_(
            headers={**r.request.headers, "Authorization": auth}))
        page = ctx.new_page()
        page.goto(f"http://127.0.0.1:{port}")
        page.locator(".tabs .tab:has-text('Настройки')").click()
        page.wait_for_function(
            "var el = document.querySelector('input[data-path=\"devices.con.host\"]');"
            " el && el.value !== ''", timeout=8000)
        page.wait_for_timeout(400)
        # 1) Чекпоинты (N) — секция 2
        page.locator("#cfg-cps").scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        page.locator("#cfg-cps").screenshot(
            path=os.path.join(shots_dir, "settings_v3_checkpoints.png"))
        # 2) Устройства (N) — секция 3
        page.locator("#cfg-devs").scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        page.locator("#cfg-devs").screenshot(
            path=os.path.join(shots_dir, "settings_v3_devices.png"))
        # 3) Камеры (N) — секция 1 (креды write-only + ONVIF-блок)
        page.locator("#cfg-cams-v3").scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        page.locator("#cfg-cams-v3").screenshot(
            path=os.path.join(shots_dir, "settings_v3_cameras.png"))
        ctx.close()
        b.close()
    w.stop()
    srv.should_exit = True
    th.join(timeout=5)
    print("shots:", sorted(os.listdir(shots_dir))[-3:])


if __name__ == "__main__":
    main()

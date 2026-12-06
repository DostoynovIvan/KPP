# -*- coding: utf-8 -*-
"""Скрин devices-секции (7.1c): выбор драйвера из реестра + params по
manifest (ipcon-modbus) и переключение на webhook -> .docs/shots/."""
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
    cfg = migrate_v2_to_v3(cfg)
    d = tempfile.mkdtemp(prefix="kpp-shots-drv-")
    p = os.path.join(d, "config.json")
    json.dump(cfg, open(p, "w"), ensure_ascii=False)
    app, _u, _r, _repo = build(cfg, cfg_path=p)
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
        # 1) Устройства: драйвер ipcon-modbus + params по manifest
        page.locator("#cfg-devs").scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        page.locator("#cfg-devs").screenshot(
            path=os.path.join(shots_dir, "settings_v3_devices_drivers.png"))
        # 2) Селект с открытым списком видов (из реестра + плагины)
        page.locator("[data-path='devices.con.kind']").select_option("webhook")
        page.wait_for_selector("[data-path='devices.con.url']")
        page.locator("#cfg-devs").scroll_into_view_if_needed()
        page.wait_for_timeout(200)
        page.locator("#cfg-devs").screenshot(
            path=os.path.join(shots_dir,
                              "settings_v3_devices_drivers_webhook.png"))
        ctx.close()
        b.close()
    srv.should_exit = True
    th.join(timeout=5)
    print("shots:", sorted(os.listdir(shots_dir))[-2:])


if __name__ == "__main__":
    main()

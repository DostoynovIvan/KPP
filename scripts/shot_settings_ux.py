#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Скриншоты новой вкладки «Настройки» (фаза 6) в .docs/shots/."""
import base64
import json
import os
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))
os.chdir(ROOT)

import tempfile  # noqa: E402

from playwright.sync_api import sync_playwright  # noqa: E402

from conftest import USER, PASS, dev_config  # noqa: E402

SHOT_DIR = os.path.join(ROOT, ".docs", "shots")


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def main():
    from kpp.main import build
    import uvicorn

    os.makedirs(SHOT_DIR, exist_ok=True)
    port = free_port()
    cfg = dev_config(port)
    # конфиг «как в проде» для реалистичного скриншота
    cfg["cameras"] = {
        "entry": {"url": "rtsp://@192.0.2.60:554/Streaming/Channels/101",
                  "source": "rtsp", "snap_width": 1280, "quality": 80,
                  "osd_mask": {"enabled": True, "tl_w": 0.62,
                               "tl_h": 0.085, "br_x": 0.65, "br_y": 0.915}},
        "exit": {"url": "rtsp://@192.0.2.64:554/Streaming/Channels/101",
                 "source": "rtsp", "snap_width": 1280, "quality": 80,
                 "osd_mask": {"enabled": True, "tl_w": 0.55,
                              "tl_h": 0.09, "br_x": 0.58, "br_y": 0.92}},
    }
    cfg_dir = tempfile.mkdtemp(prefix="kpp-shot-")
    cfg_path = os.path.join(cfg_dir, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.chmod(cfg_path, 0o600)
    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
    ucfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(ucfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.close()
            break
        except OSError:
            time.sleep(0.1)
    base = f"http://127.0.0.1:{port}"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(viewport={"width": 1280, "height": 1000})
        auth = "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()
        ctx.route("**/*", lambda r: r.continue_(
            headers={**r.request.headers, "Authorization": auth}))
        page = ctx.new_page()
        page.goto(base)
        page.locator(".tabs .tab:has-text('Настройки')").click()
        page.wait_for_function(
            "document.querySelector('input[data-path=\"modbus.host\"]').value !== ''",
            timeout=10000)
        page.wait_for_timeout(500)
        # 1) вся вкладка (все 6 секций, вертикально)
        page.locator("#tab4").screenshot(
            path=os.path.join(SHOT_DIR, "settings_ux_full.png"))
        # 2) секция «Камеры» (креды + ONVIF)
        cards = page.locator("#tab4 .card")
        cards.nth(1).screenshot(
            path=os.path.join(SHOT_DIR, "settings_ux_cams.png"))
        # 3) секция «Логика проезда» (SVG-схемы)
        cards.nth(2).screenshot(
            path=os.path.join(SHOT_DIR, "settings_ux_logic.png"))
        # 4) ANPR + тень (карточки 3-4)
        page.locator("#tab4 .card").nth(2).bounding_box()
        cards.nth(3).screenshot(
            path=os.path.join(SHOT_DIR, "settings_ux_anpr.png"))
        print("screenshots:")
        for f in sorted(os.listdir(SHOT_DIR)):
            if f.startswith("settings_ux"):
                print(" ", os.path.join(".docs", "shots", f),
                      os.path.getsize(os.path.join(SHOT_DIR, f)))
        ctx.close()
        browser.close()
    server.should_exit = True
    th.join(timeout=10)


if __name__ == "__main__":
    main()

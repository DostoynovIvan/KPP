# -*- coding: utf-8 -*-
"""ФАЗА 7.1c e2e: driver-слой на живом dev-сервисе (НИЧЕГО живого).

* /api/drivers — реестр (встроенные + плагины) для UI;
* dry-актуатор сквозной: POST /api/entry/open → драйвер state=open;
* webhook-mock: POST-тело {actuator, action, channel, ts} + ключ-заголовок;
* plugins check CLI (subprocess): OK/FAIL, exit code;
* UI: devices-секция — kind из реестра, параметры по manifest.
"""
import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

class _Conftest:
    USER, PASS = "e2e", "e2e-pass-12345"

    @staticmethod
    def _free_port():
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        return p

    @staticmethod
    def dev_config(port: int) -> dict:
        from kpp.config_v3 import migrate_v2_to_v3 as _m  # noqa: F401
        return {
            "schema": 2, "dry_run": True, "dev_cams": True,
            "dev_cars": [{"plate": "A123BB196", "driver": "Тест Т.Т.",
                          "allowed": True}],
            "modbus": {"enabled": False, "host": "127.0.0.1", "port": 502,
                       "unit": 1, "poll_s": 1.0, "pulse_ms": 1000,
                       "di_count": 4},
            "checkpoints": {
                "entry": {"kind": "entry", "open_relay": 1, "close_relay": 0,
                         "di_before": 0, "di_after": 1, "max_open_s": 120,
                         "dedupe_s": 2, "capture_ttl_s": 30,
                         "auto_open": False},
                "exit": {"kind": "exit", "open_relay": 2, "close_relay": 3,
                        "di_before": 2, "di_after": 3, "max_open_s": 120,
                        "dedupe_s": 2, "capture_ttl_s": 30,
                        "auto_open": False},
            },
            "cameras": {},
            "ui": {"host": "127.0.0.1", "port": port,
                  "user": _Conftest.USER, "pass": _Conftest.PASS},
            "anpr": {"formats": "ru",
                     "detector_conf_threshold": 0.4},
            "shadow": {"poll_s": 1.0, "crossings_source": "shadow"},
        }


USER, PASS = _Conftest.USER, _Conftest.PASS
_free_port = _Conftest._free_port
dev_config = _Conftest.dev_config
from kpp.config_v3 import migrate_v2_to_v3  # noqa: E402
from kpp.main import build  # noqa: E402


def _auth():
    return "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode()


def _start_server(cfg: dict, port: int):
    import uvicorn
    cfg_dir = tempfile.mkdtemp(prefix="kpp-e2e-drv-")
    cfg_path = os.path.join(cfg_dir, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    os.chmod(cfg_path, 0o600)
    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError("dev server не поднялся")
    return f"http://127.0.0.1:{port}", server


def _v3_cfg(port: int) -> dict:
    cfg = dev_config(port)
    cfg = migrate_v2_to_v3(cfg)
    assert cfg.get("schema") == 3
    return cfg


# ---------------------------------------------------------------- /api/drivers

def test_api_drivers_registry(kpp_server):
    base = kpp_server["base_url"]
    import urllib.request
    req = urllib.request.Request(base + "/api/drivers",
                                 headers={"Authorization": kpp_server["auth"]})
    with urllib.request.urlopen(req, timeout=5) as r:
        j = json.loads(r.read())
    kinds = {d["kind"] for d in j["drivers"]}
    assert {"ipcon-modbus", "dry", "webhook", "onvif", "modbus-rtu"} <= kinds
    ip = [d for d in j["drivers"] if d["kind"] == "ipcon-modbus"][0]
    assert [p[0] for p in ip["params"]] == \
        ["host", "port", "unit", "poll_s", "pulse_ms", "di_count"]
    assert isinstance(j["plugins"], list)


def test_api_actuator_endpoint(kpp_server):
    """В dev (dry_run) актуатор не подключён — human-детал, не crash."""
    import urllib.request
    req = urllib.request.Request(base_url := kpp_server["base_url"]
                                 + "/api/actuator",
                                 headers={"Authorization":
                                          kpp_server["auth"]})
    with urllib.request.urlopen(req, timeout=5) as r:
        j = json.loads(r.read())
    assert j["ok"] is True and j["driver"] is None


# ---------------------------------------------------------------- dry-актуатор

def test_dry_actuator_full_flow():
    """Сквозной на dev-сервисе: проезд-команда → dry-драйвер state=open."""
    port = _free_port()
    cfg = _v3_cfg(port)
    cfg["dry_run"] = False          # чтобы команды дошли до драйвера
    d = cfg["devices"]["con"]
    d["kind"] = "dry"
    d["enabled"] = True
    base, srv = _start_server(cfg, port)
    try:
        import urllib.request
        req = urllib.request.Request(base + "/api/entry/open",
                                     data=json.dumps({}).encode(),
                                     method="POST",
                                     headers={"Authorization": _auth(),
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.loads(r.read())["ok"] is True
        req = urllib.request.Request(base + "/api/actuator",
                                     headers={"Authorization": _auth()})
        with urllib.request.urlopen(req, timeout=5) as r:
            j = json.loads(r.read())
        assert j["driver"] == "dry"
        assert j["channels"]["1"] == "open"   # entry open_relay=1
        assert j["health"]["ok"] is True
        # close → closed
        req = urllib.request.Request(base + "/api/entry/close",
                                     data=json.dumps({}).encode(),
                                     method="POST",
                                     headers={"Authorization": _auth(),
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            json.loads(r.read())
        req = urllib.request.Request(base + "/api/actuator",
                                     headers={"Authorization": _auth()})
        with urllib.request.urlopen(req, timeout=5) as r:
            j = json.loads(r.read())
        assert j["channels"]["0"] == "closed"  # entry close_relay=0
    finally:
        srv.should_exit = True


# ---------------------------------------------------------------- webhook-mock

class _Wh(BaseHTTPRequestHandler):
    got = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        type(self).got.append((json.loads(self.rfile.read(n) or b"{}"),
                               self.headers.get("X-KPP-Key")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def test_webhook_mock_receives_commands():
    port = _free_port()
    wh_port = _free_port()
    wh = HTTPServer(("127.0.0.1", wh_port), _Wh)
    wh_th = threading.Thread(target=wh.serve_forever, daemon=True)
    wh_th.start()
    _Wh.got = []
    cfg = _v3_cfg(port)
    cfg["dry_run"] = False
    d = cfg["devices"]["con"]
    d.update({"kind": "webhook", "enabled": True,
              "url": f"http://127.0.0.1:{wh_port}/hook",
              "key": "e2e-wh-key", "timeout": 3})
    base, srv = _start_server(cfg, port)
    try:
        import urllib.request
        req = urllib.request.Request(base + "/api/entry/open",
                                     data=json.dumps({}).encode(),
                                     method="POST",
                                     headers={"Authorization": _auth(),
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            assert json.loads(r.read())["ok"] is True
        deadline = time.time() + 5
        while not _Wh.got and time.time() < deadline:
            time.sleep(0.1)
        assert _Wh.got, "webhook не получил команду"
        body, key = _Wh.got[0]
        assert body["actuator"] == "con"
        assert body["action"] == "open"
        assert body["channel"] == 1
        assert isinstance(body["ts"], int)
        assert key == "e2e-wh-key"
    finally:
        srv.should_exit = True
        wh.shutdown()
        wh.server_close()


# ---------------------------------------------------------------- plugins CLI

def test_plugins_check_cli_ok(tmp_path):
    """plugins check: реальный пример из репо — OK, exit 0."""
    out = subprocess.run(
        [sys.executable, "-m", "kpp.drivers", "check",
         os.path.join(ROOT, "plugins")],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "OK" in out.stdout and "rs485-relay" in out.stdout


def test_plugins_check_cli_broken(tmp_path):
    """Сломанный плагин — FAIL + exit 1 (CLI не падает)."""
    plug = tmp_path / "plugins" / "broken"
    plug.mkdir(parents=True)
    (plug / "manifest.json").write_text(json.dumps(
        {"kind": "broken-kind", "module": "plugin.py"}))
    (plug / "plugin.py").write_text("raise RuntimeError('boom')")
    out = subprocess.run(
        [sys.executable, "-m", "kpp.drivers", "check",
         str(tmp_path / "plugins")],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert out.returncode == 1
    assert "FAIL" in out.stdout and "broken" in out.stdout


def test_validator_unknown_kind_human_error():
    """Неизвестный kind — human-ошибка валидатора (не crash), список видов."""
    from kpp.config_v3 import validate_config_v3
    cfg = _v3_cfg(12345)
    cfg["devices"]["con"]["kind"] = "телепорт"
    ok, errors = validate_config_v3(cfg)
    assert ok is False
    assert any("неизвестный драйвер" in e and "телепорт" in e for e in errors)
    assert any("ipcon-modbus" in e for e in errors)


# ---------------------------------------------------------------- UI

def test_ui_devices_kind_from_registry(page, kpp_server):
    """Devices-секция: kind-селект из реестра, параметры по manifest."""
    base = kpp_server["base_url"]
    page.goto(base + "/")
    page.click(".tabs .tab:has-text('Настройки')")
    page.wait_for_selector("#cfg-v3")
    page.locator("h3:has-text('Устройства')").scroll_into_view_if_needed()
    page.wait_for_selector("[data-path='devices.con.kind']")
    sel = page.locator("[data-path='devices.con.kind']")
    opts = page.eval_on_selector_all(
        "[data-path='devices.con.kind'] option", "els => els.map(e => e.value)")
    for k in ("ipcon-modbus", "dry", "webhook", "onvif", "modbus-rtu"):
        assert k in opts
    # ipcon-modbus: параметры по manifest (host/port/unit/poll_s/pulse_ms/di_count)
    for p in ("host", "port", "unit", "poll_s", "pulse_ms", "di_count"):
        assert page.locator(f"[data-path='devices.con.{p}']").count() == 1
    # переключение на webhook → url/key/timeout, host исчезает
    sel.select_option("webhook")
    page.wait_for_selector("[data-path='devices.con.url']")
    assert page.locator("[data-path='devices.con.url']").count() == 1
    assert page.locator("[data-path='devices.con.key']").count() == 1
    assert page.locator("[data-path='devices.con.host']").count() == 0
    # обратно на ipcon-modbus
    sel.select_option("ipcon-modbus")
    page.wait_for_selector("[data-path='devices.con.host']")
    assert not page._test_errors

# -*- coding: utf-8 -*-
"""ФАЗА 7.8: unit-тесты плагинной архитектуры камер.

- ICameraPlugin/registry/discover/make_camera
- HikvisionPlugin на mock-ISAPI (test_connection 401, capabilities,
  streams, alertStream DI+ANPR, reconnect, trigger_output)
- CamService: DI-роутинг (di_before/di_after), ANPR дедж 30 c,
  lpr_priority on/off, do_open_for_cp (trigger_output + аудит)
- config v3.1: валидация io_mapping/plugin_id/do_action, миграция
"""
import base64
import http.server
import json
import os
import sys
import threading
import time
import xml.etree.ElementTree as ET

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kpp import cam_plugins as cp  # noqa: E402
from kpp.camservice import CamService  # noqa: E402
from kpp.db import InMemoryRepo  # noqa: E402
from kpp.events import CPCfg, EventEngine  # noqa: E402

DEVICE = b"""<?xml version="1.0" encoding="UTF-8"?>
<DeviceInfo version="2.0" dtdVersion="1.7">
<model>iDS-2CD2032</model><deviceSerial>SN12345</deviceSerial>
<firmwareVersion>V5.5.0</firmwareVersion></DeviceInfo>"""
IOPORTS = b"""<?xml version="1.0" encoding="UTF-8"?>
<IOPorts version="2.0" dtdVersion="1.0">
<diPort index="1" status="off"/><diPort index="2" status="off"/>
<doPort index="1" status="off"/><doPort index="2" status="off"/>
</IOPorts>"""
EVENT_DOC = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Event><EventNotifier>'
    '<alarmInput channelID="1" state="on"/>'
    '</EventNotifier></Event>\n'
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Event><anprEvent><plate><text>\u0410123\u0412\u0421177</text>'
    '<confidence>99</confidence><region>0</region></plate></anprEvent></Event>\n'
)


class MockISAPI(http.server.BaseHTTPRequestHandler):
    """Mock-камера Hikvision: deviceInfo/IO/ports/alertStream/DO-trigger."""

    mode = "ok"          # ok | auth
    put_log = []
    alert_served = 0

    def log_message(self, *a):
        pass

    def _basic_ok(self):
        if self.mode != "auth":
            return True
        h = self.headers.get("Authorization", "")
        expect = "Basic " + base64.b64encode(b"admin:pass").decode()
        return h == expect

    def _send(self, code, body=b"", ct="application/xml"):
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._basic_ok():
            self._send(401, b"<e/>")
            return
        if self.path == "/ISAPI/Identity/deviceInfo":
            self._send(200, DEVICE)
        elif self.path == "/ISAPI/System/IO/ports":
            self._send(200, IOPORTS)
        elif self.path == "/ISAPI/ANPR/generalInformation":
            self._send(200, b"<g/>")
        elif self.path == "/ISAPI/Event/notification/alertStream":
            MockISAPI.alert_served += 1
            self._send(200, EVENT_DOC.encode("utf-8"))
        else:
            self._send(404, b"<e/>")

    def do_PUT(self):
        if not self._basic_ok():
            self._send(401, b"<e/>")
            return
        if self.path.startswith("/ISAPI/System/IO/outputs/"):
            MockISAPI.put_log.append(self.path)
            self._send(200, b"<ok/>")
        else:
            self._send(404, b"<e/>")


@pytest.fixture()
def mock_isapi():
    MockISAPI.mode = "ok"
    MockISAPI.put_log = []
    MockISAPI.alert_served = 0
    srv = http.server.HTTPServer(("127.0.0.1", 0), MockISAPI)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield {"port": srv.server_address[1]}
    srv.shutdown()


@pytest.fixture(autouse=True)
def _registry():
    """Реестр: onvif built-in + hikvision из plugins/ (идемпотентно)."""
    cp.discover_camera_plugins(os.path.join(ROOT, "plugins"))
    yield


def _make(port, user="admin", pw="pass", extra=None):
    cfg = {"host": "127.0.0.1", "port": port, "plugin_id": "hikvision"}
    if extra:
        cfg.update(extra)
    plugin, err = cp.make_camera(cfg, user, pw)
    assert plugin is not None, err
    return plugin


# ------------------------------------------------------------------ registry
def test_registry_has_builtins():
    assert "onvif" in cp.CAMERA_REGISTRY
    assert "hikvision" in cp.CAMERA_REGISTRY
    m = cp.CAMERA_REGISTRY["hikvision"]
    assert m["origin"].startswith("plugins/")
    assert m["caps"]["embedded_anpr"] is True


def test_make_camera_unknown_vendor():
    plugin, err = cp.make_camera({"plugin_id": "nope"}, "u", "p")
    assert plugin is None
    assert "nope" in err


def test_discover_isolated_broken(tmp_path):
    d = tmp_path / "badcam"
    d.mkdir()
    (d / "manifest.json").write_text(
        json.dumps({"kind": "camera", "vendor": "badcam",
                    "module": "plugin.py"}), encoding="utf-8")
    out = cp.discover_camera_plugins(str(tmp_path))
    assert out and out[0]["ok"] is False
    assert out[0]["error"]
    assert "badcam" not in cp.CAMERA_REGISTRY


# ------------------------------------------------------------------ hikvision
def test_hikvision_test_connection_ok(mock_isapi):
    t = _make(mock_isapi["port"]).test_connection()
    assert t["ok"] is True
    assert "iDS-2CD2032" in t["device"]["model"]
    assert t["device"]["serial"] == "SN12345"


def test_hikvision_test_connection_401(mock_isapi):
    MockISAPI.mode = "auth"
    t = _make(mock_isapi["port"], user="bad", pw="x").test_connection()
    assert t["ok"] is False
    assert "401" in t["detail"]


def test_hikvision_capabilities(mock_isapi):
    caps = _make(mock_isapi["port"]).get_capabilities()
    assert caps["di_ports"] == 2 and caps["do_ports"] == 2
    assert caps["di"] and caps["do"]
    assert caps["embedded_anpr"] is True


def test_hikvision_streams(mock_isapi):
    st = _make(mock_isapi["port"]).get_streams()
    assert st["main"].startswith("rtsp://admin:pass@127.0.0.1:554/")
    assert st["main"].endswith("/Streaming/Channels/101")
    assert st["sub"].endswith("/Streaming/Channels/102")


def test_hikvision_events_di_anpr(mock_isapi):
    p = _make(mock_isapi["port"])
    evts = []
    p.subscribe_events(lambda t, **d: evts.append((t, d)))
    for _ in range(50):
        if evts:
            break
        time.sleep(0.05)
    p.stop()
    assert ("di", {"port": 1}) in [(t, d) for t, d in evts]
    assert any(t == "anpr" and d["plate"] == "А123ВС177"
               and d["confidence"] == pytest.approx(0.99)
               for t, d in evts)


def test_hikvision_reconnect(mock_isapi):
    p = _make(mock_isapi["port"])
    evts = []
    p.subscribe_events(lambda t, **d: evts.append(t))
    time.sleep(1.5)   # mock закрывает поток после каждого сервиса — reconnect
    p.stop()
    assert MockISAPI.alert_served >= 2, "нет reconnect-повтора"
    st = p.status()
    assert st["state"] in ("idle", "subscribed", "subscribing")


def test_hikvision_trigger_output(mock_isapi):
    err = _make(mock_isapi["port"]).trigger_output(1)
    assert err == ""
    assert MockISAPI.put_log == ["/ISAPI/System/IO/outputs/1/trigger"]


# ------------------------------------------------------------------ CamService
def _engine(repo, do_action="camera_do"):
    cfgs = {"entry": CPCfg(name="entry", kind="entry", open_relay=0,
                           close_relay=1, di_before=0, di_after=1,
                           auto_open=True, do_action=do_action)}
    eng = EventEngine(repo=repo, cfgs=cfgs, auto_open=True)
    return eng


def _svc(repo, eng, port, **cam_kw):
    svc = CamService(repo=repo, engine=eng,
                     cred_for=lambda cid: ("admin", "pass"))
    cfg3 = {"schema": 3,
            "cameras": {"cam1": {
                "plugin_id": "hikvision", "host": "127.0.0.1",
                "port": port, "checkpoint": "entry",
                "lpr_priority": "on",
                "io_mapping": {"di": {"1": "barrier_trigger"},
                               "do": {"1": "barrier_open"}},
                **cam_kw}},
            "checkpoints": {}}
    svc.rebuild(cfg3)
    return svc


def test_camsvc_di_before(mock_isapi):
    repo = InMemoryRepo()
    eng = _engine(repo)
    svc = _svc(repo, eng, mock_isapi["port"])
    for _ in range(50):
        if eng._st["entry"]["state"] == "capturing":
            break
        time.sleep(0.05)
    svc.stop()
    assert eng._st["entry"]["state"] == "capturing"
    di = repo.recent_di_events(5)
    assert any(e.source == "camera:cam1:1" for e in di)


def test_camsvc_anpr_whitelist_open_and_do(mock_isapi):
    repo = InMemoryRepo()
    repo.upsert_car("А123ВС177", allowed=True)
    eng = _engine(repo, do_action="camera_do")
    svc = _svc(repo, eng, mock_isapi["port"])
    eng.on_do = svc.do_open_for_cp
    t0 = time.time()
    opened = False
    while time.time() - t0 < 3:
        if eng._st["entry"]["state"] == "open":
            opened = True
            break
        time.sleep(0.05)
    svc.stop()
    assert opened, "whitelist-номер с камеры не открыл шлагбаун"
    assert eng._st["entry"]["actor"].startswith("camera_lpr")
    time.sleep(0.2)
    assert MockISAPI.put_log == ["/ISAPI/System/IO/outputs/1/trigger"]
    doev = [e for e in repo.recent_events(20) if e.kind == "camera_do"]
    assert doev and doev[0].detail.startswith("DO1 barrier_open: ok")


def test_camsvc_anpr_dedup_window(mock_isapi):
    repo = InMemoryRepo()
    repo.upsert_car("А123ВС177", allowed=True)
    eng = _engine(repo)
    svc = _svc(repo, eng, mock_isapi["port"])
    cam = svc._cfg3["cameras"]["cam1"]
    n0 = len(MockISAPI.put_log)
    r1 = svc._on_anpr("cam1", cam, "entry",
                      {"plate": "А123ВС177", "confidence": 0.99})
    r2 = svc._on_anpr("cam1", cam, "entry",
                      {"plate": "А123ВС177", "confidence": 0.99})
    assert r1 == "auto_opened"
    assert r2 is None  # дедж 30 c — молча пропускает
    assert MockISAPI.put_log == []  # on_do не установлен — DO не шлём
    # «время прошло» — окно сбрасываем, номер снова обрабатывается
    svc._anpr_seen.clear()
    assert svc._on_anpr("cam1", cam, "entry",
                        {"plate": "А123ВС177", "confidence": 0.99}) \
        in ("auto_opened", "already_open")


def test_camsvc_lpr_priority_off_skips_capturing(mock_isapi):
    repo = InMemoryRepo()
    repo.upsert_car("А123ВС177", allowed=True)
    eng = _engine(repo)
    svc = _svc(repo, eng, mock_isapi["port"], lpr_priority="off")
    cam = svc._cfg3["cameras"]["cam1"]
    eng._st["entry"]["state"] = "capturing"
    svc._on_anpr("cam1", cam, "entry",
                 {"plate": "А123ВС177", "confidence": 0.99})
    # fallback-режим: пока локальный контур читает — не обрабатываем
    assert eng._st["entry"]["state"] == "capturing"
    assert "А123ВС177" not in [k[0] for k in svc._anpr_seen]
    # локальный контур отпустил (idle) — камера как fallback работает
    eng._st["entry"]["state"] = "idle"
    assert svc._on_anpr("cam1", cam, "entry",
                        {"plate": "А123ВС177", "confidence": 0.99}) \
        == "auto_opened"


def test_engine_camera_plate_rejected(mock_isapi):
    repo = InMemoryRepo()
    eng = _engine(repo)
    r = eng.camera_plate("entry", "Х999УУ777", 0.99)
    assert r == "rejected"
    assert eng._st["entry"]["state"] != "open"
    log = repo.recent_events(5)
    assert any(e.kind == "camera_rejected" for e in log)


def test_engine_do_action_device_ignores_on_do(mock_isapi):
    repo = InMemoryRepo()
    repo.upsert_car("А123ВС177", allowed=True)
    eng = _engine(repo, do_action="device")
    calls = []
    eng.on_do = lambda cp: calls.append(cp)
    eng.camera_plate("entry", "А123ВС177", 0.99)
    assert eng._st["entry"]["state"] == "open"
    assert calls == []   # device — только реле, on_do не вызывается


# ------------------------------------------------------------------ config
def test_config_io_validation():
    from kpp.config_v3 import validate_config_v3
    base = {
        "schema": 3,
        "devices": {"con": {"kind": "dry", "enabled": False}},
        "checkpoints": {"entry": {
            "id": "entry", "label": "В", "kind": "entry", "camera": "cam1",
            "sensors": {"s1": {"device": "con", "channel": 0,
                               "role": "di_before"},
                        "s2": {"device": "con", "channel": 1,
                               "role": "di_after"}},
            "actuators": {"a1": {"device": "con", "channel": 0,
                                 "role": "open"},
                          "a2": {"device": "con", "channel": 1,
                                 "role": "close"}},
            "logic": {"auto_open": True, "do_action": "both"}}},
        "cameras": {"cam1": {
            "checkpoint": "entry", "label": "Въезд", "roles": ["main"],
            "url": "rtsp://a:554/1", "source": "rtsp",
            "plugin_id": "hikvision", "host": "127.0.0.1", "port": 80,
            "lpr_priority": "on",
            "capabilities": {"di_ports": 1, "do_ports": 1},
            "io_mapping": {"do": {"1": "barrier_open"},
                           "di": {"1": "barrier_trigger"}}}},
        "ui": {"user": "u", "pass": "password1", "port": 8080},
    }
    ok, err = validate_config_v3(base)
    assert ok, err
    # порт вне capabilities
    bad = json.loads(json.dumps(base))
    bad["cameras"]["cam1"]["io_mapping"]["do"]["9"] = "barrier_open"
    ok, err = validate_config_v3(bad)
    assert not ok
    assert any("cameras.cam1.io_mapping.do.9" in e for e in err)
    # действие вне каталога
    bad = json.loads(json.dumps(base))
    bad["cameras"]["cam1"]["io_mapping"]["do"]["1"] = "fly"
    ok, err = validate_config_v3(bad)
    assert not ok
    assert any("cameras.cam1.io_mapping.do.1" in e for e in err)
    # I/O без плагина
    bad = json.loads(json.dumps(base))
    bad["cameras"]["cam1"]["plugin_id"] = ""
    ok, err = validate_config_v3(bad)
    assert not ok
    assert any("io_mapping" in e for e in err)
    # do_action вне каталога
    bad = json.loads(json.dumps(base))
    bad["checkpoints"]["entry"]["logic"]["do_action"] = "magic"
    ok, err = validate_config_v3(bad)
    assert not ok
    assert any("do_action" in e for e in err)


def test_config_migration_v2_adds_plugin_fields():
    from kpp.config_v3 import migrate_v2_to_v3, validate_config_v3
    v2 = {
        "schema": 2,
        "cameras": {"entry": {"url": "rtsp://a:554/1", "source": "rtsp"},
                    "exit": {"url": "rtsp://b:554/2", "source": "onvif"}},
        "checkpoints": {
            "entry": {"kind": "entry", "di_before": 0, "di_after": 1,
                      "open_relay": 0, "close_relay": 1},
            "exit": {"kind": "exit", "di_before": 2, "di_after": 3,
                     "open_relay": 2, "close_relay": 3}},
        "devices": {"con": {"kind": "modbus-rtu", "unit_id": 1,
                            "host": "127.0.0.1", "port": 502}},
        "ui": {"user": "u", "pass": "password1", "port": 8080},
        "repo": {"path": "/tmp/x.db"},
    }
    m = migrate_v2_to_v3(v2)
    assert m["cameras"]["cam1"]["plugin_id"] == ""      # rtsp — legacy
    assert m["cameras"]["cam2"]["plugin_id"] == "onvif"  # onvif → onvif
    assert m["cameras"]["cam1"]["lpr_priority"] == "off"
    # lossless: v2-поля на месте
    assert m["cameras"]["cam1"]["url"] == "rtsp://a:554/1"
    ok, err = validate_config_v3(m)
    assert ok, err
    # roundtrip: view → v3 — поля не теряются
    from kpp.config_v3 import v3_to_v2_view
    view = v3_to_v2_view(m)
    assert view["cameras"]["entry"]["url"] == "rtsp://a:554/1"

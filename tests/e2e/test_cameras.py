# -*- coding: utf-8 -*-
"""ФАЗА 7.8: E2E — плагинная архитектура камер (wizard, I/O, события).

Настоящий kpp-сервер (e2e-конфиг, dev_cams/mock) + mock-устройства:
- mock-ONVIF (SOAP: GetCapabilities/GetProfiles/GetStreamUri) — переиспользуемый
  в tests/fakes_onvif.py (TASK-08)
- mock-ISAPI (deviceInfo/alertStream/DO) — переиспользуемый
  в tests/fakes_isapi.py
- wizard: vendor → IP → тест → capabilities → save (Playwright)
- I/O-вкладка: DO1 → barrier_open (save через collectCfgV3)
- событие mock-камеры (ANPR whitelist) → engine.open + DO-триггер (PUT verified)
- DI от камеры → DI-таблица UI (source camera)
"""
import base64
import http.server
import json
import os
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

try:
    from .conftest import USER, PASS  # noqa: E402 (pytest: пакет)
except ImportError:
    from conftest import USER, PASS  # noqa: E402 (standalone)


# ------------------------------------------------------------------ mock ISAPI
DEVICE = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
          "<DeviceInfo version=\"2.0\" dtdVersion=\"1.7\">"
          "<model>IPC-MOCK</model><deviceSerial>E2E123</deviceSerial>"
          "<firmwareVersion>V9.9.9</firmwareVersion></DeviceInfo>").encode()
IOPORTS = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
           "<IOPorts version=\"2.0\" dtdVersion=\"1.0\">"
           "<diPort index=\"1\" status=\"off\"/>"
           "<diPort index=\"2\" status=\"off\"/>"
           "<doPort index=\"1\" status=\"off\"/>"
           "<doPort index=\"2\" status=\"off\"/></IOPorts>").encode()
ANPR_DOC = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Event><anprEvent><plate><text>A123BB196</text>'
    '<confidence>98</confidence><region>0</region></plate></anprEvent></Event>\n'
)
DI_DOC = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Event><EventNotifier><alarmInput channelID="1" state="on"/>'
    '</EventNotifier></Event>\n'
)


class MockISAPIE2E(http.server.BaseHTTPRequestHandler):
    """Mock-камера Hikvision. `fire` — что прислать в alertStream (анпр/di)."""
    fire = {"mode": "anpr", "n": 0}
    put_log = []

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ct="application/xml"):
        self.send_response(code)
        self.send_header("Content-Type", ct)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/ISAPI/Identity/deviceInfo":
            self._send(200, DEVICE)
        elif self.path == "/ISAPI/System/IO/ports":
            self._send(200, IOPORTS)
        elif self.path == "/ISAPI/ANPR/generalInformation":
            self._send(200, b"<g/>")
        elif self.path == "/ISAPI/Event/notification/alertStream":
            MockISAPIE2E.fire["n"] += 1
            body = (ANPR_DOC if MockISAPIE2E.fire["mode"] == "anpr"
                    else DI_DOC).encode("utf-8")
            self._send(200, body)
        else:
            self._send(404, b"<e/>")

    def do_PUT(self):
        if self.path.startswith("/ISAPI/System/IO/outputs/"):
            MockISAPIE2E.put_log.append(self.path)
            self._send(200, b"<ok/>")
        else:
            self._send(404, b"<e/>")


@pytest.fixture(scope="module")
def mock_isapi():
    MockISAPIE2E.fire = {"mode": "anpr", "n": 0}
    MockISAPIE2E.put_log = []
    srv = http.server.HTTPServer(("127.0.0.1", 0), MockISAPIE2E)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


# ------------------------------------------------------------------ mock ONVIF
NS_ENV = "http://www.w3.org/2003/05/soap-envelope"
NS_TDS = "http://www.onvif.org/ver10/device/wsdl"
NS_TMD = "http://www.onvif.org/ver10/media/wsdl"
NS_TT = "http://www.onvif.org/ver10/schema"
DEV_CAPS = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope">'
    '<env:Body><tds:GetCapabilitiesResponse '
    'xmlns:tds="http://www.onvif.org/ver10/device/wsdl">'
    '<tds:Capabilities>'
    '<tt:Media xmlns:tt="http://www.onvif.org/ver10/media/wsdl">'
    '<tt:Address>{base}/onvif/media</tt:Address>'
    '<tt:BaseAddress>{base}/onvif/media</tt:BaseAddress></tt:Media>'
    '<tt:PTZ xmlns:tt="http://www.onvif.org/ver10/ptz/wsdl">'
    '<tt:Address>{base}/onvif/ptz</tt:Address>'
    '<tt:BaseAddress>{base}/onvif/ptz</tt:BaseAddress></tt:PTZ>'
    '</tds:Capabilities></tds:GetCapabilitiesResponse></env:Body>'
    '</env:Envelope>')
PROFILES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope">'
    '<env:Body><tt:GetProfilesResponse '
    'xmlns:tt="http://www.onvif.org/ver10/media/wsdl">'
    '<tt:Profile><tt:ProfileToken>main</tt:ProfileToken>'
    '<tt:Name>Main</tt:Name></tt:Profile>'
    '<tt:Profile><tt:ProfileToken>sub</tt:ProfileToken>'
    '<tt:Name>Sub</tt:Name></tt:Profile>'
    '</tt:GetProfilesResponse></env:Body></env:Envelope>')
STREAM = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<env:Envelope xmlns:env="http://www.w3.org/2003/05/soap-envelope">'
    '<env:Body><tt:GetStreamUriResponse '
    'xmlns:tt="http://www.onvif.org/ver10/media/wsdl">'
    '<tt:StreamUri><tt:Uri>rtsp://admin:secret@127.0.0.1:8554/main'
    '</tt:Uri></tt:StreamUri></tt:GetStreamUriResponse></env:Body>'
    '</env:Envelope>')


class MockONVIF(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        txt = body.decode("utf-8", "ignore")
        if "GetCapabilities" in txt:
            base = f"http://127.0.0.1:{self.server.server_address[1]}"
            out = DEV_CAPS.format(base=base)
        elif "GetProfiles" in txt:
            out = PROFILES
        elif "GetStreamUri" in txt:
            out = STREAM
        else:
            out = ('<?xml version="1.0"?><env:Envelope xmlns:env='
                   '"http://www.w3.org/2003/05/soap-envelope"><env:Body>'
                   '<env:Fault><env:Reason><env:Text>неизвестно</env:Text>'
                   '</env:Reason></env:Fault></env:Body></env:Envelope>')
        data = out.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture(scope="module")
def mock_onvif():
    srv = http.server.HTTPServer(("127.0.0.1", 0), MockONVIF)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


# ------------------------------------------------------------------ helpers
def _api(kpp_server, method, path, body=None):
    import urllib.request
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        kpp_server["base_url"] + path, data=data, method=method,
        headers={"Authorization": kpp_server["auth"],
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.load(r)
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        try:
            data = e.read().decode() if hasattr(e, "read") else "{}"
        except Exception:  # noqa: BLE001
            data = "{}"
        try:
            return code, json.loads(data)
        except Exception:  # noqa: BLE001
            return code, {"raw": data[:200], "err": str(e)[:200]}


def _cp_key(cfg3, kind):
    """v3-id чекпоинта по kind (cam1↔entry)."""
    for cid, c in (cfg3.get("checkpoints") or {}).items():
        if isinstance(c, dict) and c.get("kind") == kind:
            return cid
    return sorted(cfg3.get("checkpoints") or {})[0]


def _set_cam_plugin(kpp_server, cam, port, **extra):
    """Записать плагинные поля камеры на диске (тесты без UI).

    do_action — на ВСЕХ entry/exit чекпоинтах (whitelist-хит с любой
    камеры). Возврат: {cam, cp_key}."""
    cfg = json.load(open(kpp_server["app"].cfg_path, encoding="utf-8"))
    c = cfg["cameras"].setdefault(cam, {})
    c["checkpoint"] = _cp_key(cfg, "entry")
    c.update({"plugin_id": "hikvision", "host": "127.0.0.1",
              "port": port, "lpr_priority": "on",
              "io_mapping": {"di": {"1": "barrier_trigger"},
                             "do": {"1": "barrier_open"}},
              "capabilities": {"embedded_anpr": True, "di": True,
                               "do": True, "di_ports": 2, "do_ports": 2},
              **extra})
    cpk = _cp_key(cfg, c.get("checkpoint") and
                  "entry" or "entry")
    for cid, cc in cfg.get("checkpoints", {}).items():
        if isinstance(cc, dict) and cc.get("kind") in ("entry", "exit"):
            lg = cc.setdefault("logic", {})
            lg["do_action"] = "camera_do"
            lg["auto_open"] = True
    with open(kpp_server["app"].cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    from kpp.config_v3 import v3_to_v2_view
    kpp_server["app"].on_config_reload(
        v3_to_v2_view(cfg), raw=cfg)
    return {"cam": cam, "cp_key": cpk}


@pytest.fixture(scope="module", autouse=True)
def _cam_module_guard(kpp_server):
    """Модуль не копим состояние: конфиг/движок — как до наших тестов.

    UI-save (collectCfgV3) дописывает legacy-поля (source/roles/osd_mask)
    в плагинную камеру, а _set_cam_plugin — logic.auto_open/do_action;
    в общем e2e-сервисе это ломает следующие модули (v1, di, dwell, lpr).
    """
    cfg_path = kpp_server["app"].cfg_path
    orig = open(cfg_path, encoding="utf-8").read()
    yield
    with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(orig)
    from kpp.config_v3 import v3_to_v2_view
    kpp_server["app"].on_config_reload(
        v3_to_v2_view(json.loads(orig)), raw=json.loads(orig))
    eng = kpp_server["engine"]
    for cp in list(eng._st):
        eng.manual_close(cp, actor="e2e-guard")


# ------------------------------------------------------------------ tests
def test_onvif_mock_capabilities(mock_onvif):
    """Переиспользуемый mock-ONVIF: GetCapabilities/Profiles/StreamUri."""
    from kpp.onvif import OnvifCamera
    cam = OnvifCamera("127.0.0.1", user="admin", password="x",
                      port=mock_onvif)
    caps = cam.capabilities()
    assert caps.get("Media") and caps["Media"].endswith("/onvif/media")
    profs = cam.profiles()
    assert [p["token"] for p in profs] == ["main", "sub"]
    uri = cam.stream_uri("main")
    assert uri.startswith("rtsp://")
    assert "secret" not in uri   # креды — вне URL (strip_creds)


def test_cam_plugins_api(kpp_server):
    st, j = _api(kpp_server, "GET", "/api/cam-plugins")
    assert st == 200 and j["ok"]
    vendors = [p["vendor"] for p in j["plugins"]]
    assert "onvif" in vendors and "hikvision" in vendors
    hik = next(p for p in j["plugins"] if p["vendor"] == "hikvision")
    assert hik["caps"]["embedded_anpr"] is True
    assert hik["origin"].startswith("plugins/")


def test_cameras_crud_api(kpp_server, mock_isapi):
    # test_connection (до сохранения)
    st, j = _api(kpp_server, "POST", "/api/cameras/test_connection",
                 {"plugin_id": "hikvision", "host": "127.0.0.1",
                  "port": mock_isapi, "user": "admin", "password": "pass"})
    assert st == 200 and j["status"] == "ok"
    assert j["device"]["model"] == "IPC-MOCK"
    assert j["capabilities"]["do_ports"] == 2
    # add (wizard-save)
    st, j = _api(kpp_server, "POST", "/api/cameras",
                 {"checkpoint": "entry", "label": "E2E-камера",
                  "plugin_id": "hikvision", "host": "127.0.0.1",
                  "port": mock_isapi, "user": "admin", "password": "pass",
                  "lpr_priority": "on",
                  "capabilities": j["capabilities"]})
    assert st == 200 and j["ok"]
    cam_id = j["id"]
    assert cam_id.startswith("cam")
    # list
    st, j = _api(kpp_server, "GET", "/api/cameras")
    assert st == 200
    me = next(c for c in j["cameras"] if c["id"] == cam_id)
    assert me["plugin_id"] == "hikvision"
    assert me["has_creds"] is True
    assert me["cred_user"] == "admin"
    # unknown vendor — 400
    st, j = _api(kpp_server, "POST", "/api/cameras",
                 {"checkpoint": "entry", "plugin_id": "nope"})
    assert st == 400
    # delete
    st, j = _api(kpp_server, "DELETE", f"/api/cameras/{cam_id}")
    assert st == 200 and j["ok"]
    st, j = _api(kpp_server, "GET", "/api/cameras")
    assert all(c["id"] != cam_id for c in j["cameras"])


def test_cam_event_anpr_open_do(kpp_server, mock_isapi, page):
    """Событие mock-камеры (ANPR whitelist) → open + DO (PUT verified) +
    UI видит состояние (панель чекпоинта + DI-таблица не ломается)."""
    info = _set_cam_plugin(kpp_server, "cam1", mock_isapi)
    try:
        MockISAPIE2E.fire["mode"] = "anpr"
        MockISAPIE2E.put_log.clear()
        # детерминизм: предыдущие тесты могли открыть чекпоинты (тот же
        # mock, та же табличка) — закрываем вручную перед сценарием
        kpp_server["engine"].manual_close("entry", actor="e2e")
        kpp_server["engine"].manual_close("exit", actor="e2e")
        # дедж-окно: первое событие до hot-apply (auto_open) могло
        # пометить (cam, plate, cp) — чистим, иначе событие проглочено
        kpp_server["app"].camsvc._anpr_seen.clear()
        # ждём подписки и открытия (A123BB196 — dev_cars, allowed)
        t0 = time.time()
        opened = False
        while time.time() - t0 < 8:
            if kpp_server["engine"]._st["entry"]["state"] == "open":
                opened = True
                break
            time.sleep(0.1)
        assert opened, "ANPR mock-камеры не открыл шлагбаун"
        actor = kpp_server["engine"]._st["entry"]["actor"] or ""
        assert "camera_lpr" in actor
        time.sleep(0.3)
        assert MockISAPIE2E.put_log == [
            "/ISAPI/System/IO/outputs/1/trigger"], \
            "DO не сработал (PUT)"
        # UI: панель чекпоинта — состояние open (refresh() каждые 2 c)
        page.goto(kpp_server["base_url"], wait_until="domcontentloaded")
        page.wait_for_function(
            "() => (document.getElementById('st-entry')||{}).textContent && "
            "document.getElementById('st-entry').textContent.includes('open')",
            timeout=15000)
        st_txt = page.locator("#st-entry").inner_text()
        assert "open" in st_txt, "панель чекпоинта не показывает open"
    finally:
        _unset_cam_plugin(kpp_server, info["cam"])


def _unset_cam_plugin(kpp_server, cam):
    """Откат: cam без плагина, do_action убран (dev-статус-кво)."""
    cfg = json.load(open(kpp_server["app"].cfg_path, encoding="utf-8"))
    for k in ("plugin_id", "host", "port", "io_mapping", "capabilities",
              "lpr_priority", "checkpoint"):
        cfg["cameras"][cam].pop(k, None)
    if not cfg["cameras"][cam]:
        # пустую камеру не копим (иначе legacy-валидация без url ломает save)
        del cfg["cameras"][cam]
    for cc in cfg.get("checkpoints", {}).values():
        if isinstance(cc, dict) and isinstance(cc.get("logic"), dict):
            cc["logic"].pop("do_action", None)
    with open(kpp_server["app"].cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    from kpp.config_v3 import v3_to_v2_view
    kpp_server["app"].on_config_reload(
        v3_to_v2_view(cfg), raw=cfg)


def test_cam_event_di_table(kpp_server, mock_isapi, page):
    """DI от камеры → DI-таблица UI (source camera:{id}:{port})."""
    info = _set_cam_plugin(kpp_server, "cam1", mock_isapi)
    try:
        MockISAPIE2E.fire["mode"] = "di"
        t0 = time.time()
        saw = []
        while time.time() - t0 < 8:
            saw = kpp_server["repo"].recent_di_events(10)
            if any(e.source.startswith("camera:") for e in saw):
                break
            time.sleep(0.1)
        assert any(e.source == "camera:cam1:1" for e in saw), \
            "DI камеры не в DI-таблице"
        # UI: вкладка DI — строка с source camera:cam1:1
        page.goto(kpp_server["base_url"], wait_until="domcontentloaded")
        page.locator(".tabs .tab", has_text="DI").click()
        page.wait_for_function(
            "() => (document.getElementById('di-history').innerText||'')"
            ".includes('camera:cam1:1')",
            timeout=15000)
    finally:
        _unset_cam_plugin(kpp_server, info["cam"])


def test_wizard_ui(kpp_server, mock_isapi, page):
    """Wizard (Playwright): vendor → IP → тест → capabilities → save."""
    page.goto(kpp_server["base_url"], wait_until="domcontentloaded")
    # Настройки — вкладка 5
    page.locator(".tabs .tab").nth(4).click()
    page.wait_for_selector("#tab4 button.open:has-text('мастер')", timeout=10000)
    page.wait_for_timeout(300)
    # открыть мастер
    page.locator("#tab4 button.open:has-text('мастер')").click()
    page.wait_for_selector("#cw-ov", timeout=5000)
    # шаг 1: vendor
    page.locator("#cw-vendor").select_option("hikvision")
    page.locator("#cw-s1 button.open").click()
    page.wait_for_selector("#cw-s2", state="visible", timeout=5000)
    # шаг 2: IP + креды + тест
    page.locator("#cw-host").fill("127.0.0.1")
    page.locator("#cw-port").fill(str(mock_isapi))
    page.locator("#cw-user").fill("admin")
    page.locator("#cw-pass").fill("pass")
    page.locator("#cw-s2 button:has-text('Проверить соединение')").click()
    page.wait_for_function(
        "() => (document.getElementById('cw-test')||{}).textContent && "
        "document.getElementById('cw-test').textContent.includes('✓')",
        timeout=10000)
    # capabilities-бейджи (mock: DI×2 DO×2 ANPR)
    caps = page.locator("#cw-caps").inner_text()
    assert "ANPR" in caps
    # шаг 3: чекпоинт + save
    page.locator("#cw-s2 button.open").click()
    page.wait_for_selector("#cw-s3", state="visible", timeout=5000)
    page.locator("#cw-label").fill("Wizard-камера")
    page.locator("#cw-cp").select_option(index=0)
    page.locator("#cw-s3 button.open").click()
    page.wait_for_function(
        "() => !document.getElementById('cw-ov')", timeout=10000)
    # камера в списке (карточка с plugin_id hikvision)
    page.wait_for_timeout(500)
    cards = page.locator("#cfg-cams-v3 > div")
    assert cards.count() >= 1, "карточки камер не появились"
    plug_vals = page.evaluate(
        "[...document.querySelectorAll('#cfg-cams-v3 select[id^=camplug-]')]"
        ".map(s=>s.value)")
    assert "hikvision" in plug_vals, "wizard-камера без плагина"
    # скрин: wizard результат (карточка новой камеры)
    page.screenshot(path=os.path.join(ROOT, ".docs", "shots",
                                      "cam_wizard.png"), full_page=False)
    # зачистка: удалить wizard-камеру через API (e2e не копим камеры)
    st, j = _api(kpp_server, "GET", "/api/cameras")
    wiz = next(c for c in j["cameras"] if c["label"] == "Wizard-камера")
    st, j = _api(kpp_server, "DELETE", f"/api/cameras/{wiz['id']}")
    assert st == 200


def test_io_tab_ui(kpp_server, mock_isapi, page):
    """I/O-вкладка: DO1 → barrier_open (save → config на диске)."""
    # сначала — плагинные поля на cam1 (тестом ниже UI только маппинг)
    info = _set_cam_plugin(kpp_server, "cam1", mock_isapi)
    try:
        page.goto(kpp_server["base_url"], wait_until="domcontentloaded")
        page.locator(".tabs .tab").nth(4).click()
        page.wait_for_selector("#camio-cam1", timeout=10000)
        page.wait_for_timeout(300)
        io = page.locator("#camio-cam1")
        assert "DO" in io.inner_text()
        assert "DI" in io.inner_text()
        # DO1 — выбрать «открыть шлагбаун»
        do1 = io.locator('select[data-path="cameras.cam1.io_mapping.do.1"]')
        do1.select_option("barrier_open")
        # сохранить (кнопка «Сохранить» вверху настроек)
        save_btn = page.locator("#tab4 button.open:has-text('Сохранить')")
        save_btn.click()
        page.wait_for_function(
            "() => { const m = document.getElementById('cfg-msg');"
            " return m && m.textContent.includes('Сохранено'); }",
            timeout=15000)
        cfg = json.load(open(kpp_server["app"].cfg_path, encoding="utf-8"))
        assert cfg["cameras"]["cam1"]["io_mapping"]["do"]["1"] == \
            "barrier_open"
        # скрин: I/O-вкладка
        page.screenshot(path=os.path.join(ROOT, ".docs", "shots",
                                          "cam_io_tab.png"), full_page=False)
    finally:
        _unset_cam_plugin(kpp_server, info["cam"])

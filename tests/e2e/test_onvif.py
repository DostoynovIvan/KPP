# -*- coding: utf-8 -*-
"""E2E ФАЗА 6: ONVIF — на MockOnvifServer (WS-Discovery + SOAP, 127.0.0.1).

Живые камеры здесь НЕ трогаются: discovery read-only по loopback, все
write-операции (PTZ) — только на mock. Секреты: mockpass НЕ должен
попадать в config.json / API-ответы (креды — в rtsp-creds.txt).
"""
import base64
import json
import os
import socket
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))

from conftest import USER, PASS, dev_config  # noqa: E402
from tests.fakes import MockOnvifServer  # noqa: E402

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    """kpp (dev, tmp-конфиг) + MockOnvifServer (дефолтные креды mock)."""
    from kpp.main import build
    import uvicorn

    mock = MockOnvifServer()
    port = _free_port()
    cfg = dev_config(port)
    cfg["cameras"] = {}
    # фАЗА 7.1a: dev-сервер e2e — на config v3 (UI — через v2-view)
    from kpp.config_v3 import migrate_v2_to_v3
    cfg = migrate_v2_to_v3(cfg)
    cfg_dir = tmp_path_factory.mktemp("onvif")
    cfg_path = str(cfg_dir / "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    os.chmod(cfg_path, 0o600)
    # дефолтные креды — для ONVIF-вызовов к mock (write-only хранилище)
    creds_path = os.path.join(os.path.dirname(cfg_path), "..", "rtsp-creds.txt")
    with open(creds_path, "w", encoding="utf-8") as f:
        f.write("mockuser:mockpass\n")
    os.chmod(creds_path, 0o600)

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
    else:
        mock.stop()
        raise RuntimeError("onvif e2e server не поднялся")

    yield {"base_url": f"http://127.0.0.1:{port}",
           "auth": "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode(),
           "mock": mock, "cfg_path": cfg_path, "creds_path": creds_path,
           "app": app.state.app}
    mock.stop()
    server.should_exit = True
    th.join(timeout=10)


@pytest.fixture()
def ctx(pw):
    browser = pw.chromium.launch(headless=True)
    c = browser.new_context()
    yield c
    c.close()
    browser.close()


def _post(ctx, base, auth, path, body):
    return ctx.request.post(base + path,
                            headers={"Authorization": auth,
                                     "Content-Type": "application/json"},
                            data=json.dumps(body))


def test_discover_finds_mock(ctx, srv):
    # multicast на этом хосте отключён — проверяем unicast-пробу к mock
    # (тот же код пути, что и в UI: поле IP -> ips[0])
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/discover",
              {"timeout_s": 3.0,
               "ips": ["127.0.0.1:" + str(srv["mock"].discovery_port)]})
    assert r.status == 200, r.text()
    j = r.json()
    assert j["ok"]
    devs = j["devices"]
    assert any(d["vendor"] == "MockVif" and d["model"] == "MOCK-CAM-1"
               for d in devs), devs
    hit = [d for d in devs if d["vendor"] == "MockVif"][0]
    assert hit["ip"] == "127.0.0.1"
    assert set(hit) == {"ip", "vendor", "model", "firmware"}  # без URL/кредов


def test_capabilities_and_profiles(ctx, srv):
    mock = srv["mock"]
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/capabilities",
              {"ip": "127.0.0.1", "port": mock.http_port})
    assert r.status == 200, r.text()
    j = r.json()
    assert j["has_ptz"] is True
    assert j["caps"].get("Media") is True
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/profiles",
              {"ip": "127.0.0.1", "port": mock.http_port})
    assert r.status == 200, r.text()
    profs = r.json()["profiles"]
    assert any(p.get("token") == "Profile1" and p.get("has_ptz") for p in profs), profs


def test_add_from_onvif_strips_creds(ctx, srv):
    mock = srv["mock"]
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/add",
              {"ip": "127.0.0.1", "port": mock.http_port,
               "profile_token": "Profile1", "cam": "entry"})
    assert r.status == 200, r.text()
    j = r.json()
    assert j["ok"]
    assert "mockpass" not in j["url"], "секрет в API-ответе"
    assert j["url"].startswith("rtsp://@127.0.0.1:")
    # config.json: source=onvif, url БЕЗ кредов, ip+профиль сохранены
    disk = json.load(open(srv["cfg_path"]))
    cam = disk["cameras"]["cam1"]
    assert cam["source"] == "onvif"
    assert cam["onvif_ip"] == "127.0.0.1"
    assert cam["onvif_profile"] == "Profile1"
    assert "mockpass" not in json.dumps(disk)
    # креды из URI — в rtsp-creds.txt (storage), а не в config
    ct = open(srv["creds_path"]).read()
    assert "mockuser:mockpass" in ct
    # GET /api/config не отдаёт кред-значения
    g = ctx.request.get(srv["base_url"] + "/api/config",
                            headers={"Authorization": srv["auth"]}).text()
    assert "mockpass" not in g


def test_ptz_goto_preset_and_home(ctx, srv):
    mock = srv["mock"]
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/ptz",
              {"cam": "entry", "action": "goto_preset", "preset_token": "P1"})
    assert r.status == 200, r.text()
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/ptz",
              {"cam": "entry", "action": "home"})
    assert r.status == 200, r.text()
    assert mock.ptz_log == [{"action": "goto_preset", "preset": "P1"},
                            {"action": "home", "preset": None}], mock.ptz_log
    # аудит
    kinds = [e.kind for e in srv["app"].repo.recent_events(20)]
    assert "onvif_ptz" in kinds


def test_snapshot_proxy(ctx, srv):
    r = ctx.request.get(
        srv["base_url"] + "/api/onvif/snapshot?cam=entry",
        headers={"Authorization": srv["auth"]})
    assert r.status == 200
    assert r.body().startswith(b"\xff\xd8")


def test_ptz_rejected_for_not_onvif_cam(ctx, srv):
    r = _post(ctx, srv["base_url"], srv["auth"], "/api/onvif/ptz",
              {"cam": "exit", "action": "home"})
    assert r.status == 400


def test_bad_creds_no_secret_in_error(ctx, srv, tmp_path):
    """401 от камеры -> 400, в сообщении нет пароля."""
    import urllib.request
    # отдельная копия конфига с чужими кредами -> проще: временно поменять
    # дефолтные креды на неверные
    p = srv["creds_path"]
    old = open(p).read()
    open(p, "w").write("wrong:wrongpass\n")
    try:
        r = _post(ctx, srv["base_url"], srv["auth"],
                  "/api/onvif/capabilities",
                  {"ip": "127.0.0.1", "port": srv["mock"].http_port})
        assert r.status == 400, r.text()
        assert "wrongpass" not in r.text(), "секрет в ошибке"
    finally:
        open(p, "w").write(old)

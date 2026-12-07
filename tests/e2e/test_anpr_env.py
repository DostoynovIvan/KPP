# -*- coding: utf-8 -*-
"""E2E ФАЗА 6 (бонус): ANPR-секция реально действует через .env.

anpr-web/anpr-pipeline читают ANPR_* из корневого .env, а не из config.json.
Проверяем (dev-конфиг в tmp; .env — в tmp рядом, живые сервисы НЕ трогаем):
  * anpr.formats      -> ANPR_PLATE_FORMATS в .env + маркировка anpr-web;
  * anpr.detector_conf_threshold -> ANPR_DETECTOR_CONF_THRESHOLD + anpr-web;
  * anpr.feed.decimate — hot (без рестарта);
  * anpr-web.service в ALLOWED_RESTART_UNITS, anpr-feed.service — исключён;
  * аудит cfg_change содержит env-ключи (без значений).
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

pytestmark = pytest.mark.e2e


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture()
def api_ctx(pw):
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    yield ctx
    ctx.close()
    browser.close()


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    from kpp.main import build
    import uvicorn

    port = _free_port()
    cfg = dev_config(port)
    cfg_dir = tmp_path_factory.mktemp("anpr")
    cfg_path = str(cfg_dir / "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=1)
    os.chmod(cfg_path, 0o600)
    # .env рядом с config.json — именно этот файл пишет/читает сервер
    # (_write_env: dirname(cfg_path), CWD anpr-web == каталог установки)
    env_path = str(cfg_dir / ".env")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("ANPR_API_KEY=e2e\n")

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
        raise RuntimeError("anpr e2e server не поднялся")

    yield {"base_url": f"http://127.0.0.1:{port}",
           "auth": "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode(),
           "cfg_path": cfg_path, "env_path": env_path,
           "app": app.state.app}
    server.should_exit = True
    th.join(timeout=10)


def _env(env_path: str) -> dict:
    out = {}
    for line in open(env_path, encoding="utf-8"):
        if "=" in line and not line.startswith("#"):
            k, _, v = line.strip().partition("=")
            out[k] = v
    return out


def test_formats_write_env_and_mark_anpr_web(api_ctx, srv):
    base, auth = srv["base_url"], srv["auth"]
    got = api_ctx.request.get(base + "/api/config",
                              headers={"Authorization": auth}).json()["config"]
    got["anpr"]["formats"] = "ru,kz"
    r = api_ctx.request.post(base + "/api/config",
                             headers={"Authorization": auth,
                                      "Content-Type": "application/json"},
                             data=json.dumps(got))
    assert r.status == 200, r.text()
    rr = r.json()["restart_required"]
    assert any("anpr-web" in u for u in rr), rr
    env = _env(srv["env_path"])
    assert env.get("ANPR_PLATE_FORMATS") == "ru,kz"
    # чужие строки .env не потеряны
    assert env.get("ANPR_API_KEY") == "e2e"
    # аудит: env-ключ (без значения — значения в detail всё равно не ищем,
    # но проверяем, что строка форматов не попала в журнал целиком)
    app = srv["app"]
    evs = [e for e in app.repo.recent_events(30) if e.kind == "cfg_change"]
    assert any("ANPR_PLATE_FORMATS" in (e.detail or "") for e in evs)
    assert not any("ru,kz" in (e.detail or "") for e in evs), "значение в аудите"
    # restore
    got2 = api_ctx.request.get(base + "/api/config",
                               headers={"Authorization": auth}).json()["config"]
    got2["anpr"]["formats"] = "ru"
    r = api_ctx.request.post(base + "/api/config",
                             headers={"Authorization": auth,
                                      "Content-Type": "application/json"},
                             data=json.dumps(got2))
    assert r.status == 200
    assert _env(srv["env_path"]).get("ANPR_PLATE_FORMATS") == "ru"


def test_detector_threshold_env(api_ctx, srv):
    base, auth = srv["base_url"], srv["auth"]
    got = api_ctx.request.get(base + "/api/config",
                              headers={"Authorization": auth}).json()["config"]
    got["anpr"]["detector_conf_threshold"] = 0.55
    r = api_ctx.request.post(base + "/api/config",
                             headers={"Authorization": auth,
                                      "Content-Type": "application/json"},
                             data=json.dumps(got))
    assert r.status == 200, r.text()
    assert any("anpr-web" in u for u in r.json()["restart_required"])
    assert _env(srv["env_path"]).get("ANPR_DETECTOR_CONF_THRESHOLD") == "0.55"
    # restore
    got2 = api_ctx.request.get(base + "/api/config",
                               headers={"Authorization": auth}).json()["config"]
    got2["anpr"]["detector_conf_threshold"] = 0.4
    api_ctx.request.post(base + "/api/config",
                         headers={"Authorization": auth,
                                  "Content-Type": "application/json"},
                         data=json.dumps(got2))


def test_decimate_hot_no_restart(api_ctx, srv):
    base, auth = srv["base_url"], srv["auth"]
    got = api_ctx.request.get(base + "/api/config",
                              headers={"Authorization": auth}).json()["config"]
    got["anpr"]["feed"]["decimate"] = 3
    r = api_ctx.request.post(base + "/api/config",
                             headers={"Authorization": auth,
                                      "Content-Type": "application/json"},
                             data=json.dumps(got))
    assert r.status == 200, r.text()
    assert r.json()["restart_required"] == []
    disk = json.load(open(srv["cfg_path"]))
    assert disk["anpr"]["feed"]["decimate"] == 3
    # restore
    got2 = api_ctx.request.get(base + "/api/config",
                               headers={"Authorization": auth}).json()["config"]
    got2["anpr"]["feed"]["decimate"] = 2
    api_ctx.request.post(base + "/api/config",
                         headers={"Authorization": auth,
                                  "Content-Type": "application/json"},
                         data=json.dumps(got2))


def test_allowed_restart_units(api_ctx, srv):
    app = srv["app"]
    allowed = set(app.ALLOWED_RESTART_UNITS)
    assert "anpr-web.service" in allowed
    assert "anpr-feed.service" not in allowed, "anpr-feed — hands-off"
    # фильтр do_restart исключает anpr-feed (без реального запуска systemctl)
    sel = [u for u in ("anpr-feed.service", "anpr-web.service",
                       "evil.service") if u in allowed]
    assert sel == ["anpr-web.service"]

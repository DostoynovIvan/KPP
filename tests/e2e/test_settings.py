# -*- coding: utf-8 -*-
"""E2E (слой C): меню настроек config v2 — полная матрица.

НИЧЕГО живого: dev-конфиг в tmp-файле, InMemoryRepo, mock-камеры, dry_run.
Проверяем (критерии приёмки фазы 3):
  * GET /api/config — маски секретов;
  * POST /api/config — hot-применение БЕЗ рестарта (движок жив), 400 на
    hands-off (di_before=4, relay=4) и пароль в rtsp-URL (диск не меняется),
    write-only секреты (пусто/•••• = не менять), рестарт-маркировки;
  * внешнее повреждение файла -> cfg_reload_error + работа со старым;
  * UI: вкладка «Настройки» — смена порога через форму -> hot-применение.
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

MASK = "••••"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _read_cfg(path: str) -> dict:
    return json.load(open(path))


@pytest.fixture(scope="module")
def cfg_server(tmp_path_factory):
    """kpp-сервер (dev) + config v3 в tmp-файле (7.1a) + ConfigWatcher (0.3 c)."""
    from kpp.config_reload import ConfigWatcher
    from kpp.config_v3 import migrate_v2_to_v3
    from kpp.main import build
    import uvicorn

    port = _free_port()
    cfg = dev_config(port)
    cfg["repo"] = {"backend": "memory", "password": "e2e-secret-123"}
    cfg["cameras"] = {"entry": {"url": "rtsp://@127.0.0.1:554/x",
                                "source": "rtsp", "snap_width": 640,
                                "quality": 80,
                                "osd_mask": {"enabled": True, "tl_w": 0.62,
                                             "tl_h": 0.085, "br_x": 0.65,
                                             "br_y": 0.915}}}
    cfg = migrate_v2_to_v3(cfg)
    p = tmp_path_factory.mktemp("cfg") / "config.json"
    p.write_text(json.dumps(cfg, ensure_ascii=False, indent=1))
    os.chmod(p, 0o600)
    cfg_path = str(p)

    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
    state = app.state.app   # AppState
    watch = ConfigWatcher(cfg_path, state.on_config_reload, repo=state.repo,
                          interval=0.3, log=lambda *a: None)
    state.watcher = watch
    watch.start()

    ucfg = uvicorn.Config(app, host="127.0.0.1", port=port,
                          log_level="warning")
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
        raise RuntimeError("e2e settings server не поднялся")

    yield {"base_url": f"http://127.0.0.1:{port}",
           "auth": "Basic " + base64.b64encode(
               f"{USER}:{PASS}".encode()).decode(),
           "app": state, "cfg_path": cfg_path, "watcher": watch}
    watch.stop()
    server.should_exit = True
    th.join(timeout=10)


@pytest.fixture()
def api_ctx(pw, cfg_server):
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    yield ctx
    ctx.close()
    browser.close()


def _client(base: str, auth: str):
    return base, {"Authorization": auth}


def test_get_masks_secrets(api_ctx, cfg_server):
    j = api_ctx.request.get(cfg_server["base_url"] + "/api/config",
                            headers={"Authorization": cfg_server["auth"]}).json()
    assert j["config"]["ui"]["pass"] == MASK
    assert j["config"]["repo"]["password"] == MASK
    # фАЗА 7.1b: disk v3 → API v3-нативный (disk == api)
    assert j["schema"] == 3
    assert set(j["config"]["checkpoints"]) == {"cp1", "cp2"}
    assert j["restart_token"]


def test_post_invalid_400_disk_unchanged(api_ctx, cfg_server):
    base, h = _client(cfg_server["base_url"], cfg_server["auth"])
    before = _read_cfg(cfg_server["cfg_path"])
    got = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]

    # 1) reserved-DI: cp1.s1.channel = 4 (reserved на dev-устройстве)
    bad = json.loads(json.dumps(got))
    bad["checkpoints"]["cp1"]["sensors"]["s1"]["channel"] = 4
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(bad))
    assert r.status == 400, r.text()
    # 2) reserved-DO: cp1.a1.channel = 4
    bad2 = json.loads(json.dumps(got))
    bad2["checkpoints"]["cp1"]["actuators"]["a1"]["channel"] = 4
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(bad2))
    assert r.status == 400, r.text()
    # 3) пароль в rtsp-URL
    bad3 = json.loads(json.dumps(got))
    bad3["cameras"]["cam1"]["url"] = "rtsp://admin:SecretPass1@127.0.0.1:554/x"
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(bad3))
    assert r.status == 400, r.text()
    assert "SecretPass1" not in r.text()
    # диск НЕ изменился
    assert _read_cfg(cfg_server["cfg_path"]) == before


def test_hot_apply_without_restart(api_ctx, cfg_server):
    base, h = _client(cfg_server["base_url"], cfg_server["auth"])
    app = cfg_server["app"]
    got = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]

    # hot: shadow.motion_thresh + checkpoints cp1.logic.dedupe_s (v3-путь)
    got["shadow"]["motion_thresh"] = 0.03
    got["checkpoints"]["cp1"]["logic"]["dedupe_s"] = 42
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(got))
    assert r.status == 200, r.text()
    j = r.json()
    assert j["restart_required"] == []          # hot-секции — без рестарта
    # поведение ЖИВОГО движка изменилось без рестарта (view: cp1→entry)
    assert app.engine.cfgs["entry"].dedupe_s == 42
    disk = _read_cfg(cfg_server["cfg_path"])
    assert disk["shadow"]["motion_thresh"] == 0.03
    assert disk["checkpoints"]["cp1"]["logic"]["dedupe_s"] == 42
    # сервис жив и отвечает
    assert api_ctx.request.get(base + "/api/state", headers=h).status == 200

    # restore
    got2 = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]
    got2["checkpoints"]["cp1"]["logic"]["dedupe_s"] = 2
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(got2))
    assert r.status == 200


def test_restart_marks(api_ctx, cfg_server):
    base, h = _client(cfg_server["base_url"], cfg_server["auth"])
    got = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]

    # фАЗА 7.1b: modbus → devices.con (v3)
    got["devices"]["con"]["host"] = "192.168.99.99"
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(got))
    assert r.status == 200
    assert any("kpp.service" in u for u in r.json()["restart_required"])

    got = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]
    got["anpr"]["formats"] = "ru,kz"
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(got))
    assert r.status == 200
    assert any("anpr-web" in u for u in r.json()["restart_required"]), r.json()

    # restore
    got2 = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]
    got2["devices"]["con"]["host"] = "127.0.0.1"
    got2["anpr"]["formats"] = "ru"
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(got2))
    assert r.status == 200


def test_secret_writeonly(api_ctx, cfg_server):
    base, h = _client(cfg_server["base_url"], cfg_server["auth"])
    got = api_ctx.request.get(base + "/api/config", headers=h).json()["config"]
    assert got["ui"]["pass"] == MASK
    got["shadow"]["lpr_scale"] = 1.1     # любое hot-изменение, чтобы записать
    r = api_ctx.request.post(base + "/api/config", headers={**h, "Content-Type": "application/json"},
                         data=json.dumps(got))
    assert r.status == 200
    disk = _read_cfg(cfg_server["cfg_path"])
    assert disk["ui"]["pass"] == PASS      # «••••» = не менять
    assert disk["repo"]["password"] == "e2e-secret-123"


def test_external_invalid_alert_keeps_old(api_ctx, cfg_server):
    base, h = _client(cfg_server["base_url"], cfg_server["auth"])
    app, path = cfg_server["app"], cfg_server["cfg_path"]
    old_dedupe = app.engine.cfgs["entry"].dedupe_s
    bad = _read_cfg(path)
    if bad["schema"] == 3:
        bad["checkpoints"]["cp1"]["sensors"]["s1"]["channel"] = 9
        needle = "sensors"
    else:
        bad["checkpoints"]["entry"]["di_before"] = 9
        needle = "di_before"
    open(path, "w").write(json.dumps(bad, ensure_ascii=False))
    t0 = time.time()
    while time.time() - t0 < 10:
        if app.watcher.last_error:
            break
        time.sleep(0.1)
    assert app.watcher.last_error and needle in app.watcher.last_error["reason"]
    kinds = [e.kind for e in app.repo.recent_events(20)]
    assert "cfg_reload_error" in kinds
    assert app.engine.cfgs["entry"].dedupe_s == old_dedupe  # старые значения

    # восстановление -> hot-применение (секреты из GET-вида НЕ пишем на диск)
    good = _read_cfg(path)
    if good["schema"] == 3:
        good["checkpoints"]["cp1"]["sensors"]["s1"]["channel"] = 0
    else:
        good["checkpoints"]["entry"]["di_before"] = 0
    open(path, "w").write(json.dumps(good, ensure_ascii=False))
    t0 = time.time()
    while time.time() - t0 < 10 and app.watcher.last_error:
        time.sleep(0.1)
    assert not app.watcher.last_error


def test_audit_cfg_change(api_ctx, cfg_server):
    app = cfg_server["app"]
    kinds = [e.kind for e in app.repo.recent_events(50)]
    assert "cfg_change" in kinds


def test_ui_settings_tab(page, cfg_server):
    page.goto(cfg_server["base_url"])
    # вкладка появляется
    tabs = page.locator(".tabs .tab")
    assert tabs.count() == 7  # + «Аналитика» (5), «LPR» (7.5)
    page.locator(".tabs .tab").nth(4).click()
    page.wait_for_function(
        "var el = document.querySelector('input[data-path=\"devices.con.host\"]'); el && el.value !== ''",
        timeout=8000)
    # форма заполнена из API (v3-нативная форма)
    assert page.locator('input[data-path="devices.con.host"]').input_value() == "127.0.0.1"
    # смена порога через форму -> hot-применение
    page.locator('input[data-path="shadow.motion_thresh"]').fill("0.045")
    page.locator('#tab4 button.open:has-text("Сохранить")').click()
    page.wait_for_function(
        "document.getElementById('cfg-msg').textContent.includes('Сохранено')",
        timeout=10000)
    msg = page.locator("#cfg-msg").text_content()
    assert "без рестарта" in msg
    disk = _read_cfg(cfg_server["cfg_path"])
    assert disk["shadow"]["motion_thresh"] == 0.045
    # OSD-превью: есть зоны у камеры cam1 (v3-id)
    assert page.locator('.osd-prev[data-cam="cam1"] .osd-tl').count() == 1
    # restore
    page.locator('input[data-path="shadow.motion_thresh"]').fill("0.012")
    page.locator('#tab4 button.open:has-text("Сохранить")').click()
    page.wait_for_function(
        "document.getElementById('cfg-msg').textContent.includes('Сохранено')",
        timeout=10000)

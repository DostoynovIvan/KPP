# -*- coding: utf-8 -*-
"""ФАЗА 7.7: e2e «чистая машина».

Сценарий: пустой каталог (нет config.json) → сервер поднимается в
bootstrap-режиме (127.0.0.1, wizard без auth) → мастер через UI
(Playwright): site → admin → чекпоинты → dry-run → save → config.json v3
на диске (0600) + vault → hot-apply → main UI (basic auth) → dry-проезд
(manual open/close, dry-реле) → аналитика 200. + CLI init + backup/restore.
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

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, ROOT)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def clean_server():
    """Сервер в bootstrap-режиме: tmp-каталог, config.json НЕТ."""
    import uvicorn
    from kpp.bootstrap import bootstrap_config
    from kpp.main import build

    port = _free_port()
    cfg_dir = tempfile.mkdtemp(prefix="kpp-clean-")
    # плагины — как в live (discover из dirname(cfg_path)/plugins)
    _plugins_src = os.path.join(ROOT, "plugins")
    if os.path.isdir(_plugins_src):
        os.symlink(_plugins_src, os.path.join(cfg_dir, "plugins"))
    cfg_path = os.path.join(cfg_dir, "config.json")
    assert not os.path.exists(cfg_path)
    app, _ui, _rec, _repo = build(bootstrap_config(port), cfg_path=cfg_path)
    app.state.app.wizard_mode = True
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                        log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError("clean e2e server не поднялся")
    yield {"base_url": f"http://127.0.0.1:{port}", "cfg_dir": cfg_dir,
           "cfg_path": cfg_path, "app": app.state.app,
           "repo": _repo, "engine": app.state.app.engine}
    srv.should_exit = True
    th.join(timeout=10)


@pytest.fixture()
def clean_page(pw):
    """Page БЕЗ inject-аута (wizard) + доступ к ctx (set_http_credentials)."""
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    pg = ctx.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda err: errors.append(str(err)))
    pg._test_errors = errors  # noqa: SLF001
    yield pg, ctx
    ctx.close()
    browser.close()


def test_cli_init_wizardless():
    """CLI: python -m kpp.main init --wizardless --dry-run (авто-поставки)."""
    d = tempfile.mkdtemp(prefix="kpp-clean-cli-")
    r = subprocess.run(
        [sys.executable, "-m", "kpp.main", "init", "--wizardless",
         "--dry-run", "--site", "CLI-объект", "--user", "admin",
         "--pass", "cliadmin123", "--cfg", os.path.join(d, "config.json")],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-500:]
    cfg = json.load(open(os.path.join(d, "config.json")))
    assert cfg["schema"] == 3 and cfg["dry_run"] is True
    assert cfg["ui"]["user"] == "admin"
    assert list(cfg["checkpoints"]) == ["cp1", "cp2"]
    assert os.path.isfile(os.path.join(d, "secrets.db"))
    assert oct(os.stat(os.path.join(d, "config.json")).st_mode & 0o777) == "0o600"
    # повторный init — человекочитаемая ошибка, не затирает
    r2 = subprocess.run(
        [sys.executable, "-m", "kpp.main", "init", "--wizardless",
         "--dry-run", "--user", "admin", "--pass", "cliadmin123",
         "--cfg", os.path.join(d, "config.json")],
        cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert r2.returncode != 0
    assert "уже существует" in (r2.stderr + r2.stdout)


def test_wizard_ui_flow(clean_server, clean_page):
    """Мастер: site → admin → чекпоинты → dry-run → save → main UI."""
    pg, ctx = clean_page
    base = clean_server["base_url"]
    # bootstrap: wizard без auth, status — не инициализирован
    r = pg.request.get(base + "/api/bootstrap/status")
    assert r.ok and r.json()["initialized"] is False
    pg.goto(base, wait_until="domcontentloaded")
    pg.wait_for_selector("#bw-site", timeout=10000)
    assert pg.locator("#w1.on").count() == 1, "шаг 1 должен быть активен"
    # шаг 1: site
    pg.locator("#bw-site").fill("E2E-объект")
    pg.locator("#w1 button.btn:has-text('Далее')").click()
    # шаг 2: admin
    pg.locator("#bw-user").fill("boss")
    pg.locator("#bw-pass").fill("secret123")
    pg.locator("#bw-pass2").fill("secret123")
    pg.locator("#w2 button.btn:has-text('Далее')").click()
    # шаг 3: чекпоинты (деф. entry+exit — как есть)
    assert pg.locator("#bw-cps .cp").count() == 2
    pg.screenshot(path=os.path.join(ROOT, ".docs", "shots",
                                    "clean_wizard.png"), full_page=False)
    pg.locator("#w3 button.btn:has-text('Далее')").click()
    # шаг 4: dry-run (дефолт)
    assert pg.locator("#bw-mode").input_value() == "dry"
    pg.locator("#bw-save").click()
    pg.wait_for_selector("#w5.on", timeout=15000)
    assert not any(pg.locator("#w5 .err").text_content().strip() for _ in [0])
    # config на диске
    cfg = json.load(open(clean_server["cfg_path"]))
    assert cfg["schema"] == 3 and cfg["dry_run"] is True
    assert cfg["ui"]["user"] == "boss"
    assert cfg["site"]["label"] == "E2E-объект"
    assert list(cfg["checkpoints"]) == ["cp1", "cp2"]
    assert cfg["devices"] == {"dry1": {"kind": "dry", "enabled": True}}
    assert oct(os.stat(clean_server["cfg_path"]).st_mode & 0o777) == "0o600"
    assert os.path.isfile(os.path.join(clean_server["cfg_dir"], "secrets.db"))
    assert os.path.isfile(os.path.join(clean_server["cfg_dir"], ".vault.key"))
    # hot-apply: движок видит cp (без рестарта)
    assert set(clean_server["engine"]._st) == {"entry", "exit"}
    # auth включён: Basic-заголовки на все запросы → main UI
    _auth = "Basic " + base64.b64encode(b"boss:secret123").decode()
    ctx.route("**/*", lambda route: route.continue_(
        headers={**route.request.headers, "Authorization": _auth}))
    pg.reload(wait_until="domcontentloaded")
    pg.wait_for_selector("#st-entry", timeout=15000)
    assert "мастер первого запуска" not in pg.content()
    # dry-проезд: manual open/close (dry-реле, всё в памяти)
    pg.locator("button.open:has-text('Открыть въезд')").click()
    pg.wait_for_function(
        "() => { const s = document.getElementById('st-entry'); "
        "const j = JSON.parse(s.dataset.s || '{}'); "
        "return j.state === 'open' || (s.textContent||'').includes('open'); }",
        timeout=10000)
    # аналитика работает (пустые метрики, но 200/JSON)
    import urllib.request as _ur
    req = _ur.Request(base + "/api/analytics?days=1",
                      headers={"Authorization": _auth})
    with _ur.urlopen(req, timeout=10) as r:
        an = json.load(r)
    assert r.status == 200 and "m8_di" in an
    pg.screenshot(path=os.path.join(ROOT, ".docs", "shots",
                                    "clean_after_init.png"), full_page=False)
    # pageerror не должно быть (JS wizard + main UI)
    assert not pg._test_errors, pg._test_errors[:3]  # noqa: SLF001


def test_backup_restore_flow(clean_server):
    """Бэкап → изменение → restore → 1-в-1 (на сервере из wizard-теста)."""
    from kpp.backup import make_backup, restore
    d = clean_server["cfg_dir"]
    orig = json.load(open(clean_server["cfg_path"]))
    z = make_backup(d)
    # изменение через API (как пользователь)
    r = pg_api_post_config(clean_server, {**orig, "site": {
        "label": "ИЗМЕНЕНО"}})
    assert r is True, "API-изменение не применилось"
    assert json.load(open(clean_server["cfg_path"]))["site"]["label"] == \
        "ИЗМЕНЕНО"
    # restore → 1-в-1
    restored = restore(z, d)
    assert "config.json" in restored
    back = json.load(open(clean_server["cfg_path"]))
    assert back == orig, "после restore конфиг не 1-в-1"


def pg_api_post_config(clean_server, cfg):
    """POST /api/config с admin-аутом (boss/secret123 из wizard-теста)."""
    import urllib.request
    auth = "Basic " + base64.b64encode(b"boss:secret123").decode()
    req = urllib.request.Request(
        clean_server["base_url"] + "/api/config", method="POST",
        data=json.dumps(cfg).encode("utf-8"),
        headers={"Content-Type": "application/json",
                 "Authorization": auth})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            j = json.load(r)
            return r.status == 200 and j.get("ok") is not False
    except Exception:  # noqa: BLE001
        return False

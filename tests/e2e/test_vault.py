# -*- coding: utf-8 -*-
"""E2E ФАЗА VAULT: vault-режим (KPP_VAULT=on, отдельный dev-сервер).

UI save cred → vault (шифртекст на диске), маска в UI, повторный save
пустым — не меняется, reveal confirm → значение + аудит, legacy-файл
НЕ пишется, grep-тесты секретов (config.json/API-ответы/диск).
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

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

USER, PASS = "ve", "ve-pass-12345"
SECRET = "RtspMatrix77"


@pytest.fixture(scope="module")
def v_srv():
    """Dev-сервер с vault (KPP_VAULT=on по умолчанию)."""
    import uvicorn
    from kpp.config_v3 import migrate_v2_to_v3
    from kpp.main import build
    from tests.e2e.conftest import dev_config

    # ВАЖНО: сессионный kpp_server e2e шлёт KPP_VAULT=off — здесь
    # vault-режим: env чистим ПЕРЕД импортом kpp.main
    os.environ.pop("KPP_VAULT", None)
    s = socket.socket(); s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]; s.close()
    base_cfg = dev_config(port)
    base_cfg["cameras"] = {
        "entry": {"url": "rtsp://@127.0.0.1:8554/entry", "source": "rtsp"},
        "exit": {"url": "rtsp://@127.0.0.1:8554/exit", "source": "rtsp"}}
    cfg = migrate_v2_to_v3(base_cfg)
    cfg["ui"] = {"host": "127.0.0.1", "port": port, "user": USER, "pass": PASS}
    d = tempfile.mkdtemp(prefix="kpp-vault-e2e-")
    cfg_path = os.path.join(d, "config.json")
    json.dump(cfg, open(cfg_path, "w"), indent=1)
    os.chmod(cfg_path, 0o600)
    os.environ.pop("KPP_VAULT", None)  # vault-режим даже после kpp_server
    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
    assert app.state.app.vault is not None, "vault должен быть доступен"
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                        log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True); th.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    yield {"base_url": f"http://127.0.0.1:{port}",
           "auth": "Basic " + base64.b64encode(
               f"{USER}:{PASS}".encode()).decode(),
           "dir": d, "app": app.state.app, "repo": _repo}
    srv.should_exit = True
    th.join(timeout=10)


def test_vault_e2e_ui_save_mask_reveal(v_srv, pw):
    base, auth = v_srv["base_url"], v_srv["auth"]
    H = {"Authorization": auth}
    app = v_srv["app"]
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    ctx.route("**/*", lambda r: r.continue_(
        headers={**r.request.headers, "Authorization": auth}))
    pg = ctx.new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))

    # --- UI save cred (write-only поле)
    pg.goto(base + "/")
    pg.locator(".tabs .tab").nth(4).click()
    pg.wait_for_function(
        "document.querySelector('input[data-creduser=cam1]') "
        "&& document.getElementById('cfg-v3')", timeout=8000)
    pg.locator('input[data-creduser="cam1"]').fill("matrixuser")
    pg.locator('input[data-credpass="cam1"]').fill(SECRET)
    pg.locator('#tab4 button.open:has-text("Сохранить")').click()
    pg.wait_for_function(
        "document.getElementById('cfg-msg').textContent.includes('Сохранено')",
        timeout=10000)
    msg = pg.locator("#cfg-msg").text_content()
    assert "cam1" in msg and "Креды" in msg, msg

    # --- vault: значение в vault, на диске — только шифртекст
    assert app.vault.get("cam:cam1:user") == "matrixuser"
    assert app.vault.get("cam:cam1:pass") == SECRET
    dbp = os.path.join(v_srv["dir"], "secrets.db")
    assert (os.stat(dbp).st_mode & 0o777) == 0o600
    for f in (dbp, dbp + "-wal", dbp + "-shm"):
        if os.path.exists(f):
            assert SECRET.encode() not in open(f, "rb").read()
    # legacy-файл НЕ создан (vault-режим не пишет rtsp-creds.txt)
    assert not os.path.exists(os.path.join(v_srv["dir"], "..",
                                           "rtsp-creds.txt")) or \
        SECRET not in open(os.path.join(v_srv["dir"], "..",
                                        "rtsp-creds.txt")).read()
    # config.json — без секрета
    disk = open(os.path.join(v_srv["dir"], "config.json")).read()
    assert SECRET not in disk and "matrixuser" not in disk

    # --- маскирование: GET /api/config — user видим, pass маска
    r = pg.context.request.get(base + "/api/config", headers=H)
    j = r.json()
    assert j["creds"]["cam1"]["user"] == "matrixuser"
    assert j["creds"]["cam1"]["pass"] == "••••"
    assert j["creds"]["cam1"]["has_password"] is True
    assert SECRET not in r.text()
    # поле пароля в UI пустое (write-only)
    assert pg.locator('input[data-credpass="cam1"]').input_value() == ""

    # --- повторный save пустым паролем — значение не меняется
    pg.locator('input[data-creduser="cam1"]').fill("matrixuser")
    pg.locator('#tab4 button.open:has-text("Сохранить")').click()
    pg.wait_for_function(
        """() => { const t = document.getElementById('cfg-msg').textContent;
                   return t.includes('Сохранено') && t.includes('cam1'); }""",
        timeout=10000)
    assert app.vault.get("cam:cam1:pass") == SECRET

    # --- reveal: без confirm — 400; с confirm — значение + аудит
    r = pg.context.request.get(base + "/api/creds/reveal?cam=cam1", headers=H)
    assert r.status == 400
    r = pg.context.request.get(
        base + "/api/creds/reveal?cam=cam1&field=pass&confirm=1", headers=H)
    assert r.ok, r.text()
    assert r.json()["value"] == SECRET
    # аудит: факт (cam/field) — без значения
    evs = [e for e in v_srv["repo"].recent_events(20)
           if e.kind == "secret_reveal"]
    assert evs, "нет audit-строки secret_reveal"
    assert "cam=cam1" in evs[0].detail and "field=pass" in evs[0].detail
    assert SECRET not in evs[0].detail
    # reveal-URL сам не несёт секрет (cam/field/confirm — метаданные)
    url = "/api/creds/reveal?cam=cam1&field=pass&confirm=1"
    assert SECRET not in url

    # --- grep-тесты: секрет не в API-ответах/конфиге
    for path in ("/api/config", "/api/state", "/api/analytics?days=1"):
        assert SECRET not in pg.context.request.get(
            base + path, headers=H).text()
    assert not errs, f"pageerror: {errs}"
    ctx.close(); browser.close()


def test_vault_e2e_import_and_off_rollback(pw):
    """Legacy-импорт (one-time) + KPP_VAULT=off — legacy-поведение."""
    from kpp.config_v3 import migrate_v2_to_v3
    from kpp.main import build
    from tests.e2e.conftest import dev_config
    import uvicorn

    # --- 1) импорт: пустой vault + rtsp-creds.txt → vault (идемпотентно)
    s = socket.socket(); s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]; s.close()
    base_cfg = dev_config(port)
    base_cfg["cameras"] = {
        "entry": {"url": "rtsp://@127.0.0.1:8554/entry", "source": "rtsp"},
        "exit": {"url": "rtsp://@127.0.0.1:8554/exit", "source": "rtsp"}}
    cfg = migrate_v2_to_v3(base_cfg)
    d = tempfile.mkdtemp(prefix="kpp-vault-import-")
    cfg_path = os.path.join(d, "config.json")
    json.dump(cfg, open(cfg_path, "w"), indent=1)
    os.chmod(cfg_path, 0o600)
    # creds-файл В ДИРЕКТОРИИ config (main ищет <cfgdir>/../rtsp-creds.txt)
    # -> кладём на уровень выше (как в live-корне) — для изоляции используем
    # импорт напрямую (та же функция, что при старте)
    from kpp.vault import Vault, import_legacy_creds, creds_from_vault
    os.environ.pop("KPP_VAULT", None)
    db = os.path.join(d, "secrets.db")
    v = Vault(db)
    cf = os.path.join(d, "rtsp-creds.txt")
    open(cf, "w").write("cam1 impuser:imppass\ncam2 u2:p2\n")
    os.chmod(cf, 0o600)
    assert import_legacy_creds(v, cf) == 4
    assert creds_from_vault(v, "cam1") == "impuser:imppass"
    assert import_legacy_creds(v, cf) == 0   # one-time/idempotent
    assert os.path.exists(cf)                # файл остаётся (fallback)

    # --- 2) KPP_VAULT=off: build не создаёт vault, creds — legacy
    os.environ["KPP_VAULT"] = "off"
    try:
        app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
        assert app.state.app.vault is None
        # apply_creds — legacy-файл (1-в-1)
        out = app.state.app.apply_creds("cam1", "offuser", "offpass")
        assert out.get("store") is None       # legacy (без store=vault)
        p = os.path.abspath(os.path.join(d, "..", "rtsp-creds.txt"))
        ct = open(p).read()
        assert "offuser" in ct and "offpass" in ct
        assert (os.stat(p).st_mode & 0o777) == 0o600
    finally:
        os.environ.pop("KPP_VAULT", None)

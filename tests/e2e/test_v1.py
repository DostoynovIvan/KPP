# -*- coding: utf-8 -*-
"""ФАЗА 7.3 e2e: API-токены + публичный /v1 (dev-сервер, НИЧЕГО живого).

* жизненный цикл через UI: create → one-time show → использование →
  rotate → revoke → 401; значение — только один раз (не в списке/аудите);
* scope-нарушение → 403; Basic на /v1 не принимается (401);
* 429 (rate-limit 1/min в e2e-конфиге);
* read:db на seed-данных (kpp_cars/kpp_passes);
* curl-примеры design §3.5 — как есть;
* api.enabled=false → /v1 закрыт (404), health — liveness.
"""
import base64
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)

from kpp.config_v3 import migrate_v2_to_v3  # noqa: E402
from kpp.main import build  # noqa: E402

USER, PASS = "e2e", "e2e-pass-12345"
TOKEN_RE = re.compile(r"^kpp_[0-9a-f]{64}$")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _dev_cfg(port, **over):
    from tests.e2e.conftest import dev_config
    cfg = dev_config(port)
    cfg = migrate_v2_to_v3(cfg)
    assert cfg.get("schema") == 3
    for k, v in over.items():
        cfg[k] = v
    return cfg


def _start(cfg, port):
    import uvicorn
    d = tempfile.mkdtemp(prefix="kpp-e2e-v1-")
    p = os.path.join(d, "config.json")
    json.dump(cfg, open(p, "w"), ensure_ascii=False)
    os.chmod(p, 0o600)
    app, _u, _r, _repo = build(cfg, cfg_path=p)
    srv = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        raise RuntimeError("server не поднялся")
    return f"http://127.0.0.1:{port}", srv, d


def req(url, method="GET", body=None, headers=None):
    h = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, dict(resp.headers), json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            payload = json.loads(e.read())
        except Exception:
            payload = {"raw": str(e)}
        return e.code, dict(e.headers), payload


B = lambda b: {"Authorization": "Basic " + base64.b64encode(
    f"{USER}:{PASS}".encode()).decode()}
T = lambda tok: {"Authorization": "Bearer " + tok}


# ------------------------------------------------------------------ health

def test_v1_health_open(kpp_server):
    st, _h, j = req(kpp_server["base_url"] + "/v1/health")
    assert st == 200 and j["status"] == "ok"
    assert j["api_enabled"] is True


def test_v1_basic_not_accepted(kpp_server):
    """Basic (UI) на /v1 — не принимается (разделение auth, §3.4)."""
    st, _h, j = req(kpp_server["base_url"] + "/v1/crossings",
                    headers=B(kpp_server["base_url"]))
    assert st == 401 and j == {"detail": "unauthorized"} or st == 401
    st2, _h2, _j2 = req(kpp_server["base_url"] + "/v1/crossings",
                        headers={"Authorization": "Bearer kpp_" + "0" * 64})
    assert st2 == 401  # битый токен — 401 без деталей


def test_v1_admin_basic_or_bearer_admin(kpp_server):
    st, _h, j = req(kpp_server["base_url"] + "/v1/admin/tokens",
                    headers=B(kpp_server["base_url"]))
    assert st == 200 and "tokens" in j


# ------------------------------------------------------------------ lifecycle UI

def test_token_lifecycle_via_ui(page, kpp_server):
    base = kpp_server["base_url"]
    page.on("dialog", lambda d: d.accept())  # confirm() в tokRotate/tokRevoke
    page.goto(base + "/")
    page.click(".tabs .tab:has-text('Настройки')")
    # v2-форма удалена из DOM (disk v3) — уникальный #tok-* в v3-форме
    page.wait_for_function("!document.getElementById('cfg-v2')")
    page.wait_for_selector("#tok-table", state="visible")
    page.fill("#tok-name", "e2e-lifecycle")
    page.select_option("#tok-ttl", "1d")
    page.click("#tok-box button:has-text('+ Создать')")
    page.wait_for_selector("#tok-onetime", state="visible")
    one = page.locator("#tok-onetime").inner_text()
    m = re.search(r"(kpp_[0-9a-f]{64})", one)
    assert m, f"one-time show: {one[:120]}"
    tok = m.group(1)
    assert TOKEN_RE.match(tok)
    assert "ОДИН раз" in one  # предупреждение
    # список: значение НЕ в списке (только prefix)
    page.wait_for_selector("#tok-table tr:nth-child(2)")
    row_txt = page.locator("#tok-table tr:nth-child(2)").inner_text()
    assert "e2e-lifecycle" in row_txt and tok not in row_txt
    # использование: Bearer → 200
    st, _h, j = req(base + "/v1/crossings?limit=5", headers=T(tok))
    assert st == 200 and isinstance(j, list)
    # audit: вызов записан, значения токена в аудите НЕТ
    page.click("#tok-table tr:nth-child(2) button:has-text('audit')")
    page.wait_for_selector("#tok-audit", state="visible")
    audit_txt = page.locator("#tok-audit").inner_text()
    assert "/v1/crossings" in audit_txt and tok not in audit_txt
    # rotate: новое значение one-time, старое умирает
    page.click("#tok-table tr:nth-child(2) button:has-text('rotate')")
    page.wait_for_selector("#tok-onetime", state="visible")
    one2 = page.locator("#tok-onetime").inner_text()
    m2 = re.search(r"(kpp_[0-9a-f]{64})", one2)
    assert m2 and m2.group(1) != tok
    tok2 = m2.group(1)
    st, _h, _j = req(base + "/v1/crossings?limit=1", headers=T(tok2))
    assert st == 200
    st, _h, j = req(base + "/v1/crossings?limit=1", headers=T(tok))
    assert st == 401  # старое значение после rotate — 401
    # revoke: мгновенно
    page.click("#tok-table tr:nth-child(2) button:has-text('revoke')")
    page.wait_for_timeout(200)
    st, _h, _j = req(base + "/v1/crossings?limit=1", headers=T(tok2))
    assert st == 401
    assert not page._test_errors


# ------------------------------------------------------------------ scopes

def test_scope_403_and_read_db(kpp_server):
    base = kpp_server["base_url"]
    st, _h, j = req(base + "/api/tokens", method="POST",
                    body={"name": "scope-test", "scopes": ["read:crossings"],
                          "ttl": "1d"}, headers=B(base))
    assert st == 200
    tok = j["token"]
    # 403: нет read:analytics
    st, _h, j = req(base + "/v1/analytics/summary", headers=T(tok))
    assert st == 403 and "read:analytics" in j["detail"]
    # read:db на seed-данных
    st, _h, _j = req(base + "/api/tokens", method="POST",
                     body={"name": "db-test", "scopes": ["read:db"],
                           "ttl": "1d"}, headers=B(base))
    tok_db = _j["token"]
    st, _h, cars = req(base + "/v1/db/kpp_cars?limit=10", headers=T(tok_db))
    assert st == 200
    assert any(c["plate"] == "A123BB196" for c in cars)  # dev_cars seed
    st, _h, passes = req(base + "/v1/db/kpp_passes?limit=5",
                         headers=T(tok_db))
    assert st == 200 and isinstance(passes, list)
    st, _h, j = req(base + "/v1/db/kpp_suchtable?limit=1",
                    headers=T(tok_db))
    assert st == 404
    # vehicles scope
    st, _h, _j = req(base + "/api/tokens", method="POST",
                     body={"name": "veh", "scopes": ["read:vehicles"],
                           "ttl": "1d"}, headers=B(base))
    tok_v = _j["token"]
    st, _h, cars = req(base + "/v1/vehicles?limit=10", headers=T(tok_v))
    assert st == 200 and any(c["plate"] == "A123BB196" for c in cars)


# ------------------------------------------------------------------ 429

def test_rate_limit_429():
    port = _free_port()
    cfg = _dev_cfg(port)
    cfg["api"]["rate_limit_per_min"] = 1
    base, srv, _d = _start(cfg, port)
    try:
        st, _h, j = req(base + "/api/tokens", method="POST",
                        body={"name": "rl", "scopes": ["read:crossings"],
                              "ttl": "1d"}, headers=B(base))
        assert st == 200
        tok = j["token"]
        st1, h1, _j = req(base + "/v1/crossings?limit=1", headers=T(tok))
        assert st1 == 200
        st2, h2, j2 = req(base + "/v1/crossings?limit=1", headers=T(tok))
        assert st2 == 429
        ra = h2.get("Retry-After") or h2.get("retry-after")
        assert ra and int(ra) > 0
    finally:
        srv.should_exit = True


# ------------------------------------------------------------------ actuate

def test_actuate_via_token(kpp_server):
    base = kpp_server["base_url"]
    st, _h, j = req(base + "/api/tokens", method="POST",
                    body={"name": "act", "scopes": ["control:actuator"],
                          "ttl": "1d"}, headers=B(base))
    tok = j["token"]
    st, _h, j = req(base + "/v1/actuate", method="POST",
                    body={"checkpoint": "cp1", "action": "open"},
                    headers=T(tok))
    assert st == 200 and j["ok"] is True
    assert j["dry_run"] is True  # dev-сервер: relay в dry-run
    # без scope — 403
    st, _h, _j = req(base + "/api/tokens", method="POST",
                     body={"name": "noact", "scopes": ["read:crossings"],
                           "ttl": "1d"}, headers=B(base))
    st, _h, j = req(base + "/v1/actuate", method="POST",
                    body={"checkpoint": "cp1", "action": "open"},
                    headers=T(_j["token"]))
    assert st == 403
    # 422: человеческие ошибки
    st, _h, j = req(base + "/v1/actuate", method="POST",
                    body={"checkpoint": "cp1", "action": "sideways"},
                    headers=T(tok))
    assert st == 422 and "action" in j["error"]


# ------------------------------------------------------------------ config v1

def test_config_write_via_token(kpp_server):
    base = kpp_server["base_url"]
    st, _h, j = req(base + "/api/tokens", method="POST",
                    body={"name": "cfgw", "scopes": ["write:config"],
                          "ttl": "1d"}, headers=B(base))
    tok = j["token"]
    # валидное v3-тело (те же валидации, что UI)
    st, _h, cfgj = req(base + "/api/config", headers=B(base))
    body = cfgj["config"]
    body["shadow"]["poll_s"] = 2.0
    st, _h, j = req(base + "/v1/config", method="PUT", body=body,
                    headers=T(tok))
    assert st == 200 and j["ok"] is True
    # невалидное → 422 с деталями
    body["checkpoints"]["cp1"]["logic"]["dedupe_s"] = 999999
    st, _h, j = req(base + "/v1/config", method="PUT", body=body,
                    headers=T(tok))
    assert st == 422 and j["details"]
    # откат изменения
    st, _h, cfgj = req(base + "/api/config", headers=B(base))
    cfgj["config"]["shadow"]["poll_s"] = 1.0
    req(base + "/api/config", method="POST", body=cfgj["config"],
        headers=B(base))


# ------------------------------------------------------------------ disabled

def test_api_disabled_flag():
    port = _free_port()
    cfg = _dev_cfg(port)
    cfg["api"]["enabled"] = False
    base, srv, _d = _start(cfg, port)
    try:
        st, _h, j = req(base + "/v1/health")
        assert st == 200 and j["api_enabled"] is False  # liveness — открыт
        st, _h, _j = req(base + "/v1/crossings",
                         headers={"Authorization": "Bearer kpp_" + "1" * 64})
        assert st == 404  # всё остальное закрыто
    finally:
        srv.should_exit = True


# ------------------------------------------------------------------ curl §3.5

def test_curl_examples_from_docs(kpp_server):
    """curl-примеры design §3.5 — как есть (подставив dev-хост/токены)."""
    base = kpp_server["base_url"]
    st, _h, j = req(base + "/api/tokens", method="POST",
                    body={"name": "bitrix-integration",
                          "scopes": ["read:crossings", "read:vehicles",
                                     "read:db", "read:analytics",
                                     "control:actuator"],
                          "ttl": "1y"}, headers=B(base))
    assert st == 200
    tok = j["token"]
    assert j["prefix"] == tok[:12]

    def curl(*args):
        out = subprocess.run(["curl", "-s", *args], capture_output=True,
                             text=True, timeout=20)
        return out.stdout

    # 2) последние проезды
    day = time.strftime("%Y-%m-%d", time.gmtime())
    out = curl("-H", f"Authorization: Bearer {tok}",
               f"{base}/v1/crossings?from={day}&checkpoint=cp1&limit=50")
    assert json.loads(out) == [] or isinstance(json.loads(out), list)
    # 3) сводка аналитики за день
    out = curl("-H", f"Authorization: Bearer {tok}",
               f"{base}/v1/analytics/summary?day={day}")
    j = json.loads(out)
    assert "m1_flows" in j and "m4_quality" in j
    # 4) read:db — данные KPP
    out = curl("-H", f"Authorization: Bearer {tok}",
               f"{base}/v1/db/kpp_passes?limit=20")
    assert isinstance(json.loads(out), list)
    # 5) управление (dry-run dev: команда дошла до движка — dry-режим)
    out = curl("-H", f"Authorization: Bearer {tok}", "-X", "POST",
               f"{base}/v1/actuate", "-d",
               '{"checkpoint":"cp1","action":"open"}')
    j5 = json.loads(out)
    assert j5["result"] in ("opened", "noop") and j5["dry_run"] is True
    assert j5["ok"] is (j5["result"] != "noop")
    # 6) аудит токена (admin, через UI Basic — как в доке: -su + Bearer admin
    # не обязателен: basic принимается на /v1/admin/*)
    out = curl("-s", "-u", f"{USER}:{PASS}",
               f"{base}/v1/admin/tokens/{tok[:12]}/audit")
    j = json.loads(out)
    assert j["token"] == tok[:12] and isinstance(j["calls"], list)
    assert len(j["calls"]) >= 4
    assert tok not in json.dumps(j)  # значение токена в аудите нет
    # 1) create через UI-basic (как в доке: curl -su ... -d ...)
    out = curl("-s", "-u", f"{USER}:{PASS}", "-d",
               json.dumps({"name": "bitrix-2",
                           "scopes": ["read:crossings"], "ttl": "1y"}),
               f"{base}/v1/admin/tokens")
    j = json.loads(out)
    assert TOKEN_RE.match(j["token"])

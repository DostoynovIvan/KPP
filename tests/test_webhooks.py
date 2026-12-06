# -*- coding: utf-8 -*-
"""ФАЗА 7.6: unit — webhooks out (HMAC, retry, dedup, rate, categories,
notifiers-изоляция, test_event) + tg-notifier (mock-Telegram, auth-ошибка).
"""
import hashlib
import hmac as hmac_mod
import json
import socket
import threading
import time
import urllib.request

import pytest

from kpp.webhooks import (DEDUP_S, RATE_BURST, RETRIES,
                          WebhookDispatcher, categories_for,
                          hmac_sha256, notifier_registry)


# ------------------------------------------------------------------ helpers
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class _HttpLog:
    """Мини-сервер: логирует (path, headers, body), отвечает per-path
    сценарием (список статусов: сдвигается на каждый запрос)."""

    def __init__(self):
        self.port = _free_port()
        self.requests = []          # [{"path","headers","body"}]
        self.plans = {}             # path -> [status, status, ...]
        self.default = 200
        self._srv = None
        self._th = None

    def plan(self, path: str, statuses: list):
        self.plans[path] = list(statuses)

    def start(self):
        from http.server import BaseHTTPRequestHandler, HTTPServer

        outer = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n)
                outer.requests.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                })
                plan = outer.plans.get(self.path)
                if plan:
                    code = plan.pop(0) if len(plan) > 1 else plan[0]
                else:
                    code = outer.default
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, *a):
                pass

        self._srv = HTTPServer(("127.0.0.1", self.port), H)
        self._th = threading.Thread(target=self._srv.serve_forever,
                                    daemon=True)
        self._th.start()
        for _ in range(50):
            try:
                socket.create_connection(
                    ("127.0.0.1", self.port), timeout=0.2).close()
                return
            except OSError:
                time.sleep(0.05)
        pytest.fail("mock-сервер не стартовал")

    def stop(self):
        if self._srv:
            self._srv.shutdown()
            self._srv.server_close()

    def wait_n(self, n: int, timeout: float = 5.0) -> bool:
        t0 = time.time()
        while time.time() - t0 < timeout:
            if len(self.requests) >= n:
                return True
            time.sleep(0.05)
        return False


@pytest.fixture()
def http_log():
    h = _HttpLog()
    h.start()
    yield h
    h.stop()


# ------------------------------------------------------------------ HMAC
def test_hmac_vector_known():
    """Вектор: secret='k', body=b'x' — сверка с независимым вычислением."""
    sig = hmac_sha256("k", b"x")
    ref = hmac_mod.new(b"k", b"x", hashlib.sha256).hexdigest()
    assert sig == ref
    assert len(sig) == 64  # hex sha256

    # unicode-body: кодирование utf-8 (детерминировано)
    sig2 = hmac_sha256("секрет", "привет".encode("utf-8"))
    ref2 = hmac_mod.new("секрет".encode("utf-8"), "привет".encode("utf-8"),
                        hashlib.sha256).hexdigest()
    assert sig2 == ref2


def test_categories_mapping():
    assert "crossing" in categories_for("passed_entry")
    assert "crossing" in categories_for("passed_exit")
    assert "incident" in categories_for("alarm")
    assert "incident" in categories_for("orphan_exit")
    assert "overstay" in categories_for("overstay")
    assert "gate" in categories_for("manual_open")
    assert "gate" in categories_for("auto_open")
    assert "config" in categories_for("cfg_change")
    assert categories_for("unknown_kind_x") == []


# ------------------------------------------------------------------ delivery
def _wait_status(d: WebhookDispatcher, name: str, key: str,
                 timeout: float = 6.0) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        st = d.statuses().get(name, {})
        if st.get(key):
            return st
        time.sleep(0.05)
    return d.statuses().get(name, {})


def test_delivery_hmac_header(http_log):
    d = WebhookDispatcher(site_id="s1")
    d.configure([{"name": "w1", "url": f"http://127.0.0.1:{http_log.port}/h1",
                  "events": ["crossing"]}],
                {"w1": "s3cret"})
    d.notify("passed_entry", cp="entry", plate="A123BB196")
    assert http_log.wait_n(1), "доставка не пришла"
    req = http_log.requests[0]
    assert req["path"] == "/h1"
    sig = req["headers"].get("x-kpp-signature")
    assert sig
    # верификация подписи (независимо)
    ref = hmac_mod.new(b"s3cret", req["body"], hashlib.sha256).hexdigest()
    assert sig == ref
    ev = json.loads(req["body"])
    assert ev["event"] == "passed_entry"
    assert ev["site"] == "s1"
    assert ev["payload"]["plate"] == "A123BB196"
    st = _wait_status(d, "w1", "ok_n")
    assert st["ok_n"] == 1 and st["fail_n"] == 0
    d.stop()


def test_no_secret_no_header(http_log):
    d = WebhookDispatcher(site_id="s1")
    d.configure([{"name": "w1", "url": f"http://127.0.0.1:{http_log.port}/h2",
                  "events": []}])
    d.notify("alarm", cp="exit")
    assert http_log.wait_n(1)
    assert "x-kpp-signature" not in http_log.requests[0]["headers"]
    d.stop()


def test_retry_3x_then_fail(http_log):
    d = WebhookDispatcher(site_id="s1")
    # 500, 500, 200 → ok после 2 retry (всего 3 запроса)
    http_log.plan("/h3", [500, 500, 200])
    d.configure([{"name": "w1", "url": f"http://127.0.0.1:{http_log.port}/h3",
                  "events": []}])
    d.notify("overstay", cp="entry", plate="X1")
    st = _wait_status(d, "w1", "ok_n")
    assert st["ok_n"] == 1, st
    assert len(http_log.requests) == 3, "ожидалось 3 попытки (1+2 retry)"
    d.stop()


def test_retry_exhausted(http_log):
    d = WebhookDispatcher(site_id="s1")
    http_log.plan("/h4", [500])  # всегда 500
    d.configure([{"name": "w1", "url": f"http://127.0.0.1:{http_log.port}/h4",
                  "events": []}])
    d.notify("overstay", cp="entry", plate="X2")
    st = _wait_status(d, "w1", "fail_n")
    assert st["fail_n"] == 1, st
    assert len(http_log.requests) == RETRIES + 1  # 1 + 3 retry
    assert st["last_error"]
    d.stop()


def test_client_error_no_retry(http_log):
    d = WebhookDispatcher(site_id="s1")
    http_log.plan("/h5", [404])
    d.configure([{"name": "w1", "url": f"http://127.0.0.1:{http_log.port}/h5",
                  "events": []}])
    d.notify("overstay", cp="entry", plate="X3")
    st = _wait_status(d, "w1", "fail_n")
    assert st["fail_n"] == 1
    assert len(http_log.requests) == 1  # 4xx — без retry
    d.stop()


def test_dedup_window(http_log):
    d = WebhookDispatcher(site_id="s1")
    url = f"http://127.0.0.1:{http_log.port}/h6"
    d.configure([{"name": "w1", "url": url, "events": []}])
    d.notify("alarm", cp="exit", plate="A1")
    d.notify("alarm", cp="exit", plate="A1")  # дедж: 30 c — то же событие
    assert http_log.wait_n(1)
    time.sleep(0.5)
    assert len(http_log.requests) == 1, "дедж-окно не сработало"
    st = d.statuses()["w1"]
    assert st.get("rate_limited_n", 0) >= 1
    # другое событие — доставляется
    d.notify("alarm", cp="entry", plate="A1")
    assert http_log.wait_n(2)
    d.stop()


def test_rate_burst(http_log, monkeypatch):
    import kpp.webhooks as wh
    monkeypatch.setattr(wh, "RATE_BURST", 3)
    d = WebhookDispatcher(site_id="s1")
    url = f"http://127.0.0.1:{http_log.port}/h7"
    d.configure([{"name": "w1", "url": url, "events": []}])
    for i in range(6):  # 6 разных событий подряд
        d.notify("passed_entry", cp=f"cp{i}", plate=f"P{i}")
    time.sleep(1.2)
    assert len(http_log.requests) <= 3, "burst-защита не сработала"
    assert d.statuses()["w1"].get("rate_limited_n", 0) >= 3
    d.stop()


def test_events_filter(http_log):
    d = WebhookDispatcher(site_id="s1")
    url = f"http://127.0.0.1:{http_log.port}/h8"
    d.configure([{"name": "w1", "url": url, "events": ["overstay"]}])
    d.notify("passed_entry", cp="entry", plate="A")  # не в events
    d.notify("overstay", cp="entry", plate="A")     # в events
    assert http_log.wait_n(1)
    time.sleep(0.3)
    assert len(http_log.requests) == 1
    assert json.loads(http_log.requests[0]["body"])["event"] == "overstay"
    d.stop()


def test_test_event(http_log):
    d = WebhookDispatcher(site_id="s1")
    url = f"http://127.0.0.1:{http_log.port}/h9"
    d.configure([{"name": "w1", "url": url, "events": []}],
                {"w1": "tt"})
    res = d.test_event("w1")
    assert res["ok"] is True and res["detail"] == "доставлено", res
    req = http_log.requests[-1]
    assert json.loads(req["body"])["event"] == "test"
    sig = hmac_mod.new(b"tt", req["body"], hashlib.sha256).hexdigest()
    assert req["headers"]["x-kpp-signature"] == sig
    res2 = d.test_event("nope")
    assert res2["ok"] is False and "не найден" in res2["detail"]
    d.stop()


# ------------------------------------------------------------------ notifiers
def test_notifier_isolation_and_delivery(http_log, monkeypatch):
    """Плагин-уведомитель: вызывается на каждое событие; ошибка одного
    не роняет доставку webhook'ов и других notifiers."""
    calls = []

    def good(event, cfg, vault):
        calls.append(("good", event["event"]))
        return "ok"

    def bad(event, cfg, vault):
        raise RuntimeError("boom")

    from kpp import webhooks as wh
    wh.register_notifier("n-good", good)
    wh.register_notifier("n-bad", bad)
    try:
        d = WebhookDispatcher(site_id="s1")
        url = f"http://127.0.0.1:{http_log.port}/h10"
        d.configure([{"name": "w1", "url": url, "events": []}])
        d.notify("passed_entry", cp="entry", plate="A")
        assert http_log.wait_n(1)
        t0 = time.time()
        while time.time() - t0 < 3 and len(calls) < 1:
            time.sleep(0.05)
        assert any(c[0] == "good" for c in calls), calls
    finally:
        wh._NOTIFIERS.pop("n-good", None)
        wh._NOTIFIERS.pop("n-bad", None)
        d.stop()


# ------------------------------------------------------------------ tg-notifier
def test_tg_notifier_mock(monkeypatch):
    """tg-notifier: mock-Telegram (TELEGRAM_API), enabled/on/off,
    auth-ошибка (401) — human-статус."""
    port = _free_port()
    received = []

    from http.server import BaseHTTPRequestHandler, HTTPServer

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            received.append({"path": self.path, "body": body})
            if self.path.startswith("/bot42:BADTOKEN"):
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"ok":false,"description":"Unauthorized"}')
            else:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true,"result":{}}')

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", port), H)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()

    # импорт модуля плагина напрямую (не через discover — изоляция)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "kpp_tg_test", "plugins/tg-notifier/notifier.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "TELEGRAM_API", f"http://127.0.0.1:{port}")

    class FakeVault:
        available = True

        def __init__(self, token):
            self._t = token

        def get(self, name):
            return self._t if name == "tg:bot_token" else None

    ev = {"ts": 1.0, "event": "passed_entry", "site": "s1",
          "payload": {"cp": "entry", "plate": "A123BB196",
                      "detail": "", "actor": ""}}
    # выключено → молча
    assert mod.notify_tg(ev, {"integrations": {"telegram":
                                               {"enabled": False}}},
                         FakeVault("123:abc")) == ""
    # включено, нет токена → human
    r = mod.notify_tg(ev, {"integrations": {"telegram":
                                            {"enabled": True,
                                             "chat_id": "99"}}}, None)
    assert "токен" in r
    # включено, нет chat_id → human
    r = mod.notify_tg(ev, {"integrations": {"telegram":
                                            {"enabled": True}}},
                      FakeVault("123:abc"))
    assert "chat_id" in r
    # ok-путь
    r = mod.notify_tg(ev, {"integrations": {"telegram":
                                            {"enabled": True,
                                             "chat_id": "99"}}},
                      FakeVault("123:abc"))
    assert r == "", r
    assert received[-1]["path"] == "/bot123:abc/sendMessage"
    body = json.loads(received[-1]["body"])
    assert body["chat_id"] == "99"
    assert "A123BB196" in body["text"] and "entry" in body["text"]
    # 401 → human-статус
    r = mod.notify_tg(ev, {"integrations": {"telegram":
                                            {"enabled": True,
                                             "chat_id": "99"}}},
                      FakeVault("42:BADTOKEN"))
    assert "401" in r and "токен" in r
    srv.shutdown()
    srv.server_close()

# -*- coding: utf-8 -*-
"""Unit: kpp/cameras.py HttpSnapshotSource — Basic/Digest auth против
локального HTTP-сервера (stdlib).

Live-инцидент 08.12: _fetch не слал Basic-аутентификацию вообще (первый
запрос без заголовка) — камеры с Basic (DS-серия) получали вечный 401,
fallback молчал. Регрессия: Basic-first + Digest-fallback.
"""
import base64
import hashlib
import http.server
import io
import threading
import time

import pytest

from kpp.cameras import HttpSnapshotSource

JPEG = b"\xff\xd8\xff\xe0" + b"JFIF-test-frame" + b"\xff\xd9"

pytestmark = pytest.mark.unit


class _Handler(http.server.BaseHTTPRequestHandler):
    """/basic — Basic auth; /digest — Digest (MD5, qop=auth); /open — без."""
    server_version = "TestCam/1.0"
    user_pw = ("camuser", "campass")

    def log_message(self, *a):  # тишина в тестах
        pass

    def _send(self, code, body=b"", extra=None):
        self.send_response(code)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/open":
            self._send(200, JPEG)
            return
        u, pw = self.user_pw
        auth = self.headers.get("Authorization", "")
        if self.path == "/basic":
            want = "Basic " + base64.b64encode(
                f"{u}:{pw}".encode()).decode()
            if auth == want:
                self._send(200, JPEG)
            else:
                self._send(401, b"", {"WWW-Authenticate":
                                       'Basic realm="test"'})
            return
        if self.path == "/digest":
            if auth.startswith("Digest "):
                f = dict(p.split("=", 1) for p in
                         auth[len("Digest "):].split(", ")
                         if "=" in p)
                f = {k: v.strip('"') for k, v in f.items()}
                realm = "digest-realm"
                nonce = f.get("nonce", "")
                qop = f.get("qop", "")
                ha1 = hashlib.md5(f"{u}:{realm}:{pw}".encode()).hexdigest()
                ha2 = hashlib.md5(f"GET:{self.path}".encode()).hexdigest()
                if qop:
                    expect = hashlib.md5(
                        f"{ha1}:{nonce}:{f.get('nc','')}:{f.get('cnonce','')}:"
                        f"{qop}:{ha2}".encode()).hexdigest()
                else:
                    expect = hashlib.md5(
                        f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
                if f.get("response") == expect and \
                        f.get("username") == u and f.get("uri") == self.path:
                    self._send(200, JPEG)
                else:
                    self._send(401, b"", {"WWW-Authenticate":
                                          f'Digest realm="{realm}", '
                                          f'nonce="{nonce}", qop="auth"'})
            else:
                nonce = hashlib.md5(b"seed").hexdigest()
                self._send(401, b"", {"WWW-Authenticate":
                                      f'Digest realm="digest-realm", '
                                      f'nonce="{nonce}", qop="auth"'})
            return
        self._send(404, b"nf")


@pytest.fixture()
def cam_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    t.join(2)


def _wait_frame(src, timeout=6.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        _, data = src.latest()
        if data:
            return data
        time.sleep(0.05)
    return None


def test_http_snapshot_basic_auth(cam_server):
    """Basic-камера (DS-серия): первый же запрос несёт Basic-заголовок."""
    src = HttpSnapshotSource(
        f"http://camuser:campass@{cam_server}/basic", interval=0.1)
    try:
        data = _wait_frame(src)
        assert data is not None and data[:2] == b"\xff\xd8"
        assert src._err is None
    finally:
        src.stop()


def test_http_snapshot_digest_qop(cam_server):
    """Digest-камера (iDS-TCM203-A): 401 challenge -> qop=auth handshake."""
    src = HttpSnapshotSource(
        f"http://camuser:campass@{cam_server}/digest", interval=0.1)
    try:
        data = _wait_frame(src)
        assert data is not None and data[:2] == b"\xff\xd8"
    finally:
        src.stop()


def test_http_snapshot_no_auth(cam_server):
    src = HttpSnapshotSource(f"http://{cam_server}/open", interval=0.1)
    try:
        data = _wait_frame(src)
        assert data is not None
    finally:
        src.stop()


def test_http_snapshot_wrong_cred(cam_server):
    """Неверный пароль: кадры нет, _err заполнен (видимая ошибка)."""
    src = HttpSnapshotSource(
        f"http://camuser:WRONG@{cam_server}/basic", interval=0.1)
    try:
        time.sleep(0.5)
        assert _wait_frame(src, timeout=0.5) is None
        assert src._err  # нет «молчаливого» фейла
    finally:
        src.stop()

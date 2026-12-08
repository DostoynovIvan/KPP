# -*- coding: utf-8 -*-
"""Источники кадров: RTSP (live, паттерн shlagbaum) и mock для dev/тестов."""
from __future__ import annotations

import threading
import time
from typing import Optional, Tuple


class FrameSource:
    """(ts, jpeg_bytes) — свежайший кадр."""

    name = ""

    def latest(self) -> Tuple[float, Optional[bytes]]:
        raise NotImplementedError

    def ok(self) -> bool:
        raise NotImplementedError


class RTSPSource(FrameSource):
    """Поток-граббер: тред consumes RTSP, хранит свежайший JPEG (паттерн
    shlagbaum _cam_loop: reopen при read-fail, stale>30s -> reopen)."""

    def __init__(self, url: str, width: int = 640, quality: int = 78):
        import os
        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
        self.name = url
        self.url = url
        self.width = width
        self.quality = quality
        self._lock = threading.Lock()
        self._ts = 0.0
        self._data: Optional[bytes] = None
        self._err: Optional[str] = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        import cv2
        cap = None
        last_ts = 0.0
        fail = 0
        while not self._stop.is_set():
            if cap is None or not cap.isOpened():
                cap = cv2.VideoCapture(self.url, cv2.CAP_FFMPEG)
                if not cap.isOpened():
                    self._set(0.0, None, "capture-open-fail")
                    time.sleep(3)
                    continue
                fail = 0
            ok, frame = cap.read()
            if ok and frame is not None:
                w = frame.shape[1]
                if w > self.width:
                    frame = cv2.resize(frame,
                                       (self.width, int(frame.shape[0] * self.width / w)))
                ok2, enc = cv2.imencode(".jpg", frame,
                                        [cv2.IMWRITE_JPEG_QUALITY, self.quality])
                if ok2:
                    self._set(time.time(), enc.tobytes(), None)
                    last_ts = time.time()
                    fail = 0
            else:
                fail += 1
                if fail > 10:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    cap = None
                    self._set(last_ts, None, "read-fail->reopen")
                    time.sleep(1)
            if last_ts and time.time() - last_ts > 30:
                try:
                    cap.release()
                except Exception:
                    pass
                cap = None
                self._set(last_ts, None, "stale->reopen")
                time.sleep(1)
        try:
            if cap:
                cap.release()
        except Exception:
            pass

    def _set(self, ts: float, data: Optional[bytes], err: Optional[str]):
        with self._lock:
            self._ts, self._data, self._err = ts, data, err

    def latest(self) -> Tuple[float, Optional[bytes]]:
        with self._lock:
            return self._ts, self._data

    def ok(self) -> bool:
        with self._lock:
            return self._err is None and self._ts > 0


class HTTPSource(FrameSource):
    """Свежайший JPEG по HTTP-эндпоинту (например, /cam/entrance на
    shlagbaum-мониторе :8777, который держит живые RTSP-сессии).
    Нужен, пока Hikvision отдаёт 401 новым RTSP-клиентам (креды пересели
    в Автосшал)."""

    def __init__(self, url: str, interval: float = 1.0):
        self.name = url
        self.url = url
        self.interval = interval
        self._lock = threading.Lock()
        self._ts = 0.0
        self._data: Optional[bytes] = None
        self._err: Optional[str] = None
        self._stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        import urllib.request
        while not self._stop.is_set():
            try:
                with urllib.request.urlopen(self.url, timeout=6) as r:
                    data = r.read()
                if data[:2] == b"\xff\xd8":
                    with self._lock:
                        self._ts, self._data, self._err = time.time(), data, None
                else:
                    with self._lock:
                        self._err = "not-jpeg"
            except Exception as e:
                with self._lock:
                    self._err = repr(e)
            self._stop.wait(self.interval)

    def latest(self) -> Tuple[float, Optional[bytes]]:
        with self._lock:
            return self._ts, self._data

    def ok(self) -> bool:
        with self._lock:
            return self._err is None and self._ts > 0

    def stop(self):
        self._stop.set()


class MockSource(FrameSource):
    """Детерминированный кадр 640x360 с подписью и тиком — для dev без сети."""

    def __init__(self, label: str):
        import cv2
        self._cv2 = cv2
        self.name = f"mock:{label}"
        self.label = label
        self._lock = threading.Lock()
        self._ts = 0.0
        self._data: Optional[bytes] = None
        self._stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _make(self) -> bytes:
        cv2 = self._cv2
        import numpy as np
        t = time.time()
        frame = np.full((360, 640, 3), 255, dtype=np.uint8)
        cv2.rectangle(frame, (40, 40), (600, 320), (40, 40, 40), -1)
        cv2.putText(frame, self.label, (40, 100),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.6, (0, 0, 0), 3)
        cv2.putText(frame, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)),
                    (40, 180), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 0, 0), 2)
        cv2.rectangle(frame, (200, 140), (440, 190), (0, 0, 255), 2)
        ok, enc = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return enc.tobytes()

    def _loop(self):
        while not self._stop.is_set():
            with self._lock:
                self._ts = time.time()
                self._data = self._make()
            self._stop.wait(0.5)

    def latest(self) -> Tuple[float, Optional[bytes]]:
        with self._lock:
            return self._ts, self._data

    def ok(self) -> bool:
        with self._lock:
            return self._data is not None


class HttpSnapshotSource(FrameSource):
    """Свежайший JPEG по HTTP-эндпоинту (напр. Hikvision ISAPI
    /ISAPI/Streaming/channels/<id>/picture): один запрос за interval.
    Auth: user:pass из URL — сначала Basic, на 401 с Digest-челленджем —
    Digest (MD5, qop-aware, stdlib). Не держит RTSP-сессию — не consumes
    слот стриминга камеры (для случая «камера на лимите соединений:
    RTSP SETUP 500»)."""

    def __init__(self, url: str, interval: float = 1.0, timeout: float = 6.0):
        import urllib.parse
        self.name = url
        self.url = url
        self.interval = float(interval)
        self.timeout = float(timeout)
        parts = urllib.parse.urlsplit(url)
        self._host = parts.hostname
        self._port = parts.port or 80
        self._path = parts.path or "/"
        self._user = urllib.parse.unquote(parts.username or "")
        self._pass = urllib.parse.unquote(parts.password or "")
        self._lock = threading.Lock()
        self._ts = 0.0
        self._data: Optional[bytes] = None
        self._err: Optional[str] = None
        self._stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _fetch(self) -> Optional[bytes]:
        import base64
        import hashlib
        import http.client
        import re

        def req(headers=None):
            c = http.client.HTTPConnection(self._host, self._port,
                                           timeout=self.timeout)
            c.request("GET", self._path, headers=headers or {})
            r = c.getresponse()
            body = r.read()
            c.close()
            return r.status, r.getheader("WWW-Authenticate") or "", body

        # сначала Basic (если креды заданы) — Hikvision DS-серии и др.;
        # на 401 с Digest-челленджем — Digest (MD5, qop-aware, stdlib).
        if self._user:
            b64 = base64.b64encode(f"{self._user}:{self._pass}".encode()).decode()
            st, wa, body = req({"Authorization": "Basic " + b64})
        else:
            st, wa, body = req()
        if st == 401 and self._user:
            fields = dict(re.findall(r'(\w+)="([^"]*)"', wa))
            realm, nonce = fields.get("realm", ""), fields.get("nonce", "")
            if realm and nonce:
                qop = (fields.get("qop") or "").split(",")[0] or None
                ha1 = hashlib.md5(f"{self._user}:{realm}:{self._pass}"
                                  .encode()).hexdigest()
                ha2 = hashlib.md5(f"GET:{self._path}".encode()).hexdigest()
                if qop:
                    nc, cn = "00000001", "0123456789"
                    resp = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cn}:{qop}:{ha2}"
                                       .encode()).hexdigest()
                    auth = (f'Digest username="{self._user}", '
                            f'realm="{realm}", nonce="{nonce}", nc="{nc}", '
                            f'cnonce="{cn}", qop="{qop}", uri="{self._path}", '
                            f'response="{resp}"')
                else:
                    resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}"
                                       .encode()).hexdigest()
                    auth = (f'Digest username="{self._user}", '
                            f'realm="{realm}", nonce="{nonce}", '
                            f'uri="{self._path}", response="{resp}"')
                st, wa, body = req({"Authorization": auth})
        return body if st == 200 else None

    def _loop(self):
        while not self._stop.is_set():
            try:
                data = self._fetch()
                if data and data[:2] == b"\xff\xd8":
                    with self._lock:
                        self._ts, self._data, self._err = (time.time(),
                                                           data, None)
                else:
                    with self._lock:
                        self._err = "no-jpeg"
            except Exception as e:  # noqa: BLE001 — тред не падает
                with self._lock:
                    self._err = f"{type(e).__name__}: {str(e)[:60]}"
            self._stop.wait(self.interval)

    def latest(self) -> Tuple[float, Optional[bytes]]:
        with self._lock:
            return self._ts, self._data

    def ok(self) -> bool:
        with self._lock:
            return self._data is not None

    def stop(self) -> None:
        self._stop.set()

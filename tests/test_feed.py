# -*- coding: utf-8 -*-
"""Слой E: E2E anpr_feed (mock-WS + mock-MJPEG + настоящий feed-код).

Проверяем: (1) кадры реально уходят на WS; (2) ВСЕ отправленные кадры
замазаны в OSD-зонах (таймкод TL / «Camera 01» BR); (3) табличка в центре
кадра цела; (4) детект-событие с WS доставлено фидером на /ingest с cam/ts.
Живые :8310/:8320/:8780 не трогаются (feed.WS / feed.VIEW подменяются).
Запуск: envs/anpr/bin/python (websockets + cv2).
"""
import asyncio
import json
import os
import socket
import sys
import threading
import time

import numpy as np
import pytest

pytestmark = pytest.mark.feed

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _wait_port(port: int, timeout: float = 10.0):
    """Faza 7.6: детерминированный старт — ждём, пока mock реально слушает
    (раньше race: под нагрузкой полного прогона feed подключался до bind
    mock-MJPEG → ConnectionRefused → 0 кадров → RED)."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            socket.create_connection(("127.0.0.1", port), 0.3).close()
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"port {port} не поднялся за {timeout}s")


def _osd_frame_jpeg():
    """Кадр 640x360 «как у Hikvision»: тёмный фон, табличка в центре,
    таймкод TL, «Camera 01» BR."""
    import cv2
    img = np.full((360, 640, 3), 80, dtype=np.uint8)
    cv2.rectangle(img, (240, 150), (400, 210), (245, 245, 245), -1)
    cv2.putText(img, "A123BC196", (248, 195), cv2.FONT_HERSHEY_SIMPLEX,
                0.9, (10, 10, 10), 2)
    cv2.putText(img, "12-05-2026 Sat 17:17:41", (8, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (255, 255, 255), 2)
    cv2.putText(img, "Camera 01", (500, 348), cv2.FONT_HERSHEY_SIMPLEX,
                0.7, (255, 255, 255), 2)
    ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    assert ok
    return enc.tobytes()


class MockMJPEG(threading.Thread):
    """Multipart-JPEG-сервер: лента кадра ~20 fps (лимит max_frames —
    страховка: соединение закроется само, фидер-ридер получит EOF)."""

    def __init__(self, max_frames: int = 500):
        super().__init__(daemon=True)
        self.port = _free_port()
        self.frame = _osd_frame_jpeg()
        self.max_frames = max_frames
        self._stop = threading.Event()
        self.srv = None

    def run(self):
        import http.server

        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type",
                                 "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                n = 0
                while not outer._stop.is_set() and n < outer.max_frames:
                    try:
                        self.wfile.write(
                            b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
                            + outer.frame + b"\r\n")
                        self.wfile.flush()
                        n += 1
                        time.sleep(0.05)
                    except OSError:
                        return

        self.srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", self.port), H)
        self.srv.timeout = 1
        while not self._stop.is_set():
            self.srv.handle_request()

    def stop(self):
        self._stop.set()
        if self.srv:
            self.srv.server_close()


class MockIngest:
    """Собирает POST /ingest (куда фидер пересылает WS-события)."""

    def __init__(self):
        self.port = _free_port()
        self.posts: list[dict] = []
        self._stop = threading.Event()
        self.srv = None
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        import http.server

        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                try:
                    outer.posts.append(json.loads(self.rfile.read(n)))
                except Exception:
                    pass
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok": true}')

        self.srv = http.server.ThreadingHTTPServer(
            ("127.0.0.1", self.port), H)
        self.srv.timeout = 1
        while not self._stop.is_set():
            self.srv.handle_request()

    def stop(self):
        self._stop.set()
        if self.srv:
            self.srv.server_close()


def test_feed_masks_osd_and_forwards_events():
    import cv2
    from websockets.asyncio.server import serve

    import scripts.anpr_feed as feed

    mjpeg = MockMJPEG()
    mjpeg.start()
    _wait_port(mjpeg.port)
    ingest = MockIngest()
    _wait_port(ingest.port)
    frames: list[bytes] = []

    async def ws_handler(ws):
        try:
            while True:
                r = await ws.recv()
                if isinstance(r, (bytes, bytearray)):
                    frames.append(bytes(r))
        except Exception:
            pass

    async def scenario():
        # select_subprotocol: фидер предлагает ["anpr", "anpr.key.*"] —
        # принимаем первое (иначе RFC-рукопожатие рвётся и кадры не идут).
        async with serve(ws_handler, "127.0.0.1", 0,
                         select_subprotocol=lambda ws, off:
                             off[0] if off else None) as server:
            ws_port = server.sockets[0].getsockname()[1]
            feed.WS = f"ws://127.0.0.1:{ws_port}/ws/stream"
            feed.VIEW = f"http://127.0.0.1:{ingest.port}"

            async def send_event():
                await asyncio.sleep(0.5)
                for client in list(server.connections):
                    try:
                        await client.send(json.dumps(
                            {"plate": {"text": "A123BC196",
                                       "confidence": 0.93},
                             "country": "ru"}))
                        return
                    except Exception as e:
                        print(f"[test] send_event fail: {e!r}", flush=True)
                print("[test] send_event: no clients", flush=True)

            t_ev = asyncio.create_task(send_event())
            task = asyncio.create_task(
                feed.feed_cam("entry",
                              f"http://127.0.0.1:{mjpeg.port}/stream"))
            t0 = time.time()
            while len(frames) < 5 and time.time() - t0 < 25:
                await asyncio.sleep(0.2)
            # событие-«детект» → фидер → /ingest: ждём доставку (устраняем race
            # с cancel)
            t1 = time.time()
            while not ingest.posts and time.time() - t1 < 10:
                await asyncio.sleep(0.1)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            await asyncio.sleep(0.3)
            t_ev.cancel()
            # ВАЖНО: закрыть MJPEG ДО выхода из asyncio.run — иначе чистка
            # Runner.close() (shutdown_default_executor) ждёт фидер-ридер в
            # executor-потоке, а тот ждёт EOF, которого нет (deadlock).
            mjpeg.stop()
            await asyncio.sleep(1.0)

    try:
        asyncio.run(asyncio.wait_for(scenario(), timeout=90))
    except asyncio.TimeoutError:
        pytest.fail("feed E2E: таймаут сценария (90 c) — кадры/событие не пришли")
    finally:
        mjpeg.stop()
        ingest.stop()

    assert len(frames) >= 5, f"кадры не пришли в WS: {len(frames)}"
    for i, f in enumerate(frames):
        img = cv2.imdecode(np.frombuffer(f, np.uint8), cv2.IMREAD_GRAYSCALE)
        assert img is not None, f"кадр {i} не JPEG"
        h, w = img.shape
        assert img[0:int(h * 0.085), 0:int(w * 0.62)].mean() < 8, \
            f"кадр {i}: TL-зона (таймкод) не замаскирована"
        assert img[int(h * 0.915):, int(w * 0.65):].mean() < 8, \
            f"кадр {i}: BR-зона (Camera 01) не замаскирована"
        assert img[int(h * 0.45):int(h * 0.6),
                   int(w * 0.37):int(w * 0.63)].mean() > 60, \
            f"кадр {i}: табличка в центре повреждена"

    # событие-«детект» с WS доставлено фидером на /ingest (cam/ts добавлены)
    assert ingest.posts, "детект-событие не доставлено на /ingest"
    ev = ingest.posts[0]
    assert ev.get("cam") == "entry" and "ts" in ev

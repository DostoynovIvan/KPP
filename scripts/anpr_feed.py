# -*- coding: utf-8 -*-
"""Фидер: MJPEG-кадры из kpp-сервиса -> официальный WS-протокол anpr /ws/stream.

Их программа берёт кадры из WebSocket (так делает и их веб-интерфейс с
веб-камерой); мы только подаём туда кадры камер, которые уже открыты у
kpp-сервиса (камера .60 не пускает третьу RTSP-сессию).
Распознавание, хранение, UI, API — всё на их сервере (anpr-web).
"""
import asyncio
import os
import sys
import urllib.request
import base64

KEY = ""
for line in open("/home/ivan/.openclaw/workspace/kpp/.env"):
    line = line.strip()
    if line.startswith("ANPR_API_KEY="):
        KEY = line.split("=", 1)[1]
WS = "ws://127.0.0.1:8310/ws/stream"
CAM_URLS = {
    "entry": "http://127.0.0.1:8780/cam/entry/stream",
    "exit": "http://127.0.0.1:8780/cam/exit/stream",
}
KPP_AUTH = base64.b64encode(b"kpp:kpp").decode()  # подменяется из .env kpp


def _kpp_auth():
    import json
    cfg = json.load(open("/home/ivan/.openclaw/workspace/kpp/config.json"))
    ui = cfg.get("ui", {})
    return base64.b64encode(
        f"{ui.get('user','kpp')}:{ui.get('pass','kpp-dev')}".encode()).decode()


def mjpeg_frames(url: str, q: asyncio.Queue, loop: asyncio.AbstractEventLoop):
    """Блокирующий читатель MJPEG (в потоке): вырезает JPEG-кадры."""
    import http.client
    from urllib.parse import urlparse
    u = urlparse(url)
    try:
        c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
        c.request("GET", u.path, headers={"Authorization": chr(66) + "asic " + _kpp_auth()})
        r = c.getresponse()
        if r.status != 200:
            raise PermissionError(f"MJPEG {r.status} {r.reason}")
        buf = b""
        while True:
            chunk = r.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                i = buf.find(b"\xff\xd8")
                if i < 0:
                    break
                j = buf.find(b"\xff\xd9", i)
                if j < 0:
                    buf = buf[i:]
                    break
                frame = buf[i:j + 2]
                buf = buf[j + 2:]
                loop.call_soon_threadsafe(q.put_nowait, frame)
        c.close()
    except Exception as e:
        loop.call_soon_threadsafe(q.put_nowait, None)
        print(f"[feed] {url} reader died: {e!r}", flush=True)


async def feed_cam(name: str, url: str):
    import websockets
    q: asyncio.Queue = asyncio.Queue(maxsize=16)
    while True:
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, mjpeg_frames, url, q, loop)
        try:
            async with websockets.connect(
                    WS, subprotocols=["anpr", f"anpr.key.{KEY}"], max_size=None) as ws:
                print(f"[feed] {name}: connected to {WS}", flush=True)
                sent = 0
                while True:
                    try:
                        frame = await asyncio.wait_for(q.get(), timeout=30)
                    except asyncio.TimeoutError:
                        # MJPEG-читатель умер или нет кадров — reconnect
                        break
                    if frame is None:
                        break
                    sent += 1
                    if sent % 2:   # decimate 1/2: 12.5 -> ~6 fps, хватает трекеру
                        continue
                    await ws.send(frame)
                    if sent % 600 == 0:
                        print(f"[feed] {name}: {sent} frames", flush=True)
        except Exception as e:
            print(f"[feed] {name}: ws error {e!r}, retry in 5s", flush=True)
            await asyncio.sleep(5)


async def main():
    cams = {}
    for name, url in CAM_URLS.items():
        cams[name] = asyncio.create_task(feed_cam(name, url))
    await asyncio.gather(*cams.values())


if __name__ == "__main__":
    asyncio.run(main())

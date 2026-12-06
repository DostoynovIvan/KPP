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
import json
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Точечная переопределимость (тесты / config v2, F3): env-переменные,
# дефолты — текущая живая топология.
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.environ.get("KPP_CONFIG", os.path.join(ROOT, "config.json"))
WS = os.environ.get("KPP_ANPR_WS", "ws://127.0.0.1:8310/ws/stream")
VIEW = os.environ.get("KPP_ANPR_VIEW", "http://127.0.0.1:8320")
CAM_URLS = json.loads(os.environ.get("KPP_CAM_URLS", json.dumps({
    "entry": "http://127.0.0.1:8780/cam/entry/stream",
    "exit": "http://127.0.0.1:8780/cam/exit/stream",
})))

KEY = ""
for line in open("/home/ivan/.openclaw/workspace/kpp/.env"):
    line = line.strip()
    if line.startswith("ANPR_API_KEY="):
        KEY = line.split("=", 1)[1]


def _kpp_auth():
    import json
    cfg = json.load(open(CONFIG_PATH))
    ui = cfg.get("ui", {})
    return base64.b64encode(
        f"{ui.get('user','kpp')}:{ui.get('pass','kpp-dev')}".encode()).decode()


def _load_config() -> dict:
    try:
        return json.load(open(CONFIG_PATH))
    except Exception:
        return {}


def _cfg_mtime():
    try:
        return os.stat(CONFIG_PATH).st_mtime
    except OSError:
        return None


def _decimate() -> int:
    """anpr.feed.decimate (config v2): 1 кадр из N. Дефолт 2 (как до v2)."""
    try:
        d = int(_load_config().get("anpr", {}).get("feed", {}).get("decimate", 2))
        return max(1, min(10, d))
    except Exception:
        return 2


def mjpeg_frames(name: str, url: str, q: asyncio.Queue,
                 loop: asyncio.AbstractEventLoop):
    """Блокирующий читатель MJPEG (в потоке): вырезает JPEG-кадры.

    OSD-маска (наш фидер, не anpr): декод→mask_osd→ре-энкод ПЕРЕД отправкой
    в anpr (таймкод TL / «Camera 01» BR — см. kpp/osd_mask.py, дизайн §1).
    """
    import http.client
    from urllib.parse import urlparse
    from kpp.osd_mask import apply_mask_to_jpeg, mask_cfg_from_config
    cfg = _load_config()
    mask = mask_cfg_from_config(cfg, camera=name)
    cfg_stat = _cfg_mtime()
    last_mask_check = time.time()
    u = urlparse(url)
    try:
        c = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
        c.request("GET", u.path, headers={"Authorization": chr(66) + "asic " + _kpp_auth()})
        r = c.getresponse()
        if r.status != 200:
            raise PermissionError(f"MJPEG {r.status} {r.reason}")
        buf = b""
        mask_fail = 0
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
                # config v2 hot: маски перечитываются при смене mtime (~10 c)
                if time.time() - last_mask_check > 10:
                    last_mask_check = time.time()
                    st = _cfg_mtime()
                    if st != cfg_stat:
                        cfg_stat = st
                        mask = mask_cfg_from_config(_load_config(), camera=name)
                        print(f"[feed] {name}: osd_mask перечитан из config",
                              flush=True)
                if mask.get("enabled", True):
                    try:
                        frame = apply_mask_to_jpeg(frame, mask)
                    except Exception:
                        mask_fail += 1
                        if mask_fail == 1:
                            print(f"[feed] {name}: mask fail — кадры без маски",
                                  flush=True)
                loop.call_soon_threadsafe(q.put_nowait, frame)
        c.close()
    except Exception as e:
        loop.call_soon_threadsafe(q.put_nowait, None)
        print(f"[feed] {url} reader died: {e!r}", flush=True)


async def _post_view(ev: dict):
    import http.client
    try:
        u = urlparse(VIEW)
        c = http.client.HTTPConnection(u.hostname or "127.0.0.1",
                                       u.port or 8320, timeout=3)
        c.request("POST", (u.path or "") + "/ingest",
                  body=json.dumps(ev, ensure_ascii=False).encode(),
                  headers={"Content-Type": "application/json"})
        c.getresponse().read()
        c.close()
    except Exception:
        pass


async def feed_cam(name: str, url: str):
    """Поток камеры: MJPEG → маска → WS. Faza 7.6: reconnect — при смерти
    MJPEG-читателя (камера/mediamtx перезапустились) или обрыве WS сессия
    переподключается (backoff), а не рвёт процесс (раньше break после
    первой смерти reader'а — feed умирал на первом сбросе соединения)."""
    import websockets
    while True:
        q: asyncio.Queue = asyncio.Queue(maxsize=16)
        loop = asyncio.get_running_loop()
        loop.run_in_executor(None, mjpeg_frames, name, url, q, loop)
        try:
            async with websockets.connect(
                    WS, subprotocols=["anpr", f"anpr.key.{KEY}"], max_size=None) as ws:
                print(f"[feed] {name}: connected to {WS}", flush=True)

                async def sender():
                    sent = 0
                    dec = _decimate()
                    cfg_stat = _cfg_mtime()
                    last_dec_check = time.time()
                    while True:
                        try:
                            frame = await asyncio.wait_for(q.get(), timeout=30)
                        except asyncio.TimeoutError:
                            return  # MJPEG-читатель умер — reconnect
                        if frame is None:
                            return
                        if time.time() - last_dec_check > 10:
                            last_dec_check = time.time()
                            st = _cfg_mtime()
                            if st != cfg_stat:
                                cfg_stat = st
                                dec = _decimate()
                                print(f"[feed] {name}: decimate={dec}", flush=True)
                        sent += 1
                        if sent % dec:   # 1 кадр из N: трекеру anpr хватает
                            continue
                        await ws.send(frame)
                        if sent % 600 == 0:
                            print(f"[feed] {name}: {sent} frames", flush=True)

                async def receiver():
                    seen = 0
                    while True:
                        r = await ws.recv()
                        if isinstance(r, (bytes, bytearray)):
                            continue
                        ev = json.loads(r)
                        ev["cam"] = name
                        ev["ts"] = time.time()
                        await _post_view(ev)
                        seen += 1
                        if seen % 50 == 0:
                            print(f"[feed] {name}: {seen} detections", flush=True)

                tasks = [asyncio.create_task(sender()),
                         asyncio.create_task(receiver())]
                try:
                    done, _ = await asyncio.wait(
                        tasks, return_when=asyncio.FIRST_COMPLETED)
                    for t in done:
                        try:
                            t.result()
                        except Exception as e:
                            print(f"[feed] {name}: loop end {e!r}", flush=True)
                finally:
                    for t in tasks:
                        t.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
                # сессия закончилась (MJPEG-ридер умер/EOF) — reconnect
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"[feed] {name}: ws error {e!r}, retry in 5s", flush=True)
            await asyncio.sleep(5)
        del q


async def main():
    cams = {}
    for name, url in CAM_URLS.items():
        cams[name] = asyncio.create_task(feed_cam(name, url))
    await asyncio.gather(*cams.values())


if __name__ == "__main__":
    asyncio.run(main())

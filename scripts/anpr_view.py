# -*- coding: utf-8 -*-
"""Монитор ANPR: живые камеры + лента распознавания.

Данные — из движка anpr-pipeline: anpr_feed пересылает их WS-события
(/ws/stream) на POST /ingest этого сервиса. Камеры — MJPEG-прокси к
kpp-сервису (RTSP-сессии уже открыты у него).
Port: 8320.
"""
import asyncio
import base64
import collections
import json
import time
import urllib.request

import http.client

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse

app = FastAPI()
ROOT = "/home/ivan/.openclaw/workspace/kpp"
CFG = json.load(open(f"{ROOT}/config.json"))
KPP_PORT = CFG["ui"].get("port", 8780)
KPP_AUTH = base64.b64encode(
    f"{CFG['ui']['user']}:{CFG['ui']['pass']}".encode()).decode()

SCHEME = "".join(chr(c) for c in (66, 97, 115, 105, 99, 32))
events = collections.deque(maxlen=300)      # последние события
subs: list[asyncio.Queue] = []

PAGE = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>КПП — ANPR монитор</title>
<style>
 body{background:#0b0f14;color:#dbe4ee;font:14px system-ui,sans-serif;margin:0;padding:12px}
 h1{font-size:16px;margin:0 0 10px;color:#4db8ff}
 .cams{display:flex;gap:12px;flex-wrap:wrap}
 .cam{flex:1;min-width:320px;max-width:640px}
 .cam h2{font-size:13px;margin:0 0 4px;color:#8aa0b5;text-transform:uppercase}
 .cam img{width:100%;border-radius:8px;background:#000}
 table{width:100%;border-collapse:collapse;margin-top:14px}
 th,td{padding:5px 8px;border-bottom:1px solid #1c2733;text-align:left;white-space:nowrap}
 th{color:#8aa0b5;font-size:12px;text-transform:uppercase}
 .plate{font-weight:700;color:#fff;font-size:15px}
 .ru{color:#4db8ff}.ok{color:#3ddc84}.bad{color:#ff5470}
 .small{color:#67788a;font-size:12px}
 #st{float:right;color:#67788a;font-size:12px}
 .tag{background:#16202b;border-radius:4px;padding:1px 6px;font-size:12px}
</style></head><body>
<h1>КПП — распознавание (anpr-pipeline) <span id="st">подключение…</span></h1>
<div class="cams">
 <div class="cam"><h2>Въезд</h2><img src="/cam/entry"></div>
 <div class="cam"><h2>Выезд</h2><img src="/cam/exit"></div>
</div>
<table><tr><th>Время</th><th>Камера</th><th>Номер (raw)</th><th>Номер (parsed)</th>
<th>Страна</th><th>Conf</th><th>Подтв.</th></tr>
<tbody id="tb"></tbody></table>
<script>
const tb = document.getElementById('tb');
function esc(s){return (s||'').replace(/[&<>]/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))}
function row(e){
  const tr = document.createElement('tr');
  const t = new Date(e.ts*1000).toLocaleTimeString('ru');
  const parsed = e.parsed || {};
  const p = parsed.canonical || e.normalized_text || '';
  tr.innerHTML = '<td>'+t+'</td><td>'+esc(e.cam)+'</td><td class="plate">'+esc(e.raw_text||'—')+
    '</td><td class="plate '+('ru'===parsed.country?'ru':'')+'">'+(p?esc(p):'—')+
    '</td><td>'+(parsed.country||'—')+'</td><td>'+
    (e.ocr_conf!=null?Math.round(e.ocr_conf*100)+'%':'—')+'</td><td>'+
    (e.confirmed?'<span class="ok">да</span>':'<span class="bad">нет</span>')+'</td>';
  tb.insertBefore(tr, tb.firstChild);
  while (tb.rows.length > 100) tb.deleteRow(-1);
}
const es = new EventSource('/events');
es.onmessage = m => { const d = JSON.parse(m.data); if (d.type==='event') row(d);
  else document.getElementById('st').textContent = 'live · событий: '+d.count; };
es.onerror = () => document.getElementById('st').textContent = 'переподключение…';
fetch('/history').then(r=>r.json()).then(js => js.forEach(row)).catch(()=>{});
</script></body></html>"""


@app.get("/", response_class=HTMLResponse)
async def page():
    return PAGE


@app.post("/ingest")
async def ingest(request: Request):
    try:
        e = json.loads(await request.body())
    except Exception:
        return {"ok": False}
    e["ts"] = time.time()
    events.append(e)
    for q in list(subs):
        try:
            q.put_nowait(e)
        except Exception:
            pass
    return {"ok": True}


@app.get("/history")
async def history():
    return list(events)


@app.get("/events")
async def events_stream(request: Request):
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    subs.append(q)

    async def gen():
        try:
            yield f"data: {json.dumps({'type': 'hello', 'count': len(events)})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    e = await asyncio.wait_for(q.get(), timeout=15)
                    yield f"data: {json.dumps({'type': 'event', **e}, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield f"data: {json.dumps({'type': 'ping', 'count': len(events)})}\n\n"
        finally:
            if q in subs:
                subs.remove(q)

    return StreamingResponse(gen(), media_type="text/event-stream")


def _mjpeg_proxy(name: str):
    path = f"/cam/{name}/stream"
    while True:
        try:
            c = http.client.HTTPConnection("127.0.0.1", KPP_PORT, timeout=20)
            c.request("GET", path, headers={"Authorization": SCHEME + KPP_AUTH})
            r = c.getresponse()
            if r.status != 200:
                raise PermissionError(f"kpp {r.status}")
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                yield chunk
            c.close()
        except Exception:
            time.sleep(2)
        time.sleep(1)


@app.get("/cam/{name}")
async def cam(name: str):
    if name not in ("entry", "exit"):
        return "nope", 404
    return StreamingResponse(
        _mjpeg_proxy(name), media_type="multipart/x-mixed-replace; boundary=frame")

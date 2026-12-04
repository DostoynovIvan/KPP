# -*- coding: utf-8 -*-
"""Web UI КПП (FastAPI): камеры + рамка номера, ручные кнопки, статус, проезды.

Фаза 1: manual-режим (auto_open=false). Аутентификация: HTTP Basic.
"""
from __future__ import annotations

import base64
import time
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from .cameras import FrameSource
from .db import Repo
from .events import EventEngine


class AppState:
    def __init__(self, engine: EventEngine, repo: Repo,
                 cams: dict[str, FrameSource],
                 user: str, password: str, dry_run: bool):
        self.engine = engine
        self.repo = repo
        self.cams = cams
        self.user = user
        self.password = password
        self.dry_run = dry_run


def _check_auth(request: Request,
                authorization: Optional[str] = Header(default=None)) -> str:
    app: AppState = request.app.state.app
    if not authorization:
        raise HTTPException(401, "basic auth required",
                            headers={"WWW-Authenticate": "Basic"})
    try:
        _scheme, b64 = authorization.split(" ", 1)
        u, _, p = base64.b64decode(b64).decode("utf-8").partition(":")
    except Exception:
        raise HTTPException(401, "bad auth header")
    if not (u == app.user and p == app.password):
        raise HTTPException(401, "bad credentials")
    return u


class OpenReq(BaseModel):
    plate: str = ""
    reason: str = ""


class MockPlateReq(BaseModel):
    plate: str
    confidence: float = 0.99


class PassReq(BaseModel):
    plate: str
    driver: str = ""
    org: str = "Гость"
    phone: str = ""
    hours: float = 24.0
    taxi: bool = False


HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<title>КПП — управление</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{font-family:system-ui,sans-serif;background:#10141a;color:#e8edf4;margin:0;padding:16px}
 h1{font-size:1.2rem;margin:0 0 12px}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:14px}
 .card{background:#1a212c;border:1px solid #2a3547;border-radius:10px;padding:12px}
 .cam{position:relative;display:block;width:100%;border-radius:8px;overflow:hidden;background:#000}
 .cam canvas{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}
 .btns{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;align-items:center}
 button{border:0;border-radius:8px;padding:10px 14px;font-size:14px;cursor:pointer;color:#fff}
 .open{background:#1f7a3d}.close{background:#a33}.st{background:#334}
 .plate{font-size:1.15rem;letter-spacing:2px;font-weight:700;color:#ffd76a}
 .st-line{color:#8fa1b8;font-size:12px;margin-top:6px;white-space:pre-line}
 table{width:100%;border-collapse:collapse;font-size:13px}
 td,th{border-bottom:1px solid #2a3547;padding:5px 6px;text-align:left}
 .tag{padding:1px 7px;border-radius:8px;font-size:11px;background:#243447}
 .auto{background:#1f7a3d}.manual{background:#4a3b12;color:#ffd76a}
 .dry{background:#3d2c14;color:#ffce7a}
 input[type=text]{padding:8px;border-radius:8px;border:0;background:#0d1117;color:#fff}
</style></head><body>
<h1>КПП — шлагбаумы <span id="mode"></span></h1>
<div class="grid">
 <div class="card">
   <div class="cam"><img id="cam-entry" src="/cam/entry/stream" alt="въезд">
   <canvas id="ov-entry"></canvas></div>
   <div class="plate" id="plate-entry">—</div>
   <div class="st-line" id="st-entry"></div>
   <div class="btns">
     <button class="open" onclick="act('entry','open')">Открыть въезд</button>
     <button class="close" onclick="act('entry','close')">Закрыть въезд</button>
   </div>
 </div>
 <div class="card">
   <div class="cam"><img id="cam-exit" src="/cam/exit/stream" alt="выезд">
   <canvas id="ov-exit"></canvas></div>
   <div class="plate" id="plate-exit">—</div>
   <div class="st-line" id="st-exit"></div>
   <div class="btns">
     <button class="open" onclick="act('exit','open')">Открыть выезд</button>
     <button class="close" onclick="act('exit','close')">Закрыть выезд</button>
   </div>
 </div>
</div>
<div class="card" style="margin-top:14px">
 <h3 style="margin:0 0 8px">Пропуск для гостя/такси</h3>
 <div class="btns" style="margin-top:0">
   <input id="p-plate" type="text" placeholder="Номер ТС">
   <input id="p-driver" type="text" placeholder="ФИО">
   <input id="p-org" type="text" placeholder="Организация/Такси" value="Гость">
   <input id="p-phone" type="text" placeholder="Телефон">
   <input id="p-hours" type="number" value="24" min="1" style="width:70px" title="Срок, часов">
   <label style="margin-left:8px"><input type="checkbox" id="p-taxi"> такси</label>
   <button class="open" onclick="mkpass()">Сделать пропуск</button>
   <button class="st" onclick="sheetpass()">Печать листа</button>
 </div>
 <div id="pass-out" style="margin-top:8px;color:#8fa1b8"></div>
</div>
<div class="card" style="margin-top:14px">
 <h3 style="margin:0 0 8px">Последние проезды</h3>
 <table id="visits"><tr><th>Номер</th><th>Въезд</th><th>Выезд</th><th>Время</th><th>Источник</th><th>Статус</th></tr></table>
 <h3 style="margin:14px 0 8px">Мок-распознавание (dev):</h3>
 <div class="btns">
   <input id="mockplate" type="text" placeholder="А123ВС97">
   <button class="st" onclick="mockPlate('entry')">кадр въезд</button>
   <button class="st" onclick="mockPlate('exit')">кадр выезд</button>
 </div>
</div>
<script>
async function act(cp, kind){
  const cur = document.getElementById('plate-'+cp).textContent;
  const plate = prompt('Номер машины (для фиксации):', cur==='—'?'':cur.split(' ')[0])||'';
  await fetch('/api/'+cp+'/'+kind, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({plate: plate, reason: kind})});
  refresh();
}
async function mockPlate(cp){
  const p = document.getElementById('mockplate').value;
  if(!p) return;
  await fetch('/api/mock/plate?cp='+cp, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({plate: p, confidence: 0.99})});
  refresh();
}
function drawRect(cp){
  const img = document.getElementById('cam-'+cp);
  const cv = document.getElementById('ov-'+cp);
  if(!img.complete || !img.naturalWidth){return;}
  cv.width = img.naturalWidth; cv.height = img.naturalHeight;
  const ctx = cv.getContext('2d'); ctx.clearRect(0,0,cv.width,cv.height);
  const s = JSON.parse(document.getElementById('st-'+cp).dataset.s || '{}');
  const cap = s.last_captured;
  if(cap && cap.rect){
    const x0 = cap.rect[0], y0 = cap.rect[1];
    const w = cap.rect[2]-x0, h = cap.rect[3]-y0;
    const m = 8;
    ctx.strokeStyle = '#ffd76a'; ctx.lineWidth = 3;
    ctx.strokeRect(x0-m, y0-m, w+2*m, h+2*m);
    ctx.fillStyle = '#ffd76a'; ctx.font = 'bold 16px sans-serif';
    ctx.fillText(cap.plate + ' ' + Math.round((cap.confidence||0)*100) + '%',
                 x0-m, Math.max(14, y0-m-6));
  }
}
async function mkpass(){
  const p = document.getElementById('p-plate').value;
  if(!p){ alert('Номер ТС обязателен'); return; }
  const r = await fetch('/api/pass', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({plate:p, driver:document.getElementById('p-driver').value,
      org:document.getElementById('p-org').value, phone:document.getElementById('p-phone').value,
      hours:parseFloat(document.getElementById('p-hours').value)||24,
      taxi:document.getElementById('p-taxi').checked})});
  const j = await r.json();
  const el = document.getElementById('pass-out');
  if(j.detail){ el.textContent = 'Ошибка: '+j.detail; return; }
  el.innerHTML = 'Пропуск <b style="color:#ffd76a">'+j.pass_no+'</b> для '+j.plate+': <a href="/api/pass/'+j.pass_no+'.png" target="_blank">карточка</a>';
}
async function sheetpass(){
  // печать: все активные пропуски листа пока недоступны списком — выводим карточку последней
  const t = document.getElementById('pass-out').textContent.match(/KPP-\d{4}-\d{4}/);
  if(!t){ alert('Сначала сделайте пропуск'); return; }
  window.open('/api/pass/'+t[0]+'.png','_blank');
}
async function refresh(){
  try {
    const r = await fetch('/api/state'); const j = await r.json();
    document.getElementById('mode').innerHTML =
      (j.dry_run ? '<span class="dry">DRY-RUN</span> ' : '') +
      (j.auto_open ? '<span class="auto">AUTO</span>' : '<span class="manual">РУЧНОЙ</span>');
    for (const cp of ['entry','exit']){
      const s = j.checkpoints[cp] || {};
      const el = document.getElementById('st-'+cp);
      el.dataset.s = JSON.stringify(s);
      const cap = s.last_captured;
      document.getElementById('plate-'+cp).textContent =
        cap ? cap.plate + ' (' + cap.country + ')' : (s.pending_plate || '—');
      el.textContent = 'состояние: ' + (s.state||'?') +
        (s.open_for_s ? ' · открыт ' + Math.round(s.open_for_s) + 'с' : '') +
        (s.pending_plate ? '\\nожидает: ' + s.pending_plate : '');
      drawRect(cp);
    }
    const vr = await fetch('/api/visits'); const vj = await vr.json();
    const tb = document.getElementById('visits');
    while (tb.rows.length > 1) tb.deleteRow(-1);
    for (const v of vj){
      const tr = document.createElement('tr');
      tr.innerHTML = '<td>'+v.plate+'</td><td>'+v.entry_ts+'</td><td>'+(v.exit_ts||'—')+
        '</td><td>'+v.duration+'</td><td>'+v.source+'</td><td><span class="tag">'+v.status+'</span></td>';
      tb.appendChild(tr);
    }
  } catch(e){ console.error(e); }
}
setInterval(refresh, 2000); refresh();
</script></body></html>"""


def _fmt_dur(s: float) -> str:
    if s <= 0:
        return "—"
    h, rem = divmod(int(s), 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}ч{m}м"
    if m:
        return f"{m}м"
    return f"{sec}с"


def make_app(app: AppState) -> FastAPI:
    api = FastAPI(title="KPP control")
    api.state.app = app

    @api.get("/", response_class=HTMLResponse,
             dependencies=[Depends(_check_auth)])
    def index():
        return HTML

    @api.get("/cam/{name}/stream", dependencies=[Depends(_check_auth)])
    def cam_stream(name: str):
        src: Optional[FrameSource] = app.cams.get(name)
        if src is None:
            raise HTTPException(404, "no such camera")

        def gen():
            while True:
                _, data = src.latest()
                if data:
                    yield (b"--frame\r\nContent-Type: image/jpeg\r\n\r\n"
                           + data + b"\r\n")
                time.sleep(0.2)

        return StreamingResponse(
            gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @api.post("/api/mock/plate", dependencies=[Depends(_check_auth)])
    async def mock_plate(cp: str, req: MockPlateReq):
        from .plate import make_result
        if cp not in app.engine.cfgs:
            raise HTTPException(404, "unknown checkpoint")
        st = app.engine._st[cp]  # noqa: SLF001 — dev-эндпоинт
        st["last_captured"] = make_result(req.plate, req.confidence,
                                          rect=(200, 140, 440, 190))
        st["last_plate_ts"] = time.time()
        return {"ok": True}

    @api.post("/api/{cp}/{kind}", dependencies=[Depends(_check_auth)])
    async def manual(cp: str, kind: str, req: OpenReq):
        if kind == "open":
            res = app.engine.manual_open(cp, actor="ui", plate=req.plate or None,
                                         reason=req.reason)
        elif kind == "close":
            res = app.engine.manual_close(cp, actor="ui")
        else:
            raise HTTPException(404, "kind must be open|close")
        return {"ok": res != "noop", "result": res}

    @api.post("/api/pass", dependencies=[Depends(_check_auth)])
    async def create_pass(req: PassReq):
        import time as _t
        from .passes import PassInput, make_pass
        try:
            out = make_pass(app.repo, PassInput(
                org=req.org, driver=req.driver, plate=req.plate,
                phone=req.phone, taxi=req.taxi,
                valid_until=_t.time() + req.hours * 3600),
                now=_t.time(), actor="ui")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"pass_no": out["pass_no"], "plate": out["plate"],
                "valid_until": out["valid_until"]}

    @api.get("/api/pass/{pass_no}.png", dependencies=[Depends(_check_auth)])
    def pass_png(pass_no: str):
        # карточка на лету (данные из KPP_CARS по PASS_NO)
        import io
        import base64
        from .passes import PassInput, render_card
        import time as _t
        car = None
        for c in app.repo.all_cars():
            if c.passport_no == pass_no:
                car = c
                break
        if car is None:
            raise HTTPException(404, "неизвестный пропуск")
        inp = PassInput(org="Гость", driver=car.driver, plate=car.plate,
                        valid_until=car.valid_until,
                        taxi="Такси" in (car.notes or ""))
        png = render_card(pass_no, inp, _t.time())
        return Response(content=png, media_type="image/png")

    @api.get("/api/state", dependencies=[Depends(_check_auth)])
    def state():
        return {
            "dry_run": app.dry_run,
            "auto_open": app.engine.auto_open,
            "checkpoints": app.engine.status(),
        }

    @api.get("/api/visits", dependencies=[Depends(_check_auth)])
    def visits():
        out = []
        for v in app.repo.recent_visits(30):
            out.append({
                "plate": v.plate,
                "entry_ts": time.strftime("%d.%m %H:%M", time.localtime(v.entry_ts)),
                "exit_ts": (time.strftime("%d.%m %H:%M", time.localtime(v.exit_ts))
                            if v.exit_ts else None),
                "duration": (_fmt_dur(v.duration_s) if v.exit_ts else "…"),
                "source": v.source,
                "status": v.status,
            })
        return out

    return api

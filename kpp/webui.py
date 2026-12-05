# -*- coding: utf-8 -*-
"""Web UI КПП (FastAPI): камеры, кнопки, пропуска, база, проезды.

Аутентификация: HTTP Basic. Поток камер — от mediamtx :8554 (сторонний
сервис; ONVIF не используется).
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
from .plate import normalize_plate


class AppState:
    def __init__(self, engine: EventEngine, repo: Repo,
                 cams: dict[str, FrameSource],
                 user: str, password: str, dry_run: bool,
                 di_device=None, di_count: int = 4,
                 media_dirs: Optional[list[str]] = None):
        self.engine = engine
        self.repo = repo
        self.cams = cams
        self.user = user
        self.password = password
        self.dry_run = dry_run
        self.di_device = di_device      # ModbusDevice | None (read-only FC2)
        self.di_count = di_count
        self.media_dirs = media_dirs or []   # каталоги снапов/кропов


DI_LABELS = {
    0: "въезд · датчик 1",
    1: "въезд · датчик 2",
    2: "выезд · датчик 1",
    3: "выезд · датчик 2",
}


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


class CarReq(BaseModel):
    plate: str
    driver: str = ""
    org: str = ""
    pass_no: str = ""
    region: str = "RU"
    allowed: bool = True
    notes: str = ""
    valid_until: float = 0.0


HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<title>КПП — управление</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
 body{font-family:system-ui,sans-serif;background:#10141a;color:#e8edf4;margin:0;padding:16px}
 h1{font-size:1.2rem;margin:0 0 12px}
 .tabs{display:flex;gap:8px;margin-bottom:14px}
 .tab{background:#1a212c;color:#8fa1b8;border:1px solid #2a3547;border-radius:8px;
      padding:9px 16px;font-size:14px;cursor:pointer}
 .tab.on{background:#243447;color:#fff}
 .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(400px,1fr));gap:14px}
 .card{background:#1a212c;border:1px solid #2a3547;border-radius:10px;padding:12px}
 .cam{position:relative;display:block;border-radius:8px;overflow:hidden;background:#000}
 .cam img{width:100%;height:auto;display:block}
 .cam canvas{position:absolute;left:0;top:0;width:100%;height:100%;pointer-events:none}
 .btns{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;align-items:center}
 button{border:0;border-radius:8px;padding:10px 14px;font-size:14px;cursor:pointer;color:#fff}
 .open{background:#1f7a3d}.close{background:#a33}.st{background:#334}
 .plate{font-size:1.15rem;letter-spacing:2px;font-weight:700;color:#ffd76a}
 .st-line{color:#8fa1b8;font-size:12px;margin-top:6px;white-space:pre-line}
 table{width:100%;border-collapse:collapse;font-size:13px}
 td,th{border-bottom:1px solid #2a3547;padding:5px 6px;text-align:left}
 .tag{padding:1px 7px;border-radius:8px;font-size:11px;background:#243447}
.auto{background:#1f7a3d}.manual{background:#4a3b12;color:#ffd76a}
 .lamp{display:inline-block;width:22px;height:22px;border-radius:50%;vertical-align:middle}
 .lamp-on{background:#37e06b;box-shadow:0 0 12px #37e06b}
 .lamp-off{background:#4a2222;box-shadow:inset 0 0 0 2px #2a3547}
 .lamp-txt{font-weight:600;margin-left:8px}
 .di-row td{padding:8px}
 .dry{background:#3d2c14;color:#ffce7a}
 input[type=text],input[type=number],input[type=datetime-local],select{
   padding:8px;border-radius:8px;border:0;background:#0d1117;color:#fff;font-size:14px}
 .hidden{display:none}
 .row-edit{background:#141b25}
 .ok{color:#7fd79a}.bad{color:#ff8f8f}
 a{color:#7fb4ff}
</style></head><body>
<h1>КПП — шлагбаумы <span id="mode"></span></h1>
<div class="tabs">
 <div class="tab on" onclick="showTab(0)">Камеры</div>
 <div class="tab" onclick="showTab(1)">База</div>
 <div class="tab" onclick="showTab(2)">Проезды</div>
 <div class="tab" onclick="showTab(3)">DI</div>
</div>

<div id="tab0">
<div class="grid">
 <div class="card">
   <div class="cam"><img id="cam-entry" src="/cam/entry/stream" alt="въезд">
   <canvas id="ov-entry"></canvas></div>
   <div class="st-line" id="st-entry"></div>
   <div class="btns">
     <button class="open" onclick="act('entry','open')">Открыть въезд</button>
     <button class="close" onclick="act('entry','close')">Закрыть въезд</button>
   </div>
 </div>
 <div class="card">
   <div class="cam"><img id="cam-exit" src="/cam/exit/stream" alt="выезд">
   <canvas id="ov-exit"></canvas></div>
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
   <button class="st" onclick="sheetpass()">Печать</button>
 </div>
 <div id="pass-out" style="margin-top:8px;color:#8fa1b8"></div>
</div>
</div>

<div id="tab1" class="hidden">
<div class="card">
 <div class="btns" style="margin-top:0">
   <input id="car-search" type="text" placeholder="Поиск по номеру/ФИО" oninput="loadCars()">
   <button class="open" onclick="showCarForm()">+ Добавить машину</button>
   <span id="cars-count" style="color:#8fa1b8"></span>
 </div>
 <div id="car-form" class="hidden" style="margin-top:10px;background:#141b25;border-radius:8px;padding:10px">
   <div class="btns" style="margin-top:0">
     <input id="c-plate" type="text" placeholder="Номер ТС *" style="width:130px">
     <input id="c-driver" type="text" placeholder="ФИО водителя">
     <input id="c-org" type="text" placeholder="Организация">
     <input id="c-pass" type="text" placeholder="№ пропуска" style="width:120px">
   </div>
   <div class="btns">
     <input id="c-notes" type="text" placeholder="Заметки (тел., и т.д.)">
     <input id="c-until" type="datetime-local">
     <label><input type="checkbox" id="c-allowed" checked> допуск</label>
     <button class="open" onclick="saveCar()">Сохранить</button>
     <button class="st" onclick="hideCarForm()">Отмена</button>
   </div>
 </div>
 <table id="cars" style="margin-top:10px">
  <tr><th>Номер</th><th>Водитель</th><th>Организация</th><th>Пропуск</th><th>Срок</th><th>Допуск</th><th>Заметки</th><th></th></tr>
 </table>
</div>
</div>

<div id="tab2" class="hidden">
<div class="card">
 <h3 style="margin:0 0 8px">Последние проезды (наши данные)</h3>
 <table id="crossings">
  <tr><th>Время</th><th>КПП</th><th>Номер</th><th>Кадр номера</th><th>Conf</th><th>В базе</th><th>Водитель</th><th>Источник</th></tr>
 </table>
</div>
<div class="card" style="margin-top:14px">
 <h3 style="margin:0 0 8px">Последние пребывания</h3>
 <table id="visits"><tr><th>Номер</th><th>Въезд</th><th>Выезд</th><th>Время на площадке</th><th>Источник</th><th>Статус</th></tr></table>
</div>
</div>

<div id="tab3" class="hidden">
<div class="card">
 <h3 style="margin:0 0 4px">Датчики DI0–DI3 (контроллер .58, Modbus FC2)</h3>
 <div id="di-status" style="color:#8fa1b8;font-size:12px;margin-bottom:10px">…</div>
 <table id="di-table">
  <tr><th>Лампочка</th><th>Вход</th><th>Назначение</th><th>Состояние</th></tr>
  <tr class="di-row"><td><span id="di-lamp-0" class="lamp lamp-off"></span></td><td>DI0</td><td>въезд · датчик 1</td><td id="di-lbl-0" class="lamp-txt bad">…</td></tr>
  <tr class="di-row"><td><span id="di-lamp-1" class="lamp lamp-off"></span></td><td>DI1</td><td>въезд · датчик 2</td><td id="di-lbl-1" class="lamp-txt bad">…</td></tr>
  <tr class="di-row"><td><span id="di-lamp-2" class="lamp lamp-off"></span></td><td>DI2</td><td>выезд · датчик 1</td><td id="di-lbl-2" class="lamp-txt bad">…</td></tr>
  <tr class="di-row"><td><span id="di-lamp-3" class="lamp lamp-off"></span></td><td>DI3</td><td>выезд · датчик 2</td><td id="di-lbl-3" class="lamp-txt bad">…</td></tr>
 </table>
</div>
<div class="card" style="margin-top:14px">
 <h3 style="margin:0 0 8px">История замыканий/размыканий DI0–DI3 (последние 300)</h3>
 <table id="di-history">
  <tr><th>Время</th><th>Вход</th><th>Событие</th></tr>
 </table>
</div>
</div>

<script>
function showTab(n){
  document.querySelectorAll('.tabs .tab').forEach((t,i)=>t.classList.toggle('on', i===n));
  for(let i=0;i<4;i++) document.getElementById('tab'+i).classList.toggle('hidden', i!==n);
  if(n===3) loadDi();
}
async function act(cp, kind){
  const r = await fetch('/api/'+cp+'/'+kind, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({plate:'', reason: kind})});
  const j = await r.json();
  if(j.error) alert(j.error);
  refresh();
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
  loadCars();
}
function sheetpass(){
  const t = document.getElementById('pass-out').textContent.match(/KPP-\\d{4}-\\d{4}/);
  if(!t){ alert('Сначала сделайте пропуск'); return; }
  window.open('/api/pass/'+t[0]+'.png','_blank');
}

let editingPlate = null;
function showCarForm(plate, vals){
  editingPlate = plate || null;
  const f = document.getElementById('car-form');
  f.classList.remove('hidden');
  const v = vals || {};
  document.getElementById('c-plate').value = plate || '';
  document.getElementById('c-plate').disabled = !!plate;
  document.getElementById('c-driver').value = v.driver||'';
  document.getElementById('c-org').value = v.org||'';
  document.getElementById('c-pass').value = v.pass_no||'';
  document.getElementById('c-notes').value = v.notes||'';
  document.getElementById('c-allowed').checked = v.allowed!==false;
  const u = v.valid_until ? new Date(v.valid_until*1000) : null;
  document.getElementById('c-until').value = u ? u.toISOString().slice(0,16) : '';
}
function hideCarForm(){ document.getElementById('car-form').classList.add('hidden'); editingPlate=null; }
async function saveCar(){
  const body = {
    plate: document.getElementById('c-plate').value.trim(),
    driver: document.getElementById('c-driver').value.trim(),
    org: document.getElementById('c-org').value.trim(),
    pass_no: document.getElementById('c-pass').value.trim(),
    notes: document.getElementById('c-notes').value.trim(),
    allowed: document.getElementById('c-allowed').checked
  };
  const u = document.getElementById('c-until').value;
  if(u) body.valid_until = new Date(u).getTime()/1000;
  if(!body.plate){ alert('Номер обязателен'); return; }
  const r = await fetch('/api/car', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)});
  const j = await r.json();
  if(j.detail){ alert(j.detail); return; }
  hideCarForm(); loadCars();
}
async function delCar(plate){
  if(!confirm('Удалить '+plate+'?')) return;
  await fetch('/api/car?plate='+encodeURIComponent(plate), {method:'DELETE'});
  loadCars();
}
async function loadCars(){
  const q = document.getElementById('car-search').value.trim().toUpperCase();
  const r = await fetch('/api/cars'); const arr = await r.json();
  const tb = document.getElementById('cars');
  while (tb.rows.length > 1) tb.deleteRow(-1);
  let n = 0;
  for (const c of arr){
    const hay = (c.plate+' '+(c.driver||'')+' '+(c.org||'')).toUpperCase();
    if(q && !hay.includes(q)) continue;
    n++;
    const tr = document.createElement('tr');
    tr.innerHTML = '<td>'+c.plate+'</td><td>'+esc(c.driver||'')+'</td><td>'+esc(c.org||'')+
      '</td><td>'+esc(c.pass_no||'')+'</td><td>'+(c.valid_until?new Date(c.valid_until*1000).toLocaleDateString('ru'):'—')+
      '</td><td class="'+(c.allowed?'ok':'bad')+'">'+(c.allowed?'да':'нет')+'</td><td>'+esc(c.notes||'')+
      '</td><td><button class="st" onclick=\\"editCar(\\''+c.plate+'\\')\\">изм</button> '+
      '<button class="close" onclick=\\"delCar(\\''+c.plate+'\\')\\">удал</button></td>';
    tb.appendChild(tr);
  }
  document.getElementById('cars-count').textContent = 'машин: '+n;
  window._cars = arr;
}
function esc(s){ return (s||'').replace(/[&<>"]/g, m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[m])); }
function editCar(plate){
  const c = (window._cars||[]).find(x=>x.plate===plate);
  if(c) showCarForm(plate, c);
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
      el.textContent = 'состояние: ' + (s.state||'?') +
        (s.open_for_s ? ' · открыт ' + Math.round(s.open_for_s) + 'с' : '');
    }
  } catch(e){ console.error(e); }
}
async function loadTraffic(){
  try{
    const cr = await fetch('/api/crossings'); const cj = await cr.json();
    const tb = document.getElementById('crossings');
    while (tb.rows.length > 1) tb.deleteRow(-1);
    for (const c of cj.slice(0, 100)){
      const tr = document.createElement('tr');
      const plateCell = (c.plate ? '<b>'+c.plate+'</b>' +
        (c.ok ? '' : ' <span class="tag bad" title="не соответствует формату или низкий conf">недочит</span>')
        : '—') +
        (c.driver ? '<div class="small" style="color:#8aa">'+c.driver+'</div>' : '');
      let img = '—';
      if (c.plateimg){
        const fn = c.plateimg.split('/').slice(-2).join('/');
        img = '<img src="/media/'+fn+'" style="max-height:26px;cursor:pointer" '
          + 'onclick="openSnap(this)" title="открыть">';
      } else if (c.frame){
        const fn = c.frame.split('/').slice(-2).join('/');
        img = '<img src="/media/'+fn+'" style="max-height:26px;cursor:pointer" '
          + 'onclick="openSnap(this)" title="кадр">';
      }
      tr.innerHTML = '<td>'+new Date(c.ts*1000).toLocaleString('ru')+'</td><td>'+c.cp+
        '</td><td>'+plateCell+'</td><td>'+img+'</td><td>'+(c.conf?Math.round(c.conf*100)+'%':'—')+
        '</td><td class="'+(c.in_db?'ok':'bad')+'">'+(c.in_db?'да':'нет')+'</td><td>'+(c.driver||'—')+'</td><td>'+c.source+'</td>';
      tb.appendChild(tr);
    }
    window.openSnap = function(im){ window.open(im.src, '_blank'); };
    const vr = await fetch('/api/visits'); const vj = await vr.json();
    const tv = document.getElementById('visits');
    while (tv.rows.length > 1) tv.deleteRow(-1);
    for (const v of vj){
      const tr = document.createElement('tr');
      tr.innerHTML = '<td>'+v.plate+'</td><td>'+v.entry_ts+'</td><td>'+(v.exit_ts||'—')+
        '</td><td>'+v.duration+'</td><td>'+v.source+'</td><td><span class="tag">'+v.status+'</span></td>';
      tv.appendChild(tr);
    }
  }catch(e){ console.error(e); }
}
async function loadDi(){
  try {
    const r = await fetch('/api/di'); const j = await r.json();
    for (let i=0;i<4;i++){
      const el = document.getElementById('di-lamp-'+i);
      const lbl = document.getElementById('di-lbl-'+i);
      const on = j.ok && j.bits && j.bits[i];
      el.className = 'lamp ' + (on ? 'lamp-on' : 'lamp-off');
      if (j.ok){
        lbl.textContent = on ? 'замкнуто' : 'разомкнуто';
        lbl.className = 'lamp-txt ' + (on ? 'ok' : 'bad');
      } else { lbl.textContent = 'нет ответа'; lbl.className = 'lamp-txt bad'; }
    }
    const st = document.getElementById('di-status');
    st.textContent = j.ok ? ('опрос OK · ' + new Date().toLocaleTimeString('ru')) : 'нет ответа от контроллера .58';
    st.className = j.ok ? 'ok' : 'bad';
    const hr = await fetch('/api/di/history'); const hj = await hr.json();
    const tb = document.getElementById('di-history');
    while (tb.rows.length > 1) tb.deleteRow(-1);
    for (const e of hj.slice(0, 300)){
      const tr = document.createElement('tr');
      tr.innerHTML = '<td>' + new Date(e.ts*1000).toLocaleString('ru') + '</td><td>DI' + e.di +
        '</td><td class="' + (e.state ? 'ok' : 'bad') + '">' +
        (e.state ? 'замкнуто' : 'разомкнуто') + '</td>';
      tb.appendChild(tr);
    }
  } catch(e){ console.error(e); }
}
setInterval(refresh, 2000); refresh();
loadCars(); loadTraffic(); setInterval(loadTraffic, 15000);
setInterval(() => { if (!document.getElementById('tab3').classList.contains('hidden')) loadDi(); }, 2000);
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
        if cp not in app.engine.cfgs:
            raise HTTPException(404, "unknown checkpoint")
        if kind == "open":
            res = app.engine.manual_open(cp, actor="ui", plate=req.plate or None,
                                         reason=req.reason)
        elif kind == "close":
            res = app.engine.manual_close(cp, actor="ui")
        else:
            raise HTTPException(404, "kind must be open|close")
        return {"ok": res != "noop", "result": res}

    # ---- база машин ----
    def _car_dict(c) -> dict:
        return {
            "plate": c.plate, "driver": c.driver, "org": c.car_model,
            "pass_no": c.passport_no, "region": c.region,
            "allowed": c.allowed, "notes": c.notes,
            "valid_until": c.valid_until,
        }

    @api.get("/api/cars", dependencies=[Depends(_check_auth)])
    def cars():
        return [_car_dict(c) for c in app.repo.all_cars()]

    @api.post("/api/car", dependencies=[Depends(_check_auth)])
    async def save_car(req: CarReq):
        plate = normalize_plate(req.plate)
        if not plate:
            raise HTTPException(400, "номер ТС обязателен")
        car = app.repo.upsert_car(
            plate, driver=req.driver, car_model=req.org,
            passport_no=req.pass_no, region=req.region,
            allowed=req.allowed, notes=req.notes, valid_until=req.valid_until)
        app.repo.add_event("car_saved", actor="ui", plate=plate,
                           detail="изменена в UI")
        return _car_dict(car)

    @api.delete("/api/car", dependencies=[Depends(_check_auth)])
    def del_car(plate: str):
        p = normalize_plate(plate)
        if not app.repo.delete_car(p):
            raise HTTPException(404, "машина не найдена")
        app.repo.add_event("car_deleted", actor="ui", plate=p, detail="удалена в UI")
        return {"ok": True}

    # ---- проезды (наши данные) ----
    @api.get("/api/crossings", dependencies=[Depends(_check_auth)])
    def crossings():
        now = time.time()
        rows = app.repo.query_crossings(now - 7 * 86400, now, limit=300)
        out = []
        for c in reversed(rows):
            # качество: RU-формат + conf >= 0.6 -> ок; иначе пометка "недочит"
            kind = ""
            try:
                from .plate import classify
                kind = classify(c.plate)
            except Exception:
                pass
            out.append({
                "ts": c.ts, "cp": c.cp, "plate": c.plate, "conf": c.conf,
                "in_db": c.in_db, "driver": c.driver, "source": c.source,
                "kind": kind, "frame": c.frame, "plateimg": c.plateimg,
                "ok": kind in ("RU", "KZ", "BY", "EU") and c.conf >= 0.6})
        return out

    @api.get("/media/{filename:path}", dependencies=[Depends(_check_auth)])
    def media(filename: str):
        """Снапы и кропы номеров (только каталоги из AppState.media_dirs)."""
        import os.path as _p
        from starlette.responses import FileResponse
        for d in app.media_dirs:
            d = _p.realpath(d)
            full = _p.realpath(_p.join(d, filename))
            if full.startswith(d + _p.sep) and _p.isfile(full):
                return FileResponse(full)
        raise HTTPException(404, "not found")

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
        import time as _t
        from .passes import PassInput, render_card
        car = None
        for c in app.repo.all_cars():
            if c.passport_no == pass_no:
                car = c
                break
        if car is None:
            raise HTTPException(404, "неизвестный пропуск")
        inp = PassInput(org=car.car_model or "Гость", driver=car.driver,
                        plate=car.plate, valid_until=car.valid_until,
                        taxi="Такси" in (car.notes or ""))
        png = render_card(pass_no, inp, _t.time())
        return Response(content=png, media_type="image/png")

    @api.get("/api/di", dependencies=[Depends(_check_auth)])
    def di_now():
        """Текущее состояние DI0-3 (живой read-only FC2 с .58)."""
        bits = [0, 0, 0, 0]
        ok = False
        if app.di_device is not None:
            try:
                raw = app.di_device.read_bits(2, 0, app.di_count)
                if raw:
                    ok = True
                    for i in range(app.di_count):
                        bits[i] = raw[i] if i < len(raw) else 0
            except Exception as e:  # noqa: BLE001
                bits = [0, 0, 0, 0]
        return {"ok": ok, "bits": bits}

    @api.get("/api/di/history", dependencies=[Depends(_check_auth)])
    def di_history(limit: int = 300):
        limit = max(1, min(int(limit), 1000))
        out = []
        for e in app.repo.recent_di_events(limit):
            out.append({"ts": e.ts, "di": e.di, "state": e.state})
        return out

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

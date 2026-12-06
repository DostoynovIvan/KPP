# -*- coding: utf-8 -*-
"""Web UI КПП (FastAPI): камеры, кнопки, пропуска, база, проезды.

Аутентификация: HTTP Basic. Поток камер — от mediamtx :8554 (сторонний
сервис; ONVIF не используется).
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
import uuid
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from pydantic import BaseModel

from .cameras import FrameSource
from .config_schema import changed_paths, validate_config
from .db import Repo
from .events import CPCfg, EventEngine
from .plate import normalize_plate

MASK = "••••"
SECRET_PATHS = ("ui.pass", "repo.password")
# рестарт-маркировка (design §2): что применять hot, а что — после рестарта
RESTART_ANPR_WEB = "anpr-web.service (заказчик: .env + рестарт)"
RESTART_ANPR_FEED = "anpr-feed.service (сервис)"
RESTART_KPP = "kpp.service"
RESTART_KPP_SHADOW = "kpp.service + kpp-shadow.service"
HOT_CP_KEYS = {"dedupe_s", "capture_ttl_s", "max_open_s", "auto_open",
               # фаза 4: логика проезда — hot (engine.reload_cfgs)
               "open_on", "stray_after", "second_before",
               "exit_without_entry", "entry_no_plate", "cooldown_s"}


def classify_restart(old: dict, new: dict) -> list[str]:
    """Изменённые ключи -> список нужных рестартов (hot-ключи отфильтрованы)."""
    units: list[str] = []
    for path in changed_paths(old, new):
        parts = path.split(".")
        if path == "anpr.feed.decimate":
            continue  # hot (feed перечитывает)
        if parts[0] == "cameras" and len(parts) >= 3 and parts[1] == "osd_mask":
            continue  # hot
        if parts[0] == "checkpoints" and len(parts) >= 3 and parts[2] in HOT_CP_KEYS:
            continue  # hot (engine.reload_cfgs)
        if parts[0] == "shadow":
            continue  # hot (kpp-shadow перечитывает config)
        if parts[0] == "anpr":
            u = (RESTART_ANPR_WEB if len(parts) > 1 and parts[1] in
                 ("formats", "detector_conf_threshold") else RESTART_ANPR_FEED)
        elif parts[0] in ("modbus", "repo"):
            u = RESTART_KPP_SHADOW
        else:
            u = RESTART_KPP
        if u not in units:
            units.append(u)
    return units


class AppState:
    def __init__(self, engine: EventEngine, repo: Repo,
                 cams: dict[str, FrameSource],
                 user: str, password: str, dry_run: bool,
                 di_device=None, di_count: int = 4,
                 media_dirs: Optional[list[str]] = None,
                 cfg_path: Optional[str] = None, config: Optional[dict] = None):
        self.engine = engine
        self.repo = repo
        self.cams = cams
        self.user = user
        self.password = password
        self.dry_run = dry_run
        self.di_device = di_device      # ModbusDevice | None (read-only FC2)
        self.di_count = di_count
        self.media_dirs = media_dirs or []   # каталоги снапов/кропов
        # --- config v2 (фаза 3)
        self.cfg_path = cfg_path
        self._cfg = json.loads(json.dumps(config or {}))
        self._cfg_lock = threading.Lock()
        self.watcher = None            # ConfigWatcher (ставит main.py)
        self.di_poller = None          # DIPoller (ставит main.py; hot-rebuild)
        self.restart_token = uuid.uuid4().hex
        self.last_save = None          # {ts, actor, paths}

    # ------------------------------------------------------------- config API
    def current_config(self) -> dict:
        with self._cfg_lock:
            return json.loads(json.dumps(self._cfg))

    def _set_cfg(self, cfg: dict):
        with self._cfg_lock:
            self._cfg = json.loads(json.dumps(cfg))

    def on_config_reload(self, cfg: dict):
        """Hot-apply (из ConfigWatcher и из POST /api/config).

        Применяет только hot-секции; restart-значимые — в статус/UI.
        Точка атомарной замены: engine.reload_cfgs (состояние cp сохраняется).
        """
        ui = cfg.get("ui", {})
        mb = cfg.get("modbus", {})
        auto_global = cfg.get("auto_open", self.engine.auto_open)
        new_cfgs = {}
        for name, c in cfg.get("checkpoints", {}).items():
            new_cfgs[name] = CPCfg(
                name=name, kind=c["kind"], open_relay=c["open_relay"],
                close_relay=c["close_relay"], di_before=c["di_before"],
                di_after=c["di_after"], max_open_s=c.get("max_open_s", 120.0),
                dedupe_s=c.get("dedupe_s", 2.0),
                capture_ttl_s=c.get("capture_ttl_s", 30.0),
                auto_open=bool(c.get("auto_open", auto_global)),
                open_on=c.get("open_on", "plate"),
                stray_after=c.get("stray_after", "alarm"),
                second_before=c.get("second_before", "ignore"),
                exit_without_entry=c.get("exit_without_entry", "alarm"),
                entry_no_plate=c.get("entry_no_plate", "log"),
                cooldown_s=float(c.get("cooldown_s", 5.0)))
        sh = cfg.get("shadow", {})
        csrc = sh.get("crossings_source", "shadow") if isinstance(sh, dict) else "shadow"
        if new_cfgs:
            self.engine.reload_cfgs(new_cfgs,
                                    auto_open=auto_global if "auto_open" in cfg
                                    else None,
                                    crossings_source=csrc if "shadow" in cfg
                                    else None)
        # DIPoller: мапа di→(cp,role) из нового config (hot, без рестарта)
        if self.di_poller is not None:
            try:
                self.di_poller.rebuild()
            except Exception:  # noqa: BLE001
                pass
        # UI-креды (hot; при смене — новая сессия авторизации)
        if isinstance(ui, dict):
            if ui.get("user"):
                self.user = ui["user"]
            if ui.get("pass"):
                self.password = ui["pass"]
            if "port" in ui:
                pass  # ui.port — restart (uvicorn) — только маркировка
        if isinstance(mb, dict) and "di_count" in mb:
            self.di_count = int(mb["di_count"])
        self._set_cfg(cfg)
        self.repo.add_event("cfg_reload", actor="watch",
                            detail="hot-секции применены (engine/ui)")

    def config_view(self) -> dict:
        """GET /api/config: маски на секретах, ничего лишнего."""
        cfg = self.current_config()
        out = json.loads(json.dumps(cfg))
        for path in SECRET_PATHS:
            sec = out
            parts = path.split(".")
            try:
                for p in parts[:-1]:
                    sec = sec[p]
                if sec.get(parts[-1]):
                    sec[parts[-1]] = MASK
            except (KeyError, TypeError):
                pass
        st = None
        if self.cfg_path and os.path.exists(self.cfg_path):
            st = os.stat(self.cfg_path)
        return {
            "config": out,
            "schema": cfg.get("schema"),
            "mtime": st.st_mtime if st else None,
            "restart_token": self.restart_token,
            "watch": self.watcher.status() if self.watcher else None,
            "last_save": self.last_save,
        }

    def apply_config(self, body: dict) -> tuple[bool, list[str], dict]:
        """POST /api/config: validate -> 400 (диск не меняется) | запись+
        аудит+hot-apply. Секреты: пустое/"••••" = не менять."""
        if not isinstance(body, dict):
            return False, ["config: объект"], {}
        current = self.current_config()
        # восстановление секретов (write-only)
        for path in SECRET_PATHS:
            parts = path.split(".")
            b_sec, c_sec = body, current
            for p in parts[:-1]:
                b_sec = b_sec.get(p) if isinstance(b_sec, dict) else None
                c_sec = c_sec.get(p) if isinstance(c_sec, dict) else None
                if not isinstance(b_sec, dict):
                    break
            else:
                v = b_sec.get(parts[-1]) if isinstance(b_sec, dict) else None
                if isinstance(v, str) and (v == "" or v == MASK):
                    old_v = c_sec.get(parts[-1]) if isinstance(c_sec, dict) else None
                    if old_v:
                        b_sec[parts[-1]] = old_v
        ok, errors = validate_config(body)
        if not ok:
            return False, errors, {}   # диск НЕ изменялся
        if not self.cfg_path:
            return False, ["config: путь не задан (cfg_path)"], {}
        old_disk = self.current_config()
        ts = int(time.time())
        bak = f"{self.cfg_path}.bak-{ts}"
        try:
            if os.path.exists(self.cfg_path):
                import shutil
                shutil.copy2(self.cfg_path, bak)
            mode = os.stat(self.cfg_path).st_mode if os.path.exists(self.cfg_path) else 0o600
            tmp = f"{self.cfg_path}.tmp-{ts}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(body, f, ensure_ascii=False, indent=1)
                f.write("\n")
            os.chmod(tmp, mode & 0o777 or 0o600)
            os.replace(tmp, self.cfg_path)
        except OSError as e:
            return False, [f"config: запись: {type(e).__name__}"], {}
        paths = changed_paths(old_disk, body)
        try:
            # ТОЛЬКО имена путей — значений в аудите нет
            self.repo.add_event("cfg_change", actor="ui",
                                detail=("sections: " + ", ".join(paths[:20]))
                                if paths else "no changes")
        except Exception:  # noqa: BLE001
            pass
        self.last_save = {"ts": ts, "actor": "ui", "paths": paths[:20]}
        restart_required = classify_restart(old_disk, body)
        self.on_config_reload(body)   # hot-секции (ошибка не критична — в статусе)
        return True, [], {"restart_required": restart_required, "backup": bak}

    def config_status(self) -> dict:
        cfg = self.current_config()
        st = None
        if self.cfg_path and os.path.exists(self.cfg_path):
            st = os.stat(self.cfg_path)
        return {
            "schema": cfg.get("schema"),
            "mtime": st.st_mtime if st else None,
            "restart_token": self.restart_token,
            "watch": self.watcher.status() if self.watcher else None,
            "last_save": self.last_save,
        }

    ALLOWED_RESTART_UNITS = ("kpp.service", "kpp-shadow.service")

    def do_restart(self, units: list[str]) -> tuple[bool, str, list[str]]:
        """Рестарт ТОЛЬКО kpp/kpp-shadow (anpr-web/anpr-feed — hands-off)."""
        sel = [u for u in units if u in self.ALLOWED_RESTART_UNITS]
        if not sel:
            return False, "нет разрешённых к рестарту сервисов", []
        try:
            # detached: процесс kpp может перезапустить сам себя
            subprocess.Popen(["systemctl", "--user", "restart", *sel],
                             start_new_session=True,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError as e:
            return False, f"systemctl: {type(e).__name__}", []
        try:
            self.repo.add_event("cfg_restart", actor="ui", detail="units: " + ", ".join(sel))
        except Exception:  # noqa: BLE001
            pass
        return True, "ok", sel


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
 <div class="tab" onclick="showTab(4)">Настройки</div>
 <div class="tab" onclick="showTab(5)">Аналитика</div>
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
  <tr class="di-row"><td><span id="di-lamp-0" class="lamp lamp-off"></span></td><td>DI0</td><td id="di-role-0">…</td><td id="di-lbl-0" class="lamp-txt bad">…</td></tr>
  <tr class="di-row"><td><span id="di-lamp-1" class="lamp lamp-off"></span></td><td>DI1</td><td id="di-role-1">…</td><td id="di-lbl-1" class="lamp-txt bad">…</td></tr>
  <tr class="di-row"><td><span id="di-lamp-2" class="lamp lamp-off"></span></td><td>DI2</td><td id="di-role-2">…</td><td id="di-lbl-2" class="lamp-txt bad">…</td></tr>
  <tr class="di-row"><td><span id="di-lamp-3" class="lamp lamp-off"></span></td><td>DI3</td><td id="di-role-3">…</td><td id="di-lbl-3" class="lamp-txt bad">…</td></tr>
 </table>
</div>
<div class="card" style="margin-top:14px">
 <h3 style="margin:0 0 8px">История замыканий/размыканий DI0–DI3 (последние 300)</h3>
 <table id="di-history">
  <tr><th>Время</th><th>Вход</th><th>Событие</th></tr>
 </table>
</div>
</div>

<div id="tab4" class="hidden">
<div id="cfg-banner" style="display:none;margin-bottom:10px;padding:8px 12px;border-radius:8px;background:#3d2c14;color:#ffce7a"></div>
<div class="card">
 <div class="btns" style="margin-top:0">
   <button class="open" onclick="saveCfg()">Сохранить</button>
   <button class="st" onclick="restartCfg()">Перезапустить сервисы</button>
   <span id="cfg-msg" style="color:#8fa1b8;font-size:13px;white-space:pre-line"></span>
 </div>
</div>
<div class="grid" style="margin-top:14px">
 <div class="card">
  <h3 style="margin:0 0 8px">Камеры</h3>
  <div id="cfg-cams"></div>
 </div>
 <div class="card">
  <h3 style="margin:0 0 8px">Modbus (контроллер .58)</h3>
  <div class="btns" style="margin-top:0">
   <label><input type="checkbox" data-path="modbus.enabled"> enabled</label>
   <span>host</span><input type="text" data-path="modbus.host" style="width:130px">
   <span>port</span><input type="number" data-path="modbus.port" style="width:70px">
   <span>unit</span><input type="number" data-path="modbus.unit" style="width:60px">
   <span>poll_s</span><input type="number" step="0.1" data-path="modbus.poll_s" style="width:70px">
   <span>pulse_ms</span><input type="number" data-path="modbus.pulse_ms" style="width:80px">
   <span>di_count</span><input type="number" data-path="modbus.di_count" style="width:60px" title="1..4 (DI4–5 — hands-off)">
  </div>
 </div>
 <div class="card">
  <h3 style="margin:0 0 4px">Логика проезда (чепки/DI-маппинг)</h3>
  <div style="font-size:12px;color:#8fa1b8;margin-bottom:6px">R/DI только 0–3 (R4–5, DI4–5 — hands-off, валидатор блокирует)</div>
  <table id="cfg-di-table"></table>
 </div>
 <div class="card">
  <h3 style="margin:0 0 8px">ANPR (anpr-pipeline)</h3>
  <div id="cfg-formats" style="margin-bottom:6px"></div>
  <div style="font-size:12px;color:#8fa1b8;margin-bottom:8px">Активация форматов — в .env (ANPR_PLATE_FORMATS) + рестарт anpr-web.service: решение заказчика. Здесь — запись в config (справка меню).</div>
  <div class="btns" style="margin-top:0">
   <span>det threshold</span><input type="number" step="0.05" data-path="anpr.detector_conf_threshold" style="width:80px">
   <span>decimate (1 из N)</span><input type="number" data-path="anpr.feed.decimate" style="width:60px">
  </div>
  <div class="btns">
   <input type="text" data-path="anpr.feed.ws_url" style="flex:1" title="ws_url">
   <input type="text" data-path="anpr.feed.view_url" style="flex:1" title="view_url">
  </div>
 </div>
 <div class="card">
  <h3 style="margin:0 0 8px">Тень / движение (kpp-shadow)</h3>
  <div class="btns" style="margin-top:0">
   <span>motion_thresh</span><input type="number" step="0.001" data-path="shadow.motion_thresh" style="width:90px">
   <span>motion_check_s</span><input type="number" data-path="shadow.motion_check_s" style="width:80px">
   <span>car_session_gap_s</span><input type="number" data-path="shadow.car_session_gap_s" style="width:90px">
   <span>lpr_dedup_s</span><input type="number" data-path="shadow.lpr_dedup_s" style="width:90px">
  </div>
  <div class="btns">
   <span>poll_s</span><input type="number" step="0.1" data-path="shadow.poll_s" style="width:70px">
   <span>max_snaps_day</span><input type="number" data-path="shadow.max_snaps_day" style="width:80px">
   <span>snap_width</span><input type="number" data-path="shadow.snap_width" style="width:80px">
   <span>lpr_scale</span><input type="number" step="0.1" data-path="shadow.lpr_scale" style="width:70px">
  </div>
  <div class="btns">
   <span>crossings_source (кто пишет KPP_CROSSINGS)</span>
   <select data-path="shadow.crossings_source"><option value="shadow">shadow (статус-кво)</option><option value="di">di (DI-контур, LIVE)</option><option value="both">both (сверка)</option></select>
   <label title="DI-контур kpp (edge → engine); LIVE-перевод — только после чек-листа PLAN.md §4"><input type="checkbox" data-path="di_poll"> di_poll (DI-контур)</label>
  </div>
 </div>
 <div class="card">
  <h3 style="margin:0 0 8px">Безопасность / сервисы</h3>
  <div class="btns" style="margin-top:0">
   <label><input type="checkbox" data-path="dry_run"> dry_run (без живых реле)</label>
   <label><input type="checkbox" data-path="dev_cams"> dev_cams (mock-камеры)</label>
  </div>
  <div class="btns">
   <span>UI-пользователь</span><input type="text" data-path="ui.user" style="width:100px">
   <span>UI-пароль (write-only, пусто = не менять)</span><input type="password" data-path="ui.pass" placeholder="••••" style="width:150px">
  </div>
  <div class="btns">
   <span>repo (Firebird)</span>
   <input type="text" data-path="repo.host" style="width:120px">
   <input type="number" data-path="repo.port" style="width:70px">
   <input type="text" data-path="repo.database" style="width:220px" title="database">
   <input type="text" data-path="repo.user" style="width:90px">
   <input type="password" data-path="repo.password" placeholder="••••" style="width:120px">
  </div>
 </div>
</div>
</div>

<div id="tab5" class="hidden">
 <div class="card">
  <h3 style="margin:0 0 8px">Аналитика (KPP_CROSSINGS / KPP_VISITS / KPP_CARS / KPP_EVENTS / KPP_DI_EVENTS)</h3>
  <div class="btns" style="margin-top:0">
   <span>Период</span>
   <select id="an-period"><option value="1">1 день</option><option value="7" selected>7 дней</option><option value="30">30 дней</option></select>
   <span>Камера</span>
   <select id="an-cp"><option value="all">обе</option><option value="entry">въезд</option><option value="exit">выезд</option></select>
   <span>База</span>
   <select id="an-indb"><option value="all">все</option><option value="known">известные</option><option value="unknown">неизвестные</option></select>
   <button onclick="loadAnalytics()" style="background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">Обновить</button>
   <span style="flex:1"></span>
   <span>Экспорт</span>
   <button onclick="anExport('xlsx')" style="background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">xlsx</button>
   <button onclick="anExport('csv')" style="background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">csv</button>
   <button onclick="anExport('pdf')" style="background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">pdf</button>
   <button onclick="anExport('docx')" style="background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">docx</button>
  </div>
  <div id="an-status" class="lamp-txt bad" style="margin-top:6px">…</div>
 </div>
 <div class="grid">
  <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">Проездов</div><div id="an-total" style="font-size:26px;font-weight:700">—</div></div>
  <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">В базе</div><div id="an-known" style="font-size:26px;font-weight:700">—</div></div>
  <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">На площадке сейчас</div><div id="an-occ" style="font-size:26px;font-weight:700">—</div></div>
  <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">Недочиты</div><div id="an-nopl" style="font-size:26px;font-weight:700">—</div></div>
 </div>
 <div class="grid">
  <div class="card"><h3 style="margin:0 0 6px">Проезды по часам (въезд/выезд)</h3><div id="an-chart-hour"></div></div>
  <div class="card"><h3 style="margin:0 0 6px">Проезды по дням</h3><div id="an-chart-day"></div></div>
 </div>
 <div class="grid">
  <div class="card"><h3 style="margin:0 0 6px">Топ номера</h3><table id="an-top"></table></div>
  <div class="card"><h3 style="margin:0 0 6px">Топ неизвестных (без пропуска)</h3><table id="an-unk"></table></div>
 </div>
 <div class="grid">
  <div class="card"><h3 style="margin:0 0 6px">Инциденты</h3><div id="an-inc-sum" style="font-size:13px;margin-bottom:6px"></div><table id="an-inc"></table></div>
  <div class="card"><h3 style="margin:0 0 6px">DI-диагностика</h3><table id="an-di"></table></div>
 </div>
</div>

<script>
function showTab(n){
  document.querySelectorAll('.tabs .tab').forEach((t,i)=>t.classList.toggle('on', i===n));
  for(let i=0;i<6;i++) document.getElementById('tab'+i).classList.toggle('hidden', i!==n);
  if(n===3) loadDi();
  if(n===4) loadCfg();
  if(n===5) loadAnalytics();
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
      const roleEl = document.getElementById('di-role-'+i);
      const on = j.ok && j.bits && j.bits[i];
      el.className = 'lamp ' + (on ? 'lamp-on' : 'lamp-off');
      if (j.ok){
        lbl.textContent = on ? 'замкнуто' : 'разомкнуто';
        lbl.className = 'lamp-txt ' + (on ? 'ok' : 'bad');
      } else { lbl.textContent = 'нет ответа'; lbl.className = 'lamp-txt bad'; }
      const role = (j.roles||{})[String(i)];
      if (role) roleEl.textContent = role.cp + ' · ' + role.role;
      else roleEl.textContent = 'не назначен';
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
// ------------------------------------------------------------ аналитика (фаза 5)
function anBarChart(elId, labels, series, colors, title) {
  // inline SVG, без внешних JS: series = [{name, values[]}], colors[i]
  const el = document.getElementById(elId);
  const W = 560, H = 180, pad = 24, bw = Math.max(2, (W - 2 * pad) / labels.length);
  const maxV = Math.max(1, ...series.flatMap(s => s.values));
  let s = '<svg viewBox="0 0 '+W+' '+H+'" style="width:100%;height:auto" xmlns="http://www.w3.org/2000/svg">';
  for (let i = 0; i < labels.length; i++) {
    const x0 = pad + i * bw;
    series.forEach((sr, si) => {
      const v = sr.values[i] || 0;
      const h = (H - 2 * pad) * v / maxV;
      const x = x0 + si * (bw / series.length) + 0.5;
      const w = bw / series.length - 1;
      s += '<rect x="'+x.toFixed(1)+'" y="'+(H - pad - h).toFixed(1)+'" width="'+w.toFixed(1)+'" height="'+h.toFixed(1)+'" fill="'+colors[si]+'"><title>'+labels[i]+' · '+sr.name+': '+v+'</title></rect>';
    });
    if (labels.length <= 31 || i % 2 === 0) {
      s += '<text x="'+(x0 + bw / 2).toFixed(1)+'" y="'+(H - pad + 12)+'" font-size="9" fill="#8fa1b8" text-anchor="middle">'+labels[i]+'</text>';
    }
  }
  s += '</svg>';
  s += '<div style="font-size:11px;color:#8fa1b8;margin-top:2px">' +
    series.map((sr, si) => '<span style="color:'+colors[si]+'">▪</span> '+sr.name).join('  ') + '</div>';
  el.innerHTML = s;
}
function anTable(elId, header, rows) {
  const el = document.getElementById(elId);
  el.innerHTML = '<tr>' + header.map(h => '<th>'+h+'</th>').join('') + '</tr>' +
    rows.map(r => '<tr>' + r.map(c => '<td>'+c+'</td>').join('') + '</tr>').join('');
}
async function loadAnalytics(){
  const st = document.getElementById('an-status');
  st.textContent = 'загрузка…'; st.className = 'lamp-txt bad';
  try {
    const days = document.getElementById('an-period').value;
    const cp = document.getElementById('an-cp').value;
    const indb = document.getElementById('an-indb').value;
    const r = await fetch('/api/analytics?days='+days+'&cp='+cp+'&in_db='+indb);
    if(!r.ok) throw new Error('HTTP '+r.status);
    const j = await r.json();
    const m1 = j.m1_flows, m2 = j.m2_known_unknown, m4 = j.m4_quality;
    document.getElementById('an-total').textContent = m1.total;
    document.getElementById('an-known').textContent = m2.known + ' (' + m2.known_pct + '%)';
    document.getElementById('an-occ').textContent = j.m5_stays.occupancy;
    document.getElementById('an-nopl').textContent = m4.no_plate + ' (' + m4.no_plate_pct + '%)';
    const hours = Object.keys(m1.by_hour).map(Number).sort((a,b)=>a-b);
    anBarChart('an-chart-hour', hours,
      [{name:'въезд', values: hours.map(h=>m1.by_hour[h].entry)},
       {name:'выезд', values: hours.map(h=>m1.by_hour[h].exit)}],
      ['#3a7d44', '#a3402f']);
    const days_ = Object.keys(m1.by_day);
    anBarChart('an-chart-day', days_.map(d=>d.slice(0,5)),
      [{name:'проезды', values: days_.map(d=>m1.by_day[d].entry + m1.by_day[d].exit)}],
      ['#3a6ea5']);
    anTable('an-top', ['Номер','Поездок','Статус','Водитель'],
      (j.m3_top_plates||[]).map(c=>[c.plate, c.n, c.in_db?'в базе':'НЕ в базе', c.driver||'—']));
    anTable('an-unk', ['Номер','Поездок','Последний'],
      (m2.top_unknown||[]).map(c=>[c.plate, c.n, new Date(c.last*1000).toLocaleString('ru')]));
    const m7 = j.m7_incidents;
    document.getElementById('an-inc-sum').textContent =
      'Всего: ' + m7.total + ' · ' +
      Object.entries(m7.by_kind).filter(([k,v])=>v).map(([k,v])=>k+': '+v).join(', ') || 'инцидентов нет';
    anTable('an-inc', ['Время','Вид','CP','Номер','Детали'],
      (m7.last||[]).slice().reverse().map(x=>[new Date(x.ts*1000).toLocaleString('ru'), x.kind, x.cp||'—', x.plate||'—', x.detail||'']));
    const m8 = j.m8_di;
    const tl = Object.entries(m8.traffic_light).map(([k,v])=> 'DI'+k+': '+(v?'●':'○')).join('  ');
    anTable('an-di', ['Показатель','Значение'],
      [['Замыканий DI0–3 за период', m8.closes_total],
       ['По входам', Object.entries(m8.closes_by_di).map(([k,v])=>'DI'+k+': '+v).join(', ')],
       ['Сработок без проезда (ложные?)', m8.false_triggers_n],
       ['Светофор 24ч', tl]]);
    st.textContent = 'обновлено ' + new Date().toLocaleTimeString('ru') +
      ' · период: ' + days + ' дн' + (cp!=='all'?' · cp='+cp:'') + (indb!=='all'?' · '+indb:'');
    st.className = 'lamp-txt ok';
  } catch(e) {
    st.textContent = 'ошибка: ' + e.message; st.className = 'lamp-txt bad';
  }
}
function anExport(fmt){
  const days = document.getElementById('an-period').value;
  const cp = document.getElementById('an-cp').value;
  const indb = document.getElementById('an-indb').value;
  window.open('/api/analytics/export?fmt='+fmt+'&days='+days+'&cp='+cp+'&in_db='+indb, '_blank');
}
// ------------------------------------------------------------ настройки (v2)
const FMTS = ["ru","kz","by","de","fr","it","es","be","pt","tr"];
let _cfg = null, _cfgToken = null;
function setPath(o, path, v){ const p = path.split('.'); let s = o;
  for(let i=0;i<p.length-1;i++){ if(typeof s[p[i]]!=='object' || s[p[i]]===null) s[p[i]] = {};
    s = s[p[i]]; } s[p[p.length-1]] = v; }
function getPath(o, path){ return path.split('.').reduce((s,p)=> (s||{})[p], o); }
function val(el){ if(el.type==='checkbox') return el.checked;
  if(el.type==='number') return el.value==='' ? null : Number(el.value);
  return el.value.trim(); }
function updateOsdPrev(name){
  const box = document.querySelector('.osd-prev[data-cam="'+name+'"]'); if(!box) return;
  const g = p => { const el = box.querySelector('[data-path="cameras.'+name+'.'+p+'"]');
    return el ? (Number(el.value)||0) : 0; };
  const tlw=g('osd_mask.tl_w'), tlh=g('osd_mask.tl_h'), brx=g('osd_mask.br_x'), bry=g('osd_mask.br_y');
  const enEl = box.querySelector('[data-path="cameras.'+name+'.osd_mask.enabled"]');
  const en = enEl ? enEl.checked : true;
  const tl = box.querySelector('.osd-tl'), br = box.querySelector('.osd-br');
  tl.style.display = en ? 'block':'none'; br.style.display = en ? 'block':'none';
  tl.style.width=(tlw*100)+'%'; tl.style.height=(tlh*100)+'%';
  br.style.left=(brx*100)+'%'; br.style.width=((1-brx)*100)+'%';
  br.style.top=(bry*100)+'%'; br.style.height=((1-bry)*100)+'%';
}
function renderCfg(cfg){
  _cfg = cfg;
  const cw = document.getElementById('cfg-cams'); cw.innerHTML='';
  for(const [name, c] of Object.entries(cfg.cameras||{})){
    const d = document.createElement('div'); d.style.marginBottom='12px';
    d.innerHTML = '<b>'+name+'</b> <span class="tag">'+(c.source||'rtsp')+'</span>'+
      '<div class="btns" style="margin-top:6px">'+
      '<input type="text" data-path="cameras.'+name+'.url" style="flex:1;min-width:220px" value="'+esc(c.url||'')+'" title="URL (rtsp без пароля: rtsp://@host/...)" >'+
      '<select data-path="cameras.'+name+'.source"><option value="rtsp">rtsp</option><option value="http">http</option></select>'+
      '<input type="number" data-path="cameras.'+name+'.snap_width" style="width:80px" value="'+(c.snap_width||1280)+'" title="ширина, px">'+
      '<input type="number" data-path="cameras.'+name+'.quality" style="width:60px" value="'+(c.quality||80)+'" title="JPEG-качество">'+
      '</div>'+
      '<div style="font-size:12px;color:#8fa1b8;margin-top:6px">OSD-маска: '+
      '<label><input type="checkbox" data-path="cameras.'+name+'.osd_mask.enabled"> вкл</label> '+
      'tl_w <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.tl_w" style="width:62px"> '+
      'tl_h <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.tl_h" style="width:62px"> '+
      'br_x <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.br_x" style="width:62px"> '+
      'br_y <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.br_y" style="width:62px">'+
      '</div>'+
      '<div class="osd-prev" data-cam="'+name+'" style="position:relative;height:64px;background:linear-gradient(#2a3140,#1a2029);border-radius:6px;overflow:hidden;margin-top:6px">'+
      '<div class="osd-tl" style="position:absolute;left:0;top:0;background:rgba(0,0,0,.92);border:1px solid #a33"></div>'+
      '<div class="osd-br" style="position:absolute;background:rgba(0,0,0,.92);border:1px solid #a33"></div>'+
      '<span style="position:absolute;left:4px;top:2px;font-size:10px;color:#f88">12.06.2026 01:23:45</span>'+
      '<span style="position:absolute;right:4px;bottom:2px;font-size:10px;color:#f88">Camera 01</span>'+
      '</div>';
    cw.appendChild(d);
    for(const el of d.querySelectorAll('[data-path]')){
      const v = getPath(cfg, el.dataset.path);
      if(el.type==='checkbox') el.checked = !!v;
      else if(el.tagName==='SELECT' || v!=null) el.value = v;
      if(el.dataset.path.includes('osd_mask')) el.addEventListener('input', ()=>updateOsdPrev(name));
    }
    updateOsdPrev(name);
  }
  const tb = document.getElementById('cfg-di-table');
  tb.innerHTML = '<tr><th>Чекпоинт</th><th>kind</th><th>R open</th><th>R close</th><th>DI перед</th><th>DI после</th><th>max_open_s</th><th>dedupe_s</th><th>capture_ttl_s</th><th>cooldown_s</th><th>auto_open</th><th>open_on</th><th>stray_after</th><th>second_before</th><th>exit без въезда</th><th>въезд без №</th></tr>';
  for(const [name, c] of Object.entries(cfg.checkpoints||{})){
    const sel = (path, cur, opts) => { let h='<select data-path="'+path+'">';
      for(const o of opts) h+='<option'+(String(o)===String(cur)?' selected':'')+'>'+o+'</option>';
      return h+'</select>'; };
    const tr = document.createElement('tr');
    tr.innerHTML = '<td><b>'+name+'</b></td>'+
      sel('checkpoints.'+name+'.kind', c.kind, ['entry','exit'])+
      sel('checkpoints.'+name+'.open_relay', c.open_relay, [0,1,2,3])+ 
      sel('checkpoints.'+name+'.close_relay', c.close_relay, [0,1,2,3])+ 
      sel('checkpoints.'+name+'.di_before', c.di_before, [0,1,2,3])+ 
      sel('checkpoints.'+name+'.di_after', c.di_after, [0,1,2,3])+ 
      '<td><input type="number" data-path="checkpoints.'+name+'.max_open_s" value="'+(c.max_open_s??120)+'" style="width:76px"></td>'+
      '<td><input type="number" data-path="checkpoints.'+name+'.dedupe_s" value="'+(c.dedupe_s??2)+'" style="width:66px"></td>'+
      '<td><input type="number" data-path="checkpoints.'+name+'.capture_ttl_s" value="'+(c.capture_ttl_s??30)+'" style="width:66px"></td>'+
      '<td><input type="number" data-path="checkpoints.'+name+'.cooldown_s" value="'+(c.cooldown_s??5)+'" style="width:66px" title="пауза на новые edges после open/close"></td>'+
      '<td><label><input type="checkbox" data-path="checkpoints.'+name+'.auto_open"> auto</label></td>'+
      sel('checkpoints.'+name+'.open_on', c.open_on??'plate', ['plate','manual'])+
      sel('checkpoints.'+name+'.stray_after', c.stray_after??'alarm', ['alarm','log','ignore'])+
      sel('checkpoints.'+name+'.second_before', c.second_before??'ignore', ['ignore','alarm'])+
      sel('checkpoints.'+name+'.exit_without_entry', c.exit_without_entry??'alarm', ['alarm','log'])+
      sel('checkpoints.'+name+'.entry_no_plate', c.entry_no_plate??'log', ['log','alarm']);
    tb.appendChild(tr);
  }
  const fc = document.getElementById('cfg-formats'); fc.innerHTML='';
  const codes = String((cfg.anpr||{}).formats||'ru').split(',').map(s=>s.trim()).filter(Boolean);
  for(const f of FMTS){
    const l = document.createElement('label'); l.style.marginRight='8px';
    const cb = document.createElement('input'); cb.type='checkbox'; cb.dataset.fmt=f;
    cb.checked = codes.includes(f);
    l.appendChild(cb); l.appendChild(document.createTextNode(' '+f+' ')); fc.appendChild(l);
  }
  for(const el of document.querySelectorAll('#tab4 [data-path]')){
    if(el.closest('#cfg-cams') || el.closest('#cfg-di-table')) continue;
    const v = getPath(cfg, el.dataset.path);
    if(el.type==='checkbox') el.checked = !!v;
    else if(el.tagName==='SELECT' || v!=null) el.value = v;
  }
}
function collectCfg(){
  const out = JSON.parse(JSON.stringify(_cfg||{}));
  for(const el of document.querySelectorAll('#tab4 [data-path]')){
    let v = val(el);
    const orig = getPath(_cfg||{}, el.dataset.path);
    // пустое поле + ключа не было -> не создавать (иначе ложный changed-path)
    if(orig === undefined && (v === '' || v === null || v === false)) continue;
    // типы сохраняем как на сервере (select/text всегда строка в DOM)
    if(typeof orig === 'number' && typeof v === 'string') v = v === '' ? null : Number(v);
    setPath(out, el.dataset.path, v);
  }
  const codes = [...document.querySelectorAll('#cfg-formats input:checked')].map(i=>i.dataset.fmt);
  if(out.anpr) out.anpr.formats = codes.join(',');
  return out;
}
async function loadCfg(){
  try{
    const r = await fetch('/api/config'); const j = await r.json();
    _cfgToken = j.restart_token;
    renderCfg(j.config); statusCfg(j);
  }catch(e){ console.error(e); }
}
async function saveCfg(){
  const body = collectCfg();
  const r = await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)});
  const j = await r.json().catch(()=>({}));
  const msg = document.getElementById('cfg-msg');
  if(!r.ok){ msg.textContent = 'Ошибка (на диск НЕ записано):\\n'+(j.detail||r.status);
    msg.style.color='#ff8f8f'; }
  else{
    const rr = j.restart_required||[];
    msg.textContent = rr.length ? ('Сохранено. Для: '+rr.join('; ')+' — нужен рестарт (кнопка справа)')
      : 'Сохранено. Hot-секции применены без рестарта';
    msg.style.color = rr.length ? '#ffce7a' : '#7fd79a';
  }
  loadCfg();
}
function statusCfg(j){
  const st = j && j.watch ? j.watch : null;
  const ban = document.getElementById('cfg-banner');
  if(st && st.last_error){ ban.style.display='block';
    ban.textContent = '⚠ config невалиден (внешнее изменение) — работаем со старыми значениями: '+st.last_error.reason; }
  else ban.style.display='none';
}
async function restartCfg(){
  if(!confirm('Перезапустить kpp.service и kpp-shadow.service?\\n(страница отключится на несколько секунд)')) return;
  const r = await fetch('/api/config/restart', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({confirm: _cfgToken, units: ['kpp.service','kpp-shadow.service']})});
  const j = await r.json().catch(()=>({}));
  alert(r.ok ? 'Перезапуск запущен: '+(j.units||[]).join(', ') : 'Ошибка: '+(j.detail||r.status));
}
setInterval(refresh, 2000); refresh();
loadCars(); loadTraffic(); setInterval(loadTraffic, 15000);
setInterval(() => { if (!document.getElementById('tab3').classList.contains('hidden')) loadDi(); }, 2000);
if (location.hash === '#2') showTab(2);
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
        """Текущее состояние DI0-3 (живой read-only FC2 с .58) + назначение
        из config (фаза 4): di → (cp, role)."""
        bits = [0, 0, 0, 0]
        ok = False
        if app.di_device is not None:
            try:
                raw = app.di_device.read_bits(2, 0, app.di_count)
                if raw:
                    ok = True
                    for i in range(app.di_count):
                        bits[i] = raw[i] if i < len(raw) else 0
            except Exception:  # noqa: BLE001
                bits = [0, 0, 0, 0]
        roles = {}
        for name, c in app.engine.cfgs.items():
            roles[str(c.di_before)] = {"cp": name, "role": "перед"}
            roles[str(c.di_after)] = {"cp": name, "role": "после"}
        return {"ok": ok, "bits": bits, "roles": roles}

    @api.get("/api/di/history", dependencies=[Depends(_check_auth)])
    def di_history(limit: int = 300):
        limit = max(1, min(int(limit), 1000))
        out = []
        for e in app.repo.recent_di_events(limit):
            out.append({"ts": e.ts, "di": e.di, "state": e.state})
        return out

    # ---- аналитика (фаза 5): агрегаты + экспорт
    @api.get("/api/analytics", dependencies=[Depends(_check_auth)])
    def analytics(days: float = 7, cp: str = "all", in_db: str = "all",
                  top_n: int = 10):
        from .analytics import analytics as _an
        days = min(max(float(days), 0.25), 92)
        if cp not in ("all", "entry", "exit"):
            cp = "all"
        if in_db not in ("all", "known", "unknown"):
            in_db = "all"
        t1 = time.time()
        return _an(app.repo, t1 - days * 86400, t1,
                   cp=None if cp == "all" else cp,
                   in_db=None if in_db == "all" else in_db,
                   top_n=min(int(top_n), 50), now=t1)

    @api.get("/api/analytics/export", dependencies=[Depends(_check_auth)])
    def analytics_export(fmt: str = "xlsx", days: float = 7, cp: str = "all",
                         in_db: str = "all"):
        import tempfile
        from .report_builder import ReportFilter, build
        if fmt not in ("xlsx", "csv", "pdf", "docx"):
            raise HTTPException(400, "fmt: xlsx|csv|pdf|docx")
        days = min(max(float(days), 0.25), 92)
        if cp not in ("all", "entry", "exit"):
            cp = "all"
        if in_db not in ("all", "known", "unknown"):
            in_db = "all"
        t1 = time.time()
        f = ReportFilter(t0=t1 - days * 86400, t1=t1,
                         cp=None if cp == "all" else cp,
                         in_db=None if in_db == "all" else in_db,
                         title="Аналитика КПП")
        td = tempfile.mkdtemp(prefix="kpp-an-")
        out = build(app.repo, f, td, fmts=[fmt])
        p = out[fmt]
        types = {"xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                 "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "pdf": "application/pdf", "csv": "text/csv"}
        return FileResponse(p, media_type=types[fmt],
                            filename=os.path.basename(p))

    @api.get("/api/state", dependencies=[Depends(_check_auth)])
    def state():
        return {
            "dry_run": app.dry_run,
            "auto_open": app.engine.auto_open,
            "crossings_source": app.engine.crossings_source,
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

    # ---- настройки (фаза 3): config v2, маски секретов, hot-apply, аудит ----
    @api.get("/api/config", dependencies=[Depends(_check_auth)])
    def cfg_get():
        return app.config_view()

    @api.post("/api/config", dependencies=[Depends(_check_auth)])
    async def cfg_post(request: Request):
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(400, "config: нужен JSON-объект")
        ok, errors, extra = app.apply_config(body)
        if not ok:
            raise HTTPException(400, "\n".join(errors))   # диск не изменён
        return {"ok": True, **extra}

    @api.get("/api/config/status", dependencies=[Depends(_check_auth)])
    def cfg_status():
        return app.config_status()

    class RestartReq(BaseModel):
        confirm: str = ""
        units: list[str] = []

    @api.post("/api/config/restart", dependencies=[Depends(_check_auth)])
    def cfg_restart(req: RestartReq):
        if req.confirm != app.restart_token:
            raise HTTPException(400, "нужен confirm-токен (GET /api/config/status)")
        ok, msg, sel = app.do_restart(req.units)
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True, "units": sel,
                "note": "рестарт запущен (kpp/kpp-shadow); anpr-* — не трогаем"}

    return api

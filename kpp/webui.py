# -*- coding: utf-8 -*-
"""Web UI КПП (FastAPI): камеры, кнопки, пропуска, база, проезды.

Аутентификация: HTTP Basic. Поток камер — mediamtx :8554 / RTSP (креды per-камера
rtsp-creds.txt, инъекция in-process). ONVIF (фаза 6) — kpp/onvif.py:
discovery/profiles/RTSP-URI/PTZ.
"""
from __future__ import annotations

import base64
import json
import logging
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
from .lpr import (CATALOG, LPRStats, SECOND_READER, ab_share,
                  active_reader, create_dataset, delete_dataset,
                  env_model, export_zip, list_datasets, reader_status)
from .vault import Vault, vault_enabled
from .webhooks import WebhookDispatcher, _CATEGORY_NAMES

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
               "exit_without_entry", "entry_no_plate", "cooldown_s",
               # ФАЗА 7.8: кто открывает шлагбаум (device/camera_do/both)
               "do_action"}


def classify_restart(old: dict, new: dict) -> list[str]:
    """Изменённые ключи -> список нужных рестартов (hot-ключи отфильтрованы)."""
    # фАЗА 7.1b: v3-пути (checkpoints.cp1.logic.X, cameras.cam1.osd_mask,
    # devices.con.*) — hot-правила те же, по v3-форме
    if (new or {}).get("schema") == 3 or (old or {}).get("schema") == 3:
        return _classify_restart_v3(old, new)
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
        if parts[0] == "dwell":
            continue  # hot (7.4: engine.set_dwell — overstay + policy)
        if parts[0] == "lpr":
            continue  # hot (7.5: kpp-shadow перечитывает lpr.* — active/A-B)
        if parts[0] == "integrations":
            continue  # hot (7.6: webhooks out — dispatcher.configure сразу)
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


def _classify_restart_v3(old: dict, new: dict) -> list[str]:
    units: list[str] = []
    for path in changed_paths(old, new):
        parts = path.split(".")
        if path == "anpr.feed.decimate":
            continue  # hot (feed перечитывает)
        if parts[0] == "cameras" and len(parts) >= 4 and parts[2] == "osd_mask":
            continue  # hot (cameras.<cam>.osd_mask.*)
        if parts[0] == "cameras" and len(parts) >= 3 and parts[2] in (
                "plugin_id", "io_mapping", "lpr_priority", "host", "port",
                "rtsp_port", "capabilities", "label", "vendor"):
            continue  # hot (7.8: camsvc переподписывает камеры без рестарта)
        if parts[0] == "checkpoints" and len(parts) >= 4 and parts[2] == "logic" \
                and parts[3] in HOT_CP_KEYS:
            continue  # hot (checkpoints.<cp>.logic.*)
        if parts[0] == "shadow":
            continue  # hot (kpp-shadow перечитывает config)
        if parts[0] == "dwell":
            continue  # hot (7.4: engine.set_dwell — overstay + policy)
        if parts[0] == "lpr":
            continue  # hot (7.5: kpp-shadow перечитывает lpr.* — active/A-B)
        if parts[0] == "integrations":
            continue  # hot (7.6: webhooks out — dispatcher.configure сразу)
        if parts[0] == "api":
            continue  # hot (7.3: флаг /v1 + rate-limit применяются сразу)
        if parts[0] == "anpr":
            u = (RESTART_ANPR_WEB if len(parts) > 1 and parts[1] in
                 ("formats", "detector_conf_threshold") else RESTART_ANPR_FEED)
        elif parts[0] in ("devices", "repo"):
            u = RESTART_KPP_SHADOW
        else:
            u = RESTART_KPP
        if u not in units:
            units.append(u)
    return units


def _lpr_ab_report(repo) -> dict:
    """Faza 7.5: A/B-сравнение из KPP_CROSSINGS (90 дней).

    Подтверждённые = in_db (номер в KPP_CARS). Основной reader — активный
    (номер в строке проезда = его чтение, поэтому main_acc на
    подтверждённых = 1.0 по построению); второй — second_result (paddle).
    Сравнение — по нормализованным номерам + latency/conf из second_result.
    """
    import time as _t
    now = _t.time()
    try:
        rows = repo.query_crossings(now - 90 * 86400, now + 60, limit=5000)
    except Exception:  # noqa: BLE001
        return {"n": 0, "n_confirmed": 0}
    n = n_conf = 0
    s_match = 0
    s_conf = 0.0
    s_lat = 0.0
    m_conf = 0.0
    m_lat = 0.0
    second_reader = SECOND_READER
    for c in rows:
        if not c.second_result:
            continue
        try:
            sr = json.loads(c.second_result)
        except (ValueError, TypeError):
            continue
        n += 1
        second_reader = sr.get("reader") or second_reader
        m_conf += float(c.conf or 0.0)
        # latency основного — в строке нет (хранится только second); в
        # отчёте latency основного — из live-статистики (stats), здесь None.
        if c.in_db:
            n_conf += 1
            try:
                from .plate import normalize_plate as _np
                if sr.get("available") and _np(sr.get("text") or "") == _np(c.plate):
                    s_match += 1
            except Exception:  # noqa: BLE001
                pass
        if sr.get("available"):
            s_conf += float(sr.get("conf") or 0.0)
            s_lat += float(sr.get("latency_ms") or 0.0)
    return {
        "n": n,
        "n_confirmed": n_conf,
        "main_acc": 1.0 if n_conf else None,   # см. док: по построению
        "second_acc": round(s_match / n_conf, 3) if n_conf else None,
        "main_avg_conf": round(m_conf / n, 3) if n else None,
        "second_avg_conf": round(s_conf / n, 3) if n else None,
        "main_avg_latency_ms": None,            # из stats (live)
        "second_avg_latency_ms": round(s_lat / n, 1) if n else None,
        "second_reader": second_reader,
    }


class AppState:
    def __init__(self, engine: EventEngine, repo: Repo,
                 cams: dict[str, FrameSource],
                 user: str, password: str, dry_run: bool,
                 di_device=None, di_count: int = 4,
                 media_dirs: Optional[list[str]] = None,
                 cfg_path: Optional[str] = None, config: Optional[dict] = None,
        raw_config: Optional[dict] = None, wizard_mode: bool = False):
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
        self.wizard_mode = wizard_mode  # фАЗА 7.7: bootstrap-режим (нет config)
        self.di_poller = None          # DIPoller (ставит main.py; hot-rebuild)
        self.camsvc = None             # ФАЗА 7.8: CamService (ставит main.py)
        # фАЗА 7.3: API-токены + /v1 (tokens.db рядом с config.json, 0600)
        self.tokens = None
        if cfg_path:
            try:
                from .tokens import TokenStore
                self.tokens = TokenStore(
                    os.path.join(os.path.dirname(os.path.abspath(cfg_path)),
                                 "tokens.db"))
            except Exception:  # noqa: BLE001 — токены не роняют сервис
                self.tokens = None
        # фАЗА VAULT: secrets.db рядом с config.json (0600, Fernet;
        # ключ .vault.key 0600, автогенерация). KPP_VAULT=off — legacy.
        # Vault=None — vault выключён/сломан: creds идут по legacy-пути.
        self.vault = None
        if cfg_path and vault_enabled():
            try:
                self.vault = Vault(
                    os.path.join(os.path.dirname(os.path.abspath(cfg_path)),
                                 "secrets.db"))
            except Exception as e:  # noqa: BLE001 — не роняем сервис
                logging.getLogger("kpp").warning(
                    "vault: недоступен (%s: %s) — legacy-режим",
                    type(e).__name__, str(e)[:80])
                self.vault = None
        api0 = (raw_config or config or {}).get("api") or {}
        self.v1_enabled = bool(api0.get("enabled", True)) \
            if isinstance(api0, dict) else True
        # Faza 7.5: live-статистика LPR (LPR-таб); shadow-процесс
        # наполняет свой экземпляр, в kpp-процессе — только чтение
        # (stats виден из /api/lpr; в live shadow и kpp — разные процессы,
        # статистика shadow-инстанса отображается после его запуска —
        # см. док: dev-сервер без shadow — пусто).
        self.lpr_stats = LPRStats()
        # Faza 7.6: webhooks out — шина (repo.event_listener) + нефер-реестр.
        # Секреты — vault (webhook:<name>:secret, tg:bot_token); в конфиг/логи
        # /ответы не попадают (write-only).
        self.webhooks = WebhookDispatcher(
            site_id=str(((raw_config or config or {}).get("site") or {})
                        .get("id") or "kpp"),
            log=lambda *a: logging.getLogger("kpp").info(
                "webhooks: %s", a[0] if a else ""))
        self.webhooks._get_cfg = self.current_config
        self.webhooks._get_vault = lambda: self.vault
        try:
            repo.event_listener = self.webhooks.notify
        except Exception:  # noqa: BLE001 — шина не роняет UI
            pass
        self._webhooks_reload(self.current_config())
        self.restart_token = uuid.uuid4().hex
        self.last_save = None          # {ts, actor, paths}
        # фАЗА 7.1b: self._cfg — config с диска как есть (v3 при disk v3);
        # движок/UI-view — в main.build и on_config_reload (v2-форма)
        self._disk_schema = (raw_config or config or {}).get("schema", 2)

    # ------------------------------------------------------------- config API
    def _webhooks_reload(self, cfg: dict) -> None:
        """Faza 7.6: hot — webhooks из integrations.webhooks + секреты
        из vault (webhook:<name>:secret). Vault off — без подписи."""
        integ = cfg.get("integrations") or {}
        whs = integ.get("webhooks") or []
        secrets = {}
        if self.vault is not None and self.vault.available:
            for w in whs:
                if not isinstance(w, dict):
                    continue
                nm = str(w.get("name") or "")
                if nm:
                    try:
                        secrets[nm] = self.vault.get(
                            f"webhook:{nm}:secret") or ""
                    except Exception:  # noqa: BLE001
                        secrets[nm] = ""
        try:
            self.webhooks.configure(whs, secrets)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("kpp").warning(
                "webhooks: configure fail: %r", e)

    def current_config(self) -> dict:
        with self._cfg_lock:
            return json.loads(json.dumps(self._cfg))

    def _set_cfg(self, cfg: dict):
        with self._cfg_lock:
            self._cfg = json.loads(json.dumps(cfg))

    def _resolve_cam(self, cam: str) -> str:
        """7.1b: cam-id в v3 (cam1…) и v2-имена (entry/exit) — оба
        принимаются в API (UI/API на v3-ид; старые клиенты — по v2-именам)."""
        cams = self.current_config().get("cameras") or {}
        if cam in cams:
            return cam
        if self._disk_schema == 3 and cam in ("entry", "exit"):
            from .config_v3 import v3_creds_engine_keys
            for cam_id, engine_name in v3_creds_engine_keys(
                    self.current_config()).items():
                if engine_name == cam:
                    return cam_id
            # камер пока нет (напр. onvif.add первой камеры) — следующий id
            n = 1
            while f"cam{n}" in cams:
                n += 1
            return f"cam{n}"
        return cam

    def on_config_reload(self, cfg: dict, raw: dict | None = None):
        """Hot-apply (из ConfigWatcher и из POST /api/config).

        Применяет только hot-секции; restart-значимые — в статус/UI.
        Точка атомарной замены: engine.reload_cfgs (состояние cp сохраняется).
        cfg — v2-форма (для движка); raw — config с диска как есть (v3 при
        disk v3), чтобы self._cfg оставался в форме диска (UI/API v3-натив).
        """
        # фАЗА 7.3: api.enabled / rate-limit — hot (флаг /v1 на каждый запрос)
        api0 = cfg.get("api") if isinstance(cfg.get("api"), dict) else None
        if api0 is not None:
            self.v1_enabled = bool(api0.get("enabled", True))
        # фАЗА 7.4: dwell (hot: overstay-порог + политика повторного entry)
        dw = cfg.get("dwell") if isinstance(cfg.get("dwell"), dict) else None
        if dw is not None:
            try:
                self.engine.set_dwell(
                    overstay_s=float(dw.get("overstay_minutes", 480)) * 60.0
                    if "overstay_minutes" in dw else None,
                    policy=dw.get("policy"))
            except (TypeError, ValueError):
                pass  # валидатор уже отклонил; движок остаётся со старым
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
                cooldown_s=float(c.get("cooldown_s", 5.0)),
                do_action=c.get("do_action", "device"))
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
        # ФАЗА 7.8: камеры-плагины (hot: plugin_id/io_mapping/lpr_priority/host)
        if self.camsvc is not None:
            try:
                self.camsvc.rebuild(raw if raw is not None else self._cfg)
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
        self._set_cfg(raw if raw is not None else cfg)
        self._webhooks_reload(self.current_config())  # Faza 7.6: hot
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
            "disk_schema": self._disk_schema,
            "creds": self.creds_view(),
            "mtime": st.st_mtime if st else None,
            "restart_token": self.restart_token,
            "watch": self.watcher.status() if self.watcher else None,
            "last_save": self.last_save,
        }

    # ------------------------------------------------- креды камер (фаза 6)
    def _creds_path(self) -> str:
        return os.path.join(os.path.dirname(self.cfg_path or "."), "..",
                            "rtsp-creds.txt")

    def creds_view(self) -> dict:
        """Креды per-камера, пароль — MASK (значение НИКОГДА наружу).

        фАЗА VAULT: vault-режим — из secrets.db (user видимый, pass =
        has_password). Legacy (KPP_VAULT=off / vault=None) — rtsp-creds.txt.
        """
        from .creds import read_file
        if self.vault is not None and self.vault.available:
            out: dict = {}
            cams = list((self.current_config().get("cameras") or {}).keys())
            cams = cams or ["entry", "exit"]
            for cam in cams:
                u = self.vault.get(f"cam:{cam}:user")
                pw = self.vault.get(f"cam:{cam}:pass")
                if u is None and pw is None:
                    u = self.vault.get("creds:__default__:user") or ""
                    pw = self.vault.get("creds:__default__:pass") or ""
                else:
                    u = u or ""
                    pw = pw or ""
                if u or pw:
                    out[cam] = {"user": u, "pass": MASK if pw else "",
                                "has_password": bool(pw)}
            du = self.vault.get("creds:__default__:user") or ""
            dp = self.vault.get("creds:__default__:pass") or ""
            if du or dp:
                out["__default__"] = {"user": du,
                                      "pass": MASK if dp else "",
                                      "has_password": bool(dp)}
            return out
        p = self._creds_path()
        parsed = read_file(p) if p else {}
        out = {}
        for k, v in parsed.items():
            user, _, pw = v.partition(":")
            cam = "__default__" if k == "__default__" else k
            out[cam] = {"user": user, "pass": MASK if pw else "",
                        "has_password": bool(pw)}
        return out

    def apply_creds(self, cam: str, user: str, password: str) -> dict:
        """POST /api/creds: запись кредов (vault — фАЗА VAULT; иначе
        rtsp-creds.txt 0600+бэкап — legacy 1-в-1). Аудит — только факт.

        password пусто = не менять. Значения НЕ попадают в аудит/ошибки.
        """
        from .creds import creds_for, read_file, write_file
        p = self._creds_path()
        if cam != "__default__":
            cam = self._resolve_cam(cam)   # 7.1b: v2-имя → v3-id
        cam_ids = set((self.current_config().get("cameras") or {}).keys())
        # ---- vault-режим (design §4: запись в secrets.db, не в файл)
        if self.vault is not None and self.vault.available:
            if cam != "__default__" and cam not in cam_ids and \
                    cam not in ("entry", "exit"):
                raise HTTPException(400, "creds: cam — id камеры в config")
            try:
                if cam == "__default__":
                    if user:
                        self.vault.put("creds:__default__:user", user)
                    if password:
                        self.vault.put("creds:__default__:pass", password)
                else:
                    if user:
                        self.vault.put(f"cam:{cam}:user", user)
                    if password:
                        self.vault.put(f"cam:{cam}:pass", password)
            except Exception as e:  # noqa: BLE001 — без значения в ошибке
                raise HTTPException(500,
                                    "creds: vault-запись (" + type(e).__name__ + ")")
            try:
                self.repo.add_event("cfg_change", actor="ui",
                                    detail=f"sections: creds.{cam} (vault)")
            except Exception:  # noqa: BLE001
                pass
            self.last_save = {"ts": int(time.time()), "actor": "ui",
                              "paths": [f"creds.{cam}"]}
            return {"restart_required": [RESTART_KPP_SHADOW], "backup": None,
                    "store": "vault"}
        # ---- legacy: rtsp-creds.txt (KPP_VAULT=off / откат)
        if not p:
            raise HTTPException(500, "creds: путь не задан (cfg_path)")
        parsed = read_file(p)
        if password and cam != "__default__" and cam not in cam_ids and \
                cam not in ("entry", "exit"):
            raise HTTPException(400, "creds: cam — id камеры в config")
        if not p:
            raise HTTPException(500, "creds: путь не задан (cfg_path)")
        parsed = read_file(p)
        old = creds_for(cam, parsed) if cam != "__default__" \
            else parsed.get("__default__", "")
        old_user = old.partition(":")[0]
        if cam == "__default__":
            user = user or old_user
            pw = password or (parsed.get("__default__", "").partition(":")[2])
            parsed["__default__"] = f"{user}:{pw}"
        else:
            if cam not in cam_ids and cam not in ("entry", "exit"):
                raise HTTPException(400,
                                    "creds: cam — id камеры в config "
                                    f"({', '.join(sorted(cam_ids))})")
            user = user or (old.partition(":")[0])
            pw = password or (old.partition(":")[2])
            parsed[cam] = f"{user}:{pw}"
        try:
            bak = write_file(p, parsed, backup=True)
        except OSError:
            raise HTTPException(500, "creds: запись файла (тип: OSError)")
        try:
            self.repo.add_event("cfg_change", actor="ui",
                                detail=f"sections: creds.{cam} (rtsp-creds.txt)")
        except Exception:  # noqa: BLE001
            pass
        self.last_save = {"ts": int(time.time()), "actor": "ui",
                          "paths": [f"creds.{cam}"]}
        return {"restart_required": [RESTART_KPP_SHADOW], "backup": bak}

    # ------------------------------------------- ANPR .env (фаза 6, бонус)
    ENV_PATH = ".env"

    def _write_env(self, key: str, value: str) -> bool:
        """Запись строки KEY=value в .env рядом с config.json — именно этот
        файл читает anpr-web (pydantic-settings env_file=".env" относительно
        CWD; CWD anpr-web.service == каталог установки kpp, там же config.json).
        Дефолт e2e: cfg_path во временном каталоге -> .env рядом с ним."""
        p = os.path.join(os.path.dirname(self.cfg_path or "."),
                         self.ENV_PATH)
        try:
            lines = open(p, encoding="utf-8").read().splitlines() if \
                os.path.exists(p) else []
        except OSError:
            return False
        prefix = key + "="
        found = False
        for i, line in enumerate(lines):
            if line.startswith(prefix):
                lines[i] = f"{prefix}{value}"
                found = True
                break
        if not found:
            lines.append(f"{prefix}{value}")
        try:
            with open(p, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            return True
        except OSError:
            return False

    def do_restart(self, units: list[str]) -> tuple[bool, str, list[str]]:
        """Рестарт kpp/kpp-shadow/anpr-web (anpr-web — только по формату
        ANPR-настроек с confirm+аудит; anpr-feed — hands-off, исключён)."""
        sel = [u for u in units if u in self.ALLOWED_RESTART_UNITS]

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
        # фАЗА 7.1b: disk==api — v3-тело валидируется v3-валидатором;
        # hot-apply идёт через v2-view (движок в переходном режиме)
        view = body
        if self._disk_schema == 3:
            from .config_v3 import validate_config_v3, v3_to_v2_view
            ok, errors = validate_config_v3(body)
            if not ok:
                return False, errors, {}   # диск НЕ изменялся
            view = v3_to_v2_view(body)
        else:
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
        # ФАЗА 6 (бонус): ANPR форматы/порог реально действуют через .env
        # (anpr-web/anpr-pipeline читают ANPR_* из .env, а не из config.json)
        env_written: list[str] = []
        if "anpr.formats" in paths:
            fmts = (body.get("anpr") or {}).get("formats", "")
            if isinstance(fmts, str) and self._write_env("ANPR_PLATE_FORMATS", fmts):
                env_written.append("ANPR_PLATE_FORMATS")
        if "anpr.detector_conf_threshold" in paths:
            thr = (body.get("anpr") or {}).get("detector_conf_threshold")
            if isinstance(thr, (int, float)) and \
                    self._write_env("ANPR_DETECTOR_CONF_THRESHOLD", str(thr)):
                env_written.append("ANPR_DETECTOR_CONF_THRESHOLD")
        try:
            # ТОЛЬКО имена путей — значений в аудите нет
            self.repo.add_event("cfg_change", actor="ui",
                                detail=("sections: " + ", ".join(paths[:20]) +
                                        (" env: " + ", ".join(env_written)
                                         if env_written else ""))
                                if paths else "no changes")
        except Exception:  # noqa: BLE001
            pass
        self.last_save = {"ts": ts, "actor": "ui", "paths": paths[:20]}
        restart_required = classify_restart(old_disk, body)
        self.on_config_reload(view, raw=body if self._disk_schema == 3 else None)
        self._webhooks_reload(self.current_config())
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

    ALLOWED_RESTART_UNITS = ("kpp.service", "kpp-shadow.service",
                             "anpr-web.service")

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


class TokCreateReq(BaseModel):
    name: str
    scopes: list[str] = []
    ttl: str = "30d"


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


class OnvifIpReq(BaseModel):
    ip: str = ""
    port: int = 80
    timeout_s: float = 5.0
    ips: list[str] = []   # discover: явные цели (unicast-пробы)

class CamTestReq(BaseModel):
    """POST /api/cameras/test_connection (wizard, до сохранения)."""
    plugin_id: str = ""
    host: str = ""
    port: int = 0
    user: str = ""
    password: str = ""

class CamTestSavedReq(BaseModel):
    """POST /api/cameras/{cam}/test — пустое тело = креды из vault."""
    host: str = ""
    port: int = 0
    plugin_id: str = ""
    user: str = ""
    password: str = ""

class CamAddReq(BaseModel):
    """POST /api/cameras (wizard: сохранить новую камеру)."""
    checkpoint: str = ""
    label: str = ""
    plugin_id: str = ""
    host: str = ""
    port: int = 0
    user: str = ""
    password: str = ""
    lpr_priority: str = "off"
    io_mapping: dict = {}
    source: str = "rtsp"
    url: str = ""

class CamUpdateReq(BaseModel):
    """PUT /api/cameras/{cam} — частичное обновление (None = не менять)."""
    plugin_id: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    lpr_priority: Optional[str] = None
    io_mapping: Optional[dict] = None
    label: Optional[str] = None
    capabilities: Optional[dict] = None

class OnvifProfReq(BaseModel):
    ip: str = ""
    port: int = 80
    profile_token: str = ""
    cam: str = ""

class OnvifPtzReq(BaseModel):
    cam: str = ""
    action: str = ""     # goto_preset | home
    preset_token: str = ""

class RestartReq(BaseModel):
    confirm: str = ""
    units: list[str] = []

class CredsReq(BaseModel):
    cam: str = ""
    user: str = ""
    password: str = ""    # write-only: пусто = не менять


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
.fld{margin-bottom:12px}
.fld>label{display:block;font-size:12px;color:#aab8cc;margin-bottom:3px}
.hint{font-size:11px;color:#7c8aa0;margin-top:3px;line-height:1.35}
.btns .hint{display:inline;margin-left:8px;margin-top:0}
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
 <div class="tab" onclick="showTab(6)">LPR</div>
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
<div id="cfg-mig-banner" style="display:none;margin-bottom:10px;padding:8px 12px;border-radius:8px;background:#3d2c14;color:#ffce7a">⚠ Конфиг старой версии (schema 2). Он будет автоматически перемигрирован на v3 при следующем рестарте kpp (бэкап config.json.bak-v2 сохраняется). Редактирование возможно в текущей форме.</div>
<div class="card">
  <div class="btns" style="margin-top:0;align-items:center">
    <button class="open" onclick="saveCfg()">Сохранить</button>
    <button class="st" onclick="restartCfg()">Перезапустить сервисы (kpp + shadow)</button>
    <span id="cfg-msg" style="color:#8fa1b8;font-size:13px;white-space:pre-line"></span>
  </div>
  <div class="hint" style="margin-top:6px">Изменения пишутся в config.json (каждый раз создаётся бэкап). Секции с пометкой «hot» применяются без рестарта; для остальных — кнопка «Перезапустить сервисы».</div>
</div>

<div id="cfg-v2">
<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">1. Камеры — источник кадров, креды, ONVIF</h3>
  <div class="hint" style="margin-bottom:10px">Логин/пароль каждой камеры задаются на её карточке ниже. Хранятся ТОЛЬКО в файле rtsp-creds.txt (0600, вне git): не в config.json, не в URL, не в логах. Применяются после перезапуска kpp и shadow.</div>
  <div id="cfg-cams"></div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">2. Логика проезда — по чекпоинтам</h3>
  <div class="hint" style="margin-bottom:10px">Реле R и фото-датчики DI — только номера 0–3 (4–5 — hands-off, валидатор блокирует); один номер не может обслуживать два чекпоинта.</div>
  <div id="cfg-logic"></div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">3. ANPR (anpr-pipeline)</h3>
  <div class="fld">
    <label>Форматы номеров для распознавания</label>
    <div id="cfg-formats" style="margin:4px 0"></div>
    <div class="hint">Записываются в файл .env (ANPR_PLATE_FORMATS) и действуют после перезапуска anpr-web (кнопка ниже). anpr-feed не трогаем — подхватит сам.</div>
  </div>
  <div class="fld">
    <label>Порог обнаружения (0–1)</label>
    <input type="number" step="0.05" min="0.05" max="0.95" data-path="anpr.detector_conf_threshold" style="width:90px">
    <div class="hint">Насколько уверенно детектор должен видеть «табличку». Чем выше — тем строже: меньше ложных, больше пропусков. Применяется к LPR-снапшотам со следующего кадра; к pipeline anpr-web — после его перезапуска.</div>
  </div>
  <div class="fld">
    <label>Децимация кадров (1 из N в ANPR)</label>
    <input type="number" data-path="anpr.feed.decimate" style="width:70px">
    <div class="hint">Снижает нагрузку на ANPR. Hot: anpr-feed подхватит за ~10 с без рестарта.</div>
  </div>
  <div class="btns" style="margin-top:8px">
    <button class="st" onclick="anprWebRestart()">Перезапустить anpr-web</button>
    <span class="hint">С подтверждением и записью в журнал. anpr-feed не перезапускается (исключён).</span>
  </div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">4. Тень / распознавание (kpp-shadow)</h3>
  <div class="fld"><label>Порог обнаружения движения</label>
    <input type="number" step="0.001" data-path="shadow.motion_thresh" style="width:90px">
    <div class="hint">Разница двух кадров, выше которой считаем «есть машина». Ниже — чувствительнее (норма 0.012). Hot: без рестарта.</div></div>
  <div class="fld"><label>Интервал сравнения кадров, с</label>
    <input type="number" data-path="shadow.motion_check_s" style="width:80px">
    <div class="hint">Как часто сравнивать кадры на движение. Hot: без рестарта.</div></div>
  <div class="fld"><label>Пауза между «двумя разными машинами», с</label>
    <input type="number" data-path="shadow.car_session_gap_s" style="width:80px">
    <div class="hint">Столько секунд без движения — и сессия предыдущей машины закрыта. Hot: без рестарта.</div></div>
  <div class="fld"><label>Повторно распознавать один номер не чаще, с</label>
    <input type="number" data-path="shadow.lpr_dedup_s" style="width:80px">
    <div class="hint">Дубли того же номера за это время в проезды не пишутся. Hot: без рестарта.</div></div>
  <div class="fld"><label>Интервал снимков, с</label>
    <input type="number" step="0.1" data-path="shadow.poll_s" style="width:70px">
    <div class="hint">Как часто снимать кадр. Hot: без рестарта.</div></div>
  <div class="fld"><label>Лимит снимков в день, шт</label>
    <input type="number" data-path="shadow.max_snaps_day" style="width:80px">
    <div class="hint">Защита от переполнения диска. Hot: без рестарта.</div></div>
  <div class="fld"><label>Ширина снимка, px</label>
    <input type="number" data-path="shadow.snap_width" style="width:80px">
    <div class="hint">Норма 1280 px: номер ~200 px по ширине, детектор его «видит». Hot: без рестарта.</div></div>
  <div class="fld"><label>Масштаб кадра номера (апскейл)</label>
    <input type="number" step="0.1" data-path="shadow.lpr_scale" style="width:70px">
    <div class="hint">Увеличение малого кадра перед OCR (1.0 = без изменения). Hot: без рестарта.</div></div>
  <div class="fld"><label>Кто пишет таблицу проездов (KPP_CROSSINGS)</label>
    <select data-path="shadow.crossings_source" style="width:320px">
      <option value="shadow">shadow — по камерам (статус-кво)</option>
      <option value="di">di — по фото-датчикам (LIVE, после разводки)</option>
      <option value="both">both — сверка обоих контуров</option>
    </select>
    <div class="hint">shadow = проезды по движению в кадре; di = по фото-датчикам (dry-режим до финализации разводки). Hot: без рестарта.</div></div>
  <div class="fld"><label>DI-контур (опрос датчиков)</label>
    <label style="font-weight:400"><input type="checkbox" data-path="di_poll"> включать di_poll</label>
    <div class="hint">Опрос DI0–3 и запись событий (dry-режим: шлагбаумы не реагируют, пока это dry). Hot: без рестарта.</div></div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">5. Modbus (контроллер .58)</h3>
  <div class="fld"><label>Контроллер включён</label>
    <label style="font-weight:400"><input type="checkbox" data-path="modbus.enabled"> enabled</label>
    <div class="hint">Опрос шлагбаумов и фото-датчиков; без него никаких команд реле. Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Адрес контроллера, IP</label>
    <input type="text" data-path="modbus.host" style="width:150px">
    <div class="hint">IP-адрес контроллера. Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Порт / номер единицы (unit)</label>
    <input type="number" data-path="modbus.port" style="width:70px">
    <input type="number" data-path="modbus.unit" style="width:60px">
    <div class="hint">Порт Modbus (502) и номер контроллера на шине (1). Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Интервал опроса, с</label>
    <input type="number" step="0.1" data-path="modbus.poll_s" style="width:70px">
    <div class="hint">Как часто читать состояния датчиков. Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Длительность импульса реле, мс</label>
    <input type="number" data-path="modbus.pulse_ms" style="width:80px">
    <div class="hint">На сколько миллисекунд удерживать реле для открывания/закрывания. Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Количество фото-датчиков</label>
    <input type="number" data-path="modbus.di_count" style="width:60px" title="1..4 (DI4–5 — hands-off)">
    <div class="hint">1–4. Датчики 4–5 не используются (hands-off). Рестарт: kpp + shadow.</div></div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">6. Безопасность / сервисы</h3>
  <div class="fld"><label>Сухой режим</label>
    <label style="font-weight:400"><input type="checkbox" data-path="dry_run"> dry_run — без живых реле</label>
    <div class="hint">Все решения считаются и записываются, но шлагбаумы не движутся. Страховка на отладке. Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Тестовые камеры</label>
    <label style="font-weight:400"><input type="checkbox" data-path="dev_cams"> dev_cams — mock-камеры</label>
    <div class="hint">Без сети: генерируются тестовые кадры. Рестарт: kpp.</div></div>
  <div class="fld"><label>Логин UI</label>
    <input type="text" data-path="ui.user" style="width:120px">
    <div class="hint">Логин для входа в эту панель. Hot: без рестарта (может попросить перелогиниться).</div></div>
  <div class="fld"><label>Пароль UI (пусто = не менять)</label>
    <input type="password" data-path="ui.pass" placeholder="••••" style="width:150px" autocomplete="new-password">
    <div class="hint">Write-only: показан маской, хранится только в config.json (0600). Hot: без рестарта.</div></div>
  <div class="fld"><label>База (Firebird; чтение/запись только наших KPP-таблиц)</label>
    <input type="text" data-path="repo.host" style="width:130px">
    <input type="number" data-path="repo.port" style="width:70px">
    <input type="text" data-path="repo.database" style="width:230px" placeholder="путь к .fdb">
    <input type="text" data-path="repo.user" style="width:100px">
    <input type="password" data-path="repo.password" placeholder="•••• (пусто = не менять)" style="width:160px" autocomplete="new-password">
    <div class="hint">Адрес, порт, путь к базе, логин, пароль (write-only). Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Публичный REST /v1 (API-токены)</label>
    <label style="font-weight:400"><input type="checkbox" data-path="api.enabled"> /v1 включён</label>
    rate-limit <input type="number" data-path="api.rate_limit_per_min" style="width:80px"> req/min (per-IP)
    <div class="hint">Публичное API /v1 — только по токенам; UI — локальный Basic. Hot: без рестарта.</div>
    <div id="tok-box" style="width:100%;margin-top:8px">
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
        <input type="text" id="tok-name" style="width:180px" placeholder="имя (bitrix-integration)">
        <select id="tok-ttl" style="width:90px">
          <option value="1d">1 день</option>
          <option value="30d" selected>30 дней</option>
          <option value="1y">1 год</option>
          <option value="never">без срока</option>
        </select>
        <button class="st" onclick="tokCreate()">+ Создать</button>
      </div>
      <div style="margin-top:6px" id="tok-scopes"></div>
      <div id="tok-onetime" style="display:none;margin-top:8px;padding:8px;border:1px solid #2ecc71;border-radius:6px;white-space:pre-wrap;word-break:break-all"></div>
      <div style="overflow-x:auto;margin-top:8px"><table id="tok-table" class="t">
        <tr><th>Имя</th><th>Prefix</th><th>Scopes</th><th>Создан</th><th>До</th><th>Последний вызов</th><th>Статус</th><th></th></tr>
      </table></div>
      <div id="tok-audit" style="display:none;margin-top:8px;max-height:220px;overflow-y:auto;font-size:12px" class="mono"></div>
    </div>
  </div>
</div>
</div>

<div id="cfg-v3">
<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">1. Камеры (N)</h3>
  <div class="hint" style="margin-bottom:10px">Каждая камера привязана к чекпоинту (основная для номера). Логин/пароль — на карточке (write-only, rtsp-creds.txt). ONVIF — поиск, профили, RTSP-URL, PTZ.</div>
  <div id="cfg-cams-v3"></div>
  <button class="open" onclick="openCamWizard()">+ Добавить камеру (мастер)</button>
  <button class="st" onclick="cpAddCam()">+ Добавить камеру (legacy)</button>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">2. Чекпоинты (N) — логика проезда</h3>
  <div class="hint" style="margin-bottom:10px">Чекпоинт — точка контроля (въезд/выезд/парковка). Датчики и актуаторы — по устройствам (секция 3): канал одного устройства не может обслуживать два чекпоинта; reserved-каналы (автоматика заказчика) блокируются.</div>
  <div id="cfg-cps"></div>
  <button class="st" onclick="cpAddCp()">+ Добавить чекпоинт</button>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">3. Устройства (контроллеры / актуаторы)</h3>
  <div class="hint" style="margin-bottom:10px">Физические устройства: контроллеры (Modbus), ONVIF-камеры, dry (демо), webhook (любой HTTP). Reserved-каналы — какие DI/DO заняты автоматикой заказчика (не использовать).</div>
  <div id="cfg-devs"></div>
  <button class="st" onclick="devAdd()">+ Добавить устройство</button>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">4. ANPR (anpr-pipeline)</h3>
  <div class="fld">
    <label>Форматы номеров для распознавания</label>
    <div id="cfg-formats" style="margin:4px 0"></div>
    <div class="hint">Записываются в файл .env (ANPR_PLATE_FORMATS) и действуют после перезапуска anpr-web (кнопка ниже). anpr-feed не трогаем — подхватит сам.</div>
  </div>
  <div class="fld">
    <label>Порог обнаружения (0–1)</label>
    <input type="number" step="0.05" min="0.05" max="0.95" data-path="anpr.detector_conf_threshold" style="width:90px">
    <div class="hint">Насколько уверенно детектор должен видеть «табличку». Чем выше — тем строже: меньше ложных, больше пропусков. Применяется к LPR-снапшотам со следующего кадра; к pipeline anpr-web — после его перезапуска.</div>
  </div>
  <div class="fld">
    <label>Децимация кадров (1 из N в ANPR)</label>
    <input type="number" data-path="anpr.feed.decimate" style="width:70px">
    <div class="hint">Снижает нагрузку на ANPR. Hot: anpr-feed подхватит за ~10 с без рестарта.</div>
  </div>
  <div class="btns" style="margin-top:8px">
    <button class="st" onclick="anprWebRestart()">Перезапустить anpr-web</button>
    <span class="hint">С подтверждением и записью в журнал. anpr-feed не перезапускается (исключён).</span>
  </div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">5. Тень / распознавание (kpp-shadow)</h3>
  <div class="fld"><label>Порог обнаружения движения</label>
    <input type="number" step="0.001" data-path="shadow.motion_thresh" style="width:90px">
    <div class="hint">Разница двух кадров, выше которой считаем «есть машина». Ниже — чувствительнее (норма 0.012). Hot: без рестарта.</div></div>
  <div class="fld"><label>Интервал сравнения кадров, с</label>
    <input type="number" data-path="shadow.motion_check_s" style="width:80px">
    <div class="hint">Как часто сравнивать кадры на движение. Hot: без рестарта.</div></div>
  <div class="fld"><label>Пауза между «двумя разными машинами», с</label>
    <input type="number" data-path="shadow.car_session_gap_s" style="width:80px">
    <div class="hint">Столько секунд без движения — и сессия предыдущей машины закрыта. Hot: без рестарта.</div></div>
  <div class="fld"><label>Повторно распознавать один номер не чаще, с</label>
    <input type="number" data-path="shadow.lpr_dedup_s" style="width:80px">
    <div class="hint">Дубли того же номера за это время в проезды не пишутся. Hot: без рестарта.</div></div>
  <div class="fld"><label>Интервал снимков, с</label>
    <input type="number" step="0.1" data-path="shadow.poll_s" style="width:70px">
    <div class="hint">Как часто снимать кадр. Hot: без рестарта.</div></div>
  <div class="fld"><label>Лимит снимков в день, шт</label>
    <input type="number" data-path="shadow.max_snaps_day" style="width:80px">
    <div class="hint">Защита от переполнения диска. Hot: без рестарта.</div></div>
  <div class="fld"><label>Ширина снимка, px</label>
    <input type="number" data-path="shadow.snap_width" style="width:80px">
    <div class="hint">Норма 1280 px: номер ~200 px по ширине, детектор его «видит». Hot: без рестарта.</div></div>
  <div class="fld"><label>Масштаб кадра номера (апскейл)</label>
    <input type="number" step="0.1" data-path="shadow.lpr_scale" style="width:70px">
    <div class="hint">Увеличение малого кадра перед OCR (1.0 = без изменения). Hot: без рестарта.</div></div>
  <div class="fld"><label>Кто пишет таблицу проездов (KPP_CROSSINGS)</label>
    <select data-path="shadow.crossings_source" style="width:320px">
      <option value="shadow">shadow — по камерам (статус-кво)</option>
      <option value="di">di — по фото-датчикам (LIVE, после разводки)</option>
      <option value="both">both — сверка обоих контуров</option>
    </select>
    <div class="hint">shadow = проезды по движению в кадре; di = по фото-датчикам (dry-режим до финализации разводки). Hot: без рестарта.</div></div>
  <div class="fld"><label>DI-контур (опрос датчиков)</label>
    <label style="font-weight:400"><input type="checkbox" data-path="di_poll"> включать di_poll</label>
    <div class="hint">Опрос DI0–3 и запись событий (dry-режим: шлагбаумы не реагируют, пока это dry). Hot: без рестарта.</div></div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">Пребывание (dwell: overstay + повторный въезд)</h3>
  <div class="fld"><label>Порог overstay, мин (0 — выкл)</label>
    <input type="number" data-path="dwell.overstay_minutes" style="width:100px">
    <div class="hint">Машина на территории дольше порога (in-progress пребывание) → событие «overstay» в инциденты/журнал (номер, чекпоинт, минуты). Одно событие на пребывание (не спамит). Hot: без рестарта. Дефолт 480 (8 ч).</div></div>
  <div class="fld"><label>Повторный въезд без выезда</label>
    <select data-path="dwell.policy" style="width:380px">
      <option value="last">last — новый визит закрывает старый (старый → «брак/orphan», в статистику не идёт)</option>
      <option value="ignore">ignore — повторный въезд не создаёт новый визит (первый въезд продолжает идти)</option>
    </select>
    <div class="hint">Что делать, если машина «на территории», а на въезде снова её номер. Hot: без рестарта.</div></div>
</div>

<div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 4px">6. Безопасность / сервисы</h3>
  <div class="fld"><label>Сухой режим</label>
    <label style="font-weight:400"><input type="checkbox" data-path="dry_run"> dry_run — без живых реле</label>
    <div class="hint">Все решения считаются и записываются, но шлагбаумы не движутся. Страховка на отладке. Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Тестовые камеры</label>
    <label style="font-weight:400"><input type="checkbox" data-path="dev_cams"> dev_cams — mock-камеры</label>
    <div class="hint">Без сети: генерируются тестовые кадры. Рестарт: kpp.</div></div>
  <div class="fld"><label>Логин UI</label>
    <input type="text" data-path="ui.user" style="width:120px">
    <div class="hint">Логин для входа в эту панель. Hot: без рестарта (может попросить перелогиниться).</div></div>
  <div class="fld"><label>Пароль UI (пусто = не менять)</label>
    <input type="password" data-path="ui.pass" placeholder="••••" style="width:150px" autocomplete="new-password">
    <div class="hint">Write-only: показан маской, хранится только в config.json (0600). Hot: без рестарта.</div></div>
  <div class="fld"><label>База (Firebird; чтение/запись только наших KPP-таблиц)</label>
    <input type="text" data-path="repo.host" style="width:130px">
    <input type="number" data-path="repo.port" style="width:70px">
    <input type="text" data-path="repo.database" style="width:230px" placeholder="путь к .fdb">
    <input type="text" data-path="repo.user" style="width:100px">
    <input type="password" data-path="repo.password" placeholder="•••• (пусто = не менять)" style="width:160px" autocomplete="new-password">
    <div class="hint">Адрес, порт, путь к базе, логин, пароль (write-only). Рестарт: kpp + shadow.</div></div>
  <div class="fld"><label>Публичный REST /v1 (API-токены)</label>
    <label style="font-weight:400"><input type="checkbox" data-path="api.enabled"> /v1 включён</label>
    rate-limit <input type="number" data-path="api.rate_limit_per_min" style="width:80px"> req/min (per-IP)
    <div class="hint">Публичное API /v1 (crossings/analytics/vehicles/db/actuate/config) — только по токенам; UI остаётся на локальном Basic. Hot: без рестарта. Откат — выключить флажок.</div></div>
  <div class="fld"><label>API-токены (публичный /v1)</label>
    <div id="tok-box" style="width:100%">
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
        <input type="text" id="tok-name" style="width:180px" placeholder="имя (bitrix-integration)">
        <select id="tok-ttl" style="width:90px">
          <option value="1d">1 день</option>
          <option value="30d" selected>30 дней</option>
          <option value="1y">1 год</option>
          <option value="never">без срока</option>
        </select>
        <button class="st" onclick="tokCreate()">+ Создать</button>
      </div>
      <div style="margin-top:6px" id="tok-scopes"></div>
      <div id="tok-onetime" style="display:none;margin-top:8px;padding:8px;border:1px solid #2ecc71;border-radius:6px;white-space:pre-wrap;word-break:break-all"></div>
      <div style="overflow-x:auto;margin-top:8px"><table id="tok-table" class="t">
        <tr><th>Имя</th><th>Prefix</th><th>Scopes</th><th>Создан</th><th>До</th><th>Последний вызов</th><th>Статус</th><th></th></tr>
      </table></div>
      <div id="tok-audit" style="display:none;margin-top:8px;max-height:220px;overflow-y:auto;font-size:12px" class="mono"></div>
    </div>
    <div class="hint">Скоп: read-only — по умолчанию. write:config / control:actuator — с подтверждением (публичная поверхность). Значение токена показывается ОДИН раз при создании/ротации — храните его в секретах. Audit: последние 200 вызовов (ts, IP, endpoint, scope, status).</div></div>
  <div class="fld"><label>7. Интеграции (webhooks out, Telegram, внешние системы) <span style="font-weight:400;color:#8fa1b8">— hot, без рестарта</span></label>
    <div id="integ-wrap">
      <h3 style="margin:0 0 6px">7. Интеграции (webhooks out, Telegram, внешние системы)</h3>
      <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:8px">
        <input type="text" id="wh-name" style="width:150px" placeholder="имя (bitrix24)">
        <input type="text" id="wh-url" style="width:280px" placeholder="https://host/hook (http/https)">
        <button class="st" onclick="whSave()">+ Сохранить</button>
        <button class="st" onclick="whTest()" style="background:#233;color:#2ecc71;border:1px solid #2ecc71;border-radius:6px;padding:4px 10px;cursor:pointer">тестовое событие</button>
        <span id="wh-msg" style="font-size:12px;color:#8fa1b8"></span>
      </div>
      <div style="overflow-x:auto"><table id="wh-table" class="t">
        <tr><th>Имя</th><th>URL</th><th>Категории</th><th>Секрет</th><th>Доставки</th><th>Последнее</th><th></th></tr>
      </table></div>
      <div id="wh-events" style="margin-top:6px"></div>
      <div id="wh-status" style="margin-top:8px;max-height:200px;overflow-y:auto;font-size:12px" class="mono"></div>
      <div style="margin-top:10px;padding-top:8px;border-top:1px solid #2a3a55">
        <b>Telegram (плагин tg-notifier)</b>
        <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:6px">
          <label style="font-weight:400"><input type="checkbox" id="tg-enabled"> включить</label>
          <input type="text" id="tg-chat" style="width:160px" placeholder="chat_id (123456789)">
          <input type="password" id="tg-token" style="width:200px" placeholder="токен бота (write-only)">
          <button class="st" onclick="tgSave()">сохранить</button>
          <span id="tg-msg" style="font-size:12px;color:#8fa1b8"></span>
        </div>
        <div id="tg-status" style="margin-top:6px;font-size:12px" class="mono"></div>
        <div class="hint" style="margin-top:4px">Токен — только в vault (0600), в UI/логах не показывается. Без vault — хранение недоступно. События → Telegram Bot API (stdlib, без зависимостей).</div>
      </div>
      <div style="margin-top:10px;padding-top:8px;border-top:1px solid #2a3a55">
        <b>Внешние системы (задел)</b>
        <div style="display:flex;gap:14px;flex-wrap:wrap;margin-top:6px;font-size:12px">
          <span><b>Bitrix24</b> — <span id="b24-state">выкл</span><br><span style="color:#8fa1b8">через webhook out: создайте webhook «bitrix24» с URL rest endpoint (см. .docs/integrations.md, готовый пример)</span></span>
          <span><b>1C</b> — <span id="onec-state">выкл</span><br><span style="color:#8fa1b8">через webhook out: POST в HTTP-сервис 1C (см. .docs/integrations.md)</span></span>
        </div>
      </div>
    </div>
    <div class="hint">Подпись: HMAC-SHA256 в заголовке X-KPP-Signature (секрет per-webhook, vault). Delivery: retry 3x (backoff), очередь в памяти, дедж 30 с, burst 10/s. Статусы — последние доставки/ошибки (человекочитаемо).</div></div></div>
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
 <div class="card" style="margin-top:14px">
  <h3 style="margin:0 0 6px">Пребывание (KPP_VISITS: въезд → выезд)</h3>
  <div class="grid">
   <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">Сейчас на территории</div><div id="an-dwell-onsite" style="font-size:15px;font-weight:700;margin-top:4px">—</div><div id="an-dwell-onsite-who" style="font-size:12px;color:#8fa1b8;margin-top:4px"></div></div>
   <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">Среднее за день (последний день с визитами)</div><div id="an-dwell-mean-day" style="font-size:26px;font-weight:700">—</div><div id="an-dwell-mean-day-sub" style="font-size:12px;color:#8fa1b8;margin-top:4px"></div></div>
   <div class="card" style="text-align:center"><div style="font-size:12px;color:#8fa1b8">Визитов закрыто за период</div><div id="an-dwell-closed" style="font-size:26px;font-weight:700">—</div><div id="an-dwell-closed-sub" style="font-size:12px;color:#8fa1b8;margin-top:4px"></div></div>
  </div>
  <div class="grid" style="margin-top:12px">
   <div class="card" style="margin:0"><h3 style="margin:0 0 6px">Топ-10 по суммарному времени</h3><table id="an-dwell-top"></table></div>
   <div class="card" style="margin:0">
    <h3 style="margin:0 0 6px">Визиты (фильтр по машине)</h3>
    <input id="an-dwell-plate" placeholder="например A123BB196" style="width:160px;background:#16202f;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:3px 8px;font-size:12px" oninput="anDwellTable()">
    <table id="an-dwell" style="margin-top:6px"></table>
   </div>
  </div>
  <div class="hint" style="margin-top:6px">Экспорт (кнопки сверху) — xlsx/csv: лист/секция «Визиты» + «По машинам». Overstay-события — в «Инциденты» выше.</div>
 </div>
</div>

<div id="tab6" class="hidden">
 <div class="card">
  <h3 style="margin:0 0 8px">LPR-модели (плагинные readers)</h3>
  <div id="lpr-env" class="hint" style="margin-top:0;font-weight:700"></div>
  <div class="hint" style="margin-top:2px">Смена — без правки ядра (config lpr.active, hot: kpp-shadow перечитывает на каждом цикле). Текущая live-модель fast-plate-ocr — из env KPP_LPR_MODEL.</div>
  <div id="lpr-cards" class="grid" style="margin-top:10px">…</div>
 </div>
 <div class="grid" style="margin-top:12px">
  <div class="card" style="margin:0">
   <h3 style="margin:0 0 6px">A/B-тест</h3>
   <div style="font-size:13px;margin-bottom:6px">Доля проездов, которую прогоняет <b>второй</b> reader (paddle-задел): hash-номера — стабильно. Результат хранится рядом (second_result).</div>
   <select id="lpr-ab" style="width:120px;background:#16202f;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 8px">
    <option value="off">выкл</option><option value="50">50/50</option><option value="100">100%</option>
   </select>
   <button onclick="lprAbSave()" style="margin-left:6px;background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">Применить</button>
   <div id="lpr-ab-status" class="lamp-txt" style="margin-top:6px"></div>
   <div id="lpr-ab-report" style="margin-top:10px">…</div>
  </div>
  <div class="card" style="margin:0">
   <h3 style="margin:0 0 6px">Live-статистика (shadow)</h3>
   <div id="lpr-stats">…</div>
  </div>
 </div>
 <div class="card" style="margin-top:12px">
  <h3 style="margin:0 0 6px">Датасет для fine-tune (из подтверждённых проездов)</h3>
  <div class="hint" style="margin-top:0">Подтверждённый проезд = номер в базе KPP_CARS (in_db) + сохранённый кроп (shadow/crops). Формат — fast-plate-ocr fine-tune CSV. Как дообучить — .docs/lpr-training.md.</div>
  <div style="margin-top:8px">
   <span>Имя</span>
   <input id="ds-name" placeholder="например 2026-12-entry" style="width:220px;background:#16202f;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 8px;font-size:13px">
   <span>Период</span>
   <select id="ds-days" style="background:#16202f;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 8px"><option value="1">1 день</option><option value="7" selected>7 дней</option><option value="30">30 дней</option><option value="90">90 дней</option></select>
   <span>Чекпоинт</span>
   <select id="ds-cp" style="background:#16202f;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 8px"><option value="">оба</option><option value="entry">въезд</option><option value="exit">выезд</option></select>
   <button onclick="dsCreate()" style="background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">Создать</button>
   <span id="ds-status" class="lamp-txt" style="margin-left:8px"></span>
  </div>
  <table id="ds-list" style="margin-top:10px"></table>
 </div>
</div>

<script>
function showTab(n){
  document.querySelectorAll('.tabs .tab').forEach((t,i)=>t.classList.toggle('on', i===n));
  for(let i=0;i<7;i++) document.getElementById('tab'+i).classList.toggle('hidden', i!==n);
  if(n===3) loadDi();
  if(n===4) loadCfg();
  if(n===5) loadAnalytics();
  if(n===6) loadLpr();
}
// ---- Faza 7.5: LPR-таб (readers / A-B / датасеты)
async function loadLpr(){
  try{
    const r = await fetch('/api/lpr'); const j = await r.json();
    document.getElementById('lpr-env').textContent = 'live-модель (env KPP_LPR_MODEL): ' + j.env_model;
    const gc = document.getElementById('lpr-cards');
    gc.innerHTML = '';
    for(const rd of j.readers){
      const st = rd.status || {};
      const d = document.createElement('div');
      d.className = 'card'; d.style.margin = '0';
      let html = '<div style="font-weight:700;font-size:15px">'+ rd.name +
        (rd.active ? ' <span class="tag ok">активная</span>' : '') + '</div>' +
        '<div class="hint" style="margin-top:2px">'+ rd.desc + '</div>' +
        '<table style="margin-top:6px"><tr><td>версия</td><td>'+(st.version||'—')+'</td>' +
        '<td>лицензия</td><td>'+ rd.license +'</td></tr>' +
        '<tr><td>форматы</td><td colspan="3">'+ rd.formats.join(', ') +'</td></tr>' +
        '<tr><td>двигатель</td><td colspan="3">'+ rd.engine +'</td></tr></table>' +
        (st.available
          ? '<div class="hint" style="margin-top:6px">установлен</div>'
          : '<div class="hint" style="margin-top:6px;color:#e2a3a3">'+(st.detail||'не установлен')+'</div>') +
        (!rd.active ? '<button data-lpr-act="'+ rd.id +'" style="margin-top:8px;background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:4px 10px;cursor:pointer">сделать активной</button>' : '');
      d.innerHTML = html;
      gc.appendChild(d);
    }
    // A/B: выборка + отчёт + live-статистика + датасеты
    document.getElementById('lpr-ab').value = j.ab_test || 'off';
    const ab = j.ab_report || {};
    const ar = document.getElementById('lpr-ab-report');
    if(ab.n){
      ar.innerHTML = '<table><tr><th>показатель</th><th>основной</th><th>второй ('+ab.second_reader+')</th></tr>' +
        '<tr><td>проездов с A/B</td><td colspan="2">'+ab.n+' (подтверждено: '+ab.n_confirmed+')</td></tr>' +
        '<tr><td>accuracy на подтверждённых</td><td>'+(ab.main_acc==null?'—':Math.round(ab.main_acc*100)+'%')+'</td><td>'+(ab.second_acc==null?'—':Math.round(ab.second_acc*100)+'%')+'</td></tr>' +
        '<tr><td>средний conf</td><td>'+(ab.main_avg_conf==null?'—':ab.main_avg_conf)+'</td><td>'+(ab.second_avg_conf==null?'—':ab.second_avg_conf)+'</td></tr>' +
        '<tr><td>средняя latency, мс</td><td>'+(ab.main_avg_latency_ms==null?'—':ab.main_avg_latency_ms)+'</td><td>'+(ab.second_avg_latency_ms==null?'—':ab.second_avg_latency_ms)+'</td></tr></table>' +
        '<div class="hint" style="margin-top:6px">Основной = активный reader (номер в строке проезда — его чтение). Второй — '+ (j.second_reader||'') +', доля lpr.ab_test.</div>';
    } else {
      ar.innerHTML = '<div class="hint">A/B-данных пока нет (lpr.ab_test выключен или ещё не было проездов с кропом).</div>';
    }
    const s = j.stats || {};
    document.getElementById('lpr-stats').innerHTML =
      '<table><tr><td>LPR-прогонов</td><td>'+(s.n_main||0)+'</td></tr>' +
      '<tr><td>средняя latency, мс</td><td>'+(s.main_avg_latency_ms==null?'—':s.main_avg_latency_ms)+'</td></tr>' +
      '<tr><td>средний conf</td><td>'+(s.main_avg_conf==null?'—':s.main_avg_conf)+'</td></tr>' +
      '<tr><td>A/B прогонов</td><td>'+(s.n_ab||0)+'</td></tr>' +
      '<tr><td>A/B средняя latency, мс</td><td>'+(s.ab_avg_latency_ms==null?'—':s.ab_avg_latency_ms)+'</td></tr></table>' +
      '<div class="hint" style="margin-top:6px">Наполняется kpp-shadow в live-режиме (dev-сервер без shadow — пусто).</div>';
    const tb = document.getElementById('ds-list');
    while(tb.rows.length > 0) tb.deleteRow(-1);
    const head = document.createElement('tr');
    head.innerHTML = '<th>имя</th><th>кропов</th><th>номеров</th><th>создан</th><th></th>';
    tb.appendChild(head);
    for(const ds of (j.datasets||[])){
      const tr = document.createElement('tr');
      tr.innerHTML = '<td><b>'+ds.name+'</b></td><td>'+ds.n_crops+'</td><td>'+ds.plates+'</td>' +
        '<td>'+(ds.created_ts?new Date(ds.created_ts*1000).toLocaleString('ru'):'—')+'</td>' +
        '<td></td>';
      const td = tr.lastElementChild;
      const bExp = document.createElement('button');
      bExp.textContent = 'экспорт zip';
      bExp.style.cssText = 'margin-right:6px;background:#233;color:#dfe8f5;border:1px solid #3a4a63;border-radius:6px;padding:3px 8px;cursor:pointer';
      bExp.onclick = function(){ dsExport(ds.name); };
      const bDel = document.createElement('button');
      bDel.textContent = 'удалить';
      bDel.style.cssText = 'background:#3a2530;color:#e2a3a3;border:1px solid #5a3540;border-radius:6px;padding:3px 8px;cursor:pointer';
      bDel.onclick = function(){ dsDelete(ds.name); };
      td.appendChild(bExp); td.appendChild(bDel);
      tb.appendChild(tr);
    }
    // кнопки «сделать активной» (data-lpr-act)
    document.querySelectorAll('[data-lpr-act]').forEach(function(b){
      b.onclick = function(){ lprSetActive(b.getAttribute('data-lpr-act')); };
    });
  }catch(e){ console.error('loadLpr', e); }
}
async function _cfgSetLpr(key, value){
  const r = await fetch('/api/config'); const j = await r.json();
  j.config.lpr = j.config.lpr || {};
  j.config.lpr[key] = value;
  const p = await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(j.config)});
  const pj = await p.json();
  return {ok: p.ok, j: pj};
}
async function lprSetActive(id){
  if(!confirm('Сделать «'+id+'» активной? Применяется kpp-shadow без рестарта (новые чтения).')) return;
  const {ok, j} = await _cfgSetLpr('active', id);
  const st = document.getElementById('lpr-ab-status');
  st.textContent = ok ? 'Активная модель: '+id+' (hot, без рестарта)' : 'Ошибка: '+(j.detail||'');
  st.className = 'lamp-txt ' + (ok ? 'ok' : 'bad');
  loadLpr();
}
async function lprAbSave(){
  const v = document.getElementById('lpr-ab').value;
  const {ok, j} = await _cfgSetLpr('ab_test', v);
  const st = document.getElementById('lpr-ab-status');
  st.textContent = ok ? 'A/B: ' + (v==='off' ? 'выкл' : v + '%') + ' (hot, без рестарта)' : 'Ошибка: ' + (j.detail||'');
  st.className = 'lamp-txt ' + (ok ? 'ok' : 'bad');
  loadLpr();
}
async function dsCreate(){
  const body = {name: document.getElementById('ds-name').value.trim(),
                days: parseInt(document.getElementById('ds-days').value, 10),
                cp: document.getElementById('ds-cp').value || null};
  const st = document.getElementById('ds-status');
  const r = await fetch('/api/lpr/dataset', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json();
  st.textContent = r.ok ? ('создан: '+j.n+' кропов, '+j.plates+' номеров' + (j.skipped ? ' (пропущено '+j.skipped+')' : '')) : ('Ошибка: '+(j.error||''));
  st.className = 'lamp-txt ' + (r.ok ? 'ok' : 'bad');
  loadLpr();
}
function dsExport(name){ window.open('/api/lpr/dataset/export?name='+encodeURIComponent(name), '_blank'); }
async function dsDelete(name){
  if(!confirm('Удалить датасет «'+name+'» (кропы + CSV)?')) return;
  await fetch('/api/lpr/dataset?name='+encodeURIComponent(name), {method:'DELETE'});
  loadLpr();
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
      '</td><td><button class="st" onclick="editCar(\\''+c.plate+'\\')">изм</button> '+
      '<button class="close" onclick="delCar(\\''+c.plate+'\\')">удал</button></td>';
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
      // ФАЗА 7.8: DI камеры — source camera:{id}:{port} (вместо DI-номера)
      const who = e.source ? '<b style="color:#8fa1b8">'+e.source+'</b>' : ('DI' + e.di);
      tr.innerHTML = '<td>' + new Date(e.ts*1000).toLocaleString('ru') + '</td><td>' + who +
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
    anDwell(j.m5_dwell);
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
// ------------------------------------------------------------ пребывание (7.4)
let _dwellData = null;
function _fmtDurMin(s){
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s/3600), m = Math.floor((s%3600)/60);
  return h ? h+' ч '+(m?m+' мин':'') : (m ? m+' мин' : Math.round(s/60)+' мин');
}
function anDwell(d){
  if(!d) return;
  _dwellData = d;
  const os = d.on_site||[];
  document.getElementById('an-dwell-onsite').textContent = os.length;
  document.getElementById('an-dwell-onsite-who').innerHTML =
    os.length ? os.map(v=>v.plate+' · '+(new Date(v.since*1000).toLocaleString('ru'))+' ('+_fmtDurMin(v.dur_s)+')').join('; ') : 'пусто';
  const days = Object.keys(d.by_day||{});
  if(days.length){
    const last = days[days.length-1];
    document.getElementById('an-dwell-mean-day').textContent = _fmtDurMin(d.by_day[last].mean_s);
    document.getElementById('an-dwell-mean-day-sub').textContent = last+' · визитов: '+d.by_day[last].visits;
  } else {
    document.getElementById('an-dwell-mean-day').textContent = '—';
    document.getElementById('an-dwell-mean-day-sub').textContent = 'визитов за период нет';
  }
  document.getElementById('an-dwell-closed').textContent = d.closed;
  document.getElementById('an-dwell-closed-sub').textContent =
    (d.closed? 'среднее '+_fmtDurMin(d.mean_s)+' · максимум '+_fmtDurMin(d.max_s) : '—')+
    (d.orphan? ' · брак (повторный въезд): '+d.orphan : '');
  anTable('an-dwell-top', ['Номер','Визитов','Суммарно','Среднее','Максимум'],
    (d.top||[]).map(s=>[s.plate, s.visits, _fmtDurMin(s.total_s),
                        _fmtDurMin(s.mean_s), _fmtDurMin(s.max_s)]));
  anDwellTable();
}
function anDwellTable(){
  if(!_dwellData) return;
  const q = (document.getElementById('an-dwell-plate')?.value||'').trim().toUpperCase();
  let rows = _dwellData.visits||[];
  if(q) rows = rows.filter(v=>v.plate.includes(q));
  const shown = rows.slice(0,100);
    anTable('an-dwell', ['Машина','Въезд','Выезд','Время','Статус',''],
    shown.map(v=>[v.plate||'(без номера)',
      new Date(v.entry_ts*1000).toLocaleString('ru'),
      v.exit_ts? new Date(v.exit_ts*1000).toLocaleString('ru') : '—',
      v.in_progress? '… ('+_fmtDurMin(v.dur_s)+')' : _fmtDurMin(v.dur_s),
      v.status==='open'? 'на территории' : (v.status==='orphan'? 'брак' : 'закрыт'),
      ((v.status==='open'||v.status==='orphan') && v.plate) ? '<button onclick="visitClose(\\''+v.plate+'\\')" style="background:#233;color:#f0b429;border:1px solid #f0b429;border-radius:6px;padding:2px 8px;font-size:11px;cursor:pointer">Закрыть</button>' : '']));
  if(rows.length > shown.length)
    document.getElementById('an-dwell').insertAdjacentHTML('beforeend',
      '<tr><td colspan="6" style="color:#8fa1b8">… ещё '+(rows.length-shown.length)+' (фильтр по машине)</td></tr>');
}
// Faza 7.6: ручное закрытие open/orphan-визита (confirm + аудит)
async function visitClose(plate){
  if(!confirm('Закрыть визит '+plate+' вручную?\\\\n(orphan/in-progress → закрыт, выход=текущее время; действие в аудите)')) return;
  try{
    const r = await fetch('/api/visits/close', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({plate, confirm:true})});
    const j = await r.json();
    if(!r.ok) alert('Не удалось: '+(j.detail||r.status));
    else loadAnalytics();
  }catch(e){ alert('Ошибка: '+e); }
}
// ------------------------------------------------------------ настройки (v2)
const FMTS = ["ru","kz","by","de","fr","it","es","be","pt","tr"];
let _cfg = null, _cfgToken = null;
let _drivers = null;  // реестр драйверов (7.1c): [{kind,name,params,builtin,origin}]
async function loadDrivers(){
  try{
    const r = await fetch('/api/drivers'); const j = await r.json();
    _drivers = j.drivers||[];
  }catch(e){ _drivers = null; console.error('drivers:', e); }
}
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
const _onvif = {};   // {devs:[], caps_<cam>, profs_<cam>}
let _cfgCreds = {};  // {cam: {user, pass:'••••'}} из GET /api/config

function _esc(s){return (s==null?'':String(s)).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;');}
function _urlHint(name){
  const sel = document.querySelector('select[data-path="cameras.'+name+'.source"]');
  const src = (sel && sel.value) || getPath(_cfg||{}, 'cameras.'+name+'.source')||'rtsp';
  const map = {
    rtsp: 'RTSP-поток. Формат: rtsp://@host:554/path (БЕЗ пароля — пароль в поле «Пароль» ниже).',
    http: 'HTTP-источник (MJPEG). Формат: http://host/path — MJPEG-страница камеры или монитора.',
    onvif: 'URL берётся из ONVIF-профиля (RTSP URI). Заполните кнопкой «Профили + добавить» ниже — ручное исправление возможно.'
  };
  return map[src]||map.rtsp;
}
function updUrlHint(name){
  const el = document.getElementById('urlhint-'+name);
  if(el) el.textContent = _urlHint(name);
}
function _diOpts(v){
  return [0,1,2,3].map(i=>'<option value="'+i+'"'+(i===v?' selected':'')+'>DI'+i+'</option>').join('');
}
function _logicCard(name, c){
  const title = name==='entry' ? 'Въезд (.60)' : 'Выезд (.64)';
  const sel = (path, cur, opts) => { let h='<select data-path="'+path+'" onchange="lgUpdate(\\''+name+'\\')" style="width:220px">';
    for(const o of opts) h+='<option value="'+o.value+'"'+(o.value===String(cur)?' selected':'')+'>'+o.t+'</option>';
    return h+'</select>'; };
  return '<div style="border-bottom:1px solid #26303f;padding-bottom:14px;margin-bottom:14px">'+
    '<b style="font-size:14px">'+title+'</b>'+
    '<svg viewBox="0 0 640 64" style="width:100%;max-width:640px;height:auto;margin:8px 0">'+
      '<defs><marker id="arr-'+name+'" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto"><path d="M0,0 L6,3 L0,6 z" fill="#4a5a73"/></marker></defs>'+
      '<rect x="8" y="16" width="90" height="32" rx="6" fill="#22304a" stroke="#3a4a63"/>'+
      '<text x="53" y="36" font-size="12" fill="#cfe0f5" text-anchor="middle">Камера</text>'+
      '<line x1="98" y1="32" x2="148" y2="32" stroke="#4a5a73" marker-end="url(#arr-'+name+')"/>'+
      '<rect x="150" y="16" width="130" height="32" rx="6" fill="#2a3550" stroke="#4a5a73"/>'+
      '<text x="215" y="36" font-size="12" fill="#cfe0f5" text-anchor="middle">Датчик перед</text>'+
      '<text id="lg-di1-'+name+'" x="215" y="58" font-size="11" fill="#7fd79a" text-anchor="middle">DI'+(c.di_before??'-')+'</text>'+
      '<line x1="280" y1="32" x2="324" y2="32" stroke="#4a5a73" marker-end="url(#arr-'+name+')"/>'+
      '<rect x="326" y="8" width="84" height="48" rx="6" fill="#3a2c14" stroke="#8a6d2f"/>'+
      '<text x="368" y="36" font-size="12" fill="#ffd97a" text-anchor="middle">Шлагбаум</text>'+
      '<line x1="410" y1="32" x2="456" y2="32" stroke="#4a5a73" marker-end="url(#arr-'+name+')"/>'+
      '<rect x="458" y="16" width="130" height="32" rx="6" fill="#2a3550" stroke="#4a5a73"/>'+
      '<text x="523" y="36" font-size="12" fill="#cfe0f5" text-anchor="middle">Датчик после</text>'+
      '<text id="lg-di2-'+name+'" x="523" y="58" font-size="11" fill="#7fd79a" text-anchor="middle">DI'+(c.di_after??'-')+'</text>'+
    '</svg>'+
    '<div class="fld"><label>Датчик перед шлагбаумом (машина подходит)</label>'+
      '<select data-path="checkpoints.'+name+'.di_before" style="width:90px" onchange="lgUpdate(\\''+name+'\\')">'+_diOpts(c.di_before)+'</select>'+
      '<div class="hint">Фото-датчик перед шлагбаумом. Номера 0–3 (4–5 — hands-off). Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Датчик после шлагбаума (машина уехала)</label>'+
      '<select data-path="checkpoints.'+name+'.di_after" style="width:90px" onchange="lgUpdate(\\''+name+'\\')">'+_diOpts(c.di_after)+'</select>'+
      '<div class="hint">Фото-датчик после шлагбаума: машина доехала. Номера 0–3. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Когда машина пересекла линию:</label>'+
      sel('checkpoints.'+name+'.open_on', c.open_on??'plate',
          [{value:'manual', t:'только записать (шлагбаум не трогать)'},
           {value:'plate', t:'записать и открыть шлагбаум'}]) +
      '<div class="hint">«Только записать» — решение за оператором (кнопка на панели). «Открыть шлагбаум» — при включённом авто-открытии ниже. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Разрешить авто-открытие шлагбаума</label>'+
      '<label style="font-weight:400"><input type="checkbox" data-path="checkpoints.'+name+'.auto_open"> разрешено</label>'+
      '<div class="hint">Если выключено — шлагбаум не открывается автоматически ни при каких настройках. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Машина не доехала (датчик после не сработал):</label>'+
      sel('checkpoints.'+name+'.stray_after', c.stray_after??'alarm',
          [{value:'alarm', t:'уведомить (сигнал + журнал)'},
           {value:'log', t:'только в журнал'},
           {value:'ignore', t:'игнорировать'}]) +
      '<div class="hint">Что делать, если датчик после шлагбаума не подтвердил проезд. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Интервал повторных срабатываний, с</label>'+
      '<input type="number" data-path="checkpoints.'+name+'.cooldown_s" style="width:80px">'+
      '<div class="hint">Пауза после срабатывания, пока датчик не «успокоился» (защита от повторных). Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Дополнительно: реле открыть/закрыть, удержание, дубли, фото</label>'+
      'R-открыть <select data-path="checkpoints.'+name+'.open_relay" style="width:66px">'+[0,1,2,3].map(i=>'<option value="'+i+'"'+(i===c.open_relay?' selected':'')+'>R'+i+'</option>').join('')+'</select> '+
      'R-закрыть <select data-path="checkpoints.'+name+'.close_relay" style="width:66px">'+[0,1,2,3].map(i=>'<option value="'+i+'"'+(i===c.close_relay?' selected':'')+'>R'+i+'</option>').join('')+'</select> '+
      'макс. удержание <input type="number" data-path="checkpoints.'+name+'.max_open_s" style="width:70px"> с '+
      'фильтр дублей <input type="number" data-path="checkpoints.'+name+'.dedupe_s" style="width:66px"> с '+
      'действительность фото <input type="number" data-path="checkpoints.'+name+'.capture_ttl_s" style="width:70px"> с'+
      '<div class="hint">Реле 0–3 (hands-off 4–5), удержание шлагбаума, повторные события с того же датчика, срок действия съёмки номера. Рестарт-значимые: только маппинг датчиков (DI) и реле.</div></div>'+
    '<div class="fld"><label>Выезд без заезда / въезд без номера</label>'+
      'выезд без заезда: <select data-path="checkpoints.'+name+'.exit_without_entry" style="width:150px">'+
        '<option value="alarm"'+((c.exit_without_entry??'alarm')==='alarm'?' selected':'')+'>уведомить</option>'+
        '<option value="log"'+((c.exit_without_entry??'alarm')==='log'?' selected':'')+'>только в журнал</option></select> '+
      'въезд без номера: <select data-path="checkpoints.'+name+'.entry_no_plate" style="width:150px">'+
        '<option value="log"'+((c.entry_no_plate??'log')==='log'?' selected':'')+'>только в журнал</option>'+
        '<option value="alarm"'+((c.entry_no_plate??'log')==='alarm'?' selected':'')+'>уведомить</option></select>'+
      '<div class="hint">Инциденты: «машина выехала, не заезжая» и «на въезде номер не прочитан». Hot: без рестарта.</div></div>'+
    '</div>';
}
function lgUpdate(name){
  const c = getPath(_cfg||{}, 'checkpoints.'+name)||{};
  const t1 = document.getElementById('lg-di1-'+name);
  const t2 = document.getElementById('lg-di2-'+name);
  const sel1 = document.querySelector('[data-path="checkpoints.'+name+'.di_before"]');
  const sel2 = document.querySelector('[data-path="checkpoints.'+name+'.di_after"]');
  if(t1 && sel1) t1.textContent = 'DI'+sel1.value;
  if(t2 && sel2) t2.textContent = 'DI'+sel2.value;
}
function _camCard(name, c){
  const cr = (_cfgCreds||{})[name]||{};
  const title = name==='entry' ? 'Камера «Въезд» (.60)' : 'Камера «Выезд» (.64)';
  const srcOpts = ['rtsp','http','onvif'].map(o=>'<option value="'+o+'"'+((c.source||'rtsp')===o?' selected':'')+'>'+o.toUpperCase()+'</option>').join('');
  return '<div style="border-bottom:1px solid #26303f;padding-bottom:14px;margin-bottom:14px">'+
    '<b style="font-size:14px">'+title+'</b> <span class="tag">'+(c.source||'rtsp')+'</span>'+
    (c.source==='onvif' ? ' <span class="tag" style="background:#1c3a2a;color:#7fd79a">URL из ONVIF</span>':'') +
    '<div class="fld" style="margin-top:8px"><label>Источник кадров</label>'+
    '<select data-path="cameras.'+name+'.source" style="width:110px" onchange="updUrlHint(\\''+name+'\\')">'+srcOpts+'</select>'+
    '<div class="hint" id="urlhint-'+name+'">'+_urlHint(name)+'</div></div>'+
    '<div class="fld"><label>URL</label>'+
    '<input type="text" data-path="cameras.'+name+'.url" style="flex:1;min-width:260px" value="'+_esc(c.url||'')+'">'+
    '<div class="hint">Рестарт-значимо: kpp и shadow подхватят после перезапуска.</div></div>'+
    '<div class="fld"><label>Ширина кадра, px / JPEG-качество</label>'+
    '<input type="number" data-path="cameras.'+name+'.snap_width" style="width:80px" value="'+(c.snap_width||1280)+'"> '+
    '<input type="number" data-path="cameras.'+name+'.quality" style="width:60px" value="'+(c.quality||80)+'">'+
    '<div class="hint">Разрешение и сжатие снапов (норма: 1280 px, 80). Рестарт-значимо.</div></div>'+
    '<div class="fld"><label>OSD-маска (таймкод / «Camera 01» в кадре)</label>'+
    '<label style="font-weight:400"><input type="checkbox" data-path="cameras.'+name+'.osd_mask.enabled"> вкл</label> '+
    'tl_w <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.tl_w" style="width:62px"> '+
    'tl_h <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.tl_h" style="width:62px"> '+
    'br_x <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.br_x" style="width:62px"> '+
    'br_y <input type="number" step="0.005" data-path="cameras.'+name+'.osd_mask.br_y" style="width:62px">'+
    '<div class="hint">Закрашивает угол кадра, где камера пишет таймкод/подпись (мешает OCR). Доли 0.05–0.95. Hot: без рестарта.</div>'+
    '<div class="osd-prev" data-cam="'+name+'" style="position:relative;height:64px;background:linear-gradient(#2a3140,#1a2029);border-radius:6px;overflow:hidden;margin-top:6px;max-width:520px">'+
    '<div class="osd-tl" style="position:absolute;left:0;top:0;background:rgba(0,0,0,.92);border:1px solid #a33"></div>'+
    '<div class="osd-br" style="position:absolute;background:rgba(0,0,0,.92);border:1px solid #a33"></div>'+
    '<span style="position:absolute;left:4px;top:2px;font-size:10px;color:#f88">12.06.2026 01:23:45</span>'+
    '<span style="position:absolute;right:4px;bottom:2px;font-size:10px;color:#f88">Camera 01</span>'+
    '</div></div>'+
    '<div class="fld"><label>Логин камеры (RTSP/ONVIF)</label>'+
    '<input type="text" data-creduser="'+name+'" value="'+_esc(cr.user||'')+'" style="width:170px">'+
    '<div class="hint">Для подключения к потоку. Хранится в vault (secrets.db, шифр Fernet) — в config.json/URL/логи не попадает.</div></div>'+
    '<div class="fld"><label>Пароль камеры (пусто = не менять)</label>'+
    '<input type="password" data-credpass="'+name+'" placeholder="••••" style="width:170px" autocomplete="new-password">'+
    '<div class="hint">Write-only: маской (пусто = не менять), в config.json/URL/логи не попадает. Применяется после перезапуска kpp и shadow.</div></div>'+
    '<div class="fld"><label>ONVIF (поиск в сети, профили, RTSP-URL, PTZ)</label>'+
    '<button class="st" onclick="anOnvifDiscover(\\''+name+'\\')"" style="margin-right:6px">Найти камеры ONVIF</button>'+
    '<input type="text" id="onvif-ip-'+name+'" placeholder="IP камеры (например 192.0.2.60)" style="width:220px">'+
    '<button class="st" onclick="anOnvifProfiles(\\''+name+'\\')">Возможности + профили</button>'+
    '<button class="open" id="onvif-add-'+name+'" onclick="anOnvifAdd(\\''+name+'\\')" disabled>Добавить в эту камеру</button>'+
    '<div id="onvif-devs" class="hint" style="margin-top:6px"></div>'+
    '<div id="onvif-prof-'+name+'" style="margin-top:6px;font-size:13px"></div>'+
    '<div id="onvif-ptz-'+name+'" style="margin-top:6px"></div>'+
    '<div id="onvif-msg-'+name+'" class="hint" style="margin-top:4px"></div>'+
    '<div id="onvif-snapdiv-'+name+'" style="margin-top:6px;display:none"><img id="onvif-snap-'+name+'" style="max-width:320px;border-radius:6px" alt="snapshot"></div>'+
    '<div class="hint">Найти камеры ONVIF — поиск по сети (read-only). «Возможности + профили» — спрашивает камеру (read-only). «Добавить» — возьмёт RTSP-URL из профиля и заполнит поля выше (нажмите «Сохранить»). PTZ — только после добавления, если у камеры есть PTZ; команды идут только по явному нажатию.</div>'+
    '</div>'+
    '</div>';
}
function renderCfgV2(cfg){
  _cfg = cfg;
  const cw = document.getElementById('cfg-cams'); cw.innerHTML='';
  for(const [name, c] of Object.entries(cfg.cameras||{})){
    const d = document.createElement('div');
    d.innerHTML = _camCard(name, c||{});
    cw.appendChild(d);
    for(const el of d.querySelectorAll('[data-path]')){
      const v = getPath(cfg, el.dataset.path);
      if(el.type==='checkbox') el.checked = !!v;
      else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
    else if(v!=null) el.value = v;
      if(el.dataset.path.includes('osd_mask')) el.addEventListener('input', ()=>updateOsdPrev(name));
    }
    updateOsdPrev(name);
  }
  const lg = document.getElementById('cfg-logic'); lg.innerHTML='';
  for(const [name, c] of Object.entries(cfg.checkpoints||{})){
    const d = document.createElement('div');
    d.innerHTML = _logicCard(name, c||{});
    lg.appendChild(d);
    for(const el of d.querySelectorAll('[data-path]')){
      const v = getPath(cfg, el.dataset.path);
      if(el.type==='checkbox') el.checked = !!v;
      else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
    else if(v!=null) el.value = v;
    }
    lgUpdate(name);
  }
  const fc = document.getElementById('cfg-formats'); fc.innerHTML='';
  const codes = String((cfg.anpr||{}).formats||'ru').split(',').map(s=>s.trim()).filter(Boolean);
  for(const f of FMTS){
    const l = document.createElement('label'); l.style.marginRight='8px';
    const cb = document.createElement('input'); cb.type='checkbox'; cb.dataset.fmt=f;
    cb.checked = codes.includes(f);
    l.appendChild(cb); l.appendChild(document.createTextNode(' '+f+' ')); fc.appendChild(l);
  }
  // креды (логин — из маски, пароль — всегда пусто)
  for(const name of Object.keys(cfg.cameras||{})){
    const cr = (_cfgCreds||{})[name]||{};
    const u = document.querySelector('[data-creduser="'+name+'"]');
    const p = document.querySelector('[data-credpass="'+name+'"]');
    if(u) u.value = cr.user||'';
    if(p) p.value = '';
  }
  for(const el of document.querySelectorAll('#tab4 [data-path]')){
    if(el.closest('#cfg-cams') || el.closest('#cfg-logic')) continue;
    const v = getPath(cfg, el.dataset.path);
    if(el.type==='checkbox') el.checked = !!v;
    else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
    else if(v!=null) el.value = v;
  }
}
function renderCfg(cfg){
  const v2 = document.getElementById('cfg-v2');
  const v3el = document.getElementById('cfg-v3');
  const isV3 = !!(cfg && cfg.schema === 3);
  // в DOM остаётся ТОЛЬКО активный вариант (strict-локаторы e2e)
  if(v2 && isV3) v2.remove();
  if(v3el && !isV3) v3el.remove();
  const ban = document.getElementById('cfg-mig-banner');
  if(ban) ban.style.display = isV3 ? 'none' : 'block';
  if(isV3) renderCfgV3(cfg); else renderCfgV2(cfg);
}

// ================================================================== UI v3 (7.1b)
function _esc3(s){ return String(s==null?'':s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/"/g,'&quot;'); }
function _nextId(prefix, keys){ let n=1; while((keys||[]).includes(prefix+n)) n++; return prefix+n; }
function _devOpts(selected){
  const devs = ((_cfg||{}).devices)||{};
  return Object.keys(devs).map(d=>'<option value="'+d+'"'+(d===selected?' selected':'')+'>'+d+'</option>').join('');
}
function _cpLabel(id){
  const c = (((_cfg||{}).checkpoints)||{})[id]||{};
  return id+' — '+(c.label||c.kind||'');
}
function _rowHtml(kind, sid, s, roles){
  const rOpts = roles.map(r=>'<option value="'+r[0]+'"'+(r[0]===(s&&s.role)?' selected':'')+'>'+r[1]+'</option>').join('');
  return '<div class="sensor-row" data-row="'+kind+'" style="display:flex;gap:6px;align-items:center;margin:4px 0;flex-wrap:wrap">'+
    '<span style="width:30px;color:#7a8ba3">'+sid+'</span>'+
    '<select data-field="device" style="width:120px">'+_devOpts(s&&s.device)+'</select>'+
    '<input type="number" data-field="channel" value="'+((s&&s.channel!=null)?s.channel:0)+'" style="width:64px" title="номер канала устройства (reserved — из секции «Устройства»)">'+
    '<select data-field="role" style="width:240px">'+rOpts+'</select>'+
    '<button class="st" onclick="cpDelRow(this)" title="Удалить строку">–</button>'+
    '</div>';
}
function _devKindOpts(d){
  let opts = (_drivers&&_drivers.length)?
    _drivers.map(m=>[m.kind, m.name+(m.builtin?'':' (плагин)')]):
    [['ipcon-modbus','ipcon-modbus (наш контроллер)'],['modbus-rtu','Modbus RTU (RS-485)'],['onvif','ONVIF (PTZ/snapshot)'],['dry','dry (демо, команды в журнал)'],['webhook','webhook (любой HTTP)']];
  const cur = d.kind||'';
  if(cur && !opts.some(o=>o[0]===cur)) opts.push([cur, cur+' (неизвестный тип)']);
  return opts;
}
function _devParamsHtml(id, d){
  const m = (_drivers||[]).find(x=>x.kind===(d.kind||''));
  if(!m) return '<div class="fld"><div class="hint" style="color:#e8a33d">Неизвестный тип «'+_esc3(d.kind||'')+'»: сохранение будет отклонено валидатором. Выберите доступный тип или подключите плагин (plugins/).</div></div>';
  return (m.params||[]).map(p=>{
    const path='devices.'+id+'.'+p[0];
    const val=(d[p[0]]!=null)?d[p[0]]:p[3];
    const w=(p[2]==='number')?'width:110px':'width:280px';
    return '<div class="fld"><label>'+_esc3(p[1])+'</label>'+
      '<input '+(p[2]==='number'?'type="number" step="any" ':'type="text" ')+
      'data-path="'+path+'" style="'+w+'" value="'+_esc3(val)+'">'+
      '<div class="hint">Рестарт: kpp + shadow.</div></div>';
  }).join('');
}
function devKindChange(id){
  // смена kind: чистим параметры старого драйвера, перерисовываем карточку
  const cur = collectCfgV3();
  const d = (cur.devices && cur.devices[id]) || {};
  const m = (_drivers||[]).find(x=>x.kind===d.kind);
  const keep = {kind: d.kind, enabled: d.enabled, reserved: d.reserved};
  if(m) for(const p of m.params) if(d[p[0]]!=null) keep[p[0]] = d[p[0]];
  cur.devices[id] = keep;
  const el = document.querySelector('#cfg-devs [data-path="devices.'+id+'.kind"]');
  let card = el;
  while(card && !(card.tagName==='DIV' && (card.getAttribute('style')||'').includes('border-bottom')))
    card = card.parentElement;
  if(!card) return;
  card.innerHTML = _devCardV3(id, keep);
  for(const el2 of card.querySelectorAll('[data-path]')){
    const v = getPath(cur, el2.dataset.path);
    if(el2.type==='checkbox') el2.checked = !!v;
    else if(el2.tagName==='SELECT'){ if(v!=null) el2.value = String(v); }
    else if(Array.isArray(v)) el2.value = v.join(', ');
    else if(v!=null) el2.value = v;
  }
}
function _devCardV3(id, d){
  const res = d.reserved||{};
  const kinds = _devKindOpts(d);
  return '<div style="border-bottom:1px solid #26303f;padding-bottom:14px;margin-bottom:14px">'+
    '<b style="font-size:14px">Устройство <span class="tag">'+id+'</span></b>'+
    '<button class="st" onclick="devDel(\\''+id+'\\')" style="float:right">Удалить</button>'+
    '<div class="fld" style="margin-top:8px"><label>Тип (драйвер)</label>'+
    '<select data-path="devices.'+id+'.kind" onchange="devKindChange(\\''+id+'\\')" style="width:280px">'+kinds.map(o=>'<option value="'+o[0]+'"'+(o[0]===(d.kind||'ipcon-modbus')?' selected':'')+'>'+o[1]+'</option>').join('')+'</select>'+
    '<label style="font-weight:400;margin-left:10px"><input type="checkbox" data-path="devices.'+id+'.enabled"> включён</label>'+
    '<div class="hint">Драйвер устройства: контроллер (Modbus TCP/RTU), ONVIF-камера, dry (демо), webhook (любой HTTP) — из реестра + плагинов plugins/. Рестарт: kpp + shadow.</div></div>'+
    _devParamsHtml(id, d)+
    '<div class="fld"><label>Reserved-каналы (автоматика заказчика — НЕ использовать)</label>'+
    'DI <input type="text" data-path="devices.'+id+'.reserved.di" style="width:130px" placeholder="например 4, 5">'+
    ' DO <input type="text" data-path="devices.'+id+'.reserved.do" style="width:130px" placeholder="например 4, 5">'+
    ' прим. <input type="text" data-path="devices.'+id+'.reserved.note" style="width:210px" value="'+_esc3(res.note||'')+'">'+
    '<div class="hint">Номера каналов через запятую. Попытка занять reserved-канал — валидатор отклонит с ошибкой. Рестарт: kpp + shadow.</div></div>'+
    '</div>';
}
function _cpCardV3(id, c){
  const cfg = _cfg||{};
  const camOpts = '<option value="">— нет —</option>' + Object.keys(cfg.cameras||{}).map(k=>{
    const cm = cfg.cameras[k]||{};
    return '<option value="'+k+'"'+(k===(c.camera||'')?' selected':'')+'>'+k+' — '+(cm.label||'')+'</option>';
  }).join('');
  const kindOpts = [['entry','въезд'],['exit','выезд'],['parking','парковка'],['gate','пост/шлагбаум'],['custom','свой']].map(o=>'<option value="'+o[0]+'"'+(o[0]===(c.kind||'custom')?' selected':'')+'>'+o[1]+'</option>').join('');
  const sRoles = [['before','датчик: перед шлагбаумом'],['after','датчик: после шлагбаума'],['extra','датчик: дополнительный']];
  const aRoles = [['open','реле: открыть'],['close','реле: закрыть'],['extra','реле: дополнительный']];
  const sRows = Object.entries(c.sensors||{}).map(([sid,s])=>_rowHtml('sensors',sid,s,sRoles)).join('');
  const aRows = Object.entries(c.actuators||{}).map(([aid,a])=>_rowHtml('actuators',aid,a,aRoles)).join('');
  const lg = c.logic||{};
  const sel = (path, cur, opts) => { let h='<select data-path="'+path+'" style="width:280px">';
    for(const o of opts) h+='<option value="'+o[0]+'"'+(o[0]===String(cur!=null?cur:o[0])?' selected':'')+'>'+o[1]+'</option>';
    return h+'</select>'; };
  return '<div style="border-bottom:1px solid #26303f;padding-bottom:14px;margin-bottom:14px">'+
    '<b style="font-size:14px">Чекпоинт <span class="tag">'+id+'</span></b>'+
    '<button class="st" onclick="cpDelCp(\\''+id+'\\')" style="float:right">Удалить чекпоинт</button>'+
    '<div class="fld" style="margin-top:8px"><label>Название</label>'+
    '<input type="text" data-path="checkpoints.'+id+'.label" style="width:240px" value="'+_esc3(c.label||'')+'">'+
    '<div class="hint">Своё имя точки — в UI, журналах и отчётах. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Тип</label>'+
    '<select data-path="checkpoints.'+id+'.kind" style="width:240px">'+kindOpts+'</select>'+
    '<div class="hint">въезд/выезд — для парного учёта времени пребывания; парковка — зона стоянки; свой — любое правило. Рестарт: kpp.</div></div>'+
    '<div class="fld"><label>Основная камера (номер)</label>'+
    '<select data-path="checkpoints.'+id+'.camera" style="width:260px">'+camOpts+'</select>'+
    '<div class="hint">Камера, с которой читается номер. Рестарт: kpp.</div></div>'+
    '<div class="fld"><label>Датчики (фото-контур)</label>'+
    sRows+
    '<button class="st" onclick="cpAddRow(this, \\''+id+'\\', \\'sensors\\')">+ датчик</button>'+
    '<div class="hint">Устройство + канал (DI) + роль (перед/после шлагбаума). Один канал — один чекпоинт; reserved-каналы — из секции «Устройства». Рестарт: kpp.</div></div>'+
    '<div class="fld"><label>Актуаторы (реле / шлагбаум)</label>'+
    aRows+
    '<button class="st" onclick="cpAddRow(this, \\''+id+'\\', \\'actuators\\')">+ актуатор</button>'+
    '<div class="hint">Устройство + канал (DO) + роль (открыть/закрыть). Один канал — один чекпоинт. Рестарт: kpp.</div></div>'+
    '<div class="fld"><label>Когда машина пересекла линию:</label>'+
    sel('checkpoints.'+id+'.logic.open_on', lg.open_on??'plate',
        [['manual','только записать (шлагбаум не трогать)'],['plate','записать и открыть шлагбаум']])+
    '<div class="hint">«Только записать» — решение за оператором (кнопка на панели). «Открыть шлагбаум» — при включённом авто-открытии ниже. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Разрешить авто-открытие шлагбаума</label>'+
    '<label style="font-weight:400"><input type="checkbox" data-path="checkpoints.'+id+'.logic.auto_open"> разрешено</label>'+
    '<div class="hint">Если выключено — шлагбаум не открывается автоматически ни при каких настройках. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Машина не доехала (датчик после не сработал):</label>'+
    sel('checkpoints.'+id+'.logic.stray_after', lg.stray_after??'alarm',
        [['alarm','уведомить (сигнал + журнал)'],['log','только в журнал'],['ignore','игнорировать']])+
    '<div class="hint">Что делать, если датчик после шлагбаума не подтвердил проезд. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Интервал повторных срабатываний, с</label>'+
    '<input type="number" data-path="checkpoints.'+id+'.logic.cooldown_s" style="width:80px" value="'+((lg.cooldown_s!=null)?lg.cooldown_s:5)+'">'+
    '<div class="hint">Пауза после срабатывания, пока датчик не «успокоился» (защита от повторных). Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Дополнительно: удержание, дубли, фото</label>'+
    'макс. удержание <input type="number" data-path="checkpoints.'+id+'.logic.max_open_s" style="width:70px" value="'+((lg.max_open_s!=null)?lg.max_open_s:120)+'"> с '+
    'фильтр дублей <input type="number" data-path="checkpoints.'+id+'.logic.dedupe_s" style="width:66px" value="'+((lg.dedupe_s!=null)?lg.dedupe_s:2)+'"> с '+
    'действительность фото <input type="number" data-path="checkpoints.'+id+'.logic.capture_ttl_s" style="width:70px" value="'+((lg.capture_ttl_s!=null)?lg.capture_ttl_s:30)+'"> с'+
    '<div class="hint">Удержание шлагбаума, повторные события с того же датчика, срок действия съёмки номера. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Выезд без заезда / въезд без номера</label>'+
    'выезд без заезда: <select data-path="checkpoints.'+id+'.logic.exit_without_entry" style="width:150px">'+
      '<option value="alarm"'+((lg.exit_without_entry??'alarm')==='alarm'?' selected':'')+'>уведомить</option>'+
      '<option value="log"'+((lg.exit_without_entry??'alarm')==='log'?' selected':'')+'>только в журнал</option></select> '+
    'въезд без номера: <select data-path="checkpoints.'+id+'.logic.entry_no_plate" style="width:150px">'+
      '<option value="log"'+((lg.entry_no_plate??'log')==='log'?' selected':'')+'>только в журнал</option>'+
      '<option value="alarm"'+((lg.entry_no_plate??'log')==='alarm'?' selected':'')+'>уведомить</option></select>'+
    '<div class="hint">Инциденты: «машина выехала, не заезжая» и «на въезде номер не прочитан». Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Кто открывает шлагбаун (do_action)</label>'+
    '<select data-path="checkpoints.'+id+'.logic.do_action" style="width:300px">'+
      '<option value="device"'+((lg.do_action||'device')==='device'?' selected':'')+'>device — реле контроллера (Modbus, как сейчас)</option>'+
      '<option value="camera_do"'+(lg.do_action==='camera_do'?' selected':'')+'>camera_do — DO камеры (по маппингу I/O на карточке камеры)</option>'+
      '<option value="both"'+(lg.do_action==='both'?' selected':'')+'>both — и реле, и DO камеры</option></select>'+
    '<div class="hint">При whitelist-хите: DO с действием «открыть шлагбаун» на камере чекпоинта срабатывает. Hot: без рестарта.</div></div>'+
    '</div>';
}
function _camCardV3(id, c){
  const cfg = _cfg||{};
  const cr = (_cfgCreds||{})[id]||{};
  const cpOpts = '<option value="">— нет —</option>' + Object.keys(cfg.checkpoints||{}).map(k=>'<option value="'+k+'"'+(k===(c.checkpoint||'')?' selected':'')+'>'+_cpLabel(k)+'</option>').join('');
  const srcOpts = ['rtsp','http','onvif'].map(o=>'<option value="'+o+'"'+((c.source||'rtsp')===o?' selected':'')+'>'+o.toUpperCase()+'</option>').join('');
  const roleCbs = ['main','overview','plate'].map(r=>
    '<label style="font-weight:400;margin-right:10px"><input type="checkbox" data-roles="'+id+'" value="'+r+'"'+(((c.roles||['main']).includes(r))?' checked':'')+'> '+r+'</label>').join('');
  return '<div style="border-bottom:1px solid #26303f;padding-bottom:14px;margin-bottom:14px">'+
    '<b style="font-size:14px">Камера <span class="tag">'+id+'</span> <span class="tag">'+(c.source||'rtsp')+'</span>'+
    (c.source==='onvif' ? ' <span class="tag" style="background:#1c3a2a;color:#7fd79a">URL из ONVIF</span>':'')+'</b>'+
    '<button class="st" onclick="cpDelCam(\\''+id+'\\')" style="float:right">Удалить камеру</button>'+
    '<div class="fld" style="margin-top:8px"><label>Название</label>'+
    '<input type="text" data-path="cameras.'+id+'.label" style="width:220px" value="'+_esc3(c.label||'')+'">'+
    '<div class="hint">Своё имя камеры — в UI и журналах. Рестарт: kpp.</div></div>'+
    '<div class="fld"><label>Чекпоинт</label>'+
    '<select data-path="cameras.'+id+'.checkpoint" style="width:260px">'+cpOpts+'</select>'+
    '<div class="hint">К какой точке относится камера. Рестарт: kpp.</div></div>'+
    '<div class="fld"><label>Роли</label>'+roleCbs+
    '<div class="hint">main = основная (номер), overview = обзор, plate = только номер. Рестарт: kpp.</div></div>'+
    '<div class="fld" style="margin-top:8px"><label>Источник кадров</label>'+
    '<select data-path="cameras.'+id+'.source" style="width:110px" onchange="updUrlHint(\\''+id+'\\')">'+srcOpts+'</select>'+
    '<div class="hint" id="urlhint-'+id+'">'+_urlHint(id)+'</div></div>'+
    '<div class="fld"><label>URL</label>'+
    '<input type="text" data-path="cameras.'+id+'.url" style="flex:1;min-width:260px" value="'+_esc3(c.url||'')+'">'+
    '<div class="hint">Рестарт-значимо: kpp и shadow подхватят после перезапуска.</div></div>'+
    '<div class="fld"><label>Ширина кадра, px / JPEG-качество</label>'+
    '<input type="number" data-path="cameras.'+id+'.snap_width" style="width:80px" value="'+(c.snap_width||1280)+'"> '+
    '<input type="number" data-path="cameras.'+id+'.quality" style="width:60px" value="'+(c.quality||80)+'">'+
    '<div class="hint">Разрешение и сжатие снапов (норма: 1280 px, 80). Рестарт-значимо.</div></div>'+
    '<div class="fld"><label>OSD-маска (таймкод / «Camera 01» в кадре)</label>'+
    '<label style="font-weight:400"><input type="checkbox" data-path="cameras.'+id+'.osd_mask.enabled"> вкл</label> '+
    'tl_w <input type="number" step="0.005" data-path="cameras.'+id+'.osd_mask.tl_w" style="width:62px" value="'+((c.osd_mask&&c.osd_mask.tl_w!=null)?c.osd_mask.tl_w:0.6)+'"> '+
    'tl_h <input type="number" step="0.005" data-path="cameras.'+id+'.osd_mask.tl_h" style="width:62px" value="'+((c.osd_mask&&c.osd_mask.tl_h!=null)?c.osd_mask.tl_h:0.08)+'"> '+
    'br_x <input type="number" step="0.005" data-path="cameras.'+id+'.osd_mask.br_x" style="width:62px" value="'+((c.osd_mask&&c.osd_mask.br_x!=null)?c.osd_mask.br_x:0.65)+'"> '+
    'br_y <input type="number" step="0.005" data-path="cameras.'+id+'.osd_mask.br_y" style="width:62px" value="'+((c.osd_mask&&c.osd_mask.br_y!=null)?c.osd_mask.br_y:0.9)+'">'+
    '<div class="hint">Закрашивает угол кадра, где камера пишет таймкод/подпись (мешает OCR). Доли 0.05–0.95. Hot: без рестарта.</div>'+
    '<div class="osd-prev" data-cam="'+id+'" style="position:relative;height:64px;background:linear-gradient(#2a3140,#1a2029);border-radius:6px;overflow:hidden;margin-top:6px;max-width:520px">'+
    '<div class="osd-tl" style="position:absolute;left:0;top:0;background:rgba(0,0,0,.92);border:1px solid #a33"></div>'+
    '<div class="osd-br" style="position:absolute;left:0;top:0;background:rgba(0,0,0,.92);border:1px solid #a33"></div>'+
    '<span style="position:absolute;left:4px;top:2px;font-size:10px;color:#f88">12.06.2026 01:23:45</span>'+
    '<span style="position:absolute;right:4px;bottom:2px;font-size:10px;color:#f88">Camera 01</span>'+
    '</div></div>'+
    '<div class="fld"><label>Логин камеры (RTSP/ONVIF)</label>'+
    '<input type="text" data-creduser="'+id+'" value="'+_esc3(cr.user||'')+'" style="width:170px">'+
    '<div class="hint">Для подключения к потоку. Хранится в vault (secrets.db, шифр Fernet) — в config.json/URL/логи не попадает.</div></div>'+
    '<div class="fld"><label>Пароль камеры (пусто = не менять)</label>'+
    '<input type="password" data-credpass="'+id+'" placeholder="••••" style="width:170px" autocomplete="new-password">'+
    '<div class="hint">Write-only: маской (пусто = не менять), в config.json/URL/логи не попадает. Применяется после перезапуска kpp и shadow.</div></div>'+
    '<div class="fld"><label>ONVIF (поиск в сети, профили, RTSP-URL, PTZ)</label>'+
    '<button class="st" onclick="anOnvifDiscover(\\''+id+'\\')" style="margin-right:6px">Найти камеры ONVIF</button>'+
    '<input type="text" id="onvif-ip-'+id+'" placeholder="IP камеры (например 192.0.2.60)" style="width:220px">'+
    '<button class="st" onclick="anOnvifProfiles(\\''+id+'\\')">Возможности + профили</button>'+
    '<button class="open" id="onvif-add-'+id+'" onclick="anOnvifAdd(\\''+id+'\\')" disabled>Добавить в эту камеру</button>'+
    '<div id="onvif-devs" class="hint" style="margin-top:6px"></div>'+
    '<div id="onvif-prof-'+id+'" style="margin-top:6px;font-size:13px"></div>'+
    '<div id="onvif-ptz-'+id+'" style="margin-top:6px"></div>'+
    '<div id="onvif-msg-'+id+'" class="hint" style="margin-top:4px"></div>'+
    '<div id="onvif-snapdiv-'+id+'" style="margin-top:6px;display:none"><img id="onvif-snap-'+id+'" style="max-width:320px;border-radius:6px" alt="snapshot"></div>'+
    '<div class="hint">Найти камеры ONVIF — поиск по сети (read-only). «Возможности + профили» — спрашивает камеру (read-only). «Добавить» — возьмёт RTSP-URL из профиля и заполнит поля выше (нажмите «Сохранить»). PTZ — только после добавления, если у камеры есть PTZ; команды идут только по явному нажатию.</div>'+
    '</div>'+
    _camPluginV3(id, c)+
    '</div>';
}
function _capBadges(caps){
  if(!caps) return '';
  const B = (on, t) => on ? '<span class="tag" style="background:#1c3a2a;color:#7fd79a;margin-right:4px">'+t+'</span>' : '';
  return B(caps.embedded_anpr,'ANPR встроен') + B(caps.di,'DI×'+(caps.di_ports||0)) + B(caps.do,'DO×'+(caps.do_ports||0)) + B(caps.ptz,'PTZ') + B(caps.snapshot,'snapshot');
}
function _camPluginV3(id, c){
  const caps = c.capabilities||{};
  const iom = c.io_mapping||{};
  const diPorts = caps.di_ports||0, doPorts = caps.do_ports||0;
  const lprSel = '<select data-path="cameras.'+id+'.lpr_priority" style="width:340px">'+
    '<option value="off"'+((c.lpr_priority||'off')==='off'?' selected':'')+'>off — локальный LPR основной, камера — fallback</option>'+
    '<option value="on"'+(c.lpr_priority==='on'?' selected':'')+'>on — камера приоритетнее (embedded ANPR)</option></select>';
  const diActions = {barrier_trigger:'петля перед шлагбаумом (di_before)', manual_button:'кнопка/петля после (di_after)', custom:'без действия (только DI-таблица)'};
  const doActions = {barrier_open:'открыть шлагбаун', barrier_close:'закрыть шлагбаун', light_on:'включить свет', light_off:'выключить свет', custom:'без действия'};
  const ioRow = (side, port, actions) => {
    const cur = (iom[side]||{})[String(port)]||'';
    const lab = (side==='do' ? 'DO' : 'DI') + port;
    let opts = '<option value=""'+(cur===''?' selected':'')+'>— без действия —</option>';
    for(const [v, t] of Object.entries(actions)) opts += '<option value="'+v+'"'+(v===cur?' selected':'')+'>'+t+'</option>';
    return '<div style="margin:3px 0">'+lab+' '+
      '<select data-path="cameras.'+id+'.io_mapping.'+side+'.'+port+'" style="width:300px">'+opts+'</select></div>';
  };
  let ioHtml = '';
  const nDo = Math.max(doPorts, Object.keys(iom.do||{}).length);
  if(nDo > 0){
    let rows = '';
    for(let i=1;i<=nDo;i++) rows += ioRow('do', i, doActions);
    ioHtml += '<div class="fld"><label>DO — выходные реле камеры (действия)</label>'+rows+
      '<div class="hint">DO1/DO2 — физические релейные выходы камеры (шлагбаун/свет). При whitelist-хите: DO с действием «открыть шлагбаун» срабатывает (см. do_action в логике чекпоинта). Hot: без рестарта.</div></div>';
  }
  if(diPorts > 0){
    let rows = '';
    for(let i=1;i<=diPorts;i++) rows += ioRow('di', i, diActions);
    ioHtml += '<div class="fld"><label>DI — входные датчики камеры (триггеры)</label>'+rows+
      '<div class="hint">DI камеры → DI-контур: «петля перед» = di_before (снять кадр/открыть), «кнопка после» = di_after (подтвердить проезд). События видны в DI-таблице (source camera). Hot: без рестарта.</div></div>';
  }
  return '<div style="margin-top:10px;border-top:1px dashed #2c3a4d;padding-top:10px">'+
    '<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">'+
    '<b style="font-size:13px">Плагин (события + I/O)</b>'+
    '<select data-path="cameras.'+id+'.plugin_id" id="camplug-'+id+'" style="width:230px" onchange="camPlugChanged(\\''+id+'\\')">'+
      '<option value=""'+(!c.plugin_id?' selected':'')+'>— legacy (URL выше, без событий) —</option>'+
      '<option value="onvif"'+(c.plugin_id==='onvif'?' selected':'')+'>ONVIF (generic)</option>'+
      '<option value="hikvision"'+(c.plugin_id==='hikvision'?' selected':'')+'>Hikvision (ISAPI)</option>'+
    '</select>'+
    '<span id="camcaps-'+id+'" style="font-size:12px">'+_capBadges(caps)+'</span>'+
    '</div>'+
    '<div class="fld" style="margin-top:8px"><label>Адрес камеры (IP:порт, ISAPI)</label>'+
    '<input type="text" data-path="cameras.'+id+'.host" style="width:200px" value="'+_esc3(c.host||'')+'" placeholder="192.0.2.60">'+
    '<input type="number" data-path="cameras.'+id+'.port" style="width:80px" value="'+(c.port!=null?c.port:80)+'" placeholder="80">'+
    '<button class="st" onclick="camTest(\\''+id+'\\')">Проверить соединение</button>'+
    '<span id="camtest-'+id+'" style="font-size:12px"></span>'+
    '</div>'+
    '<div class="fld"><label>Приоритет ANPR (embedded LPR камеры vs локальный)</label>'+lprSel+
    '<div class="hint">on — номер с камеры идёт первым (дедупликация 30 c по номеру+чекпоинту); off — локальный пайплайн основной, камера — страховка. Hot: без рестарта.</div></div>'+
    '<div id="camio-'+id+'" style="display:'+(c.plugin_id?'block':'none')+'">'+ioHtml+
    '<div class="hint">Вкладка I/O: маппинг физических портов камеры на действия. Сохраняется кнопкой «Сохранить» сверху. Hot: без рестарта.</div></div>'+
    '<div class="fld"><label>Статус подписки</label><span id="camstatus-'+id+'" class="hint">…</span></div>'+
    '</div>';
}
function camPlugChanged(id){
  const sel = document.getElementById('camplug-'+id);
  const io = document.getElementById('camio-'+id);
  if(io) io.style.display = (sel && sel.value) ? 'block' : 'none';
}
async function camTest(id){
  const out = document.getElementById('camtest-'+id);
  if(out){ out.textContent = 'проверяю…'; out.style.color = '#8fa1b8'; }
  const g = p => { const el = document.querySelector('[data-path="cameras.'+id+'.'+p+'"]'); return el ? el.value : ''; };
  const pid = g('plugin_id');
  const body = {host: g('host'), port: parseInt(g('port')||'0',10), plugin_id: pid};
  try{
    const r = await fetch('/api/cameras/'+encodeURIComponent(id)+'/test', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    const j = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.detail||r.status);
    if(j.status !== 'ok') throw new Error(j.message||'нет связи');
    const dev = j.device||{};
    if(out){ out.textContent = '✓ '+(dev.model||'OK')+(dev.fw?' · '+dev.fw:''); out.style.color = '#7fd79a'; }
    const capsEl = document.getElementById('camcaps-'+id);
    if(capsEl) capsEl.innerHTML = _capBadges(j.capabilities);
    if(j.capabilities && Object.keys(j.capabilities).length){
      const ru = await fetch('/api/cameras/'+encodeURIComponent(id), {method:'PUT', headers:{'Content-Type':'application/json'}, body: JSON.stringify({capabilities: j.capabilities})});
      const rj = await ru.json().catch(()=>({}));
      if(!ru.ok) throw new Error('капс: '+(rj.detail||ru.status));
    }
    const io = document.getElementById('camio-'+id);
    if(io){ io.style.display = pid ? 'block' : 'none'; }
    renderCamStatus();
  }catch(e){
    if(out){ out.textContent = '✗ '+e.message; out.style.color = '#ff8f8f'; }
  }
}
async function renderCamStatus(){
  try{
    const r = await fetch('/api/cameras');
    const j = await r.json().catch(()=>({}));
    for(const [cam, st] of Object.entries(j.status||{})){
      const el = document.getElementById('camstatus-'+cam);
      if(!el) continue;
      const color = st.state==='subscribed' ? '#7fd79a' : (st.state==='error' ? '#ff8f8f' : '#8fa1b8');
      el.textContent = st.state+(st.detail?(' — '+st.detail):'')+(st.reconnects?(' (reconnect×'+st.reconnects+')'):'');
      el.style.color = color;
    }
  }catch(e){}
}
function renderCfgV3(cfg){
  _cfg = cfg;
  const cw = document.getElementById('cfg-cams-v3'); cw.innerHTML='';
  for(const [id, c] of Object.entries(cfg.cameras||{})){
    const d = document.createElement('div');
    d.innerHTML = _camCardV3(id, c||{});
    cw.appendChild(d);
    for(const el of d.querySelectorAll('[data-path]')){
      const v = getPath(cfg, el.dataset.path);
      if(el.type==='checkbox') el.checked = !!v;
      else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
      else if(Array.isArray(v)) el.value = v.join(', ');
      else if(v!=null) el.value = v;
      if(el.dataset.path.includes('osd_mask')) el.addEventListener('input', ()=>updateOsdPrev(id));
    }
    updateOsdPrev(id);
  }
  const cp = document.getElementById('cfg-cps'); cp.innerHTML='';
  for(const [id, c] of Object.entries(cfg.checkpoints||{})){
    const d = document.createElement('div');
    d.id = 'cp-'+id;
    d.innerHTML = _cpCardV3(id, c||{});
    cp.appendChild(d);
    for(const el of d.querySelectorAll('[data-path]')){
      const v = getPath(cfg, el.dataset.path);
      if(el.type==='checkbox') el.checked = !!v;
      else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
      else if(Array.isArray(v)) el.value = v.join(', ');
      else if(v!=null) el.value = v;
    }
  }
  const dv = document.getElementById('cfg-devs'); dv.innerHTML='';
  for(const [id, d2] of Object.entries(cfg.devices||{})){
    const el2 = document.createElement('div');
    el2.innerHTML = _devCardV3(id, d2||{});
    dv.appendChild(el2);
    for(const el of el2.querySelectorAll('[data-path]')){
      const v = getPath(cfg, el.dataset.path);
      if(el.type==='checkbox') el.checked = !!v;
      else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
      else if(Array.isArray(v)) el.value = v.join(', ');
      else if(v!=null) el.value = v;
    }
  }
  const fc = document.getElementById('cfg-formats'); fc.innerHTML='';
  const codes = String((cfg.anpr||{}).formats||'ru').split(',').map(s=>s.trim()).filter(Boolean);
  for(const f of FMTS){
    const l = document.createElement('label'); l.style.marginRight='8px';
    const cb = document.createElement('input'); cb.type='checkbox'; cb.dataset.fmt=f;
    cb.checked = codes.includes(f);
    l.appendChild(cb); l.appendChild(document.createTextNode(' '+f+' ')); fc.appendChild(l);
  }
  // креды (логин — из маски, пароль — всегда пусто) — per-камера (cam id)
  for(const name of Object.keys(cfg.cameras||{})){
    const cr = (_cfgCreds||{})[name]||{};
    const u = document.querySelector('[data-creduser="'+name+'"]');
    const p = document.querySelector('[data-credpass="'+name+'"]');
    if(u) u.value = cr.user||'';
    if(p) p.value = '';
  }
  for(const el of document.querySelectorAll('#cfg-v3 [data-path]')){
    if(el.closest('#cfg-cams-v3') || el.closest('#cfg-cps') || el.closest('#cfg-devs')) continue;
    const v = getPath(cfg, el.dataset.path);
    if(el.type==='checkbox') el.checked = !!v;
    else if(el.tagName==='SELECT'){ if(v!=null) el.value = String(v); }
    else if(Array.isArray(v)) el.value = v.join(', ');
    else if(v!=null) el.value = v;
  }
  window._cfgRev = (window._cfgRev||0)+1;  // rev. рендера (tесты ждут стабильной формы)
  renderCamStatus();
}
function cpAddCp(){
  _cfg.checkpoints = _cfg.checkpoints||{};
  const id = _nextId('cp', Object.keys(_cfg.checkpoints));
  _cfg.checkpoints[id] = {id: id, label: 'Новый чекпоинт', kind: 'parking',
    camera: Object.keys(_cfg.cameras||{})[0]||null, sensors: {}, actuators: {},
    logic: {max_open_s: 120, dedupe_s: 2, capture_ttl_s: 30, auto_open: false,
      cooldown_s: 5, open_on: 'plate', stray_after: 'alarm',
      exit_without_entry: 'alarm', entry_no_plate: 'log'}};
  renderCfgV3(_cfg);
}
function cpDelCp(id){
  const c = ((_cfg.checkpoints)||{})[id]||{};
  if(Object.keys(_cfg.checkpoints||{}).length <= 1){ alert('Нельзя удалить единственный чекпоинт'); return; }
  const cams = Object.entries(_cfg.cameras||{}).filter(([k,v])=>v&&v.checkpoint===id).map(([k,v])=>(v.label||k));
  const nS = Object.keys(c.sensors||{}).length, nA = Object.keys(c.actuators||{}).length;
  const deps = [];
  if(cams.length) deps.push('камер(ы): '+cams.join(', '));
  if(nS) deps.push('датчиков: '+nS);
  if(nA) deps.push('актуаторов: '+nA);
  if(!confirm('Удалить чекпоинт «'+(c.label||id)+'»?\\n'+(deps.length?'Связано: '+deps.join('; ')+' — привязки будут удалены.':''))) return;
  const rest = Object.keys(_cfg.checkpoints).filter(x=>x!==id);
  delete _cfg.checkpoints[id];
  for(const cm of Object.values(_cfg.cameras||{})) if(cm && cm.checkpoint===id) cm.checkpoint = rest[0]||null;
  renderCfgV3(_cfg);
}
async function openCamWizard(){
  window._cwPlugins = null;
  try{
    const r = await fetch('/api/cam-plugins');
    const j = await r.json().catch(()=>({}));
    window._cwPlugins = j.plugins||[];
  }catch(e){ window._cwPlugins = []; }
  const ov = document.createElement('div');
  ov.id = 'cw-ov';
  ov.style.cssText = 'position:fixed;inset:0;background:rgba(8,12,18,.78);z-index:99;display:flex;align-items:center;justify-content:center';
  let vendOpts = '<option value="">— legacy (RTSP/HTTP URL, без событий) —</option>';
  for(const pl of (window._cwPlugins||[]))
    vendOpts += '<option value="'+pl.vendor+'">'+pl.name+' ('+pl.vendor+')</option>';
  const cps = Object.keys((_cfg||{}).checkpoints||{});
  ov.innerHTML = '<div style="background:#141a23;border:1px solid #2c3a4d;border-radius:8px;padding:18px;width:520px;max-height:90vh;overflow-y:auto">'+
    '<b style="font-size:15px">Добавить камеру — шаг <span id="cw-step">1</span>/3</b>'+
    '<button class="st" onclick="document.getElementById(\\'cw-ov\\').remove()" style="float:right">Закрыть</button>'+
    '<div id="cw-s1" class="fld" style="margin-top:12px"><label>Вендор / плагин камеры</label>'+
    '<select id="cw-vendor" style="width:100%">'+vendOpts+'</select>'+
    '<div class="hint">Вендор определяет, какие события и I/O доступны. Legacy — обычный RTSP/HTTP (камера без событий, локальный ANPR).</div>'+
    '<div class="btns" style="margin-top:10px"><button class="open" onclick="cwStep(2)">Далее</button></div></div>'+
    '<div id="cw-s2" style="display:none">'+
    '<div class="fld"><label>IP камеры (host)</label><input type="text" id="cw-host" style="width:100%" placeholder="192.0.2.60"></div>'+
    '<div class="fld"><label>Порт ISAPI</label><input type="number" id="cw-port" value="80" style="width:90px"></div>'+
    '<div class="fld"><label>Логин (write-only)</label><input type="text" id="cw-user" style="width:200px" value="admin"></div>'+
    '<div class="fld"><label>Пароль (write-only, в vault)</label><input type="password" id="cw-pass" style="width:200px" autocomplete="new-password"></div>'+
    '<div class="btns" style="margin-top:10px">'+
    '<button class="st" onclick="cwTest()">Проверить соединение</button>'+
    '<span id="cw-test" style="font-size:12px"></span></div>'+
    '<div id="cw-caps" style="margin-top:8px;font-size:12px"></div>'+
    '<div class="btns" style="margin-top:10px"><button class="open" onclick="cwStep(3)">Далее</button></div></div>'+
    '<div id="cw-s3" style="display:none">'+
    '<div class="fld"><label>Чекпоинт</label><select id="cw-cp" style="width:260px">'+
    cps.map(k=>'<option value="'+k+'">'+_cpLabel(k)+'</option>').join('')+'</select></div>'+
    '<div class="fld"><label>Название</label><input type="text" id="cw-label" style="width:260px" placeholder="Камера въезда"></div>'+
    '<div class="fld"><label>Приоритет ANPR</label><select id="cw-lpr" style="width:320px">'+
    '<option value="off">off — локальный LPR основной</option><option value="on">on — камера приоритетнее</option></select></div>'+
    '<div class="btns" style="margin-top:12px"><button class="open" onclick="cwSave()">Сохранить камеру</button></div>'+
    '</div>'+
    '<div id="cw-err" style="margin-top:10px;color:#ff8f8f;font-size:13px"></div>'+
    '</div>';
  document.body.appendChild(ov);
}
function cwStep(n){
  document.getElementById('cw-step').textContent = n;
  ['1','2','3'].forEach(i=>{ const el = document.getElementById('cw-s'+i); if(el) el.style.display = (i===String(n))?'block':'none'; });
}
async function cwTest(){
  const out = document.getElementById('cw-test');
  const capsEl = document.getElementById('cw-caps');
  const errEl = document.getElementById('cw-err');
  errEl.textContent = '';
  if(capsEl) capsEl.textContent = '';
  out.textContent = 'проверяю…'; out.style.color = '#8fa1b8';
  const body = {plugin_id: document.getElementById('cw-vendor').value,
    host: document.getElementById('cw-host').value.trim(),
    port: parseInt(document.getElementById('cw-port').value||'0',10),
    user: document.getElementById('cw-user').value,
    password: document.getElementById('cw-pass').value};
  try{
    const r = await fetch('/api/cameras/test_connection', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
    const j = await r.json().catch(()=>({}));
    if(!r.ok) throw new Error(j.detail||r.status);
    if(j.status !== 'ok') throw new Error(j.message||'нет связи');
    const dev = j.device||{};
    out.textContent = '✓ '+(dev.model||'OK')+(dev.serial?' · '+dev.serial:'')+(dev.fw?' · '+dev.fw:'');
    out.style.color = '#7fd79a';
    window._cwCaps = j.capabilities||{};
    if(capsEl) capsEl.innerHTML = _capBadges(window._cwCaps);
  }catch(e){
    out.textContent = '✗ '+e.message; out.style.color = '#ff8f8f';
  }
}
async function cwSave(){
  const errEl = document.getElementById('cw-err');
  errEl.textContent = '';
  const body = {
    checkpoint: document.getElementById('cw-cp').value,
    label: document.getElementById('cw-label').value.trim(),
    plugin_id: document.getElementById('cw-vendor').value,
    host: document.getElementById('cw-host').value.trim(),
    port: parseInt(document.getElementById('cw-port').value||'0',10),
    user: document.getElementById('cw-user').value,
    password: document.getElementById('cw-pass').value,
    lpr_priority: document.getElementById('cw-lpr').value,
    io_mapping: {},
    capabilities: window._cwCaps||null
  };
  if(!body.checkpoint){ errEl.textContent = 'Выберите чекпоинт'; return; }
  if(body.plugin_id && !body.host){ errEl.textContent = 'Укажите IP камеры'; return; }
  const r = await fetch('/api/cameras', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const j = await r.json().catch(()=>({}));
  if(!r.ok){ errEl.textContent = (j.detail||r.status); return; }
  document.getElementById('cw-ov').remove();
  loadCfg();
}
function cpAddCam(){
  _cfg.cameras = _cfg.cameras||{};
  const id = _nextId('cam', Object.keys(_cfg.cameras));
  _cfg.cameras[id] = {label: 'Новая камера',
    checkpoint: Object.keys(_cfg.checkpoints||{})[0]||null,
    url: '', source: 'rtsp', snap_width: 1280, quality: 80,
    osd_mask: {enabled: false, tl_w: 0.6, tl_h: 0.08, br_x: 0.65, br_y: 0.9},
    roles: ['main']};
  renderCfgV3(_cfg);
}
function cpDelCam(id){
  const c = ((_cfg.cameras)||{})[id]||{};
  const used = Object.values(_cfg.checkpoints||{}).filter(x=>x&&x.camera===id).map(x=>x.label||x.id);
  const msg = used.length ? 'Чекпоинты используют эту камеру как основную: '+used.join(', ')+' (у них камера будет сброшена). ' : '';
  if(!confirm('Удалить камеру «'+(c.label||id)+'»?\\n'+msg)) return;
  delete _cfg.cameras[id];
  for(const x of Object.values(_cfg.checkpoints||{})) if(x && x.camera===id) x.camera = null;
  renderCfgV3(_cfg);
}
function devAdd(){
  _cfg.devices = _cfg.devices||{};
  const id = _nextId('dev', Object.keys(_cfg.devices));
  _cfg.devices[id] = {kind: 'ipcon-modbus', host: '127.0.0.1', port: 502, unit: 1,
    poll_s: 1, pulse_ms: 1000, di_count: 4, enabled: false,
    reserved: {di: [], do: [], note: ''}};
  renderCfgV3(_cfg);
}
function devDel(id){
  const used = [];
  for(const [cid, c] of Object.entries(_cfg.checkpoints||{})){
    for(const k of ['sensors','actuators'])
      for(const [rid, r] of Object.entries(c[k]||{}))
        if(r && r.device===id) used.push(cid+'.'+rid);
  }
  const msg = used.length ? 'Используется: '+used.join(', ')+' — после удаления валидация чекпоинтов не пройдёт. ' : '';
  if(!confirm('Удалить устройство «'+id+'»?\\n'+msg)) return;
  delete _cfg.devices[id];
  renderCfgV3(_cfg);
}
function cpAddRow(btn, cpId, kind){
  const dev = Object.keys((_cfg.devices)||{})[0]||'con';
  const row = document.createElement('div');
  row.className = 'sensor-row'; row.dataset.row = kind;
  row.style.cssText = 'display:flex;gap:6px;align-items:center;margin:4px 0;flex-wrap:wrap';
  row.innerHTML = '<span style="width:30px;color:#7a8ba3">•</span>'+
    '<select data-field="device" style="width:120px">'+_devOpts(dev)+'</select>'+
    '<input type="number" data-field="channel" value="0" style="width:64px" title="номер канала устройства">'+
    '<select data-field="role" style="width:240px">'+
    (kind==='sensors'
      ? '<option value="before">датчик: перед шлагбаумом</option><option value="after">датчик: после шлагбаума</option><option value="extra">датчик: дополнительный</option>'
      : '<option value="open">реле: открыть</option><option value="close">реле: закрыть</option><option value="extra">реле: дополнительный</option>')+
    '</select>'+
    '<button class="st" onclick="cpDelRow(this)" title="Удалить строку">–</button>';
  btn.parentNode.insertBefore(row, btn);
}
function cpDelRow(btn){ if(btn.closest('.sensor-row')) btn.closest('.sensor-row').remove(); }
function _parseIntList(v){
  return String(v||'').split(',').map(s=>s.trim()).filter(Boolean)
    .map(Number).filter(x=>Number.isInteger(x)&&x>=0);
}
function collectCfgV3(){
  const out = JSON.parse(JSON.stringify(_cfg||{}));
  for(const el of document.querySelectorAll('#tab4 [data-path]')){
    let v = val(el);
    const orig = getPath(_cfg||{}, el.dataset.path);
    if(orig === undefined && (v === '' || v === null || v === false)) continue;
    if(typeof orig === 'number' && typeof v === 'string') v = v === '' ? null : Number(v);
    if((el.dataset.path.endsWith('.camera') || el.dataset.path.endsWith('.checkpoint'))
       && v === '') v = null;   // «— нет —»
    if(el.dataset.path.endsWith('.reserved.di') || el.dataset.path.endsWith('.reserved.do')) v = _parseIntList(v);
    if(Array.isArray(orig) && typeof v === 'string') v = _parseIntList(v);
    setPath(out, el.dataset.path, v);
  }
  for(const cp of Object.keys(out.checkpoints||{})){
    for(const kind of ['sensors','actuators']){
      const rows = document.querySelectorAll('#cp-'+cp+' [data-row="'+kind+'"]');
      const coll = {};
      let n = 1;
      for(const row of rows){
        const dev = row.querySelector('[data-field="device"]').value;
        const ch = parseInt(row.querySelector('[data-field="channel"]').value, 10);
        const role = row.querySelector('[data-field="role"]').value;
        coll[(kind[0])+n] = {device: dev, channel: Number.isNaN(ch)?null:ch, role: role};
        n++;
      }
      out.checkpoints[cp][kind] = coll;
    }
  }
  for(const cam of Object.keys(out.cameras||{})){
    const cbs = document.querySelectorAll('input[data-roles="'+cam+'"]:checked');
    if(cbs.length) out.cameras[cam].roles = [...cbs].map(c=>c.value);
    const m = out.cameras[cam].io_mapping;
    if(m && typeof m === 'object'){
      for(const side of ['di','do']){
        if(!m[side] || typeof m[side] !== 'object') continue;
        for(const k of Object.keys(m[side])) if(m[side][k]===''||m[side][k]==null) delete m[side][k];
        if(!Object.keys(m[side]).length) delete m[side];
      }
      if(!Object.keys(m).length) delete out.cameras[cam].io_mapping;
    }
  }
  const codes = [...document.querySelectorAll('#cfg-formats input:checked')].map(i=>i.dataset.fmt);
  if(out.anpr) out.anpr.formats = codes.join(',');
  return out;
}
function collectCfg(){
  return (_cfg && _cfg.schema === 3) ? collectCfgV3() : collectCfgV2();
}


function collectCfgV2(){
  const out = JSON.parse(JSON.stringify(_cfg||{}));
  for(const el of document.querySelectorAll('#tab4 [data-path]')){
    let v = val(el);
    const orig = getPath(_cfg||{}, el.dataset.path);
    if(orig === undefined && (v === '' || v === null || v === false)) continue;
    if(typeof orig === 'number' && typeof v === 'string') v = v === '' ? null : Number(v);
    setPath(out, el.dataset.path, v);
  }
  const codes = [...document.querySelectorAll('#cfg-formats input:checked')].map(i=>i.dataset.fmt);
  if(out.anpr) out.anpr.formats = codes.join(',');
  return out;
}
async function loadCfg(){
  try{
    await loadDrivers();
    const r = await fetch('/api/config'); const j = await r.json();
    _cfgToken = j.restart_token;
    _cfgCreds = j.creds||{};
    renderCfg(j.config); statusCfg(j);
    renderTokens();
    loadIntegrations();
  }catch(e){ console.error(e); }
}
// ----------------------------------------------------------------- интеграции (7.6)
const CAT_NAMES = {crossing:'проезды', incident:'инциденты', overstay:'overstay', gate:'откр./закрыт.', config:'конфиг'};
let _integ = null;
async function loadIntegrations(){
  try{
    const r = await fetch('/api/integrations'); const j = await r.json();
    _integ = j;
    integRender(j);
  }catch(e){ console.error('integrations:', e); }
}
function integRender(j){
  if(!document.getElementById('wh-table')) return;
  document.getElementById('wh-events').innerHTML =
    (j.categories||[]).map(c=>
      '<label style="font-weight:400;margin-right:10px;display:inline-block;font-size:12px">'+
      '<input type="checkbox" class="wh-cat" value="'+c+'"> '+(CAT_NAMES[c]||c)+'</label>').join('');
  let rows = (j.webhooks||[]).map(w=>{
    const s = w.status||{};
    const ok = s.ok_n||0, fail = s.fail_n||0;
    let last = '';
    if(s.last_ok_ts) last = 'ок ' + new Date(s.last_ok_ts*1000).toLocaleTimeString('ru');
    if(s.last_fail_ts && s.last_fail_ts >= (s.last_ok_ts||0)) last = 'ошибка: ' + (s.last_error||'');
    return [w.name, w.url,
      (w.events||[]).map(c=>CAT_NAMES[c]||c).join(', ')||'все',
      w.has_secret ? 'есть (vault)' : 'нет — без подписи',
      ok+' ок / '+fail+' ош.'+(last? ' · '+last : ''),
      s.last_error||'—',
      '<button onclick="whDel(\\''+w.name+'\\')" style="background:#233;color:#e05555;border:1px solid #e05555;border-radius:6px;padding:2px 8px;font-size:11px;cursor:pointer">удалить</button>'];
  });
  if(!rows.length) rows = [['—','нет webhook — добавьте выше','','','','','']];
  anTable('wh-table', ['Имя','URL','Категории','Секрет','Доставки','Последнее',''], rows);
  let stxt = '';
  (j.webhooks||[]).forEach(w=>{
    const s = w.status||{};
    if(!s.ok_n && !s.fail_n) return;
    stxt += '<div>[<b>'+w.name+'</b>] ок: '+(s.ok_n||0)+', ошибок: '+(s.fail_n||0);
    if(s.last_ok_ts) stxt += '; последняя ок: '+new Date(s.last_ok_ts*1000).toLocaleString('ru');
    if(s.last_error) stxt += '; <span style="color:#e05555">последняя ошибка: '+s.last_error+'</span>';
    stxt += '</div>';
  });
  document.getElementById('wh-status').innerHTML = stxt || '<span style="color:#8fa1b8">доставок ещё не было</span>';
  const tg = j.telegram||{};
  document.getElementById('tg-enabled').checked = !!tg.enabled;
  document.getElementById('tg-chat').value = tg.chat_id||'';
  document.getElementById('tg-token').placeholder = tg.has_token? 'токен в vault (не показывается)' : 'токен бота (write-only)';
  const ts = tg.status||{};
  let tmsg = '';
  if(ts.last_error) tmsg = '<span style="color:#e05555">ошибка: '+ts.last_error+'</span>';
  else if(ts.ok_n) tmsg = 'доставлено: '+(ts.ok_n||0);
  document.getElementById('tg-status').innerHTML = tmsg || 'не доставлял(а)';
  document.getElementById('b24-state').textContent = (j.stubs&&j.stubs.bitrix24&&j.stubs.bitrix24.enabled)? 'вкл (config)' : 'выкл';
  document.getElementById('onec-state').textContent = (j.stubs&&j.stubs.onec&&j.stubs.onec.enabled)? 'вкл (config)' : 'выкл';
  if(!j.vault){
    document.getElementById('wh-msg').textContent = 'vault выключен (KPP_VAULT=off): секреты/подписи недоступны, уведомления без HMAC';
  }
}
async function whSave(){
  const name = document.getElementById('wh-name').value.trim();
  const url = document.getElementById('wh-url').value.trim();
  const events = Array.from(document.querySelectorAll('.wh-cat:checked')).map(e=>e.value);
  if(!name){ alert('имя webhook обязательно'); return; }
  if(!/^https?:\/\//i.test(url)){ alert('URL должен начинаться с http:// или https://'); return; }
  if(!confirm('Сохранить webhook «'+name+'» → '+url+'?')) return;
  const secret = prompt('Секрет HMAC (пусто = без подписи; пишется в vault, дальше не показывается):')||'';
  try{
    const r = await fetch('/api/integrations/webhook', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name, url, events, secret})});
    const j = await r.json();
    if(!r.ok){ alert('Ошибка: '+(j.detail||r.status)); return; }
    document.getElementById('wh-name').value=''; document.getElementById('wh-url').value='';
    loadIntegrations(); loadCfg();
  }catch(e){ alert('Ошибка: '+e); }
}
async function whDel(name){
  if(!confirm('Удалить webhook «'+name+'»?')) return;
  try{
    const r = await fetch('/api/integrations/webhook?name='+encodeURIComponent(name), {method:'DELETE'});
    const j = await r.json();
    if(!r.ok){ alert('Ошибка: '+(j.detail||r.status)); return; }
    loadIntegrations(); loadCfg();
  }catch(e){ alert('Ошибка: '+e); }
}
async function whTest(){
  let name = document.getElementById('wh-name').value.trim();
  const whs = ((_integ&&_integ.webhooks)||[]);
  if(!name && whs.length === 1) name = whs[0].name;
  if(!name){ alert('введите имя webhook ('+whs.map(w=>w.name).join(', ')+')'); return; }
  try{
    const r = await fetch('/api/integrations/test', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name})});
    const j = await r.json();
    if(r.ok) document.getElementById('wh-msg').textContent = 'тестовое событие: '+(j.detail||JSON.stringify(j));
    else document.getElementById('wh-msg').textContent = j.detail||String(r.status);
    loadIntegrations();
  }catch(e){ alert('Ошибка: '+e); }
}
async function tgSave(){
  const token = document.getElementById('tg-token').value.trim();
  if(token && !/^\d+:[\w-]{20,}$/.test(token)){ alert('токен не похож на токен бота (формат 123456:ABC-...)'); return; }
  try{
    const r = await fetch('/api/integrations/tg-token', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({token})});
    const j = await r.json();
    if(!r.ok){ alert('Ошибка: '+(j.detail||r.status)); return; }
    const cfg = _cfg? JSON.parse(JSON.stringify(_cfg)) : {};
    cfg.integrations = cfg.integrations||{};
    cfg.integrations.telegram = {enabled: document.getElementById('tg-enabled').checked,
      chat_id: document.getElementById('tg-chat').value.trim()};
    const r2 = await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(cfg)});
    const j2 = await r2.json();
    if(!r2.ok){ alert('Сохранить конфиг: '+(j2.detail||r2.status)); return; }
    document.getElementById('tg-token').value='';
    loadIntegrations();
  }catch(e){ alert('Ошибка: '+e); }
}
// ----------------------------------------------------------------- токены (7.3)
const TOK_SCOPES = ['read:crossings','read:analytics','read:vehicles','read:db','write:config','control:actuator','admin'];
const TOK_SCOPE_HINTS = {
  'read:crossings':'проезды (read-only)','read:analytics':'аналитика (read-only)',
  'read:vehicles':'база машин (read-only)','read:db':'данные KPP_* (read-only)',
  'write:config':'изменение config /v1 (ОСТОРОЖНО)','control:actuator':'открытие/закрытие шлагбаума (ОСТОРОЖНО)',
  'admin':'управление токенами'};
function tokRenderScopes(){
  const box = document.getElementById('tok-scopes'); if(!box) return;
  box.innerHTML = TOK_SCOPES.map(s=>
    '\u003clabel style="font-weight:400;margin-right:10px;display:inline-block"\u003e'+
    '\u003cinput type="checkbox" class="tok-scope" value="'+s+'"'+(s==='read:crossings'?' checked':'')+'\u003e '+s+' \u003csPAN STYLE="opacity:.6"\u003e'+TOK_SCOPE_HINTS[s]+'\u003c/span\u003e\u003c/label\u003e').join('');
}
function tokSelected(){
  return Array.from(document.querySelectorAll('.tok-scope:checked')).map(e=>e.value);
}
function tokShowOnetime(token, note){
  const el = document.getElementById('tok-onetime'); if(!el) return;
  el.style.display = 'block';
  el.textContent = 'ТОКЕН (показывается ОДИН раз):\\n' + token + '\\n\\n' + (note||'') +
    '\\nСохраните его в секретах (Vault/Bitrix) — повторно показать нельзя.';
}
function tokHideOnetime(){
  const el = document.getElementById('tok-onetime'); if(el) el.style.display = 'none';
}
async function renderTokens(){
  try{
    const r = await fetch('/api/tokens'); const j = await r.json();
    const t = document.getElementById('tok-table'); if(!t) return;
    tokRenderScopes();
    t.innerHTML = t.rows[0].outerHTML + (j.tokens||[]).map(x=>{
      const st = x.revoked ? '\u003cSPAN STYLE="color:#ff8f8f"\u003eотозван\u003c/span\u003e' : '\u003cSPAN STYLE="color:#7fd87f"\u003eактивен\u003c/span\u003e';
      return '\u003ctr\u003e\u003ctd\u003e'+_esc3(x.name)+'\u003c/td\u003e\u003ctd class="mono"\u003e'+_esc3(x.id)+'\u003c/td\u003e'+
        '\u003ctd\u003e'+_esc3((x.scopes||[]).join(', '))+'\u003c/td\u003e\u003ctd\u003e'+_esc3(x.created_at||'')+'\u003c/td\u003e'+
        '\u003ctd\u003e'+_esc3(x.expires_at||'без срока')+'\u003c/td\u003e\u003ctd\u003e'+_esc3(x.last_used_at||'—')+'\u003c/td\u003e'+
        '\u003ctd\u003e'+st+'\u003c/td\u003e\u003ctd\u003e'+
        (x.revoked?'':'\u003cbutton class="st" onclick="tokAudit(\\''+x.id+'\\')"\u003eaudit\u003c/button\u003e'+
        '\u003cbutton class="st" onclick="tokRotate(\\''+x.id+'\\')"\u003erotate\u003c/button\u003e'+
        '\u003cbutton class="st" onclick="tokRevoke(\\''+x.id+'\\')"\u003erevoke\u003c/button\u003e')+
        '\u003c/td\u003e\u003c/tr\u003e';
    }).join('');
  }catch(e){ console.error('tokens:', e); }
}
async function tokCreate(){
  const name = document.getElementById('tok-name').value.trim();
  const ttl = document.getElementById('tok-ttl').value;
  let scopes = tokSelected();
  if(!name){ alert('имя токена обязательно'); return; }
  if(!scopes.length) scopes = ['read:crossings'];  // дефолт — read-only
  const danger = scopes.filter(s=>s==='write:config'||s==='control:actuator');
  if(danger.length && !confirm('Токен получит публичные права: '+danger.join(', ')+'\\n\\nПродолжить?')) return;
  try{
    const r = await fetch('/api/tokens', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({name, scopes, ttl})});
    const j = await r.json();
    if(!r.ok){ alert('Ошибка: '+(j.detail||r.status)); return; }
    tokShowOnetime(j.token, j.note||'');
    document.getElementById('tok-name').value = '';
    renderTokens();
  }catch(e){ alert('Ошибка: '+e); }
}
async function tokRotate(id){
  if(!confirm('Rotate «'+id+'»: старый токен умрёт сразу, новое значение покажется один раз. Продолжить?')) return;
  tokHideOnetime();
  try{
    const r = await fetch('/api/tokens/'+id+'/rotate', {method:'POST'});
    const j = await r.json();
    if(!r.ok){ alert('Ошибка: '+(j.detail||r.status)); return; }
    tokShowOnetime(j.token, 'Ротация: '+id+' → '+j.id);
    renderTokens();
  }catch(e){ alert('Ошибка: '+e); }
}
async function tokRevoke(id){
  if(!confirm('Отозвать токен «'+id+'» мгновенно?')) return;
  try{
    const r = await fetch('/api/tokens/'+id+'/revoke', {method:'POST'});
    const j = await r.json();
    if(!r.ok){ alert('Ошибка: '+(j.detail||r.status)); return; }
    renderTokens();
  }catch(e){ alert('Ошибка: '+e); }
}
async function tokAudit(id){
  try{
    const r = await fetch('/api/tokens/'+id+'/audit'); const j = await r.json();
    const el = document.getElementById('tok-audit');
    if(!el) return;
    el.style.display = 'block';
    el.innerHTML = '\u003cb\u003eaudit: '+_esc3(id)+' (последние 200)\u003c/b\u003e\\\n' +
      (j.calls||[]).map(c=>
        _esc3((c.ts||'')+' '+c.method+' '+c.path+' ip='+(c.ip||'')+' scope='+(c.scope||'')+' → '+c.status)).join('\\n') || '(пусто)';
  }catch(e){ alert('Ошибка: '+e); }
}
function _credChanges(){
  const out = [];
  const seen = new Set();
  // v2: entry/exit; v3: id камер (cam1…) — обходим все cred-поля в DOM
  for(const u of document.querySelectorAll('[data-creduser]')){
    const cam = u.dataset.creduser;
    if(seen.has(cam)) continue;
    seen.add(cam);
    const p = document.querySelector('[data-credpass="'+cam+'"]');
    if(!p) continue;
    const u0 = ((_cfgCreds||{})[cam]||{}).user||'';
    if(u.value!==u0 || p.value) out.push({cam, user:u.value, password:p.value});
  }
  return out;
}
async function saveCfg(){
  const body = collectCfg();
  const r = await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)});
  const j = await r.json().catch(()=>({}));
  const msg = document.getElementById('cfg-msg');
  if(!r.ok){ msg.textContent = 'Ошибка (на диск НЕ записано):\\n'+(j.detail||r.status);
    msg.style.color='#ff8f8f'; return; }
  let extra = '';
  const rr = j.restart_required||[];
  for(const c of _credChanges()){
    const rc = await fetch('/api/creds', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(c)});
    if(!rc.ok){
      const ej = await rc.json().catch(()=>({}));
      extra += '\\nКреды ('+c.cam+'): ошибка: '+(ej.detail||rc.status);
    } else extra += '\\nКреды ('+c.cam+'): обновлены (применятся после рестарта)';
  }
  msg.textContent = rr.length ? ('Сохранено. Для: '+rr.join('; ')+' — нужен рестарт (кнопка сверху)')
    : 'Сохранено. Hot-секции применены без рестарта';
  if(extra) msg.textContent += extra;
  msg.style.color = rr.length ? '#ffce7a' : '#7fd79a';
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
async function anprWebRestart(){
  if(!confirm('Перезапустить anpr-web.service?\\n(ANPR-интерфейс будет недоступен несколько секунд; anpr-feed НЕ трогаем)')) return;
  const r = await fetch('/api/config/restart', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({confirm: _cfgToken, units: ['anpr-web.service']})});
  const j = await r.json().catch(()=>({}));
  const msg = document.getElementById('cfg-msg');
  msg.textContent = r.ok ? 'anpr-web перезапускается (подтверждено, в журнале)' : 'Ошибка: '+(j.detail||r.status);
  msg.style.color = r.ok ? '#7fd79a' : '#ff8f8f';
}
// ------------------------------------------------------------ ONVIF (фаза 6)
async function anOnvifDiscover(cam){
  const out = document.getElementById('onvif-devs');
  out.textContent = 'Поиск по сети (WS-Discovery)…';
  const ipEl = document.getElementById("onvif-ip-"+cam);
  const ips = (ipEl && ipEl.value.trim()) ? [ipEl.value.trim()] : [];
  try{
    const r = await fetch('/api/onvif/discover', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({timeout_s: 5, ips: ips})});
    const j = await r.json();
    if(!r.ok) throw new Error(j.detail||r.status);
    _onvif.devs = j.devices||[];
    out.textContent = j.devices.length
      ? 'Найдено: ' + j.devices.map(d=>d.ip+' — '+esc(d.vendor||'?')+' '+esc(d.model||'')).join(' · ')
      : 'ONVIF-устройств не найдено (multicast-сеть + введённый IP, если есть; проверьте ONVIF на камерах)';
  }catch(e){ out.textContent = 'Ошибка: '+e.message; }
}
async function anOnvifProfiles(cam){
  const ip = document.getElementById('onvif-ip-'+cam).value.trim();
  const out = document.getElementById('onvif-prof-'+cam);
  out.textContent = 'Запрос к '+ip+' (read-only)…';
  try{
    let r = await fetch('/api/onvif/capabilities', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ip})});
    let j = await r.json();
    if(!r.ok) throw new Error(j.detail||r.status);
    _onvif['caps_'+cam] = j;
    r = await fetch('/api/onvif/profiles', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({ip})});
    j = await r.json();
    if(!r.ok) throw new Error(j.detail||r.status);
    _onvif['profs_'+cam] = j.profiles||[];
    const capsTxt = Object.entries(j.caps).filter(([k,v])=>v).map(([k])=>k).join(', ');
    out.innerHTML = 'Возможности: <b>'+esc(capsTxt||'—')+'</b><br>Профиль: '
      + '<select id="onvif-profsel-'+cam+'" style="width:240px">'
      + (j.profiles||[]).map(p=>'<option value="'+esc(p.token)+'">'+esc(p.name||p.token)+(p.has_ptz?' (PTZ)':'')+'</option>').join('')
      + '</select>';
    document.getElementById('onvif-add-'+cam).disabled = !(j.profiles&&j.profiles.length);
    if(j.has_ptz){
      const ptz = document.getElementById('onvif-ptz-'+cam);
      ptz.innerHTML = 'PTZ: <button class="st" onclick="anOnvifPtz(\\''+cam+'\\',\\'home\\')">Домашняя позиция</button> '
        + '<span class="hint">Пресеты и перемещение доступны после «Добавить в эту камеру» + «Сохранить».</span>';
    }
  }catch(e){ out.textContent = 'Ошибка: '+e.message; }
}
async function anOnvifAdd(cam){
  const ip = document.getElementById('onvif-ip-'+cam).value.trim();
  const sel = document.getElementById('onvif-profsel-'+cam);
  const msg = document.getElementById('onvif-msg-'+cam);
  if(!ip || !sel || !sel.value){ msg.textContent = 'Укажите IP и выберите профиль'; return; }
  msg.textContent = 'Получаем RTSP-URL из ONVIF-профиля…';
  const r = await fetch('/api/onvif/add', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ip, profile_token: sel.value, cam})});
  const j = await r.json().catch(()=>({}));
  if(!r.ok){ msg.textContent = 'Ошибка: '+(j.detail||r.status); msg.style.color='#ff8f8f'; return; }
  msg.textContent = 'Готово: URL из ONVIF заполнен в полях выше. Нажмите «Сохранить» (нужен рестарт kpp + shadow).';
  msg.style.color = '#7fd79a';
  loadCfg();
}
async function anOnvifPtz(cam, action, preset){
  const msg = document.getElementById('onvif-msg-'+cam);
  const r = await fetch('/api/onvif/ptz', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({cam, action, preset_token: preset||''})});
  const j = await r.json().catch(()=>({}));
  msg.textContent = r.ok ? 'PTZ: команда отправлена ('+action+')' : 'Ошибка: '+(j.detail||r.status);
  msg.style.color = r.ok ? '#7fd79a' : '#ff8f8f';
}
function anOnvifSnap(cam){
  const div = document.getElementById('onvif-snapdiv-'+cam);
  const img = document.getElementById('onvif-snap-'+cam);
  div.style.display = 'block';
  img.src = '/api/onvif/snapshot?cam='+cam+'&t='+Date.now();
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


class BwInitReq(BaseModel):
    """7.7 wizard: POST /api/bootstrap/init (до инициализации — без auth)."""
    site: str = "Мой объект"
    user: str
    password: str
    mode: str = "dry"            # dry | live
    port: int = 8780
    checkpoints: list[dict] = []
    modbus: dict = {}


WIZARD_HTML = """<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>KPP — первый запуск</title>
<style>
 body{background:#101720;color:#dfe7f0;font:14px/1.5 system-ui,sans-serif;margin:0}
 .wrap{max-width:640px;margin:6vh auto;padding:0 16px}
 h1{font-size:20px;margin:0 0 4px}
 .hint{color:#8fa1b8;font-size:12.5px}
 .card{background:#18222f;border:1px solid #2c3a4d;border-radius:10px;
  padding:20px;margin-top:14px}
 .step{display:none}.step.on{display:block}
 .fld{margin:10px 0}
 label{display:block;color:#9fb1c8;font-size:12.5px;margin-bottom:3px}
 input,select{background:#101720;border:1px solid #2c3a4d;color:#dfe7f0;
  border-radius:6px;padding:7px 9px;width:100%;box-sizing:border-box}
 .row{display:flex;gap:8px;align-items:center}
 .btn{background:#2563eb;border:0;color:#fff;border-radius:7px;
  padding:9px 16px;font-size:14px;cursor:pointer}
 .btn.st{background:#24313f;color:#dfe7f0}
 .btn:disabled{opacity:.45;cursor:default}
 .dots{display:flex;gap:6px;margin:14px 0}
 .dot{width:26px;height:5px;border-radius:3px;background:#24313f}
 .dot.on{background:#2563eb}
 .cp{border:1px solid #2c3a4d;border-radius:8px;padding:10px;margin:8px 0}
 .err{color:#ff8f8f;font-size:13px;min-height:18px;margin-top:8px}
 .ok{color:#7fd79a;font-size:15px}
</style></head><body>
<div class="wrap">
 <h1>KPP — мастер первого запуска</h1>
 <div class="hint">Config.json не найден. Пять шагов — и комплекс работает
 (dry-режим: без камер и Modbus, всё в памяти; живые объекты подключатся
 позже в UI). После сохранения config.json будет записан (0600), vault
 инициализирован, и страница перезагрузится (попросит admin-логин).</div>
 <div class="card">
  <div class="dots">
   <div class="dot on" id="d1"></div><div class="dot" id="d2"></div>
   <div class="dot" id="d3"></div><div class="dot" id="d4"></div>
  </div>
  <div class="step on" id="w1">
   <div class="fld"><label>Имя объекта (сайта)</label>
    <input id="bw-site" value="Мой объект" maxlength="64"></div>
   <button class="btn" onclick="bwNext(2)">Далее</button>
  </div>
  <div class="step" id="w2">
   <div class="fld"><label>Admin-логин</label>
    <input id="bw-user" value="admin" maxlength="32"></div>
   <div class="fld"><label>Admin-пароль (мин. 8 символов)</label>
    <input id="bw-pass" type="password" maxlength="64"></div>
   <div class="fld"><label>Повторите пароль</label>
    <input id="bw-pass2" type="password" maxlength="64"></div>
   <div class="err" id="bw-e2"></div>
   <div class="row"><button class="btn st" onclick="bwNext(1)">Назад</button>
    <button class="btn" onclick="bwStep3()">Далее</button></div>
  </div>
  <div class="step" id="w3">
   <div class="hint">Чекпоинты (минимум 1). Типы: въезд/выезд/парковка/
    шлагбаун/свой. Каналы датчиков/реле назначаются позже в Настройках.</div>
   <div id="bw-cps"></div>
   <button class="btn st" onclick="bwAddCp()" style="margin-top:6px">+ чекпоинт</button>
   <div class="err" id="bw-e3"></div>
   <div class="row" style="margin-top:10px">
    <button class="btn st" onclick="bwNext(2)">Назад</button>
    <button class="btn" onclick="bwNext(4)">Далее</button></div>
  </div>
  <div class="step" id="w4">
   <div class="fld"><label>Режим</label>
    <select id="bw-mode" onchange="bwModeCh()">
     <option value="dry" selected>Dry-run — без Modbus и камер (всё в памяти, сразу рабочий UI)</option>
     <option value="live">Live-данные — ipcon-modbus (камеры позже в UI)</option>
    </select></div>
   <div id="bw-mb" style="display:none">
    <div class="fld"><label>Modbus (ipcon) — IP контроллера</label>
     <input id="bw-mb-host" placeholder="192.0.2.10" maxlength="40"></div>
    <div class="row">
     <div class="fld" style="flex:0 0 110px"><label>Порт</label>
      <input id="bw-mb-port" type="number" value="502"></div>
     <div class="fld" style="flex:0 0 90px"><label>Unit</label>
      <input id="bw-mb-unit" type="number" value="1"></div>
     <div class="fld" style="flex:1"><label>DI каналов</label>
      <input id="bw-mb-di" type="number" value="4"></div>
    </div>
   </div>
   <div class="err" id="bw-e4"></div>
   <div class="row" style="margin-top:10px">
    <button class="btn st" onclick="bwNext(3)">Назад</button>
    <button class="btn" id="bw-save" onclick="bwSave()">Создать и запустить</button>
   </div>
  </div>
  <div class="step" id="w5">
   <div class="ok">Готово. Config записан, vault инициализирован.</div>
   <div class="hint" style="margin-top:8px">Перезагружаем страницу —
    браузер попросит admin-логин и пароль.</div>
   <div class="err" id="bw-e5"></div>
  </div>
 </div>
<script>
const KINDS = [['entry','Въезд'],['exit','Выезд'],['parking','Парковка'],
  ['gate','Шлагбаун'],['custom','Свой']];
let cps = [{id:'cp1', label:'Въезд', kind:'entry'},
           {id:'cp2', label:'Выезд', kind:'exit'}];
function esc(s){return String(s==null?'':s).replace(/&/g,'&amp;')
 .replace(/</g,'&lt;').replace(/"/g,'&quot;');}
function renderCps(){
  const el = document.getElementById('bw-cps'); el.innerHTML='';
  cps.forEach((c,i)=>{
    const d = document.createElement('div'); d.className='cp';
    d.innerHTML =
     '<div class="row">'+
     '<div class="fld" style="flex:1"><label>Имя</label>'+
      '<input value="'+esc(c.label)+'" onchange="cps['+i+'].label=this.value" maxlength="40"></div>'+
     '<div class="fld" style="flex:1"><label>Тип</label>'+
      '<select onchange="cps['+i+'].kind=this.value">'+
       KINDS.map(k=>'<option value="'+k[0]+'"'+(k[0]===c.kind?' selected':'')+'>'+k[1]+'</option>').join('')+
      '</select></div>'+
     '<div class="fld" style="flex:0 0 80px"><label>id</label>'+
      '<input value="'+esc(c.id)+'" onchange="cps['+i+'].id=this.value" maxlength="12"></div>'+
     (cps.length>1?'<div style="align-self:flex-end"><button class="btn st" style="padding:7px 10px" onclick="cps.splice('+i+',1);renderCps()">x</button></div>':'')+   
     '</div>';
    el.appendChild(d);
  });
}
function bwAddCp(){
  let n = cps.length + 1; let id = 'cp'+n;
  while(cps.some(c=>c.id===id)) { n++; id='cp'+n; }
  cps.push({id:id, label:'Точка '+n, kind:'custom'}); renderCps();
}
function bwModeCh(){
  document.getElementById('bw-mb').style.display =
   document.getElementById('bw-mode').value==='live' ? 'block':'none';
}
function bwNext(n){
  for(let i=1;i<=4;i++) document.getElementById('w'+i).classList.toggle('on', i===n);
  for(let i=1;i<=4;i++) document.getElementById('d'+i).classList.toggle('on', i<=n);
}
function bwStep3(){
  const u=document.getElementById('bw-user').value.trim();
  const p=document.getElementById('bw-pass').value;
  const p2=document.getElementById('bw-pass2').value;
  const e=document.getElementById('bw-e2'); e.textContent='';
  if(!u){ e.textContent='нужен admin-логин'; return; }
  if(p.length<8){ e.textContent='пароль: минимум 8 символов'; return; }
  if(p!==p2){ e.textContent='пароли не совпадают'; return; }
  bwNext(3); renderCps();
}
async function bwSave(){
  const e=document.getElementById('bw-e4'); e.textContent='';
  const body = {
    site: document.getElementById('bw-site').value.trim() || 'Мой объект',
    user: document.getElementById('bw-user').value.trim(),
    password: document.getElementById('bw-pass').value,
    mode: document.getElementById('bw-mode').value,
    checkpoints: cps,
    modbus: { host: document.getElementById('bw-mb-host').value.trim(),
              port: parseInt(document.getElementById('bw-mb-port').value||'502',10),
              unit: parseInt(document.getElementById('bw-mb-unit').value||'1',10),
              di_count: parseInt(document.getElementById('bw-mb-di').value||'4',10) }
  };
  document.getElementById('bw-save').disabled = true;
  let r;
  try { r = await (await fetch('/api/bootstrap/init', {method:'POST',
    headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})).json(); }
  catch(err){ e.textContent='ошибка сети: '+err; document.getElementById('bw-save').disabled=false; return; }
  if(!r.ok){ e.textContent = r.error||'ошибка'; document.getElementById('bw-save').disabled=false; return; }
  for(let i=1;i<=4;i++) document.getElementById('w'+i).classList.remove('on');
  document.getElementById('w5').classList.add('on');
  document.querySelectorAll('.dot').forEach(d=>d.classList.add('on'));
  setTimeout(()=>location.reload(true), 1500);
}
renderCps();
</script>
</body></html>
"""


def make_app(app: AppState) -> FastAPI:
    api = FastAPI(title="KPP control")
    api.state.app = app

    # фАЗА 7.3: публичный REST /v1 (токены; UI остаётся на Basic)
    from .api_v1 import make_v1_routes
    make_v1_routes(api, app)

    @api.get("/", response_class=HTMLResponse)
    def index(request: Request,
              authorization: Optional[str] = Header(default=None)):
        if not app.wizard_mode:
            _check_auth(request, authorization)   # 401, если не так
        return WIZARD_HTML if app.wizard_mode else HTML

    # -------------------------------------------------- фАЗА 7.7: bootstrap
    @api.get("/api/bootstrap/status")
    def bootstrap_status():
        return {"initialized": not app.wizard_mode,
                "config": bool(app.cfg_path)}

    @api.post("/api/bootstrap/init")
    def bootstrap_init(req: BwInitReq):
        if not app.wizard_mode:
            raise HTTPException(409, "config уже инициализирован")
        from .bootstrap import BootstrapError, build_config, write_config
        from .config_v3 import v3_to_v2_view
        try:
            cfg = build_config(req.site, req.user, req.password,
                               req.checkpoints, mode=req.mode,
                               modbus=req.modbus, port=req.port,
                               host="0.0.0.0")
        except BootstrapError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}
        try:
            write_config(cfg, app.cfg_path)
        except BootstrapError as e:
            return {"ok": False, "error": str(e)}
        # hot-apply: движок (новые cp), UI-креды, wizard_mode off
        app.user, app.password = req.user, req.password
        app._cfg = json.loads(json.dumps(cfg))
        app.dry_run = cfg.get("dry_run", True)
        app.wizard_mode = False
        try:
            app.on_config_reload(v3_to_v2_view(cfg), raw=cfg)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("kpp.bootstrap").warning(
                "bootstrap hot-apply: %r", e)
        return {"ok": True}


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

    # -------------------------------------------------- ONVIF (фаза 6)

    def _onvif_creds(cam: str) -> tuple[str, str]:
        """Креды для ONVIF-вызовов: per-камера из rtsp-creds.txt (иначе
        дефолт; если пусто — admin/пусто). Значения никуда не логгируются."""
        from .creds import creds_for, read_file
        parsed = read_file(app._creds_path())
        user, _, pw = creds_for(cam, parsed).partition(":")
        return (user or "admin", pw)

    @api.post("/api/onvif/discover", dependencies=[Depends(_check_auth)])
    def onvif_discover(req: OnvifIpReq):
        import ipaddress as _ipa
        from .onvif import OnvifCamera, OnvifError
        targets: list[tuple[str, int]] = []
        for raw in list(req.ips or []) + ([req.ip] if req.ip else []):
            raw = raw.strip()
            if not raw:
                continue
            ip, port = raw, 3702
            if ":" in raw and raw.rsplit(":", 1)[1].isdigit():
                ip, port = raw.rsplit(":", 1)
                port = int(port)
            try:
                _ipa.ip_address(ip)
            except ValueError:
                continue
            targets.append((ip, port))
        try:
            found = OnvifCamera.discover(
                timeout_s=min(max(req.timeout_s, 1.0), 15.0),
                targets=targets or None)
        except OnvifError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "devices": [
            {"ip": d["ip"], "vendor": d["vendor"], "model": d["model"],
             "firmware": d["firmware"]} for d in found]}

    @api.post("/api/onvif/capabilities", dependencies=[Depends(_check_auth)])
    def onvif_caps(req: OnvifIpReq):
        from .onvif import OnvifCamera, OnvifError
        cam = req.ip
        user, pw = _onvif_creds(cam)
        try:
            caps = OnvifCamera(cam, user=user, password=pw, port=req.port).capabilities()
        except OnvifError as e:
            raise HTTPException(400, str(e))
        has_ptz = bool(caps.get("PTZ"))
        return {"ok": True, "caps": {k: bool(v) for k, v in caps.items()},
                "has_ptz": has_ptz}

    @api.post("/api/onvif/profiles", dependencies=[Depends(_check_auth)])
    def onvif_profiles(req: OnvifIpReq):
        from .onvif import OnvifCamera, OnvifError
        cam = req.ip
        user, pw = _onvif_creds(cam)
        try:
            profs = OnvifCamera(cam, user=user, password=pw, port=req.port).profiles()
        except OnvifError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "profiles": profs}

    @api.post("/api/onvif/add", dependencies=[Depends(_check_auth)])
    def onvif_add(req: OnvifProfReq):
        """Добавить камеру из ONVIF: GetStreamUri -> cameras.cam.url +
        source=onvif + onvif_profile/onvif_ip; сохранить config (тот же
        путь, что POST /api/config). Креды из URI (если камера их отдаёт)
        — в rtsp-creds.txt (0600); в config/URL их не оставляем."""
        import re as _re
        from .creds import read_file, write_file
        from .onvif import OnvifCamera, OnvifError, strip_creds
        req_cam_orig = req.cam
        if req.cam not in (app.current_config().get("cameras") or {}):
            req.cam = app._resolve_cam(req.cam)   # 7.1b: v2-имя → v3-id
            cams_now = app.current_config().get("cameras") or {}
            if req.cam not in cams_now and \
                    req_cam_orig not in ("entry", "exit"):
                raise HTTPException(400, "onvif.add: cam — id камеры в config")
            # v2-имя при пустых/чужих камерах — новая camN (создаётся ниже)
        user, pw = _onvif_creds(req.cam)
        cam_obj = OnvifCamera(req.ip, user=user, password=pw, port=req.port)
        try:
            raw_uri = cam_obj.stream_uri_raw(req.profile_token)
        except OnvifError as e:
            raise HTTPException(400, str(e))
        m = _re.match(r"^([a-z+][a-z0-9+.-]*://)([^/@:]+):([^/@]*)@(.+)$",
                      raw_uri)
        if m:
            # креды из ответа камеры — в creds-файл (не в config/URL)
            parsed = read_file(app._creds_path())
            parsed[req.cam] = f"{m.group(2)}:{m.group(3)}"
            try:
                write_file(app._creds_path(), parsed, backup=True)
            except OSError:
                raise HTTPException(500, "onvif.add: запись creds (OSError)")
        body = app.current_config()
        cam_new = req.cam not in (body.get("cameras") or {})
        camsec = body.setdefault("cameras", {}).setdefault(req.cam, {})
        if cam_new and req_cam_orig in ("entry", "exit"):
            # новая камера из v2-имени — привязать к чекпоинту соответствующего
            # kind (иначе v2-имя не резолвится в маппинге движка/кредов)
            cps = body.get("checkpoints") or {}
            target = next((cid for cid, c in cps.items()
                           if isinstance(c, dict) and c.get("kind") == req_cam_orig),
                          None)
            if target is None and cps:
                target = sorted(cps)[0]
            if target:
                camsec.setdefault("checkpoint", target)
        camsec["url"] = strip_creds(raw_uri)
        camsec["source"] = "onvif"
        camsec["onvif_profile"] = req.profile_token
        camsec["onvif_ip"] = req.ip
        camsec["onvif_port"] = int(req.port or 80)
        ok, errors, extra = app.apply_config(body)
        if not ok:
            raise HTTPException(400, "\n".join(errors))
        return {"ok": True, "url": strip_creds(raw_uri), **extra}

    @api.post("/api/onvif/ptz", dependencies=[Depends(_check_auth)])
    def onvif_ptz(req: OnvifPtzReq):
        """WRITE: PTZ только явным вызовом из UI. e2e — на mock-сервере."""
        from .onvif import OnvifCamera, OnvifError
        req.cam = app._resolve_cam(req.cam)   # 7.1b: v2-имя → v3-id
        cfg = app.current_config()
        camsec = (cfg.get("cameras") or {}).get(req.cam) or {}
        ip = (camsec.get("onvif_ip") or "")
        prof = camsec.get("onvif_profile") or ""
        if not ip or not prof:
            raise HTTPException(400, "onvif.ptz: камера не добавлена из ONVIF")
        user, pw = _onvif_creds(req.cam)
        cam_obj = OnvifCamera(ip, user=user, password=pw,
                              port=int(camsec.get("onvif_port") or 80))
        try:
            if req.action == "home":
                cam_obj.ptz_home(prof)
            elif req.action == "goto_preset":
                cam_obj.ptz_goto_preset(prof, req.preset_token)
            else:
                raise HTTPException(400, "onvif.ptz: action = goto_preset|home")
        except OnvifError as e:
            raise HTTPException(400, str(e))
        try:
            app.repo.add_event("onvif_ptz", actor="ui",
                               detail=f"cam={req.cam} action={req.action}")
        except Exception:  # noqa: BLE001
            pass
        return {"ok": True}

    @api.get("/api/onvif/snapshot", dependencies=[Depends(_check_auth)])
    def onvif_snapshot(cam: str):
        """Read-only: GetSnapshotUri -> проксирование JPEG."""
        import urllib.request as _ur
        from .onvif import OnvifCamera, OnvifError
        cam = app._resolve_cam(cam)   # 7.1b: v2-имя → v3-id
        cfg = app.current_config()
        camsec = (cfg.get("cameras") or {}).get(cam) or {}
        ip = camsec.get("onvif_ip") or ""
        prof = camsec.get("onvif_profile") or ""
        if not ip or not prof:
            raise HTTPException(400, "onvif.snapshot: камера не из ONVIF")
        user, pw = _onvif_creds(cam)
        try:
            uri = OnvifCamera(ip, user=user, password=pw,
                           port=int(camsec.get("onvif_port") or 80)).snapshot_uri(prof)
        except OnvifError as e:
            raise HTTPException(400, str(e))
        if not uri:
            raise HTTPException(400, "onvif.snapshot: камера не отдаёт snapshot URI")
        req = _ur.Request(uri)
        req.add_header("Authorization",
                       "Basic " + base64.b64encode(
                           f"{user}:{pw}".encode()).decode())
        try:
            with _ur.urlopen(req, timeout=8) as r:
                data = r.read()
        except Exception:  # noqa: BLE001
            raise HTTPException(502, "onvif.snapshot: нет ответа камеры")
        return Response(content=data, media_type="image/jpeg")

    # --------------------------------------------- камеры-плагины (ФАЗА 7.8)
    def _cam_creds_now(cam: str) -> tuple:
        """Креды камеры (vault → legacy → default). Значения не логгируем."""
        cam = app._resolve_cam(cam)
        if app.vault is not None and app.vault.available:
            u = app.vault.get(f"cam:{cam}:user")
            pw = app.vault.get(f"cam:{cam}:pass")
            if u is None and pw is None:
                u = app.vault.get("creds:__default__:user") or ""
                pw = app.vault.get("creds:__default__:pass") or ""
            return u or "", pw or ""
        from .creds import creds_for, read_file
        parsed = read_file(app._creds_path())
        user, _, pw = creds_for(cam, parsed).partition(":")
        return user or "", pw

    @api.get("/api/cam-plugins", dependencies=[Depends(_check_auth)])
    def cam_plugins_list():
        """Реестр vendor-плагинов камер (встроенные + plugins/, kind=camera)."""
        from .cam_plugins import CAMERA_REGISTRY
        out = []
        for v in sorted(CAMERA_REGISTRY):
            m = CAMERA_REGISTRY[v]
            out.append({"vendor": v, "name": m["name"],
                        "builtin": m["builtin"], "origin": m["origin"],
                        "caps": m["caps"]})
        return {"ok": True, "plugins": out}

    @api.post("/api/cameras/test_connection",
              dependencies=[Depends(_check_auth)])
    def cam_test_connection(req: CamTestReq):
        """Проверка соединения до сохранения (wizard, шаг 2): deviceInfo +
        capabilities (read-only, < 5 c). user/pass в теле — только для
        теста; в vault/config попадают только при сохранении."""
        from .cam_plugins import make_camera
        cfg = {"host": req.host.strip(), "port": int(req.port or 0) or None,
               "plugin_id": req.plugin_id}
        plugin, err = make_camera(cfg, req.user, req.password)
        if plugin is None:
            return {"status": "error", "message": err,
                    "device": {}, "capabilities": {}}
        t = plugin.test_connection()
        caps = {}
        if t.get("ok"):
            try:
                caps = plugin.get_capabilities()
            except Exception:  # noqa: BLE001
                caps = {}
        return {"status": "ok" if t.get("ok") else "error",
                "message": t.get("detail", ""),
                "device": t.get("device") or {},
                "capabilities": caps}

    @api.post("/api/cameras/{cam}/test", dependencies=[Depends(_check_auth)])
    def cam_test_saved(cam: str, req: CamTestSavedReq):
        """Тест сохранённой камеры (креды из vault, body — только override)."""
        cam = app._resolve_cam(cam)
        body = app.current_config()
        c = (body.get("cameras") or {}).get(cam)
        if not isinstance(c, dict):
            raise HTTPException(404, "camera not found")
        host = (req.host or c.get("host") or "").strip()
        port = int(req.port or c.get("port") or 0)
        pid = req.plugin_id or c.get("plugin_id") or ""
        user = req.user or ""
        password = req.password or ""
        if not user and not password:
            user, password = _cam_creds_now(cam)
        from .cam_plugins import make_camera
        plugin, err = make_camera({"host": host, "port": port or None,
                                   "plugin_id": pid}, user, password)
        if plugin is None:
            return {"status": "error", "message": err,
                    "device": {}, "capabilities": {}}
        t = plugin.test_connection()
        caps = {}
        if t.get("ok"):
            try:
                caps = plugin.get_capabilities()
            except Exception:  # noqa: BLE001
                caps = {}
        return {"status": "ok" if t.get("ok") else "error",
                "message": t.get("detail", ""),
                "device": t.get("device") or {},
                "capabilities": caps}

    @api.get("/api/cameras", dependencies=[Depends(_check_auth)])
    def cam_list():
        """GET /api/cameras — список камер (v3) + креды (write-only) +
        статусы подписки (camsvc)."""
        body = app.current_config()
        cams = body.get("cameras") or {}
        creds = app.creds_view()
        out = []
        for cid in sorted(cams):
            c = cams.get(cid) or {}
            cv = creds.get(cid) or {}
            out.append({
                "id": cid,
                "label": c.get("label", ""),
                "checkpoint": c.get("checkpoint"),
                "plugin_id": c.get("plugin_id") or "",
                "host": c.get("host") or "",
                "port": c.get("port") or "",
                "url": c.get("url") or "",
                "source": c.get("source") or "rtsp",
                "capabilities": c.get("capabilities") or {},
                "io_mapping": c.get("io_mapping") or {},
                "lpr_priority": c.get("lpr_priority") or "off",
                "has_creds": bool(cv.get("user") or cv.get("has_password")),
                "cred_user": cv.get("user", ""),
            })
        status = {}
        if app.camsvc is not None:
            for st in app.camsvc.rebuild_status(app.current_config()):
                status[st["cam"]] = st
        return {"ok": True, "cameras": out, "status": status}

    @api.post("/api/cameras", dependencies=[Depends(_check_auth)])
    def cam_add(req: CamAddReq):
        """Wizard: добавить камеру (checkpoint/роль + vendor + IP:порт +
        креды → vault). Сохраняет config (тот же путь, что POST /api/config)."""
        from .cam_plugins import CAMERA_REGISTRY
        pid = (req.plugin_id or "").strip()
        if pid and pid not in CAMERA_REGISTRY:
            raise HTTPException(
                400, f"vendor «{pid}» не найден в реестре "
                     f"(доступно: {', '.join(sorted(CAMERA_REGISTRY))})")
        if pid and not (req.host or "").strip():
            raise HTTPException(400, "host обязателен для плагинной камеры")
        body = app.current_config()
        # v2-имя чекпоинта (entry/exit) → v3-id (cp1/cp2) при disk v3
        ck = req.checkpoint
        if app._disk_schema == 3 and ck in ("entry", "exit"):
            from .config_v3 import _V2_KEY_TO_ID
            ck = _V2_KEY_TO_ID.get(ck, ck)
        if ck and ck not in (body.get("checkpoints") or {}):
            raise HTTPException(
                400, f"чекпоинт «{req.checkpoint}» не найден "
                     f"(есть: {', '.join(sorted(body.get('checkpoints') or {}))})")
        cams = body.setdefault("cameras", {})
        n = 1
        while f"cam{n}" in cams:
            n += 1
        cid = f"cam{n}"
        c = {"checkpoint": ck,
             "label": req.label or f"Камера {n}",
             "roles": ["main"], "plugin_id": pid}
        if pid:
            c["host"] = req.host.strip()
            if req.port:
                c["port"] = int(req.port)
            c["lpr_priority"] = (req.lpr_priority
                                 if req.lpr_priority in ("on", "off")
                                 else "off")
            if isinstance(req.io_mapping, dict):
                c["io_mapping"] = req.io_mapping
        else:
            c["source"] = req.source if req.source in ("rtsp", "http") else "rtsp"
            c["url"] = req.url or ""
        cams[cid] = c
        if req.user or req.password:
            if app.vault is not None and app.vault.available:
                if req.user:
                    app.vault.put(f"cam:{cid}:user", req.user)
                if req.password:
                    app.vault.put(f"cam:{cid}:pass", req.password)
            else:
                from .creds import read_file, write_file
                parsed = read_file(app._creds_path())
                parsed[cid] = f"{req.user}:{req.password}"
                write_file(app._creds_path(), parsed, backup=True)
        ok, errors, extra = app.apply_config(body)
        if not ok:
            raise HTTPException(400, "\n".join(errors))
        return {"ok": True, "id": cid, **extra}

    @api.put("/api/cameras/{cam}", dependencies=[Depends(_check_auth)])
    def cam_update(cam: str, req: CamUpdateReq):
        """PUT /api/cameras/{id} — обновление полей камеры (io_mapping,
        plugin_id, host/port, lpr_priority, label). Креды — отдельно
        (POST /api/creds). Сохраняет config."""
        cam = app._resolve_cam(cam)
        body = app.current_config()
        cams = body.get("cameras") or {}
        if cam not in cams or not isinstance(cams.get(cam), dict):
            raise HTTPException(404, "camera not found")
        c = cams[cam]
        if req.plugin_id is not None:
            from .cam_plugins import CAMERA_REGISTRY
            pid = req.plugin_id.strip()
            if pid and pid not in CAMERA_REGISTRY:
                raise HTTPException(400, f"vendor «{pid}» не найден в реестре")
            c["plugin_id"] = pid
        if req.host is not None:
            c["host"] = req.host.strip()
        if req.port is not None:
            if req.port:
                c["port"] = int(req.port)
            else:
                c.pop("port", None)
        if req.lpr_priority is not None and req.lpr_priority in ("on", "off"):
            c["lpr_priority"] = req.lpr_priority
        if req.io_mapping is not None:
            c["io_mapping"] = req.io_mapping
        if req.label is not None:
            c["label"] = req.label
        if req.capabilities is not None:
            c["capabilities"] = req.capabilities
        ok, errors, extra = app.apply_config(body)
        if not ok:
            raise HTTPException(400, "\n".join(errors))
        return {"ok": True, "id": cam, **extra}

    @api.delete("/api/cameras/{cam}", dependencies=[Depends(_check_auth)])
    def cam_delete(cam: str):
        """DELETE /api/cameras/{id} — удалить камеру + её креды из vault."""
        cam = app._resolve_cam(cam)
        body = app.current_config()
        cams = body.get("cameras") or {}
        if cam not in cams:
            raise HTTPException(404, "camera not found")
        del cams[cam]
        if app.vault is not None and app.vault.available:
            app.vault.delete(f"cam:{cam}:user")
            app.vault.delete(f"cam:{cam}:pass")
        ok, errors, extra = app.apply_config(body)
        if not ok:
            raise HTTPException(400, "\n".join(errors))
        return {"ok": True, "id": cam, **extra}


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

    # ---- LPR (Faza 7.5): readers / A-B / датасеты ----
    @api.get("/api/lpr", dependencies=[Depends(_check_auth)])
    def lpr_status():
        cfg = app.current_config()
        active = active_reader(cfg)
        share = ab_share(cfg)
        st = reader_status()
        readers = []
        for rid, meta in CATALOG.items():
            card = dict(meta)
            card["status"] = st.get(rid, {"available": False,
                                           "version": "", "detail": ""})
            card["active"] = (rid == active)
            readers.append(card)
        return {
            "active": active, "ab_test": share, "env_model": env_model(),
            "second_reader": SECOND_READER, "readers": readers,
            "stats": app.lpr_stats.summary(),
            "ab_report": _lpr_ab_report(app.repo),
            "datasets": list_datasets(),
        }

    @api.post("/api/lpr/dataset", dependencies=[Depends(_check_auth)])
    async def lpr_ds_create(request: Request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            raise HTTPException(400, "body: JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "body: объект")
        name = body.get("name")
        if not isinstance(name, str) or not name:
            raise HTTPException(400, "name: непустая строка")
        days = body.get("days", 7)
        try:
            days = float(days)
        except (TypeError, ValueError):
            days = 7.0
        days = max(0.25, min(days, 365))
        cp = body.get("cp")
        cp = cp if cp in ("entry", "exit") else None
        now = time.time()
        res = create_dataset(app.repo, name, now - days * 86400, now,
                             cp=cp)
        if res.get("ok"):
            app.repo.add_event("lpr_dataset_created", actor="ui",
                               detail=f"{name}: {res['n']} crops, "
                                      f"{res['plates']} plates")
        if not res.get("ok"):
            raise HTTPException(400, res.get("error") or "датасет не создан")
        return res

    @api.get("/api/lpr/dataset/export", dependencies=[Depends(_check_auth)])
    def lpr_ds_export(name: str):
        data = export_zip(name)
        if data is None:
            raise HTTPException(404, "датасет не найден")
        return Response(
            content=data, media_type="application/zip",
            headers={"Content-Disposition":
                     f'attachment; filename="{name}.zip"'})

    @api.delete("/api/lpr/dataset", dependencies=[Depends(_check_auth)])
    def lpr_ds_delete(name: str):
        if not delete_dataset(name):
            raise HTTPException(404, "датасет не найден")
        app.repo.add_event("lpr_dataset_deleted", actor="ui",
                           detail=name)
        return {"ok": True}

    # ---- Faza 7.6: интеграции (webhooks out / telegram / заглушки) ----
    @api.get("/api/integrations", dependencies=[Depends(_check_auth)])
    def integrations_get():
        cfg = app.current_config()
        integ = cfg.get("integrations") or {}
        whs = []
        has_secrets = (app.vault is not None and app.vault.available)
        for w in (integ.get("webhooks") or []):
            if not isinstance(w, dict):
                continue
            nm = str(w.get("name") or "")
            whs.append({
                "name": nm,
                "url": str(w.get("url") or ""),
                "events": [e for e in (w.get("events") or [])
                           if e in _CATEGORY_NAMES],
                "has_secret": bool(has_secrets and nm and
                                   app.vault.get(f"webhook:{nm}:secret")),
            })
        tg = integ.get("telegram") or {}
        tg_tok = bool(has_secrets and app.vault.get("tg:bot_token"))
        sts = app.webhooks.statuses()
        out_whs = []
        for w in whs:
            d = dict(w)
            d["status"] = sts.get(w["name"], {})
            out_whs.append(d)
        return {
            "webhooks": out_whs,
            "categories": list(_CATEGORY_NAMES),
            "vault": has_secrets,
            "telegram": {
                "enabled": bool(tg.get("enabled")),
                "chat_id": str(tg.get("chat_id") or ""),
                "has_token": tg_tok,
                "status": sts.get("tg-notifier", {}),
            },
            "stubs": {
                "bitrix24": (integ.get("bitrix24") or {"enabled": False}),
                "onec": (integ.get("onec") or {"enabled": False}),
            },
        }

    async def _integ_cfg_set(mutate):
        """Читает config, mutate(cfg), validate+disk+hot (apply_config)."""
        cfg = app.current_config()
        cfg.setdefault("integrations", {})
        mutate(cfg)
        ok, errors, extra = app.apply_config(cfg)
        if not ok:
            raise HTTPException(400, "\n".join(errors))
        return extra

    @api.post("/api/integrations/webhook",
              dependencies=[Depends(_check_auth)])
    async def integrations_wh_save(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "body: объект")
        name = str(body.get("name") or "").strip()
        url = str(body.get("url") or "").strip()
        events = [str(e) for e in (body.get("events") or [])
                  if str(e) in _CATEGORY_NAMES]
        secret = str(body.get("secret") or "")
        if not (1 <= len(name) <= 64):
            raise HTTPException(400, "name: 1-64 символа")
        if not url.lower().startswith(("http://", "https://")):
            raise HTTPException(400, "url: http(s)-URL")
        # секрет → vault (write-only; пусто = не менять)
        if secret:
            if app.vault is None or not app.vault.available:
                raise HTTPException(
                    400, "vault выключен (KPP_VAULT=off) — подпись "
                         "HMAC недоступна; секреты не принимаются")
            app.vault.put(f"webhook:{name}:secret", secret)
        elif name and app.vault is not None and app.vault.available:
            # явное удаление секрета — поле clear_secret
            if body.get("clear_secret"):
                app.vault.delete(f"webhook:{name}:secret")

        def _mutate(cfg):
            integ = cfg.setdefault("integrations", {})
            whs = [w for w in (integ.get("webhooks") or [])
                   if isinstance(w, dict)
                   and str(w.get("name") or "") != name]
            whs.append({"name": name, "url": url, "events": events})
            integ["webhooks"] = whs

        extra = await _integ_cfg_set(_mutate)
        app.repo.add_event("webhook_saved", actor="ui",
                           detail=f"{name} (events: {', '.join(events) or '—'})")
        return {"ok": True, **extra}

    @api.delete("/api/integrations/webhook",
                dependencies=[Depends(_check_auth)])
    async def integrations_wh_delete(name: str):
        cfg = app.current_config()
        integ = cfg.get("integrations") or {}
        whs = (integ.get("webhooks") or [])
        if not any(isinstance(w, dict) and w.get("name") == name
                   for w in whs):
            raise HTTPException(404, f"webhook «{name}» не найден")
        if app.vault is not None and app.vault.available:
            app.vault.delete(f"webhook:{name}:secret")

        def _mutate(c):
            i = c.get("integrations")
            if i and isinstance(i.get("webhooks"), list):
                i["webhooks"] = [w for w in i["webhooks"]
                                 if not (isinstance(w, dict)
                                         and w.get("name") == name)]

        extra = await _integ_cfg_set(_mutate)
        app.repo.add_event("webhook_deleted", actor="ui", detail=name)
        return {"ok": True, **extra}

    @api.post("/api/integrations/test", dependencies=[Depends(_check_auth)])
    async def integrations_test(request: Request):
        body = await request.json()
        name = str((body or {}).get("name") or "")
        if not name:
            raise HTTPException(400, "name: непустая строка")
        res = app.webhooks.test_event(name)
        return res

    @api.post("/api/integrations/tg-token",
              dependencies=[Depends(_check_auth)])
    async def integrations_tg_token(request: Request):
        """Токен Telegram-бота → vault (write-only). Пусто = не менять."""
        body = await request.json()
        token = str((body or {}).get("token") or "")
        if not token:
            if (body or {}).get("clear"):
                if app.vault is not None and app.vault.available:
                    app.vault.delete("tg:bot_token")
                return {"ok": True, "has_token": False}
            raise HTTPException(400, "token: непустая строка (или clear)")
        if app.vault is None or not app.vault.available:
            raise HTTPException(
                400, "vault выключен (KPP_VAULT=off) — токен не хранится")
        app.vault.put("tg:bot_token", token)
        app.repo.add_event("tg_token_saved", actor="ui",
                           detail="token в vault (значение не в аудите)")
        return {"ok": True, "has_token": True}

    # ---- Faza 7.6: ручное закрытие в-изита (orphan/in-progress) ----
    @api.post("/api/visits/close", dependencies=[Depends(_check_auth)])
    async def visits_close(request: Request):
        body = await request.json()
        if not isinstance(body, dict) or not body.get("confirm"):
            raise HTTPException(400, "confirm: требуется подтверждение")
        plate = str(body.get("plate") or "").strip().upper()
        if not plate:
            raise HTTPException(400, "plate: непустая строка")
        v = app.repo.force_close_visit(plate, time.time(), "manual")
        if v is None:
            raise HTTPException(
                404, "нет open/orphan-визита для этого номера")
        app.repo.add_event(
            "visit_closed_manual", cp=v.entry_cp or "", actor="ui",
            plate=plate,
            detail=f"visit#{v.id} закрыт вручную (был "
                   f"{'orphan' if v.exit_cp == '' else 'open'})")
        return {"ok": True, "plate": plate, "id": v.id,
                "exit_ts": v.exit_ts}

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

    @api.get("/api/actuator", dependencies=[Depends(_check_auth)])
    def actuator_now():
        """Драйвер-актуатор (7.1c): kind, health, state по каналам 0–3.
        driver=None — dry_run или disabled (команды только в аудит)."""
        drv = getattr(app, "driver", None)
        if drv is None:
            return {"ok": True, "driver": None,
                    "detail": "актуатор не подключён (dry_run или disabled)"}
        return {"ok": True, "driver": drv.kind,
                "health": drv.health(),
                "channels": {str(ch): drv.state(ch) for ch in range(4)}}

    @api.get("/api/drivers", dependencies=[Depends(_check_auth)])
    def drivers_now():
        """Driver-реестр (7.1c): встроенные + плагины (plugins/) для UI:
        devices-секция выбирает kind из доступных, params — по manifest."""
        from .drivers import manifest as _drv_manifest
        return {"drivers": _drv_manifest(),
                "plugins": list(getattr(app, "plugin_status", []))}

    # ------------------------------------------- API-токены (7.3, UI Basic)
    @api.get("/api/tokens", dependencies=[Depends(_check_auth)])
    def tokens_list():
        st = app.tokens
        if st is None:
            raise HTTPException(503, "токены: хранилище не настроено")
        return {"tokens": st.list(),
                "scopes": ["read:crossings", "read:analytics",
                           "read:vehicles", "read:db", "write:config",
                           "control:actuator", "admin"]}

    @api.post("/api/tokens", dependencies=[Depends(_check_auth)])
    def tokens_create(req: TokCreateReq):
        from .tokens import TokenError as _TE
        if app.tokens is None:
            raise HTTPException(503, "токены: хранилище не настроено")
        try:
            res = app.tokens.create(req.name, req.scopes, req.ttl)
        except _TE as e:
            raise HTTPException(422, str(e))
        app.repo.add_event("token_created", actor="ui",
                           detail=f"токен {res['id']} "
                                  f"scopes={','.join(res['scopes'])}")
        return res   # one-time show: значение ТОЛЬКО в этом ответе

    @api.post("/api/tokens/{token_id}/revoke",
              dependencies=[Depends(_check_auth)])
    def tokens_revoke(token_id: str):
        if app.tokens is None:
            raise HTTPException(503, "токены: хранилище не настроено")
        if not app.tokens.revoke(token_id):
            raise HTTPException(404, f"токен {token_id} не найден или уже отозван")
        app.repo.add_event("token_revoked", actor="ui",
                           detail=f"токен {token_id} отозван")
        return {"ok": True}

    @api.post("/api/tokens/{token_id}/rotate",
              dependencies=[Depends(_check_auth)])
    def tokens_rotate(token_id: str):
        from .tokens import TokenError as _TE
        if app.tokens is None:
            raise HTTPException(503, "токены: хранилище не настроено")
        try:
            res = app.tokens.rotate(token_id)
        except _TE as e:
            raise HTTPException(422, str(e))
        app.repo.add_event("token_rotated", actor="ui",
                           detail=f"{token_id} → {res['id']}")
        return res   # one-time show нового значения

    @api.get("/api/tokens/{token_id}/audit",
             dependencies=[Depends(_check_auth)])
    def tokens_audit(token_id: str, limit: int = 200):
        if app.tokens is None:
            raise HTTPException(503, "токены: хранилище не настроено")
        if app.tokens.get(token_id) is None:
            raise HTTPException(404, f"токен {token_id} не найден")
        return {"token": token_id,
                "calls": app.tokens.audit(token_id, limit=limit)}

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
            out.append({"ts": e.ts, "di": e.di, "state": e.state,
                        "source": e.source})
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


    @api.post("/api/config/restart", dependencies=[Depends(_check_auth)])
    def cfg_restart(req: RestartReq):
        if req.confirm != app.restart_token:
            raise HTTPException(400, "нужен confirm-токен (GET /api/config/status)")
        ok, msg, sel = app.do_restart(req.units)
        if not ok:
            raise HTTPException(400, msg)
        return {"ok": True, "units": sel,
                "note": "рестарт запущен; anpr-feed — не трогаем (hands-off)"}

    # ------------------------------------------- креды камер (фаза 6)

    @api.post("/api/creds", dependencies=[Depends(_check_auth)])
    def creds_save(req: CredsReq):
        import re as _re
        if not _re.match(r"^[A-Za-z0-9_-]+$", req.cam or ""):
            raise HTTPException(400, "creds: cam — имя (entry|exit|__default__)")
        if req.user and len(req.user) > 64:
            raise HTTPException(400, "creds: логин — до 64 символов")
        out = app.apply_creds(req.cam, req.user.strip(), req.password or "")
        return {"ok": True, **out}

    # ------------------------------------------- reveal секрета (фАЗА VAULT)
    @api.get("/api/creds/reveal", dependencies=[Depends(_check_auth)])
    def creds_reveal(cam: str = "", field: str = "pass", confirm: int = 0):
        """Явный экспорт секрета для админа: ТОЛЬКО с confirm=1 + аудит.

        Логируют факт (cam/field) — НЕ значение; значение — только в
        этом HTTP-ответе (в локальном UI-окне, не в URL: GET-параметры
        cam/field/confirm не содержат секрет). Только vault-режим.
        """
        if field not in ("user", "pass"):
            raise HTTPException(400, "reveal: field — user | pass")
        if not confirm:
            raise HTTPException(400, "reveal: требуется confirm=1 (явное)")
        if app.vault is None or not app.vault.available:
            raise HTTPException(400,
                                "reveal: недоступен (vault выключен/не создан)")
        import re as _re
        if not _re.match(r"^[A-Za-z0-9_-]+$", cam or ""):
            raise HTTPException(400, "reveal: cam — имя (entry|exit|cam1…)")
        if cam != "__default__":
            cam = app._resolve_cam(cam)
        name = ("creds:__default__:" + field) if cam == "__default__" \
            else f"cam:{cam}:{field}"
        val = app.vault.get(name)
        if val is None:
            # fallback на default-строку (как creds_from_vault)
            val = app.vault.get("creds:__default__:" + field)
        if val is None:
            raise HTTPException(404, "reveal: секрет не найден")
        try:
            app.repo.add_event("secret_reveal", actor="ui",
                               detail=f"cam={cam} field={field} (confirm=1)")
        except Exception:  # noqa: BLE001
            pass
        return {"cam": cam, "field": field, "value": val}

    return api

# -*- coding: utf-8 -*-
"""ФАЗА 7.8: сервис камер (TASK-07): плагинные подписки + DI/ANPR-обработка.

CamService:
  - rebuild(cfg3, cred_for) — стоп старых плагинов, make_camera +
    subscribe для камер с plugin_id (остальные — legacy url-режим,
    их читает anpr-pipeline через RTSP как раньше).
  - DI от камеры (io_mapping.di: barrier_trigger → engine.di_before,
    manual_button → engine.di_after) + запись в DI-таблицу
    (source=camera:{id}:{port}).
  - ANPR от камеры (embedded LPR) → engine.camera_plate
    (source=camera_lpr). Дедж 30 c по (plate, cp): кто раньше пришёл —
    тот и открыл. lpr_priority=on — камера приоритетнее (обрабатывает
    даже при capturing локального контура); off — fallback (пропускает,
    пока локальный контур читает кадр).
  - do_open_for_cp(cp) — whitelist-хит → DO (do_action camera_do|both):
    первая камера cp с DO→barrier_open в io_mapping → trigger_output.
"""
from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from .cam_plugins import make_camera, ICameraPlugin


class CamService:
    DEDUP_S = 30.0   # окно дедж ANPR (cam, plate, cp)

    def __init__(self, repo, engine, cred_for: Optional[Callable] = None,
                 now: Callable[[], float] = time.time):
        self.repo = repo
        self.engine = engine
        self.cred_for = cred_for          # (cam_id) -> (user, pass)
        self.now = now
        self.log = logging.getLogger("kpp.cams")
        self.plugins: dict[str, ICameraPlugin] = {}
        self._anpr_seen: dict[tuple, float] = {}

    # ------------------------------------------------------------------
    def rebuild(self, cfg3: dict) -> None:
        """(Re)подписка на камеры из config v3 (hot: cameras.* плагинные)."""
        for cid in list(self.plugins):
            try:
                self.plugins[cid].stop()
            except Exception:  # noqa: BLE001
                pass
        self.plugins = {}
        self._cfg3 = cfg3 or {}
        # io_mapping: {"do": {"1": "barrier_open"}} — ключи портов как на
        # устройстве (строки); config-валидатор требует dict порт→действие
        self._iom = {}
        for cid, c in (self._cfg3.get("cameras") or {}).items():
            if not isinstance(c, dict):
                continue
            m = c.get("io_mapping") or {}
            self._iom[cid] = {
                "di": {str(k): v for k, v in (m.get("di") or {}).items()},
                "do": {str(k): v for k, v in (m.get("do") or {}).items()},
            } if isinstance(m, dict) else {"di": {}, "do": {}}
        cams = self._cfg3.get("cameras") or {}
        for cid, c in sorted(cams.items()):
            pid = str((c or {}).get("plugin_id") or "")
            if not pid or not isinstance(c, dict):
                continue
            user, pw = ("", "")
            if self.cred_for:
                try:
                    user, pw = self.cred_for(cid)
                except Exception as e:  # noqa: BLE001
                    self.log.warning("camera %s creds: %r", cid, e)
            plugin, err = make_camera(c, user, pw)
            if plugin is None:
                self.log.warning("camera %s: %s", cid, err)
                continue
            plugin.subscribe_events(self._make_cb(cid, c))
            self.plugins[cid] = plugin
            self.log.info("camera %s: plugin %s subscribed", cid, pid)

    def stop(self) -> None:
        self.rebuild({})

    # ------------------------------------------------------------------
    def _make_cb(self, cid: str, cam: dict):
        def cb(event_type: str, **data):
            try:
                self._handle(cid, cam, event_type, data)
            except Exception as e:  # noqa: BLE001
                self.log.warning("camera %s event %s: %r", cid, event_type, e)
        return cb

    def _handle(self, cid: str, cam: dict, etype: str, data: dict) -> None:
        # v3-id чекпоинта (cp1) → имя движка (entry): движок на v2-view
        cp = cam.get("checkpoint")
        if cp:
            try:
                from .config_v3 import _ID_TO_V2_KEY
                cp = _ID_TO_V2_KEY.get(cp, cp)
            except Exception:  # noqa: BLE001
                pass
        iom = cam.get("io_mapping") or {}
        if etype == "di":
            self._on_di(cid, cp, iom, data)
        elif etype == "anpr":
            self._on_anpr(cid, cam, cp, data)

    def _on_di(self, cid: str, cp: Optional[str], iom: dict, data: dict) -> None:
        port = int(data.get("port") or 0)
        act = str((iom.get("di") or {}).get(str(port)) or "")
        if not cp:
            return
        if act == "barrier_trigger":
            self.repo.add_di_event(self.engine.clock(), -100 - port, 1,
                                   source=f"camera:{cid}:{port}")
            r = self.engine.di_before(cp)
            self.log.info("camera %s DI%d → di_before(%s): %s",
                          cid, port, cp, r)
        elif act == "manual_button":
            self.repo.add_di_event(self.engine.clock(), -200 - port, 1,
                                   source=f"camera:{cid}:{port}")
            r = self.engine.di_after(cp)
            self.log.info("camera %s DI%d → di_after(%s): %s",
                          cid, port, cp, r)
        else:
            self.repo.add_di_event(self.engine.clock(), -100 - port, 1,
                                   source=f"camera:{cid}:{port}")
            self.log.info("camera %s DI%d: действие не назначено — только "
                          "DI-таблица", cid, port)

    def _on_anpr(self, cid: str, cam: dict, cp: Optional[str],
                 data: dict) -> None:
        plate = str(data.get("plate") or "").strip().upper()
        if not plate or not cp:
            return
        conf = float(data.get("confidence") or 0.0)
        now = self.engine.clock()
        k = (cid, plate, cp)
        if now - self._anpr_seen.get(k, 0.0) < self.DEDUP_S:
            return  # дедж 30 c (на камеру: reconnect-цикл шлёт повтор)
        st = self.engine._st.get(cp) or {}
        if cam.get("lpr_priority") != "on" and st.get("state") == "capturing":
            # локальный контур читает кадр — камера fallback: пропускаем
            # (локальный LPR решит; если не прочитает — это уже «late»,
            # и следующая машина пройдёт по камере)
            return
        self._anpr_seen[k] = now
        r = self.engine.camera_plate(cp, plate, conf,
                                     source=f"camera_lpr:{cid}")
        self.log.info("camera %s ANPR %s (%s): %s", cid, plate, cp, r)
        return r

    # ------------------------------------------------------------------
    def do_open_for_cp(self, cp: str) -> None:
        """Whitelist-хит → DO камеры (do_action camera_do|both)."""
        try:
            from .config_v3 import _ID_TO_V2_KEY
        except Exception:  # noqa: BLE001
            _ID_TO_V2_KEY = {}
        cams = self._cfg3.get("cameras") or {}
        for cid in sorted(cams):
            c = cams.get(cid) or {}
            cck = _ID_TO_V2_KEY.get(c.get("checkpoint"), c.get("checkpoint"))
            if cck != cp:
                continue
            plugin = self.plugins.get(cid)
            if plugin is None:
                continue
            iom = self._iom.get(cid) or {"di": {}, "do": {}}
            for port, act in sorted(iom["do"].items()):
                if act != "barrier_open":
                    continue
                try:
                    pnum = int(port)
                except ValueError:
                    continue
                err = plugin.trigger_output(pnum)
                self.repo.add_event(
                    "camera_do", cp=cp, actor=f"camera:{cid}",
                    detail=(f"DO{port} barrier_open: "
                            + ("ok" if not err else err)))
                if not err:
                    self.log.info("camera %s DO%d: barrier_open ok (cp %s)",
                                  cid, pnum, cp)
                return  # первая карта-камера с barrier_open

    def rebuild_status(self, cfg3: dict) -> list[dict]:
        """Статусы для UI (карточки камер): state/detail/reconnects."""
        self._cfg3 = cfg3 or {}
        out = []
        for cid, p in self.plugins.items():
            try:
                out.append({"cam": cid, **p.status()})
            except Exception as e:  # noqa: BLE001
                out.append({"cam": cid, "state": "error",
                            "detail": str(e)[:100], "reconnects": 0,
                            "vendor": "?"})
        return out

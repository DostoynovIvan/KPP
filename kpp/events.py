# -*- coding: utf-8 -*-
"""Движок событий КПП. Чистая логика без I/O: часы injectable, действия — через callback.

Состояния чекпоинта:
  idle       — шлагбаум закрыт, ожидает
  capturing  — сработал датчик «перед», ждём результат распознавания
  open       — шлагбаум открыт, ждём датчик «после» (или watchdog)

Действия (Action):
  open   — открыть шлагбаум (relay open_relay ON)
  close  — закрыть (relay close_relay ON; устройство и так автозакроет +30с)
  alarm  — событие-тревога (в KPP_EVENTS, без команды реле)
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Optional

from .db import Repo
from .plate import PlateResult


@dataclass
class CPCfg:
    name: str
    kind: str            # "entry" | "exit"
    open_relay: int
    close_relay: int
    di_before: int
    di_after: int
    max_open_s: float = 120.0
    dedupe_s: float = 2.0
    capture_ttl_s: float = 30.0
    auto_open: bool = False    # config v2: per-checkpoint (design §2)
    # --- фаза 4: логика проезда (design §3, data-driven)
    open_on: str = "plate"          # plate | manual (manual — только оператор)
    stray_after: str = "alarm"      # "after" при закрытом: alarm | log | ignore
    second_before: str = "ignore"   # "before" при открытом: ignore | alarm
    exit_without_entry: str = "alarm"  # выезд без въезда: alarm | log
    entry_no_plate: str = "log"     # въезд без номера: log | alarm
    cooldown_s: float = 5.0         # пауза на новые edges после open/close
    # ФАЗА 7.8: кто открывает шлагбаум (device — modbus-реле [default],
    # camera_do — DO камеры по io_mapping, both — оба)
    do_action: str = "device"


@dataclass
class Action:
    kind: str            # "open" | "close" | "alarm"
    cp: str
    relay: int = -1
    on: bool = False
    reason: str = ""
    actor: str = ""
    plate: str = ""


class EventEngine:
    def __init__(self, repo, cfgs: dict[str, CPCfg],
                 clock: Callable[[], float] = time.time,
                 auto_open: bool = False,
                 on_action: Optional[Callable[[Action], None]] = None,
                 crossings_source: str = "shadow",
                 dwell_overstay_s: float = 480 * 60.0,
                 dwell_policy: str = "last",
                 on_overstay=None,
                 on_do=None):
        self.repo = repo
        self.cfgs = cfgs
        self.clock = clock
        self.auto_open = auto_open      # глобальный (v1); v2 — per-cp в CPCfg
        self.on_action = on_action
        # ФАЗА 7.8: on_do(cp) — открыть DO камеры при open (do_action
        # camera_do|both). Ставит main (CamService.do_open_for_cp).
        self.on_do = on_do
        self.actions: list[Action] = []
        # кто пишет KPP_CROSSINGS: shadow | di | both (design §3, hot)
        self.crossings_source = crossings_source
        # фАЗА 7.4: dwell (пребывание) — hot (dwell.overstay_minutes=0 — выкл)
        self.dwell_overstay_s = float(dwell_overstay_s)
        self.dwell_policy = dwell_policy if dwell_policy in ("last", "ignore") else "last"
        # задел на webhook-out (7.6): on_overstay(visit, minutes)
        self.on_overstay = on_overstay
        # снапы capture для строк проезда DI-контуром (frame, plateimg)
        self._capture_snaps: dict[str, tuple[str, str]] = {}
        self._st = {
            name: {
                "state": "idle",
                "last_before_ts": 0.0,
                "last_after_ts": 0.0,
                "open_ts": 0.0,
                "capture_ts": 0.0,
                "cooldown_until": 0.0,
                "pending_plate": None,
                "actor": None,
                "last_captured": None,   # PlateResult | None (для UI-рамки)
                "last_plate_ts": 0.0,
            }
            for name in cfgs
        }

    # ------------------------------------------------------------------ helpers
    def _emit(self, action: Action):
        self.actions.append(action)
        if self.on_action:
            self.on_action(action)

    def _log(self, kind: str, cp: str, actor: str = "", plate: str = "",
             detail: str = ""):
        self.repo.add_event(kind, cp=cp, actor=actor, plate=plate, detail=detail)

    def _now(self, now: Optional[float]) -> float:
        return float(now if now is not None else self.clock())

    def _open(self, cp: str, now: float, source: str,
              plate: Optional[str] = None):
        cfg = self.cfgs[cp]
        st = self._st[cp]
        st["state"] = "open"
        st["open_ts"] = now
        st["cooldown_until"] = now + cfg.cooldown_s   # фаза 4: cooldown
        st["pending_plate"] = None  # сбрасываем старый, чтобы не переносить
        if plate:
            st["pending_plate"] = plate
        elif st.get("last_captured") and st["last_captured"].usable:
            st["pending_plate"] = st["last_captured"].plate
        st["actor"] = source
        self._emit(Action("open", cp, relay=cfg.open_relay, on=True,
                          reason=source, actor=source,
                          plate=st["pending_plate"] or ""))
        # ФАЗА 7.8: whitelist-хит → DO (camera_do|both — DO камеры)
        if cfg.do_action in ("camera_do", "both") and self.on_do:
            try:
                self.on_do(cp)
            except Exception:  # noqa: BLE001 — DO не роняет open
                pass

    def _close(self, cp: str, source: str, alarm: bool = False,
               now: Optional[float] = None):
        now = self._now(now)
        cfg = self.cfgs[cp]
        st = self._st[cp]
        self._emit(Action("close", cp, relay=cfg.close_relay, on=True,
                          reason=source, actor=source,
                          plate=st["pending_plate"] or ""))
        st["state"] = "idle"
        st["pending_plate"] = None
        st["cooldown_until"] = now + cfg.cooldown_s   # фаза 4: cooldown
        if alarm:
            self._emit(Action("alarm", cp, reason=source))

    # ------------------------------------------------------------------ DI edges
    def di_before(self, cp: str, now: Optional[float] = None) -> str:
        """Edge на датчике «перед». -> статус обработки."""
        now = self._now(now)
        cfg = self.cfgs[cp]
        st = self._st[cp]
        if now - st["last_before_ts"] < cfg.dedupe_s:
            return "deduped"
        st["last_before_ts"] = now
        if now < st["cooldown_until"]:
            self._log("cooldown", cp, detail="edge в cooldown-окне — игнор")
            return "cooldown"
        if st["state"] == "open":
            # шлагбаум уже открыт — новое срабатывание не открывает повторно
            if cfg.second_before != "ignore":
                self._log("second_before_while_open", cp,
                          detail="датчик «перед» при открытом")
            if cfg.second_before == "alarm":
                self._emit(Action("alarm", cp, reason="second_before_while_open"))
            st["capture_ts"] = 0.0
            return "ignored_open"
        st["state"] = "capturing"
        st["capture_ts"] = now
        st["last_captured"] = None
        self._log("di_before", cp)
        return "capturing"

    def di_after(self, cp: str, now: Optional[float] = None) -> str:
        """Edge на датчике «после» — подтверждение прохода."""
        now = self._now(now)
        cfg = self.cfgs[cp]
        st = self._st[cp]
        if now - st["last_after_ts"] < cfg.dedupe_s:
            return "deduped"
        st["last_after_ts"] = now
        if st["state"] != "open":
            if now < st["cooldown_until"]:
                self._log("cooldown", cp, detail="after в cooldown-окне — игнор")
                return "cooldown"
            if cfg.stray_after != "ignore":
                self._log("stray_after", cp,
                          detail="датчик «после» при закрытом шлагбауме")
            if cfg.stray_after == "alarm":
                self._emit(Action("alarm", cp, reason="stray_after"))
            return "stray"
        plate = st["pending_plate"] or ""
        actor = st["actor"] or "unknown"
        cap = st.get("last_captured")
        conf = cap.confidence if cap else 0.0
        rect = ",".join(str(int(x)) for x in cap.rect) if cap and cap.rect else ""
        car = None
        if cfg.kind == "entry":
            car = self.repo.find_car(plate) if plate else None
            # фАЗА 7.4: повторный entry без exit — политика dwell_policy:
            # last — старое visit закрывается как orphan, новый visit;
            # ignore — повторный entry не создаёт новый visit (только проезд).
            prev = self.repo.find_open_visit(plate) if plate else None
            if prev is not None and self.dwell_policy == "ignore":
                self._log("repeat_entry_ignored", cp, actor=actor, plate=plate,
                          detail=f"повторный въезд при открытом visit#{prev.id} — "
                                 f"новый visit НЕ создан (dwell_policy=ignore)")
            else:
                if prev is not None:
                    self.repo.abandon_open_visit(
                        plate, note="повторный въезд (dwell_policy=last)")
                    self._log("repeat_entry_replaced", cp, actor=actor,
                              plate=plate,
                              detail=f"повторный въезд: visit#{prev.id} → orphan, "
                                     f"новый visit (dwell_policy=last)")
                v = self.repo.open_visit(
                    plate, car.id if car else None, source=actor,
                    entry_ts=now, entry_cp=cp, confidence=conf, rect=rect)
                self._log("passed_entry", cp, actor=actor, plate=plate,
                          detail=f"visit#{v.id} {actor} conf={conf:.2f}")
        else:
            if plate:
                v = self.repo.close_visit(plate, now, cp)
                if v is not None:
                    car = self.repo.find_car(plate)
                    self._log("passed_exit", cp, actor=actor, plate=plate,
                              detail=f"visit#{v.id} dur={v.duration_s:.0f}s")
                else:
                    self._log("orphan_exit", cp, actor=actor, plate=plate,
                              detail="выезд без заезда (анти-passback)")
            else:
                self._log("exit_no_plate", cp, actor=actor,
                          detail="проход на выезд без номера")
        # in_db/driver для строки проезда — по номеру (и при orphan)
        if plate and car is None:
            car = self.repo.find_car(plate)
        self._close(cp, source=f"passed:{cfg.kind}", now=now)
        # фаза 4: запись KPP_CROSSINGS DI-контуром (source=di:<cp>) —
        # только когда crossings_source в (di, both); shadow — статус-кво
        if self.crossings_source in ("di", "both"):
            frame, plateimg = self._capture_snaps.pop(cp, ("", ""))
            try:
                self.repo.add_crossing({
                    "ts": now, "cp": cp, "plate": plate,
                    "conf": conf, "in_db": car is not None,
                    "driver": (car.driver if car else ""),
                    "di": [cfg.di_before, cfg.di_after],
                    "source": f"di:{cp}",
                    "frame": frame, "plateimg": plateimg,
                })
            except Exception:  # noqa: BLE001 — запись не роняет движок
                self._log("crossing_save_fail", cp, plate=plate,
                          detail="ошибка записи KPP_CROSSINGS")
        return "passed"

    def set_capture_snaps(self, cp: str, frame: str = "",
                          plateimg: str = ""):
        """Снап capture для строки проезда DI-контуром (фаза 4)."""
        self._capture_snaps[cp] = (frame, plateimg)

    # ------------------------------------------------------------------ plates
    def plate_result(self, cp: str, res: Optional[PlateResult],
                     now: Optional[float] = None) -> str:
        now = self._now(now)
        st = self._st[cp]
        cfg = self.cfgs[cp]
        if st["state"] != "capturing":
            if res is not None and res.usable:
                st["last_captured"] = res
                st["last_plate_ts"] = now
            return "late"
        if res is None or not res.usable:
            st["state"] = "idle"
            st["capture_ts"] = 0.0
            self._log("no_plate", cp, detail="датчик сработал, номер не прочитан")
            if cfg.entry_no_plate == "alarm":
                self._emit(Action("alarm", cp, reason="entry_no_plate"))
            return "no_plate"
        st["last_captured"] = res
        st["last_plate_ts"] = now
        if cfg.open_on == "manual" or not (self.auto_open or cfg.auto_open):
            # ручной режим: номер записан для UI, решение за оператором
            self._log("captured", cp, plate=res.plate,
                      detail=f"{res.country} conf={res.confidence:.2f} (ручной режим)")
            st["state"] = "idle"
            st["capture_ts"] = 0.0
            return "captured_manual"
        # auto-режим (фаза 4)
        if cfg.kind == "entry":
            car = self.repo.find_car(res.plate)
            if car is not None and car.allowed:
                self._open(cp, now, source="auto", plate=res.plate)
                self._log("auto_open", cp, plate=res.plate,
                          detail=f"{res.country} conf={res.confidence:.2f} car#{car.id}")
                return "auto_opened"
            self._log("rejected", cp, plate=res.plate,
                      detail="номер не в базе или не разрешён — НЕ открываем (fail-closed)")
            st["state"] = "idle"
            st["capture_ts"] = 0.0
            return "rejected"
        else:
            v = self.repo.find_open_visit(res.plate)
            if v is not None:
                self._open(cp, now, source="auto", plate=res.plate)
                self._log("auto_open", cp, plate=res.plate,
                          detail=f"выезд, visit#{v.id} conf={res.confidence:.2f}")
                return "auto_opened"
            self._log("exit_without_entry", cp, plate=res.plate,
                      detail="выезд без заезда — НЕ открываем автоматически")
            if cfg.exit_without_entry == "alarm":
                self._emit(Action("alarm", cp, reason="exit_without_entry",
                                  plate=res.plate))
            st["state"] = "idle"
            st["capture_ts"] = 0.0
            return "exit_without_entry"

    # ------------------------------------------------------------------ manual
    def camera_plate(self, cp: str, plate: str, confidence: float = 0.0,
                     source: str = "camera_lpr", now: Optional[float] = None) -> str:
        """ФАЗА 7.8: ANPR с камеры (vendor-плагин, встроенный LPR).
        source=camera_lpr. Whitelist-хит — open (do_action учитывает
        camera_do|both); иначе fail-closed (rejected). Дедж 30 c по
        (plate, cp) держит CamService."""
        now = self._now(now)
        st = self._st[cp]
        cfg = self.cfgs[cp]
        if st["state"] == "open":
            self._log("camera_plate", cp, plate=plate,
                      detail="шлагбаум уже открыт (camera_lpr) — без действия")
            return "already_open"
        # тот же гейт, что у локального пайплайна: manual-режим —
        # решение за оператором (fail-closed)
        if not (self.auto_open or cfg.auto_open):
            self._log("camera_plate", cp, plate=plate,
                      detail=f"ручной режим: номер записан (conf={confidence:.2f}), "
                             "решение за оператором")
            return "captured_manual"
        car = self.repo.find_car(plate)
        if car is not None and car.allowed:
            self._open(cp, now, source=source, plate=plate)
            self._log("camera_auto_open", cp, plate=plate,
                      detail=f"ANPR камеры conf={confidence:.2f} car#{car.id}")
            return "auto_opened"
        self._log("camera_rejected", cp, plate=plate,
                  detail="ANPR камеры: номер не в белом списке — НЕ открываем (fail-closed)")
        return "rejected"

    def manual_open(self, cp: str, actor: str, plate: Optional[str] = None,
                    reason: str = "", now: Optional[float] = None) -> str:
        now = self._now(now)
        st = self._st[cp]
        if st["state"] == "open":
            self._log("manual_open_noop", cp, actor=actor, detail="уже открыт")
            return "noop"
        source = f"manual:{actor}"
        self._open(cp, now, source=source, plate=(plate or "").strip().upper() or None)
        self._log("manual_open", cp, actor=actor,
                  plate=(plate or "").strip().upper(), detail=reason)
        return "opened"

    def manual_close(self, cp: str, actor: str, now: Optional[float] = None) -> str:
        now = self._now(now)
        st = self._st[cp]
        if st["state"] != "open":
            self._log("manual_close_noop", cp, actor=actor, detail="уже закрыт")
            return "noop"
        self._log("manual_close", cp, actor=actor,
                  plate=st["pending_plate"] or "")
        self._close(cp, source=f"manual:{actor}")
        return "closed"

    # ------------------------------------------------------------------ tick
    def tick(self, now: Optional[float] = None) -> list[str]:
        """Watchdog. Возвращает список сработавших алертов."""
        now = self._now(now)
        fired = []
        for cp, st in self._st.items():
            cfg = self.cfgs[cp]
            if st["state"] == "open" and st["open_ts"] and \
                    now - st["open_ts"] > cfg.max_open_s:
                self._log("watchdog_open_timeout", cp, plate=st["pending_plate"] or "",
                          detail=f"открыт > {cfg.max_open_s:.0f}s без подтверждения — автозакрытие")
                self._close(cp, source="watchdog", alarm=True)
                fired.append("watchdog_open_timeout")
            elif st["state"] == "capturing" and st["capture_ts"] and \
                    now - st["capture_ts"] > cfg.capture_ttl_s:
                st["state"] = "idle"
                st["capture_ts"] = 0.0
                self._log("capture_timeout", cp,
                          detail="нет результата распознавания за TTL")
                fired.append("capture_timeout")
        fired += self._check_overstay(now)
        return fired

    def _check_overstay(self, now: float) -> list[str]:
        """ФАЗА 7.4: overstay — in-progress visit дольше порога.

        Одно событие на visit (идемпотентно: проверка по KPP_EVENTS —
        detail содержит visit#<id>, переживает рестарт). Порог 0 — выкл.
        Кênh уведомления: KPP_EVENTS (kind=overstay, попадает в инциденты)
        + on_overstay(visit, minutes) — задел на webhook-out (7.6).
        """
        out: list[str] = []
        if self.dwell_overstay_s <= 0:
            return out
        for v in self.repo.open_visits():
            dur = now - v.entry_ts
            if dur < self.dwell_overstay_s:
                continue
            already = any(
                e.kind == "overstay" and e.plate == v.plate
                and f"visit#{v.id}" in e.detail
                for e in self.repo.events_between(v.entry_ts, now,
                                                  kinds={"overstay"}))
            if already:
                continue
            minutes = int(dur // 60)
            self._log("overstay", v.entry_cp, plate=v.plate,
                      detail=(f"visit#{v.id}: на территории {minutes} мин "
                              f"> порога {int(self.dwell_overstay_s // 60)} мин "
                              f"(dwell.overstay_minutes)"))
            if self.on_overstay:
                try:
                    self.on_overstay(v, minutes)
                except Exception:  # noqa: BLE001 — хук не роняет движок
                    pass
            out.append("overstay")
        return out

    def set_dwell(self, overstay_s: Optional[float] = None,
                  policy: Optional[str] = None):
        """ФАЗА 7.4: hot-применение dwell.* (config v3, без рестарта)."""
        if overstay_s is not None:
            self.dwell_overstay_s = max(0.0, float(overstay_s))
        if policy in ("last", "ignore"):
            self.dwell_policy = policy

    # ------------------------------------------------------------------ hot reload
    def reload_cfgs(self, new_cfgs: dict[str, CPCfg],
                    auto_open: Optional[bool] = None,
                    crossings_source: Optional[str] = None):
        """Атомарная замена CPCfg-ов (config v2 hot-apply, design §2).

        Состояние чекпоинтов (_st) сохраняется: у новых cp — init, у
        удалённых — состояние выбрасывается. Методы движка читают cfg из
        self.cfgs на каждом вызове, поэтому замена прозрачна.
        """
        for name, st in list(self._st.items()):
            if name not in new_cfgs:
                if st["state"] != "idle":
                    self._log("cfg_reload_dropped", name, detail="cp удалён из config, не idle")
                del self._st[name]
        for name in new_cfgs:
            if name not in self._st:
                self._st[name] = {
                    "state": "idle", "last_before_ts": 0.0, "last_after_ts": 0.0,
                    "open_ts": 0.0, "capture_ts": 0.0, "cooldown_until": 0.0,
                    "pending_plate": None,
                    "actor": None, "last_captured": None, "last_plate_ts": 0.0,
                }
        # in-place замена: DIPoller и другие держат ссылку на dict
        self.cfgs.clear()
        self.cfgs.update(new_cfgs)
        if auto_open is not None:
            self.auto_open = auto_open
        if crossings_source is not None:
            self.crossings_source = crossings_source

    # ------------------------------------------------------------------ status
    def status(self, now: Optional[float] = None) -> dict:
        now = self._now(now)
        out = {}
        for cp, st in self._st.items():
            cfg = self.cfgs[cp]
            cap = st.get("last_captured")
            out[cp] = {
                "name": cp,
                "kind": cfg.kind,
                "state": st["state"],
                "open_for_s": (now - st["open_ts"]) if st["state"] == "open" and st["open_ts"] else 0.0,
                "pending_plate": st["pending_plate"],
                "actor": st["actor"],
                "last_before_ts": st["last_before_ts"],
                "last_captured": (
                    {"plate": cap.plate, "country": cap.country,
                     "confidence": cap.confidence,
                     "rect": list(cap.rect) if cap.rect else None,
                     "ts": cap.ts}
                    if cap else None),
                "auto_open": self.auto_open or cfg.auto_open,
            }
        return out

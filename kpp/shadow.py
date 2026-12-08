# -*- coding: utf-8 -*-
"""Shadow-монитор КПП: DI .58 × СВОИ камеры × СВОЙ LPR (read-only).

Автономная система (решение Ивана 2026-12-04): LPR «Автосшал» НЕ
используется. Всё своё:
  * DI 0–7 с .58 -> shadow/di_log.csv (каждый poll)
  * движение в кадре (frame-diff) -> снап + СВОЙ LPR (scripts/lpr_snap.py,
    easyocr ru, подпроцесс) -> событие проезда в СВОЮ таблицу
    KPP_CROSSINGS (ts, cp, plate, conf, di-снапшот, frame)
  * каждый кант DI -> снап обеих камер + событие di_edge (для вывода логики
    фото-датчиков после монтажа датчиков)
Режим: ТОЛЬКО чтение Modbus (FC2 read DI). Никаких записей в Modbus,
никакого влияния на шлагбаумы.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Optional

from .modbus import ModbusDevice

CSV_COLS = ["ts", "iso", "di0", "di1", "di2", "di3", "di4", "di5", "di6", "di7"]

LPR_PY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "envs", "anpr", "bin", "python")


class ShadowMonitor:
    def __init__(self, mb_host: str, mb_port: int, mb_unit: int,
                 cams: dict, log_dir: str,
                 repo=None,
                 poll_s: float = 1.0,
                 motion_check_s: float = 5.0,
                 motion_thresh: float = 0.012,
                 lpr_dedup_s: float = 300.0,
                 max_snaps_day: int = 800,
                 lpr_scale: float = 1.0,
                 car_session_gap_s: float = 60.0,
                 crossings_source: str = "shadow",
                 ab_share: int = 0,
                 active_reader: str = "fastplate",
                 lpr_stats=None,
                 clock=time.time, log=print):
        self.cams = cams
        self.log_dir = log_dir
        self.repo = repo
        self.poll_s = poll_s
        self.motion_check_s = motion_check_s
        self.motion_thresh = motion_thresh
        self.lpr_dedup_s = lpr_dedup_s
        self.max_snaps_day = max_snaps_day
        self.lpr_scale = lpr_scale
        self.car_session_gap_s = car_session_gap_s
        # фаза 4: кто пишет KPP_CROSSINGS (shadow | di | both, hot-атрибут)
        self.crossings_source = crossings_source
        # Faza 7.5: LPR A/B (hot-атрибуты; lpr.ab_test / lpr.active из config)
        self.ab_share = int(ab_share or 0)
        self.active_reader = active_reader or "fastplate"
        self.lpr_stats = lpr_stats
        self.clock = clock
        self.log = log
        self.dev = ModbusDevice(mb_host, mb_port, unit=mb_unit)
        self._last: Optional[list[int]] = None
        self._prev_gray: dict = {}
        self._last_motion_ts: dict = {}
        self._last_lpr_done: dict = {}
        self._stop = threading.Event()
        self._snaps_today = 0
        self._day = time.strftime("%Y%m%d", time.localtime())
        self._lpr_lock = threading.Lock()
        self._sessions: dict = {}   # cam -> сессия одной машины (слияние кадров)
        os.makedirs(os.path.join(log_dir, "snaps"), exist_ok=True)
        os.makedirs(os.path.join(log_dir, "crops"), exist_ok=True)
        p = os.path.join(log_dir, "di_log.csv")
        if not os.path.exists(p):
            with open(p, "w") as f:
                f.write(",".join(CSV_COLS) + "\n")

    # ------------------------------------------------------------------ DI
    def _poll_di(self) -> Optional[list[int]]:
        try:
            return self.dev.read_bits(2, 0, 8)
        except Exception as e:
            self.log(f"shadow: DI poll fail: {e!r}")
            return None

    def _append_di(self, ts: float, bits: list[int]):
        b = [bits[i] if i < len(bits) else 0 for i in range(8)]
        iso = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
        with open(os.path.join(self.log_dir, "di_log.csv"), "a") as f:
            f.write(",".join([f"{ts:.0f}", iso] + [str(x) for x in b]) + "\n")

    # ------------------------------------------------------------------ source health
    def _src_health(self, ts: float):
        """Здоровье источников камер: нет кадров > 60 c -> WARNING в лог
        (троттлинг 120 c/камера). Инцидент 08.12: shadow ~9 c не давал
        снапсов (камеры/фолбэк), а в логе не было ни одной строки об этом —
        молчаливые continue в _motion/_snap."""
        for name, src in self.cams.items():
            try:
                frame_ts, _ = src.latest()
            except Exception:  # noqa: BLE001 — здоровье не роняет цикл
                frame_ts = 0.0
            stale = (ts - frame_ts) if frame_ts else 86400.0
            if stale > 60.0 and ts - self._src_warn_ts.get(name, 0.0) > 120.0:
                self._src_warn_ts[name] = ts
                err = getattr(src, "_err", None) or "no-frame"
                self.log(
                    f"shadow: WARNING: камера {name} — нет кадров {stale:.0f} s "
                    f"(source err: {str(err)[:80]}) — проверить камеру/поток "
                    f"(RTSP-слоты? HTTP-эндпоинт?);")

    # ------------------------------------------------------------------ DI history
    def _di_history(self, ts: float, prev: list[int], cur: list[int]):
        """Каждое замыкание/размыкание DI0-3 — строка в KPP_DI_EVENTS."""
        if self.repo is None:
            return
        for di in range(4):
            a = prev[di] if di < len(prev) else 0
            b = cur[di] if di < len(cur) else 0
            if a != b:
                try:
                    self.repo.add_di_event(ts, di, b)
                except Exception as e:  # noqa: BLE001
                    self.log(f"shadow: di_history fail: {e!r}")

    # ------------------------------------------------------------------ snaps
    def _snap(self, tag: str) -> dict:
        today = time.strftime("%Y%m%d", time.localtime())
        if today != self._day:
            self._day, self._snaps_today = today, 0
        if self._snaps_today >= self.max_snaps_day:
            return {}
        stem = time.strftime("%y%m%d_%H%M%S_") + tag
        out = {}
        for name, src in self.cams.items():
            _, data = src.latest()
            if data:
                p = os.path.join(self.log_dir, "snaps", f"{stem}_{name}.jpg")
                with open(p, "wb") as f:
                    f.write(data)
                out[name] = p
        if out:
            self._snaps_today += 1
        return out

    # ------------------------------------------------------------------ events
    def _event(self, kind: str, **kw):
        rec = {"ts": self.clock(), "kind": kind}
        rec.update(kw)
        with open(os.path.join(self.log_dir, "events.jsonl"), "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # ------------------------------------------------------------------ motion
    def _motion(self, name: str) -> bool:
        src = self.cams[name]
        _, data = src.latest()
        if not data:
            return False
        try:
            import cv2
            import numpy as np
            import io
            img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
            if img is None:
                return False
            small = cv2.resize(img, (64, 36))
            prev = self._prev_gray.get(name)
            self._prev_gray[name] = small
            if prev is None:
                return False
            diff = float(np.mean(cv2.absdiff(small, prev) > 12))
            return diff > self.motion_thresh
        except Exception as e:
            self.log(f"shadow: motion fail {name}: {e!r}")
            return False

    # ------------------------------------------------------------------ LPR
    def _lpr(self, frame_path: str):
        with self._lpr_lock:
            try:
                t0 = time.monotonic()
                out = subprocess.run(
                    [LPR_PY,
                     os.path.join(os.path.dirname(os.path.dirname(
                         os.path.abspath(__file__))),
                         "scripts", "lpr_snap.py"),
                     frame_path, "--scale", str(self.lpr_scale),
                     "--out-dir", os.path.join(self.log_dir, "crops"),
                     "--reader", self.active_reader],
                    capture_output=True, text=True, timeout=120)
                res = json.loads(out.stdout.strip().splitlines()[-1])
                self._lpr_stats_done(
                    (time.monotonic() - t0) * 1000.0,
                    float(res.get("conf") or 0.0))
                return res
            except Exception as e:
                self.log(f"shadow: LPR fail: {e!r}")
                return {}

    def _lpr_stats_done(self, latency_ms: float, conf: float):
        """Faza 7.5: live-статистика LPR (LPR-таб); crash нет."""
        if self.lpr_stats is None:
            return
        try:
            self.lpr_stats.on_main(latency_ms, conf, self.active_reader)
        except Exception:  # noqa: BLE001
            pass

    def _check_crossings(self, di_now: Optional[list[int]]):
        now = self.clock()
        for name in list(self.cams):
            if now - self._last_motion_ts.get(name, 0) < self.motion_check_s:
                continue
            if not self._motion(name):
                self._last_motion_ts[name] = now
                continue
            # движение: снап этой камеры + LPR
            self._last_motion_ts[name] = now
            snaps = self._snap(f"mov-{name}")
            path = snaps.get(name)
            if not path:
                continue
            res = self._lpr(path)
            plate, conf = res.get("plate"), res.get("conf", 0.0)
            cands = res.get("candidates") or []
            plateimg = res.get("plateimg") or ""
            self._event("motion_lpr", cp=name, plate=plate, conf=conf,
                        di=list(di_now) if di_now else None,
                        source="camera-motion", frame=path)
            # фаза 4: при crossings_source=di shadow НЕ дублирует KPP_CROSSINGS
            # (строки пишет DI-контур) — только audit-событие выше
            if self.crossings_source not in ("shadow", "both"):
                return
            if not cands or self.repo is None:
                self.log(f"shadow: motion {name} plate={plate} conf={conf}")
                return
            # сессия одной машины: кадры в пределах car_session_gap_s —
            # одна строка проезда, строка улучшается лучшими чтениями
            ses = self._sessions.get(name)
            if ses is None or now - ses["last_ts"] > self.car_session_gap_s:
                car = self.repo.find_car(plate) if plate else None
                rec = {"ts": now, "cp": name, "plate": plate or "",
                       "conf": conf, "in_db": car is not None,
                       "driver": (car.driver if car else ""),
                       "di": list(di_now) if di_now else [],
                       "source": "camera-motion", "frame": path,
                       "plateimg": plateimg}
                # Faza 7.5: A/B — доля проездов (hash-номера, стабильно)
                # вторым reader'ом; результат рядом (second_result, JSON).
                if (self.ab_share > 0 and plate and plateimg):
                    self._ab_second(rec, plate, plateimg)
                try:
                    c = self.repo.add_crossing(rec)
                    self._sessions[name] = {"last_ts": now,
                                            "cross_ts": c.ts,
                                            "best_conf": conf,
                                            "best_plate": plate or "",
                                            "best_img": plateimg}
                except Exception as e:
                    self.log(f"shadow: crossing save fail: {e!r}")
            else:
                if plate and conf > ses["best_conf"]:
                    try:
                        car = self.repo.find_car(plate)
                        self.repo.update_crossing(
                            ses["cross_ts"], plate, conf,
                            plateimg or ses["best_img"],
                            car is not None)
                        ses["best_conf"] = conf
                        ses["best_plate"] = plate
                        if plateimg:
                            ses["best_img"] = plateimg
                    except Exception as e:
                        self.log(f"shadow: crossing upd fail: {e!r}")
                ses["last_ts"] = now
            self.log(f"shadow: motion {name} plate={plate} conf={conf}")

    def _ab_second(self, rec: dict, plate: str, plateimg: str) -> None:
        """Faza 7.5: A/B — второй reader (paddle-задел) на доле проездов.
        Crash нет: ошибка A/B не влияет на основную строку проезда."""
        try:
            from .lpr import SECOND_READER, pick_second, read_crop
            from .plate import normalize_plate
            if not pick_second(plate, self.ab_share):
                return
            second = read_crop(plateimg, SECOND_READER)
            ok = bool(second.get("available")) and \
                normalize_plate(second.get("text") or "") == \
                normalize_plate(plate)
            rec["second_result"] = json.dumps({
                "reader": SECOND_READER,
                "text": second.get("text") or "",
                "conf": second.get("conf", 0.0),
                "latency_ms": second.get("latency_ms", 0.0),
                "available": bool(second.get("available")),
                "match": ok}, ensure_ascii=False)
            if self.lpr_stats is not None:
                try:
                    self.lpr_stats.on_ab(second.get("latency_ms", 0.0),
                                         second.get("conf", 0.0), ok)
                except Exception:  # noqa: BLE001
                    pass
        except Exception as e:  # noqa: BLE001
            self.log(f"shadow: A/B fail: {e!r}")

    # ------------------------------------------------------------------ hot reload
    def reload_cfg(self, sh: dict, lpr: dict | None = None):
        """Hot-обновление порогов (config v2, design §2). Читается на каждом
        цикле, поэтому замена атрибута атомарна для логики. modbus.* — не
        сюда (ModbusDevice живёт с __init__ — рестарт kpp-shadow)."""
        if not isinstance(sh, dict):
            return
        self.poll_s = float(sh.get("poll_s", self.poll_s))
        self.motion_check_s = float(sh.get("motion_check_s", self.motion_check_s))
        self.motion_thresh = float(sh.get("motion_thresh", self.motion_thresh))
        self.lpr_dedup_s = float(sh.get("lpr_dedup_s", self.lpr_dedup_s))
        self.max_snaps_day = int(sh.get("max_snaps_day", self.max_snaps_day))
        self.lpr_scale = float(sh.get("lpr_scale", self.lpr_scale))
        self.car_session_gap_s = float(sh.get("car_session_gap_s", self.car_session_gap_s))
        if sh.get("crossings_source") in ("shadow", "di", "both"):
            self.crossings_source = sh["crossings_source"]
        # Faza 7.5: lpr.* — hot (A/B-доля + активный reader без рестарта)
        if isinstance(lpr, dict):
            from .lpr import ab_share as _ab_share, active_reader as _active
            self.ab_share = _ab_share({"lpr": lpr})
            self.active_reader = _active({"lpr": lpr})

    # ------------------------------------------------------------------ run
    def run(self):
        self.log("shadow: start (read-only, own LPR)")
        self._src_warn_ts: dict = {}
        while not self._stop.is_set():
            ts = self.clock()
            self._src_health(ts)
            bits = self._poll_di()
            di_cur = None
            if bits is not None:
                di_cur = [bits[i] if i < len(bits) else 0 for i in range(8)]
                self._append_di(ts, di_cur)
                if self._last is not None and di_cur != self._last:
                    snaps = self._snap("edge")
                    self._event("di_edge", prev=self._last, cur=di_cur,
                                snaps=snaps)
                    self._di_history(ts, self._last, di_cur)
                self._last = di_cur
            try:
                self._check_crossings(di_cur)
            except Exception as e:
                self.log(f"shadow: crossings fail: {e!r}")
            self._stop.wait(self.poll_s)
        self.log("shadow: stop")

    def stop(self):
        self._stop.set()

    def state(self) -> dict:
        return {"last_bits": self._last, "snaps_today": self._snaps_today}

# -*- coding: utf-8 -*-
"""Shadow-монитор КПП: DI .58 × камеры × LPR «Автосшал» (read-only).

Цель (задача Ивана 2026-12-03): поставить на мониторинг на сутки, получить
видео с обеих камер, и при фиксации проезда машины по камере (новое событие
LPR в LegacyDB.LPREVENTS) анализировать перекрытие фото-датчиков на DI —
так выводим логику работы фото-реле (какой DI = въезд перед/после, выезд
перед/после), пока нет возможности проверить датчики на месте.

Режим: ТОЛЬКО чтение. Никаких записей в Modbus (только FC2 read DI), никаких
влияний на работу шлагбаумов. Записи — только в собственные файлы:
  shadow/di_log.csv     — состояние всех 8 DI каждый poll
  shadow/events.jsonl   — кантеты DI + события LPR (с DI-снапшотом в момент)
  shadow/snaps/*.jpg    — кадры камер на кантеты и LPR-события
Корреляция: новое LPREVENTS-событие (машина прошла камеру) фиксируется с
текущим DI в тот же момент; сопоставив время LPR с кантетами DI до/после —
виден перекрытый датчик.
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Optional

from .modbus import ModbusDevice

CSV_COLS = ["ts", "iso", "di0", "di1", "di2", "di3", "di4", "di5", "di6", "di7"]


class ShadowMonitor:
    def __init__(self, fb_cfg: dict, mb_host: str, mb_port: int, mb_unit: int,
                 cams: dict, log_dir: str,
                 poll_s: float = 1.0, lpr_poll_s: float = 15.0,
                 max_snaps_day: int = 300,
                 clock=time.time, log=print):
        self.fb_cfg = fb_cfg
        self.cams = cams
        self.log_dir = log_dir
        self.poll_s = poll_s
        self.lpr_poll_s = lpr_poll_s
        self.max_snaps_day = max_snaps_day
        self.clock = clock
        self.log = log
        self.dev = ModbusDevice(mb_host, mb_port, unit=mb_unit)
        self._last: Optional[list[int]] = None
        self._last_lpr_id = 0
        self._stop = threading.Event()
        self._snaps_today = 0
        self._day = time.strftime("%Y%m%d", time.localtime())
        self._init_files()
        self._init_lpr_id()

    # ------------------------------------------------------------------ setup
    def _init_files(self):
        os.makedirs(os.path.join(self.log_dir, "snaps"), exist_ok=True)
        p = os.path.join(self.log_dir, "di_log.csv")
        if not os.path.exists(p):
            with open(p, "w") as f:
                f.write(",".join(CSV_COLS) + "\n")

    def _init_lpr_id(self):
        try:
            import firebirdsql
            params = {k: self.fb_cfg[k] for k in ("host", "port", "database",
                                                  "user", "password", "page_size")}
            conn = firebirdsql.connect(**params, timeout=20)
            try:
                cur = conn.cursor()
                cur.execute("select coalesce(max(ID),0) from LPREVENTS")
                self._last_lpr_id = cur.fetchone()[0]
            finally:
                _safe_close(conn)
            self.log(f"shadow: LPR baseline id={self._last_lpr_id}")
        except Exception as e:
            self.log(f"shadow: LPR baseline fail: {e!r}")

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

    # ------------------------------------------------------------------ LPR
    def _poll_lpr(self, di_now) -> int:
        new = 0
        try:
            import firebirdsql
            params = {k: self.fb_cfg[k] for k in ("host", "port", "database",
                                                  "user", "password", "page_size")}
            conn = firebirdsql.connect(**params, timeout=20)
            try:
                cur = conn.cursor()
                cur.execute(
                    "select first 20 ID, TIMESTAMP_, VIDEOCHANNEL, NUMBER, "
                    "REFCARID, DIRECTION, CONFIDENCE from LPREVENTS "
                    "where ID > ? order by ID", [self._last_lpr_id])
                rows = cur.fetchall()
                for (eid, ts, vc, num, ref, direction, conf) in rows:
                    self._last_lpr_id = max(self._last_lpr_id, eid)
                    snaps = self._snap(f"LPR-vc{vc}")
                    self._event(
                        "lpr", id=eid, ts_ms=ts, vc=vc,
                        plate=(num or "").strip().upper(),
                        in_db=bool(ref), direction=direction,
                        confidence=conf, di=list(di_now) if di_now else None,
                        snaps=snaps)
                    new += 1
            finally:
                _safe_close(conn)
        except Exception as e:
            self.log(f"shadow: LPR poll fail: {e!r}")
        return new

    # ------------------------------------------------------------------ run
    def run(self):
        self.log("shadow: start (read-only)")
        lpr_t0 = 0.0
        while not self._stop.is_set():
            ts = self.clock()
            bits = self._poll_di()
            if bits is not None:
                cur = [bits[i] if i < len(bits) else 0 for i in range(8)]
                self._append_di(ts, cur)
                if self._last is not None and cur != self._last:
                    self._snap("edge")
                    self._event("di_edge", prev=self._last, cur=cur)
                self._last = cur
            if ts - lpr_t0 >= self.lpr_poll_s:
                self._poll_lpr(bits)
                lpr_t0 = ts
            self._stop.wait(self.poll_s)
        self.log("shadow: stop")

    def stop(self):
        self._stop.set()

    def state(self) -> dict:
        return {"last_bits": self._last, "snaps_today": self._snaps_today,
                "last_lpr_id": self._last_lpr_id}


def _safe_close(conn):
    try:
        conn.close()
    except Exception:
        pass

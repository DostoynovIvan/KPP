# -*- coding: utf-8 -*-
"""ФАЗА 7.5: live-статистика LPR для LPR-таба (latency/conf по reader'ам).

Наполняется shadow-монитором (kpp/shadow.py: on_main при каждом LPR-кадре,
on_ab при A/B-прогоне). Агрегаты — средние, без хранения каждого события.
"""
from __future__ import annotations

import threading
import time
from typing import Optional


class LPRStats:
    """Потокобезопасные агрегаты: основной reader + A/B (второй reader)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._n_main = 0
        self._lat_main = 0.0
        self._conf_main = 0.0
        self._n_ab = 0
        self._lat_ab = 0.0
        self._conf_ab = 0.0
        self._ok_ab = 0          # A/B: вторым reader'ом совпало с основным
        self._last_main_ts: Optional[float] = None
        self._last_main_reader = ""

    def on_main(self, latency_ms: float, conf: float, reader: str) -> None:
        with self._lock:
            self._n_main += 1
            self._lat_main += float(latency_ms)
            self._conf_main += float(conf)
            self._last_main_ts = time.time()
            self._last_main_reader = reader

    def on_ab(self, latency_ms: float, conf: float, ok: bool) -> None:
        with self._lock:
            self._n_ab += 1
            self._lat_ab += float(latency_ms)
            self._conf_ab += float(conf)
            if ok:
                self._ok_ab += 1

    def summary(self) -> dict:
        with self._lock:
            n = self._n_main
            return {
                "n_main": n,
                "main_avg_latency_ms": round(self._lat_main / n, 1) if n else None,
                "main_avg_conf": round(self._conf_main / n, 3) if n else None,
                "last_main_ts": self._last_main_ts,
                "last_main_reader": self._last_main_reader,
                "n_ab": self._n_ab,
                "ab_avg_latency_ms": round(self._lat_ab / self._n_ab, 1)
                if self._n_ab else None,
                "ab_avg_conf": round(self._conf_ab / self._n_ab, 3)
                if self._n_ab else None,
                "ab_match": self._ok_ab,
            }

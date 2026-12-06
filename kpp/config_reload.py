# -*- coding: utf-8 -*-
"""Hot-reload config КПП (design.md §2): watch (mtime+size, 10 c) ->
validate -> on_reload(cfg) | алерт cfg_reload_error + работа со старым.

Поток-демон, безопасный к отмене. Ошибки валидации — ТОЛЬКО имена ключей
(кpp.config_schema гарантирует отсутствие значений).
"""
from __future__ import annotations

import json
import os
import threading
import time
from typing import Callable, Optional

from .config_schema import validate_config
from .config_v3 import SCHEMA_V3, validate_config_v3, v3_to_v2_view


class ConfigWatcher(threading.Thread):
    """Следит за config-файлом; при изменении — validate + callback.

    on_reload(cfg) вызывается в потоке watch (не в asyncio-цикле).
    Если callback бросает исключение — НЕ применяем (старый остаётся),
    статус — error.
    """

    def __init__(self, path: str, on_reload: Callable[[dict], None],
                 repo=None, interval: float = 10.0,
                 log: Callable[..., None] = print):
        super().__init__(daemon=True, name="kpp-cfg-watch")
        self.path = path
        self.on_reload = on_reload
        self.repo = repo
        self.interval = interval
        self.log = log
        self._stop = threading.Event()
        self._sig = self._stat()
        self.last_check_ts = 0.0
        self.last_ok: Optional[float] = None
        self.last_error: Optional[dict] = None

    # ------------------------------------------------------------------ stat
    def _stat(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime, st.st_size)
        except OSError:
            return None

    # ------------------------------------------------------------------ loop
    def run(self):
        self.log(f"config watch: {os.path.basename(self.path)} "
                 f"(interval={self.interval:.0f}s)")
        while not self._stop.is_set():
            self._stop.wait(self.interval)
            if self._stop.is_set():
                break
            self.last_check_ts = time.time()
            sig = self._stat()
            if sig is None or sig == self._sig:
                continue
            self._sig = sig
            self._handle()

    def _handle(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:  # noqa: BLE001
            self._fail(f"config: {type(e).__name__} (файл не читается/не JSON)")
            return
        ok, errors = self._validate(cfg)
        if not ok:
            self._fail("; ".join(errors[:5]))
            return
        try:
            # фАЗА 7.1b: движок — v2-view, а self._cfg (UI/API) — raw с диска
            if cfg.get("schema") == SCHEMA_V3:
                self.on_reload(v3_to_v2_view(cfg), raw=cfg)
            else:
                self.on_reload(cfg)
        except Exception as e:  # noqa: BLE001
            self._fail(f"on_reload: {type(e).__name__} (старые значения)")
            return
        self.last_ok = time.time()
        self.last_error = None
        self.log("config reload: применён")

    @staticmethod
    def _validate(cfg: dict) -> tuple[bool, list]:
        if isinstance(cfg, dict) and cfg.get("schema") == SCHEMA_V3:
            return validate_config_v3(cfg)
        return validate_config(cfg)

    def _fail(self, reason: str):
        self.log(f"config reload: НЕ ПРИМЕНЁН — {reason}")
        self.last_error = {"ts": time.time(), "reason": reason}
        if self.repo is not None:
            try:
                # reason — только имена ключей (гарантия config_schema)
                self.repo.add_event("cfg_reload_error", actor="watch",
                                    detail=reason[:500])
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ api
    def status(self) -> dict:
        st = self._stat()
        return {
            "watching": os.path.basename(self.path),
            "interval_s": self.interval,
            "last_check_ts": self.last_check_ts,
            "last_ok": self.last_ok,
            "last_error": self.last_error,
            "mtime": st[0] if st else None,
        }

    def stop(self):
        self._stop.set()

    def join(self, timeout: Optional[float] = None):
        super().join(timeout)

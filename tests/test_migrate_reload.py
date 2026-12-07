# -*- coding: utf-8 -*-
"""Unit: миграция v1->v2 (scripts/migrate_config.py) и hot-reload
(kpp/config_reload.ConfigWatcher)."""
import copy
import json
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

from kpp.config_reload import ConfigWatcher          # noqa: E402
from kpp.config_schema import validate_config        # noqa: E402
from migrate_config import migrate                   # noqa: E402

pytestmark = pytest.mark.unit

# реальный v1 (копия живого config.json 2026-12-05, секреты неважны для логики)
V1 = {
    "repo": {"host": "192.0.2.55", "port": 3050,
             "database": "C:/test/NumberOk/NumberOk.fdb",
             "user": "SYSDBA", "password": "changepass", "page_size": 8192,
             "backend": "firebird", "timeout": 30},
    "dry_run": False,
    "auto_open": False,
    "modbus": {"enabled": True, "host": "192.0.2.58", "port": 502,
               "unit": 1, "poll_s": 1.0, "pulse_ms": 1000},
    "checkpoints": {
        "entry": {"kind": "entry", "open_relay": 1, "close_relay": 0,
                  "di_before": 0, "di_after": 1, "max_open_s": 120,
                  "dedupe_s": 2, "capture_ttl_s": 30, "pulse_ms": 1000},
        "exit": {"kind": "exit", "open_relay": 2, "close_relay": 3,
                 "di_before": 2, "di_after": 3, "max_open_s": 120,
                 "dedupe_s": 2, "capture_ttl_s": 30, "pulse_ms": 1000},
    },
    "cameras": {
        "entry": "rtsp://@192.0.2.60:554/Streaming/Channels/101",
        "exit": "rtsp://@192.0.2.64:554/Streaming/Channels/101"},
    "recognizer": "mock",
    "ui": {"host": "0.0.0.0", "port": 8780, "user": "kpp",
           "pass": "kpp-testpass123"},
    "dev_cams": False,
    "shadow": {"poll_s": 1.0, "lpr_poll_s": 15.0, "max_snaps_day": 300,
               "snap_width": 1280},
    "osd_mask": {"enabled": True, "tl_w": 0.62, "tl_h": 0.085,
                 "br_x": 0.65, "br_y": 0.915},
}


def test_migrate_produces_valid_v2():
    v2, changes = migrate(copy.deepcopy(V1))
    ok, errors = validate_config(v2)
    assert ok, errors
    assert v2["schema"] == 2
    assert any("schema" in c for c in changes)


def test_migrate_cameras_objects():
    v2, _ = migrate(copy.deepcopy(V1))
    for name, c in v2["cameras"].items():
        assert isinstance(c, dict)
        assert c["url"] == V1["cameras"][name]
        assert c["source"] == "rtsp"
        assert c["snap_width"] == 1280 and c["quality"] == 80
        assert c["osd_mask"]["tl_w"] == 0.62   # из верхнего osd_mask
    assert "osd_mask" not in v2


def test_migrate_auto_open_per_cp():
    v2, _ = migrate(copy.deepcopy(V1))
    assert "auto_open" not in v2
    assert v2["checkpoints"]["entry"]["auto_open"] is False
    assert v2["checkpoints"]["exit"]["auto_open"] is False
    v1ao = copy.deepcopy(V1)
    v1ao["auto_open"] = True
    v2b, _ = migrate(v1ao)
    assert v2b["checkpoints"]["entry"]["auto_open"] is True


def test_migrate_pulse_to_modbus():
    v2, _ = migrate(copy.deepcopy(V1))
    assert "pulse_ms" not in v2["checkpoints"]["entry"]
    assert v2["modbus"]["pulse_ms"] == 1000
    assert v2["modbus"]["di_count"] == 4


def test_migrate_new_sections():
    v2, _ = migrate(copy.deepcopy(V1))
    assert v2["anpr"]["feed"]["decimate"] == 2
    assert v2["anpr"]["feed"]["ws_url"].startswith("ws://")
    assert v2["shadow"]["motion_thresh"] == 0.012
    assert v2["shadow"]["crossings_source"] == "shadow"
    assert v2["rtsp_creds_file"] == "rtsp-creds.txt"
    assert v2["recognizer"] == "mock"   # неизвестные ключи сохраняются


def test_migrate_idempotent():
    v2, changes = migrate(copy.deepcopy(V1))
    v2b, changes_b = migrate(v2)
    assert changes_b == []
    assert v2b == v2


def test_migrate_http_cam():
    v1 = copy.deepcopy(V1)
    v1["cameras"]["exit"] = "http://127.0.0.1:8554/exit"
    v2, _ = migrate(v1)
    assert v2["cameras"]["exit"]["source"] == "http"


# ------------------------------------------------------------------ reload
class _Repo:
    def __init__(self):
        self.events = []

    def add_event(self, kind, **kw):
        self.events.append((kind, kw.get("detail", "")))


def test_watcher_applies_valid_change():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "config.json")
        v2, _ = migrate(copy.deepcopy(V1))
        json.dump(v2, open(p, "w"))
        seen = []
        w = ConfigWatcher(p, lambda c: seen.append(c), interval=0.05,
                          log=lambda *a: None)
        w.start()
        time.sleep(0.15)
        v2["shadow"]["motion_thresh"] = 0.03
        json.dump(v2, open(p, "w"))
        t0 = time.time()
        while not seen and time.time() - t0 < 3:
            time.sleep(0.05)
        w.stop()
        assert seen and seen[0]["shadow"]["motion_thresh"] == 0.03
        assert w.last_ok and not w.last_error


def test_watcher_v3_raw_keyword_regress():
    """Live-баг 07.12: ConfigWatcher v3-путь вызывает on_reload(v2, raw=cfg).
    Колбэк с сигнатурой (c) — как в scripts/shadow_run.py — падал TypeError
    при каждом изменении v3-конфига (cfg_reload_error в KPP_EVENTS).
    Регрессия: колбэк в shadow-стиле (c, raw=None) обязан получить вызов.
    """
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "config.json")
        v2, _ = migrate(copy.deepcopy(V1))
        from kpp.config_v3 import migrate_v2_to_v3
        v3 = migrate_v2_to_v3(v2)
        json.dump(v3, open(p, "w"))
        seen = []

        def cb(c, raw=None):
            seen.append((c, raw))

        w = ConfigWatcher(p, cb, interval=0.05, log=lambda *a: None)
        w.start()
        time.sleep(0.15)
        v3["shadow"]["motion_thresh"] = 0.03
        json.dump(v3, open(p, "w"))
        t0 = time.time()
        while not seen and time.time() - t0 < 3:
            time.sleep(0.05)
        w.stop()
        assert seen, "колбэк не вызван по v3-конфигу"
        c, raw = seen[0]
        assert c["shadow"]["motion_thresh"] == 0.03  # v2-view
        assert raw is not None and raw["schema"] == 3  # raw с диска
        assert w.last_ok and not w.last_error


def test_watcher_rejects_invalid_keeps_old():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "config.json")
        v2, _ = migrate(copy.deepcopy(V1))
        json.dump(v2, open(p, "w"))
        seen = []
        repo = _Repo()
        w = ConfigWatcher(p, lambda c: seen.append(c), repo=repo,
                          interval=0.05, log=lambda *a: None)
        w.start()
        time.sleep(0.15)
        bad = copy.deepcopy(v2)
        bad["checkpoints"]["entry"]["di_before"] = 9     # hands-off (вне 0..3)
        json.dump(bad, open(p, "w"))
        time.sleep(0.5)
        st = w.status()
        w.stop()
        assert seen == []                    # старое значение работает
        assert st["last_error"] and "di_before" in st["last_error"]["reason"]
        kinds = [k for k, _ in repo.events]
        assert "cfg_reload_error" in kinds
        detail = repo.events[kinds.index("cfg_reload_error")][1]
        assert "9" not in detail             # в алерте — имена, не значения


def test_watcher_ignores_same_file():
    with tempfile.TemporaryDirectory() as td:
        p = os.path.join(td, "config.json")
        v2, _ = migrate(copy.deepcopy(V1))
        json.dump(v2, open(p, "w"))
        seen = []
        w = ConfigWatcher(p, lambda c: seen.append(c), interval=0.05,
                          log=lambda *a: None)
        w.start()
        time.sleep(0.3)
        w.stop()
        assert seen == []   # mtime не менялся — callback не вызывался

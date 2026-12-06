# -*- coding: utf-8 -*-
"""Unit: валидатор config v2 (kpp/config_schema.py)."""
import copy
import json
import os

import pytest

from kpp.config_schema import (SUPPORTED_FORMATS, changed_paths,
                               validate_config)

pytestmark = pytest.mark.unit

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def valid_cfg() -> dict:
    return {
        "schema": 2,
        "dry_run": True,
        "repo": {"backend": "firebird", "host": "192.0.2.55", "port": 3050,
                 "database": "C:/x/y.fdb", "user": "SYSDBA",
                 "password": "some-secret-value-xyz", "page_size": 8192,
                 "timeout": 30},
        "ui": {"host": "0.0.0.0", "port": 8780, "user": "kpp",
               "pass": "kpp-testpass123"},
        "cameras": {
            "entry": {"url": "rtsp://@192.0.2.60:554/Streaming/Channels/101",
                      "source": "rtsp", "snap_width": 1280, "quality": 80,
                      "osd_mask": {"enabled": True, "tl_w": 0.62,
                                   "tl_h": 0.085, "br_x": 0.65, "br_y": 0.915}},
            "exit": {"url": "http://127.0.0.1:8554/exit", "source": "http",
                     "snap_width": 1280, "quality": 80,
                     "osd_mask": {"enabled": False}},
        },
        "rtsp_creds_file": "rtsp-creds.txt",
        "modbus": {"enabled": True, "host": "192.0.2.58", "port": 502,
                   "unit": 1, "poll_s": 1.0, "pulse_ms": 1000, "di_count": 4},
        "checkpoints": {
            "entry": {"kind": "entry", "open_relay": 1, "close_relay": 0,
                      "di_before": 0, "di_after": 1, "max_open_s": 120,
                      "dedupe_s": 2, "capture_ttl_s": 30, "auto_open": False},
            "exit": {"kind": "exit", "open_relay": 2, "close_relay": 3,
                     "di_before": 2, "di_after": 3, "max_open_s": 120,
                     "dedupe_s": 2, "capture_ttl_s": 30, "auto_open": False},
        },
        "anpr": {"formats": "ru,de,fr,it,es,be,pt",
                 "detector_conf_threshold": 0.4,
                 "feed": {"ws_url": "ws://127.0.0.1:8310/ws/stream",
                          "view_url": "http://127.0.0.1:8320",
                          "decimate": 2},
                 "kpp_cam_urls": {"entry": "http://127.0.0.1:8780/cam/entry/stream",
                                  "exit": "http://127.0.0.1:8780/cam/exit/stream"}},
        "shadow": {"poll_s": 1.0, "motion_check_s": 5.0,
                   "motion_thresh": 0.012, "lpr_dedup_s": 300.0,
                   "car_session_gap_s": 60.0, "max_snaps_day": 300,
                   "snap_width": 1280, "lpr_scale": 1.0,
                   "crossings_source": "shadow"},
        "dev_cams": False,
    }


def _mutate(cfg, path, value):
    sec = cfg
    parts = path.split(".")
    for p in parts[:-1]:
        sec = sec[p]
    if value is None:
        sec.pop(parts[-1], None)
    else:
        sec[parts[-1]] = value


def test_valid():
    ok, errors = validate_config(valid_cfg())
    assert ok, errors


def test_unknown_keys_ignored():
    cfg = valid_cfg()
    cfg["v3_feature"] = {"x": 1}
    ok, errors = validate_config(cfg)
    assert ok, errors


def test_schema_missing():
    cfg = valid_cfg()
    del cfg["schema"]
    ok, errors = validate_config(cfg)
    assert not ok and any(e.startswith("schema") for e in errors)


@pytest.mark.parametrize("path,value", [
    ("checkpoints.entry.di_before", 4),      # DI4 — hands-off
    ("checkpoints.entry.di_after", 5),       # DI5 — hands-off
    ("checkpoints.exit.open_relay", 4),      # R4 — hands-off
    ("checkpoints.exit.close_relay", 7),
    ("modbus.di_count", 5),
    ("modbus.port", 70000),
    ("ui.port", 0),
    ("ui.pass", "short"),
    ("checkpoints.entry.max_open_s", 2),
    ("checkpoints.entry.dedupe_s", 120),      # dedupe_s == max_open_s
    ("shadow.motion_thresh", 0.5),
    ("shadow.motion_thresh", -0.1),
    ("anpr.feed.decimate", 0),
    ("anpr.feed.decimate", 11),
    ("cameras.entry.osd_mask.tl_w", 0.01),
    ("cameras.entry.osd_mask.br_y", 0.99),
])
def test_error_matrix(path, value):
    cfg = valid_cfg()
    _mutate(cfg, path, value)
    ok, errors = validate_config(cfg)
    assert not ok, f"{path}={value} прошло валидацию"
    assert any(path.split(".")[-1] in e or path in e for e in errors), errors


def test_relay_uniqueness():
    cfg = valid_cfg()
    cfg["checkpoints"]["exit"]["open_relay"] = 1   # занято entry
    ok, errors = validate_config(cfg)
    assert not ok and any("уникальность" in e for e in errors)


def test_di_uniqueness():
    cfg = valid_cfg()
    cfg["checkpoints"]["exit"]["di_after"] = 1     # занято entry.di_after
    ok, errors = validate_config(cfg)
    assert not ok and any("уникальность" in e for e in errors)


def test_rtsp_password_forbidden():
    cfg = valid_cfg()
    _mutate(cfg, "cameras.entry.url",
            "rtsp://admin:SuperSecret123@192.0.2.60:554/Streaming/Channels/101")
    ok, errors = validate_config(cfg)
    assert not ok and any("пароль" in e for e in errors)
    # секрет НЕ попадает в текст ошибки
    assert not any("SuperSecret123" in e for e in errors), errors


def test_source_url_mismatch():
    cfg = valid_cfg()
    _mutate(cfg, "cameras.entry.source", "http")
    ok, errors = validate_config(cfg)
    assert not ok and any("http" in e and "url" in e for e in errors)


def test_unknown_anpr_format():
    cfg = valid_cfg()
    _mutate(cfg, "anpr.formats", "ru,xx,by")
    ok, errors = validate_config(cfg)
    assert not ok and any("anpr.formats" in e for e in errors)
    assert set(SUPPORTED_FORMATS) == {"ru", "kz", "by", "de", "fr", "it",
                                      "es", "be", "pt", "tr"}


def test_firebird_password_required():
    cfg = valid_cfg()
    _mutate(cfg, "repo.password", None)
    ok, errors = validate_config(cfg)
    assert not ok and any("repo.password" in e for e in errors)
    assert not any("some-secret-value-xyz" in e for e in errors)


def test_v1_camera_string_rejected():
    cfg = valid_cfg()
    cfg["cameras"]["entry"] = "rtsp://@192.0.2.60:554/Streaming/Channels/101"
    ok, errors = validate_config(cfg)
    assert not ok and any("cameras.entry" in e for e in errors)


def test_changed_paths():
    old = {"a": {"b": 1, "c": 2}, "d": 3}
    new = {"a": {"b": 9, "c": 2}, "d": 3, "e": 5}
    assert changed_paths(old, new) == ["a.b", "e"]


def test_error_text_no_values():
    # на любом из ошибок значений секретов нет
    cfg = valid_cfg()
    _mutate(cfg, "ui.pass", None)
    _mutate(cfg, "repo.password", None)
    ok, errors = validate_config(cfg)
    joined = " ".join(errors)
    assert "kpp-testpass123" not in joined
    assert "some-secret-value-xyz" not in joined

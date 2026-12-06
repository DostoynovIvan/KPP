# -*- coding: utf-8 -*-
"""Unit-тесты config v3 (фаза 7.1a): миграция v2→v3, валидатор v3,
view v3→v2 и обратное слияние, файл-миграция (dry-run/бэкап/откат)."""
import copy
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kpp.config_schema import validate_config          # noqa: E402
from kpp.config_v3 import (SCHEMA_V3, migrate_config_file,  # noqa: E402
                           migrate_v2_to_v3, migrate_v3_to_v2,
                           restore_config_file, v3_to_v2_view,
                           validate_config_v3, view_to_v3)


def v2_cfg():
    """Реалистичный v2 (форма live-конфига Тихорецкая 12, секреты-заглушки)."""
    return {
        "schema": 2,
        "dry_run": False,
        "recognizer": "mock",
        "repo": {"host": "10.0.0.1", "port": 3050,
                 "database": "C:/x.fdb", "user": "u", "password": "p",
                 "page_size": 8192, "backend": "firebird", "timeout": 30},
        "modbus": {"enabled": True, "host": "10.0.0.2", "port": 502,
                   "unit": 1, "poll_s": 1, "pulse_ms": 1000, "di_count": 4},
        "checkpoints": {
            "entry": {"kind": "entry", "open_relay": 1, "close_relay": 0,
                      "di_before": 0, "di_after": 1, "max_open_s": 120,
                      "dedupe_s": 2, "capture_ttl_s": 30, "auto_open": False,
                      "cooldown_s": 5, "open_on": "plate",
                      "stray_after": "alarm", "second_before": "ignore",
                      "exit_without_entry": "alarm",
                      "entry_no_plate": "log"},
            "exit": {"kind": "exit", "open_relay": 2, "close_relay": 3,
                     "di_before": 2, "di_after": 3, "max_open_s": 120,
                     "dedupe_s": 2, "capture_ttl_s": 30, "auto_open": False,
                     "cooldown_s": 5, "open_on": "plate",
                     "stray_after": "alarm", "second_before": "ignore",
                     "exit_without_entry": "alarm",
                     "entry_no_plate": "log"},
        },
        "cameras": {
            "entry": {"url": "http://10.0.0.3", "source": "http",
                      "snap_width": 1280, "quality": 80,
                      "osd_mask": {"enabled": True, "tl_w": 0.62,
                                   "tl_h": 0.085, "br_x": 0.65,
                                   "br_y": 0.915}},
            "exit": {"url": "rtsp://@10.0.0.4:554/Streaming/Channels/101",
                     "source": "rtsp", "snap_width": 1280, "quality": 80,
                     "osd_mask": {"enabled": False}},
        },
        "ui": {"host": "0.0.0.0", "port": 8780, "user": "kpp",
               "pass": "kpp-12345678"},
        "anpr": {"formats": "ru", "detector_conf_threshold": 0.4,
                 "feed": {"ws_url": "ws://127.0.0.1:8310/ws/stream",
                          "view_url": "http://127.0.0.1:8320",
                          "decimate": 2}},
        "shadow": {"poll_s": 1, "lpr_poll_s": 15, "max_snaps_day": 300,
                   "snap_width": 1280, "motion_check_s": 5,
                   "motion_thresh": 0.012, "lpr_dedup_s": 300,
                   "car_session_gap_s": 60, "lpr_scale": 1,
                   "crossings_source": "shadow"},
        "rtsp_creds_file": "rtsp-creds.txt",
    }


def test_migration_structure():
    c2 = v2_cfg()
    c3 = migrate_v2_to_v3(c2)
    assert c3["schema"] == 3
    assert set(c3["checkpoints"]) == {"cp1", "cp2"}
    cp1 = c3["checkpoints"]["cp1"]
    assert cp1["id"] == "cp1" and cp1["kind"] == "entry"
    assert cp1["label"] == "Въезд"
    assert cp1["sensors"] == {
        "s1": {"device": "con", "channel": 0, "role": "before"},
        "s2": {"device": "con", "channel": 1, "role": "after"}}
    assert cp1["actuators"] == {
        "a1": {"device": "con", "channel": 1, "role": "open"},
        "a2": {"device": "con", "channel": 0, "role": "close"}}
    assert cp1["logic"]["max_open_s"] == 120
    assert cp1["logic"]["open_on"] == "plate"
    assert cp1["logic"]["cooldown_s"] == 5
    assert cp1["camera"] == "cam1"
    assert c3["checkpoints"]["cp2"]["kind"] == "exit"
    assert c3["checkpoints"]["cp2"]["camera"] == "cam2"
    # камеры
    assert set(c3["cameras"]) == {"cam1", "cam2"}
    assert c3["cameras"]["cam1"]["checkpoint"] == "cp1"
    assert c3["cameras"]["cam1"]["url"] == "http://10.0.0.3"
    assert c3["cameras"]["cam2"]["checkpoint"] == "cp2"
    assert c3["cameras"]["cam2"]["source"] == "rtsp"
    assert "label" in c3["cameras"]["cam1"] and \
        "roles" in c3["cameras"]["cam1"]
    # devices: modbus → devices.con, reserved per-site (DI4–5/R4–5)
    assert "modbus" not in c3
    dev = c3["devices"]["con"]
    assert dev["kind"] == "ipcon-modbus" and dev["host"] == "10.0.0.2"
    assert dev["di_count"] == 4 and dev["pulse_ms"] == 1000
    assert dev["reserved"]["di"] == [4, 5] and dev["reserved"]["do"] == [4, 5]
    # site — появился
    assert isinstance(c3["site"], dict) and c3["site"]["id"]
    # passthrough: anpr/shadow/ui/repo не тронуты
    assert c3["anpr"] == c2["anpr"] and c3["shadow"] == c2["shadow"]
    assert c3["ui"] == c2["ui"] and c3["repo"] == c2["repo"]
    # исходный не мутирован
    assert c2 == v2_cfg()


def _v2_subset_equal(base: dict, got: dict, p: str = ""):
    """Все ключи/значения v2-конфига сохранены в back (v3-добавки допустимы)."""
    for k, v in base.items():
        gp = f"{p}.{k}"
        if k not in got:
            raise AssertionError(f"потерян ключ {gp}")
        if isinstance(v, dict):
            _v2_subset_equal(v, got[k], gp)
        elif v != got[k]:
            raise AssertionError(f"значение {gp}: {v!r} != {got[k]!r}")


def test_migration_losslessness_roundtrip():
    c2 = v2_cfg()
    c3 = migrate_v2_to_v3(c2)
    back = migrate_v3_to_v2(c3)
    # все v2-ключи/значения сохранены (v3-добавки site/devices/label — доп.)
    _v2_subset_equal(c2, back)
    assert back["schema"] == 2


def test_migration_idempotency():
    c2 = v2_cfg()
    m1 = migrate_v2_to_v3(c2)
    m2 = migrate_v2_to_v3(m1)     # v3-вход → no-op
    assert m1 == m2
    with pytest.raises(ValueError):
        migrate_v2_to_v3({"schema": 99})


def test_migrated_v3_validates():
    ok, errors = validate_config_v3(migrate_v2_to_v3(v2_cfg()))
    assert ok, errors
    # и v2-валидатор через view тоже GREEN
    view = v3_to_v2_view(migrate_v2_to_v3(v2_cfg()))
    ok2, errors2 = validate_config(view)
    assert ok2, errors2


def test_v2_config_rejected_by_v3_validator():
    ok, errors = validate_config_v3(v2_cfg())
    assert not ok
    assert any(e.startswith("schema") for e in errors)


def test_view_structure():
    c3 = migrate_v2_to_v3(v2_cfg())
    view = v3_to_v2_view(c3)
    assert view["schema"] == 2
    assert set(view["checkpoints"]) == {"entry", "exit"}
    e = view["checkpoints"]["entry"]
    assert e["kind"] == "entry" and e["open_relay"] == 1 and \
        e["close_relay"] == 0 and e["di_before"] == 0 and e["di_after"] == 1
    assert e["max_open_s"] == 120 and e["open_on"] == "plate"
    assert set(view["cameras"]) == {"entry", "exit"}
    assert view["cameras"]["entry"]["url"] == "http://10.0.0.3"
    assert "checkpoint" not in view["cameras"]["entry"]
    assert view["modbus"]["host"] == "10.0.0.2" and \
        "kind" not in view["modbus"] and "reserved" not in view["modbus"]
    # site/devices — passthrough во view (UI их игнорирует)
    assert view["devices"]["con"]["reserved"]["di"] == [4, 5]


def test_view_to_v3_roundtrip():
    c2 = v2_cfg()
    c3 = migrate_v2_to_v3(c2)
    view = v3_to_v2_view(c3)
    merged = view_to_v3(view, c3)
    assert merged == c3, "view→v3 слияние не lossless"


def test_view_to_v3_updates_values():
    c3 = migrate_v2_to_v3(v2_cfg())
    view = v3_to_v2_view(c3)
    view["checkpoints"]["entry"]["max_open_s"] = 90
    view["checkpoints"]["entry"]["open_relay"] = 3      # всё ещё свободно? нет!
    # 3 занято exit.close_relay → v3-валидатор должен поймать
    merged = view_to_v3(view, c3)
    ok, errors = validate_config_v3(merged)
    assert not ok
    assert any("уникальность" in e for e in errors)
    # допустимое изменение
    view2 = v3_to_v2_view(c3)
    view2["checkpoints"]["entry"]["max_open_s"] = 90
    view2["cameras"]["entry"]["url"] = "http://10.0.0.9"
    m2 = view_to_v3(view2, c3)
    assert validate_config_v3(m2)[0], validate_config_v3(m2)[1]
    assert m2["checkpoints"]["cp1"]["logic"]["max_open_s"] == 90
    assert m2["cameras"]["cam1"]["url"] == "http://10.0.0.9"
    # v3-структура сохранена (id/label/reserved)
    assert m2["checkpoints"]["cp1"]["label"] == "Въезд"
    assert m2["devices"]["con"]["reserved"]["di"] == [4, 5]


def test_validator_reserved_channel():
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["checkpoints"]["cp1"]["sensors"]["s1"]["channel"] = 4   # reserved DI4
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("reserved" in e for e in errors)
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["checkpoints"]["cp1"]["actuators"]["a1"]["channel"] = 5  # reserved R5
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("reserved" in e for e in errors)


def test_validator_cross_checkpoint_uniqueness_global():
    c3 = migrate_v2_to_v3(v2_cfg())
    # DI2 уже у cp2 (di_before) — cp1 забирает → конфликт по site
    c3["checkpoints"]["cp1"]["sensors"]["s2"]["channel"] = 2
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("уникальность" in e for e in errors)
    # реле: R2 у cp2 (open) — cp1.close_relay=2 → конфликт
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["checkpoints"]["cp1"]["actuators"]["a2"]["channel"] = 2
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("уникальность" in e for e in errors)


def test_validator_device_unknown_and_range():
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["checkpoints"]["cp1"]["sensors"]["s1"]["device"] = "nope"
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("неизвестное устройство" in e for e in errors)
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["devices"]["con"]["di_count"] = 2
    c3["checkpoints"]["cp1"]["sensors"]["s1"]["channel"] = 3  # >= di_count
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("вне диапазона" in e for e in errors)


def test_validator_kind_and_logic_ranges():
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["checkpoints"]["cp1"]["kind"] = "side"
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any(".kind" in e for e in errors)
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["checkpoints"]["cp1"]["logic"]["dedupe_s"] = 500   # > max_open_s
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("dedupe_s" in e for e in errors)
    c3["checkpoints"]["cp1"]["logic"]["open_on"] = "magic"
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("open_on" in e for e in errors)


def test_validator_camera_url_rules_kept():
    c3 = migrate_v2_to_v3(v2_cfg())
    c3["cameras"]["cam2"]["url"] = "rtsp://user:secret1@10.0.0.4/554"
    ok, errors = validate_config_v3(c3)
    assert not ok
    assert any("парол" in e for e in errors)
    assert all("secret1" not in e for e in errors)   # секрет не в ошибке


def test_file_migration_dry_run_backup_restore(tmp_path):
    p = str(tmp_path / "config.json")
    src = v2_cfg()
    with open(p, "w", encoding="utf-8") as f:
        json.dump(src, f)
    # dry-run: файл НЕ изменён, diff непуст
    r = migrate_config_file(p, dry_run=True)
    assert r["dry_run"] and not r["backup"]
    assert r["changed"]
    assert json.load(open(p))["schema"] == 2
    # миграция: бэкап + v3 на диске
    r = migrate_config_file(p, dry_run=False)
    assert r["backup"] and os.path.exists(r["backup"])
    ondisk = json.load(open(p))
    assert ondisk["schema"] == 3
    assert validate_config_v3(ondisk)[0]
    assert json.load(open(r["backup"])) == src
    # уже v3 → no-op
    r2 = migrate_config_file(p, dry_run=False)
    assert r2.get("note") == "уже v3"
    # откат: 1 команда
    restore_config_file(p, r["backup"])
    assert json.load(open(p)) == src


def test_cli_dry_run(tmp_path):
    p = str(tmp_path / "config.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v2_cfg(), f)
    out = subprocess.run(
        [sys.executable, "-m", "kpp.config_v3",
         "--config", p, "--dry-run"],
        capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    assert "dry-run" in out.stdout
    assert json.load(open(p))["schema"] == 2
    out = subprocess.run(
        [sys.executable, "-m", "kpp.config_v3",
         "--config", p, "--migrate"],
        capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    assert "bak-v2" in out.stdout
    assert json.load(open(p))["schema"] == 3
    out = subprocess.run(
        [sys.executable, "-m", "kpp.config_v3",
         "--config", p, "--restore"],
        capture_output=True, text=True, cwd=ROOT)
    assert out.returncode == 0, out.stderr
    assert json.load(open(p))["schema"] == 2


def test_migration_partial_cameras():
    """В объекте только одна камера — маппинг позиции, не crash."""
    c2 = v2_cfg()
    c2["cameras"] = {"exit": v2_cfg()["cameras"]["exit"]}
    c3 = migrate_v2_to_v3(c2)
    assert list(c3["cameras"]) == ["cam1"]
    assert c3["cameras"]["cam1"]["checkpoint"] == "cp2"
    assert c3["checkpoints"]["cp2"]["camera"] == "cam1"
    assert c3["checkpoints"]["cp1"]["camera"] is None
    # roundtrip для таких кейсов: cam1→view key по checkpoint (exit)
    back = migrate_v3_to_v2(c3)
    assert set(back["cameras"]) == {"exit"}


# ------------------------------------------------------------------ 7.1b: авто-миграция при старте
def test_auto_migrate_v2_first_run(tmp_path):
    """Первый запуск на v2-диске: миграция + бэкап .bak-v2 + лог-строка."""
    from kpp.config_v3 import ensure_v3_file
    p = str(tmp_path / "config.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v2_cfg(), f, ensure_ascii=False)
    logs: list[str] = []
    did = ensure_v3_file(p, log=logs.append)
    assert did is True
    raw = json.load(open(p))
    assert raw["schema"] == 3
    assert set(raw["checkpoints"]) == {"cp1", "cp2"}
    assert set(raw["cameras"]) == {"cam1", "cam2"}
    assert raw["devices"]["con"]["kind"] == "ipcon-modbus"
    # бэкап = ПЕРВЫЙ v2-файл (точка отката)
    bak = f"{p}.bak-v2"
    assert os.path.exists(bak)
    bakcfg = json.load(open(bak))
    assert bakcfg["schema"] == 2
    assert set(bakcfg["checkpoints"]) == {"entry", "exit"}
    # лог-строка (без значений)
    assert any("auto-migrate" in l and "v2→v3" in l for l in logs), logs


def test_auto_migrate_idempotent_backup_untouched(tmp_path):
    """Повторный запуск: миграции нет, бэкап-откат НЕ затёрт."""
    from kpp.config_v3 import ensure_v3_file
    p = str(tmp_path / "config.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v2_cfg(), f, ensure_ascii=False)
    ensure_v3_file(p, log=lambda *a: None)
    bak = f"{p}.bak-v2"
    first = open(bak, "rb").read()
    # правим v3-файл (как будто оператор менял настройки)
    raw = json.load(open(p))
    raw["checkpoints"]["cp1"]["logic"]["max_open_s"] = 200
    with open(p, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False)
    logs: list[str] = []
    did = ensure_v3_file(p, log=logs.append)
    assert did is False
    assert open(bak, "rb").read() == first, "бэкап-откат затёрт!"
    raw2 = json.load(open(p))
    assert raw2["schema"] == 3
    assert raw2["checkpoints"]["cp1"]["logic"]["max_open_s"] == 200
    assert logs == [] or not any("v2→v3" in l for l in logs)


def test_auto_migrate_v3_disk_noop(tmp_path):
    """Диск уже v3 — миграции нет, бэкап не создаётся, файл не тронут."""
    from kpp.config_v3 import ensure_v3_file
    p = str(tmp_path / "config.json")
    v3 = migrate_v2_to_v3(v2_cfg())
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v3, f, ensure_ascii=False)
    before = open(p, "rb").read()
    logs: list[str] = []
    did = ensure_v3_file(p, log=logs.append)
    assert did is False
    assert open(p, "rb").read() == before
    assert not os.path.exists(f"{p}.bak-v2")
    assert logs == []


def test_auto_migrate_creds_rename(tmp_path):
    """Креды: entry/exit → cam1/cam2 (write-only файл 0600)."""
    from kpp.config_v3 import ensure_v3_file
    d = tmp_path
    p = str(d / "config.json")
    cp = str(d / "rtsp-creds.txt")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v2_cfg(), f, ensure_ascii=False)
    with open(cp, "w", encoding="utf-8") as f:
        f.write("entry  userE:passE\nexit  userX:passX\n")
    os.chmod(cp, 0o600)
    ensure_v3_file(p, creds_path=cp, log=lambda *a: None)
    ct = open(cp).read()
    assert "cam1" in ct and "cam2" in ct, ct
    assert "userE:passE" in ct and "userX:passX" in ct
    assert "entry" not in ct and "exit" not in ct
    assert (os.stat(cp).st_mode & 0o777) == 0o600


def test_auto_migrate_bad_schema_skipped(tmp_path):
    """schema != 2 и != 3 — не трогаем (чужой/сломанный файл)."""
    from kpp.config_v3 import ensure_v3_file
    p = str(tmp_path / "config.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"schema": 99, "x": 1}, f)
    before = open(p, "rb").read()
    did = ensure_v3_file(p, log=lambda *a: None)
    assert did is False
    assert open(p, "rb").read() == before


def test_build_auto_migrate(tmp_path):
    """main.build: v2-файл → auto-migrate (auto_migrate=True);
    auto_migrate=False — файл не тронут."""
    from kpp.main import build

    def mem_v2():
        c = v2_cfg()
        c["repo"] = {"backend": "memory"}
        c["ui"] = {"host": "127.0.0.1", "port": 5901, "user": "u",
                   "pass": "u-pass-12345"}
        return c

    p = str(tmp_path / "config.json")
    with open(p, "w", encoding="utf-8") as f:
        json.dump(v2_cfg(), f, ensure_ascii=False)
    # 1) без авто-миграции — файл остаётся v2
    build(mem_v2(), cfg_path=p, auto_migrate=False)
    assert json.load(open(p))["schema"] == 2
    # 2) с авто-миграцией — файл v3 + бэкап
    app, *_ = build(mem_v2(), cfg_path=p, auto_migrate=True)
    assert json.load(open(p))["schema"] == 3
    assert os.path.exists(f"{p}.bak-v2")
    assert app.state.app._disk_schema == 3
    # UI держит RAW v3 (disk == api == view): current_config() — v3-форма
    got = app.state.app.current_config()
    assert got["schema"] == 3
    assert set(got["checkpoints"]) == {"cp1", "cp2"}


# ------------------------------------------------------------------ 7.1b: доп. валидатор
def test_validator_camera_checkpoint_null_ok():
    """7.1b: камера без чекпоинта (checkpoint=None) допустима
    (временное состояние после onvif.add / add-камеры)."""
    c = migrate_v2_to_v3(v2_cfg())
    c["cameras"]["cam3"] = {"url": "rtsp://@10.0.0.9:554/x",
                            "source": "rtsp", "checkpoint": None,
                            "label": "новенькая"}
    ok, errors = validate_config_v3(c)
    assert ok, errors
    # а неизвестный чекпоинт — нет
    c["cameras"]["cam3"]["checkpoint"] = "cp99"
    ok, errors = validate_config_v3(c)
    assert not ok
    assert any("checkpoint" in e for e in errors)

# -*- coding: utf-8 -*-
"""ФАЗА 7.7: первый запуск — wizard-конфиг и CLI init.

Два пути к рабочему config.json v3:
  1. Web-wizard: сервер стартует без config.json (bootstrap-режим, UI 127.0.0.1),
     мастер собирает данные → POST /api/bootstrap/init → build_config() →
     запись config.json (0600) + vault init → hot-apply (без рестарта).
  2. CLI: python -m kpp.main init --wizardless --dry-run --site X --user U
     --pass P  (авто-поставки, без браузера).

Dry-режим: dry_run=true, dry-актуатор (всё в памяти/лог, реле не трогает),
без Modbus/камер — сразу рабочий UI. Live-режим: ipcon-modbus (host/порты).
Камеры — всегда позже, в UI (wizard их не требует).

Секреты: admin-пароль — в config ui.pass (Basic auth, как было) — файл 0600;
vault (secrets.db + .vault.key) инициализируется при init (для будущих
кредов камер/webhook/tg).
"""
from __future__ import annotations

import json
import os
import time

from .config_v3 import validate_config_v3

KPP_VERSION = "7.7"

DEFAULT_PORT = 8780


class BootstrapError(Exception):
    """Human-ошибка инициализации (текст показывается в wizard/CLI)."""


# ------------------------------------------------------------------ config
def _cp_defaults(kind: str) -> dict:
    return {
        "kind": kind,
        "logic": {
            "auto_open": False, "max_open_s": 120, "dedupe_s": 2,
            "capture_ttl_s": 30, "open_on": "plate", "cooldown_s": 5,
            "do_action": "device",
        },
    }


def build_config(site_label: str, user: str, password: str,
                 checkpoints: list[dict], mode: str = "dry",
                 modbus: dict | None = None, port: int = DEFAULT_PORT,
                 host: str = "0.0.0.0") -> dict:
    """Wizard/CLI-данные → config v3. checkpoints:
    [{"id": "cp1", "label": "Въезд", "kind": "entry"}, ...] (мин. 1)."""
    if not user or not password:
        raise BootstrapError("нужны admin-логин и пароль")
    if len(password) < 8:
        raise BootstrapError(
            "пароль слишком короткий (мин. 8 — требование валидатора ui.pass)")
    cps = [c for c in (checkpoints or [])
           if isinstance(c, dict) and c.get("kind")]
    if not cps:
        raise BootstrapError("нужен минимум один чекпоинт (имя + тип)")
    kinds = [c["kind"] for c in cps]
    if len(set(kinds)) != len(kinds):
        raise BootstrapError("типы чекпоинтов должны быть уникальны "
                             "(entry/exit/parking/gate/custom)")

    devices: dict = {}
    if mode == "live":
        mb = modbus or {}
        if not mb.get("host"):
            raise BootstrapError("live-режим: нужен host Modbus-контроллера")
        devices["modbus1"] = {
            "kind": "ipcon-modbus", "enabled": True,
            "host": str(mb["host"]), "port": int(mb.get("port") or 502),
            "unit": int(mb.get("unit") or 1), "poll_s": 1.0,
            "pulse_ms": int(mb.get("pulse_ms") or 1000),
            "di_count": int(mb.get("di_count") or 4),
        }
    else:
        devices["dry1"] = {"kind": "dry", "enabled": True}

    cps_out: dict = {}
    for c in cps:
        cid = str(c.get("id") or "").strip() or f"cp{len(cps_out) + 1}"
        if cid in cps_out:
            raise BootstrapError(f"дублируется id чекпоинта: {cid}")
        out = _cp_defaults(c["kind"])
        out["label"] = str(c.get("label") or cid)
        cps_out[cid] = out
    # каналы датчиков/реле (по 2 на cp: before/after DI + open/close DO).
    # Dry — dry-устройство (каналы не значимы); live — modbus1 (di_count
    # должен покрывать: wizard валидирует с human-ошибкой, если мало).
    dev = "dry1" if mode != "live" else "modbus1"
    for idx, (cid, c) in enumerate(cps_out.items()):
        base = idx * 2
        c["sensors"] = {
            "s1": {"device": dev, "channel": base, "role": "before"},
            "s2": {"device": dev, "channel": base + 1, "role": "after"},
        }
        c["actuators"] = {
            "a1": {"device": dev, "channel": base, "role": "open"},
            "a2": {"device": dev, "channel": base + 1, "role": "close"},
        }

    cfg = {
        "schema": 3,
        "site": {"label": str(site_label or "Мой объект")},
        "dry_run": mode != "live",
        "dev_cams": False,
        "checkpoints": cps_out,
        "cameras": {},
        "devices": devices,
        "ui": {"host": host, "port": int(port),
               "user": str(user), "pass": str(password)},
    }
    ok, errs = validate_config_v3(cfg)
    if not ok:
        raise BootstrapError("конфиг не прошёл валидацию: "
                             + "; ".join(errs[:5]))
    return cfg


# ------------------------------------------------------------------ запись
def write_config(cfg: dict, cfg_path: str) -> None:
    """config.json (0600) + vault init. Идемпотентно-безопасно: файл
    создаётся атомарно (tmp+rename); существующий НЕ затирается."""
    if os.path.exists(cfg_path):
        raise BootstrapError(
            f"config уже существует: {cfg_path} (wizard только для "
            "первого запуска; дальше — Настройки в UI)")
    d = os.path.dirname(os.path.abspath(cfg_path))
    os.makedirs(d, exist_ok=True)
    tmp = cfg_path + ".tmp-wiz"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, cfg_path)
    init_vault(d)


def init_vault(cfg_dir: str) -> None:
    """secrets.db + .vault.key (0600) — автоген, идемпотентно."""
    try:
        from .vault import Vault
        Vault(os.path.join(cfg_dir, "secrets.db"))
    except Exception as e:  # noqa: BLE001 — vault не роняет init
        import logging
        logging.getLogger("kpp.bootstrap").warning(
            "vault init: %s: %s — продолжение без vault",
            type(e).__name__, str(e)[:80])


def wizardless_init(cfg_path: str, site_label: str, user: str,
                    password: str, mode: str = "dry",
                    checkpoints: list[dict] | None = None,
                    modbus: dict | None = None, port: int = DEFAULT_PORT,
                    host: str = "0.0.0.0") -> dict:
    """CLI-инит (без браузера): build_config + write_config → cfg."""
    if checkpoints is None:
        checkpoints = [
            {"id": "cp1", "label": "Въезд", "kind": "entry"},
            {"id": "cp2", "label": "Выезд", "kind": "exit"},
        ]
    cfg = build_config(site_label, user, password, checkpoints,
                       mode=mode, modbus=modbus, port=port, host=host)
    write_config(cfg, cfg_path)
    return cfg


# ------------------------------------------------------------------ bootstrap
def bootstrap_config(port: int = DEFAULT_PORT) -> dict:
    """Конфиг bootstrap-сервера (wizard mode): 0 чекпоинтов, dry,
    UI на 127.0.0.1 (чёрный admin-пароль ещё не существует → auth
    на / и /api/* отключён ДО init; после init — включается hot)."""
    return {
        "schema": 3,
        "site": {"label": "(wizard)"},
        "dry_run": True,
        "dev_cams": False,
        "checkpoints": {},
        "cameras": {},
        "devices": {},
        "ui": {"host": "127.0.0.1", "port": int(port),
               "user": "", "pass": ""},
    }


def pre_restore_copy(cfg_path: str) -> str | None:
    """Копия текущего config.json перед restore (откат)."""
    if not os.path.exists(cfg_path):
        return None
    ts = int(time.time())
    bak = f"{cfg_path}.pre-restore-{ts}"
    import shutil as _sh
    _sh.copy2(cfg_path, bak)
    os.chmod(bak, 0o600)
    return bak

# -*- coding: utf-8 -*-
"""Config v3 КПП (design-commercial.md §1, чистые функции, без I/O).

v3 — коммерческая схема:
  site → checkpoints(N) (id cp1/cp2, kind=entry|exit|parking — СВОЙСТВО,
  label редактируемый) → cameras(N, checkpoint-ссылка, roles) →
  sensors(N)/actuators(N) с device-ссылкой → devices(N, per-site,
  reserved channels) → anpr/shadow/ui/repo (passthrough v2).

Решения (с аргументацией — design-commercial.md §1.2):
  * руки-ноги v2-секций (checkpoints/cameras/modbus) переименованы;
    всё остальное — passthrough (forward-compat).
  * reserved — per-site в devices.<id>.reserved (был хардкод hands-off
    0–3 в валидаторе v2); на нашей установке DI4–5/R4–5.
  * уникальность DI/реле — глобально per-device по site (было per
    entry/exit фактически то же самое).

Переходный режим (7.1a, UI ещё v2-формы):
  * v3_to_v2_view(cfg3) — lossless-взгляд v2-формы для UI/API/движка
    (cam1→cameras.entry, cp1→checkpoints.entry, devices.con→modbus,
    site/devices — passthrough). UI 7.1b станет v3-нативным и view
    уйдёт.
  * view_to_v3(view, disk3) — обратное слияние при POST /api/config:
    v2-формы части из UI + site/devices из тела (или с диска).
  * Migrate: v2-конфиг проходит validate_config_v3 ТОЛЬКО через
    migrate_v2_to_v3 (в задании фазы 7.1a).
"""
from __future__ import annotations

import json
import os

from .config_schema import (SCHEMA_VERSION, _check_port, _check_range,
                            _validate_cameras)

SCHEMA_V3 = 3

CP_KINDS = ("entry", "exit", "parking", "gate", "custom")

# детерминированный маппинг имён v2 → id v3 (design §1.3: для 99%
# инсталляций ровно entry/exit; остальные ключи — по алфавиту в cpN)
_V2_KEY_TO_ID = {"entry": "cp1", "exit": "cp2"}
_ID_TO_V2_KEY = {v: k for k, v in _V2_KEY_TO_ID.items()}

# v2-ключи чекпоинта, не уходящие в logic
_CP_NON_LOGIC = {"kind", "open_relay", "close_relay", "di_before",
                 "di_after"}

# roles ↔ плоские v2-поля
_ROLE_SENSOR = {"before": "di_before", "after": "di_after"}
_ROLE_ACTUATOR = {"open": "open_relay", "close": "close_relay"}


def _err(errors: list, path: str, msg: str):
    errors.append(f"{path}: {msg}")


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _first_modbus_device(devices: dict) -> tuple[str, dict] | None:
    for name in sorted(devices):
        d = devices[name]
        if isinstance(d, dict) and str(d.get("kind", "")).endswith("modbus"):
            return name, d
    for name in sorted(devices):
        if isinstance(devices[name], dict):
            return name, devices[name]
    return None


# --------------------------------------------------------------------- v2→v3
def migrate_v2_to_v3(cfg: dict) -> dict:
    """Детерминированная миграция v2→v3 (таблица маппинга design §1.3).

    Идемпотентна: v3-вход возвращается как есть.
    """
    if not isinstance(cfg, dict):
        raise ValueError("migrate_v2_to_v3: config — объект")
    if cfg.get("schema") == SCHEMA_V3:
        return json.loads(json.dumps(cfg))
    if cfg.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"migrate_v2_to_v3: schema={cfg.get('schema')} "
                         f"(ожидалась {SCHEMA_VERSION})")

    out = json.loads(json.dumps(cfg))
    out["schema"] = SCHEMA_V3
    out.setdefault("site", {"id": "site1", "label": "КПП"})

    # --- checkpoints
    old_cps = cfg.get("checkpoints") or {}
    new_cps: dict = {}
    extra = sorted(k for k in old_cps if k not in _V2_KEY_TO_ID)
    key_map = dict(_V2_KEY_TO_ID)
    for i, k in enumerate(extra, start=3):
        key_map[k] = f"cp{i}"
    dev_name = _first_modbus_device(cfg.get("devices") or {})
    dev_name = dev_name[0] if dev_name else "con"
    for k, c in old_cps.items():
        cid = key_map[k]
        if not isinstance(c, dict):
            new_cps[cid] = c          # валидатор v3 сообщит
            continue
        sensors: dict = {}
        if _is_int(c.get("di_before")):
            sensors["s1"] = {"device": dev_name, "channel": c["di_before"],
                             "role": "before"}
        if _is_int(c.get("di_after")):
            sensors["s2"] = {"device": dev_name, "channel": c["di_after"],
                             "role": "after"}
        actuators: dict = {}
        if _is_int(c.get("open_relay")):
            actuators["a1"] = {"device": dev_name,
                               "channel": c["open_relay"], "role": "open"}
        if _is_int(c.get("close_relay")):
            actuators["a2"] = {"device": dev_name,
                               "channel": c["close_relay"], "role": "close"}
        logic = {k2: v for k2, v in c.items() if k2 not in _CP_NON_LOGIC}
        label = {"entry": "Въезд", "exit": "Выезд"}.get(c.get("kind"), k)
        new_cps[cid] = {
            "id": cid, "label": label, "kind": c.get("kind"),
            "camera": f"cam{list(_V2_KEY_TO_ID).index(k) + 1}"
            if k in _V2_KEY_TO_ID else None,
            "sensors": sensors, "actuators": actuators, "logic": logic,
        }
    out["checkpoints"] = new_cps

    # --- cameras (порядок — sorted v2-ключи: cam1=entry, cam2=exit)
    old_cams = cfg.get("cameras") or {}
    sorted_cams = sorted(old_cams)
    new_cams: dict = {}
    for i, k in enumerate(sorted_cams, start=1):
        c = old_cams[k]
        cid = key_map.get(k) or (next(iter(new_cps), None))
        if isinstance(c, dict):
            c = dict(c)
            c["checkpoint"] = cid
            c.setdefault("label", {"entry": "Въезд-камера",
                                   "exit": "Выезд-камера"}.get(k, k))
            c.setdefault("roles", ["main"])
            # ФАЗА 7.8: плагинные поля (additive, lossless — v2-ключи не
            # трогаются). plugin_id: "onvif" — если v2 source=onvif, "" —
            # legacy url-режим (rtsp/http); io_mapping — новое поле.
            c.setdefault("plugin_id",
                         "onvif" if c.get("source") == "onvif" else "")
            c.setdefault("lpr_priority", "off")
        new_cams[f"cam{i}"] = c
    out["cameras"] = new_cams
    # camera-ссылка чекпоинта — по позиции v2-ключа камеры (или None)
    for cid, c in new_cps.items():
        if not isinstance(c, dict):
            continue
        v2k = _ID_TO_V2_KEY.get(cid)
        if v2k in sorted_cams:
            c["camera"] = f"cam{sorted_cams.index(v2k) + 1}"
        else:
            c["camera"] = None

    # --- modbus → devices.con (reserved — per-site, design §1.3)
    mb = cfg.get("modbus")
    if isinstance(mb, dict):
        dev = {"kind": "ipcon-modbus"}
        dev.update({k: v for k, v in mb.items() if v is not None})
        dev.setdefault("reserved", {"di": [4, 5], "do": [4, 5],
                                    "note": "hands-off: автоматика "
                                            "заказчика (DI4–5/R4–5)"})
        out.setdefault("devices", {})["con"] = dev
        out.pop("modbus", None)
    # фАЗА 7.3: api (публичный /v1) — дефолт dev/live: включён + 60/min
    api = cfg.get("api") if isinstance(cfg.get("api"), dict) else {}
    out["api"] = {"enabled": bool(api.get("enabled", True)),
                  "rate_limit_per_min": int(api.get(
                      "rate_limit_per_min", 60))}
    # фАЗА 7.4: dwell (пребывание) — overstay-порог + политика повторного entry
    dw = cfg.get("dwell") if isinstance(cfg.get("dwell"), dict) else {}
    out["dwell"] = {"overstay_minutes": int(dw.get("overstay_minutes", 480)),
                    "policy": dw.get("policy") if dw.get("policy") in
                    ("last", "ignore") else "last"}
    return out


# --------------------------------------------------------------------- v3→v2
def _v3_cp_to_flat(cp: dict) -> dict:
    """v3-чекпоинт → плоский v2-вид (channel-ы из sensors/actuators)."""
    if not isinstance(cp, dict):
        return cp
    flat: dict = {"kind": cp.get("kind")}
    logic = cp.get("logic") or {}
    flat.update({k: v for k, v in logic.items()})
    for sid, s in (cp.get("sensors") or {}).items():
        if not isinstance(s, dict):
            continue
        role = _ROLE_SENSOR.get(s.get("role"))
        if role is not None and _is_int(s.get("channel")):
            flat[role] = s["channel"]
    for aid, a in (cp.get("actuators") or {}).items():
        if not isinstance(a, dict):
            continue
        role = _ROLE_ACTUATOR.get(a.get("role"))
        if role is not None and _is_int(a.get("channel")):
            flat[role] = a["channel"]
    return flat


def _cam_key_for_checkpoint(cp_id: str, cps: dict) -> str | None:
    cp = (cps or {}).get(cp_id) or {}
    kind = cp.get("kind") if isinstance(cp, dict) else None
    return _ID_TO_V2_KEY.get(cp_id) if kind in (None, "entry", "exit") \
        and cp_id in _ID_TO_V2_KEY else None


def v3_to_v2_view(cfg3: dict) -> dict:
    """Lossless v2-взгляд v3-конфига (UI/API/движок в переходном режиме).

    Обратим для ключей v2: migrate_v3_to_v2(v3_to_v2_view(cfg3)) == cfg3
    (для наших форм; см. unit-тесты).
    """
    if not isinstance(cfg3, dict) or cfg3.get("schema") != SCHEMA_V3:
        return cfg3 if isinstance(cfg3, dict) else {}
    out = json.loads(json.dumps(cfg3))
    out["schema"] = SCHEMA_VERSION

    cps3 = cfg3.get("checkpoints") or {}
    flat_cps: dict = {}
    for cid, c in cps3.items():
        v2k = _ID_TO_V2_KEY.get(cid)
        if v2k is None or not isinstance(c, dict) or \
                c.get("kind") not in ("entry", "exit"):
            continue                      # v2-UI их не отрисует (7.1b — v3)
        flat_cps[v2k] = _v3_cp_to_flat(c)
    out["checkpoints"] = flat_cps

    new_cams: dict = {}
    for cname in sorted(cfg3.get("cameras") or {}):
        c = (cfg3.get("cameras") or {}).get(cname)
        cp_id = c.get("checkpoint") if isinstance(c, dict) else None
        v2k = _ID_TO_V2_KEY.get(cp_id)
        if v2k is None or v2k in new_cams:
            continue                      # >1 камеры на cp — 7.1b
        cc = json.loads(json.dumps(c)) if isinstance(c, dict) else c
        cc.pop("checkpoint", None)
        new_cams[v2k] = cc
    out["cameras"] = new_cams

    devices = cfg3.get("devices") or {}
    dm = _first_modbus_device(devices)
    if dm:
        _, dev = dm
        mb = {k: v for k, v in dev.items()
              if k not in ("kind", "reserved")}
        out["modbus"] = mb
    return out


def migrate_v3_to_v2(cfg3: dict) -> dict:
    """Обратная миграция (для losslessness-тестов roundtrip)."""
    return v3_to_v2_view(cfg3)


# ------------------------------------------------------------------ view→v3
def view_to_v3(view: dict, disk3: dict) -> dict:
    """Слияние v2-view (тело POST /api/config) в v3-конфиг на диске.

    site/devices — из тела (если есть), иначе с диска. Чекпоинты/камеры/
    modbus — обновляются по маппингу, структура v3 (id/label/roles/
    reserved) с диска сохраняется.
    """
    if not isinstance(view, dict) or not isinstance(disk3, dict):
        raise ValueError("view_to_v3: оба аргумента — объекты")
    out = json.loads(json.dumps(disk3))
    out["schema"] = SCHEMA_V3
    out["site"] = view.get("site") if isinstance(view.get("site"), dict) \
        else disk3.get("site", {"id": "site1", "label": "КПП"})
    devices = view.get("devices") if isinstance(view.get("devices"), dict) \
        else disk3.get("devices") or {}
    out["devices"] = devices

    # --- checkpoints
    cps_out = json.loads(json.dumps(disk3.get("checkpoints") or {}))
    flat = view.get("checkpoints") or {}
    dm = _first_modbus_device(devices)
    dev_name = dm[0] if dm else "con"
    for v2k, fv in flat.items():
        if not isinstance(fv, dict):
            continue
        cid = _V2_KEY_TO_ID.get(v2k)
        base = cps_out.get(cid) or {"id": cid,
                                    "label": {"entry": "Въезд",
                                              "exit": "Выезд"}.get(v2k, v2k),
                                    "sensors": {}, "actuators": {},
                                    "logic": {}}
        cp = json.loads(json.dumps(base))
        cp["id"] = cid
        cp["kind"] = fv.get("kind", cp.get("kind", v2k))
        for role, flatk in _ROLE_SENSOR.items():
            if _is_int(fv.get(flatk)):
                sid = next((s for s, x in cp["sensors"].items()
                            if isinstance(x, dict)
                            and x.get("role") == role), None)
                if sid is None:
                    sid = f"s{len(cp['sensors']) + 1}"
                cp["sensors"][sid] = {"device": dev_name,
                                      "channel": fv[flatk], "role": role}
        for role, flatk in _ROLE_ACTUATOR.items():
            if _is_int(fv.get(flatk)):
                aid = next((a for a, x in cp["actuators"].items()
                            if isinstance(x, dict)
                            and x.get("role") == role), None)
                if aid is None:
                    aid = f"a{len(cp['actuators']) + 1}"
                cp["actuators"][aid] = {"device": dev_name,
                                        "channel": fv[flatk], "role": role}
        logic = dict(cp.get("logic") or {})
        for k, v in fv.items():
            if k not in _CP_NON_LOGIC:
                logic[k] = v
        cp["logic"] = logic
        cps_out[cid] = cp
    out["checkpoints"] = cps_out

    # --- cameras
    cams_out = json.loads(json.dumps(disk3.get("cameras") or {}))
    for v2k, cv in (view.get("cameras") or {}).items():
        if not isinstance(cv, dict):
            continue
        cid = _V2_KEY_TO_ID.get(v2k)
        cname = next((n for n in sorted(cams_out)
                      if isinstance(cams_out[n], dict)
                      and cams_out[n].get("checkpoint") == cid), None)
        if cname is None:
            cname = f"cam{len(cams_out) + 1}"
            cams_out[cname] = {"checkpoint": cid,
                               "label": {"entry": "Въезд-камера",
                                         "exit": "Выезд-камера"}
                               .get(v2k, v2k), "roles": ["main"]}
        base = cams_out[cname]
        # все ключи камеры из view, кроме meta (checkpoint/label/roles)
        # — url/source/quality/osd_mask и доп. (onvif_ip, onvif_profile…)
        for k, v in cv.items():
            if k in ("checkpoint", "label", "roles"):
                continue
            base[k] = json.loads(json.dumps(v))
        base.setdefault("checkpoint", cid)
        base.setdefault("roles", ["main"])
    out["cameras"] = cams_out

    # --- modbus → devices
    mb = view.get("modbus")
    if isinstance(mb, dict) and dm:
        dname, dev = dm
        for k, v in mb.items():
            devices[dname][k] = v
        devices[dname].setdefault("reserved",
                                  {"di": [4, 5], "do": [4, 5],
                                   "note": "hands-off"})
    # --- passthrough: ВСЕ топ-уровневые ключи из view, кроме
    # преобразуемых (checkpoints/cameras/modbus/schema) — forward-compat
    for k, v in view.items():
        if k in ("checkpoints", "cameras", "modbus", "schema"):
            continue
        out[k] = json.loads(json.dumps(v))
    return out


# ------------------------------------------------------------------- v3 валидатор
def _known_kinds_hint() -> str:
    try:
        from .drivers import DRIVER_REGISTRY
        return "доступны: " + (", ".join(sorted(DRIVER_REGISTRY)) or "—")
    except Exception:  # noqa: BLE001 — drivers не должен падать, но на всякий
        return "доступны: ipcon-modbus, dry, webhook, onvif, modbus-rtu"


def _is_known_kind(kind: str) -> bool:
    try:
        from .drivers import DRIVER_REGISTRY
        return kind in DRIVER_REGISTRY
    except Exception:  # noqa: BLE001
        return kind in ("ipcon-modbus", "dry", "webhook", "onvif", "modbus-rtu")


def _validate_v3_devices(errors: list, devices: dict):
    for name, d in devices.items():
        p = f"devices.{name}"
        if not isinstance(d, dict):
            _err(errors, p, "объект")
            continue
        kind = d.get("kind")
        if not isinstance(kind, str) or not kind:
            _err(errors, f"{p}.kind", "строка (ipcon-modbus|modbus|webhook|…)")
            continue
        if _is_known_kind(kind):
            pass
        else:
            _err(errors, f"{p}.kind",
                 f"неизвестный драйвер «{kind}»: "
                 f"{ _known_kinds_hint() } (свои — plugins/<slug>/)")
        if "modbus" in kind:
            _check_port(errors, p, d)
            unit = d.get("unit")
            if unit is not None and (not _is_int(unit) or not 1 <= unit <= 247):
                _err(errors, f"{p}.unit", "1..247")
            _check_range(errors, p, d, "poll_s", 0, 10, lo_excl=True)
            _check_range(errors, p, d, "pulse_ms", 0, 60000, "int")
            dc = d.get("di_count")
            if dc is not None and (not _is_int(dc) or dc < 1):
                _err(errors, f"{p}.di_count", "целое >= 1")
        res = d.get("reserved")
        if res is not None:
            if not isinstance(res, dict):
                _err(errors, f"{p}.reserved", "объект {di:[..], do:[..], note}")
            else:
                for kk in ("di", "do"):
                    v = res.get(kk)
                    if v is None:
                        continue
                    if not isinstance(v, list) or \
                            not all(_is_int(x) and x >= 0 for x in v):
                        _err(errors, f"{p}.reserved.{kk}", "список целых >= 0")


def _validate_v3_checkpoints(errors: list, cps: dict, devices: dict):
    if not isinstance(cps, dict) or not cps:
        _err(errors, "checkpoints", "объект id->настройки (обязательно)")
        return
    used_di: dict[tuple, list] = {}    # (device, channel) -> [paths]
    used_do: dict[tuple, list] = {}
    for cid, c in cps.items():
        p = f"checkpoints.{cid}"
        if not isinstance(c, dict):
            _err(errors, p, "объект")
            continue
        kind = c.get("kind")
        if kind not in CP_KINDS:
            _err(errors, f"{p}.kind", " | ".join(CP_KINDS))
        if "id" in c and c["id"] != cid:
            _err(errors, f"{p}.id", f"должен совпадать с ключом ({cid})")
        if "label" in c and (not isinstance(c["label"], str)
                             or not c["label"].strip()):
            _err(errors, f"{p}.label", "непустая строка")

        for kind2, coll, used, di in (
                ("sensors", c.get("sensors") or {}, used_di, True),
                ("actuators", c.get("actuators") or {}, used_do, False)):
            if not isinstance(coll, dict):
                _err(errors, f"{p}.{kind2}", "объект id->{{device, channel, role}}")
                continue
            for sid, s in coll.items():
                sp = f"{p}.{kind2}.{sid}"
                if not isinstance(s, dict):
                    _err(errors, sp, "объект")
                    continue
                dev = s.get("device")
                if dev not in devices:
                    _err(errors, f"{sp}.device",
                         f"неизвестное устройство (есть: {', '.join(sorted(devices))})")
                    continue
                ch = s.get("channel")
                if not _is_int(ch) or ch < 0:
                    _err(errors, f"{sp}.channel", "целое >= 0")
                    continue
                res = (devices[dev].get("reserved") or {})
                res_key = "di" if di else "do"
                if ch in res.get(res_key, []):
                    _err(errors, f"{sp}.channel",
                         f"канал {ch} — reserved (автоматика заказчика, "
                         f"см. devices.{dev}.reserved)")
                if di:
                    dc = devices[dev].get("di_count")
                    if _is_int(dc) and ch >= dc:
                        _err(errors, f"{sp}.channel",
                             f"вне диапазона DI устройства (0..{dc - 1})")
                key = (dev, ch)
                used.setdefault(key, []).append(sp)
        for key, paths in used_di.items():
            if len(paths) > 1:
                _err(errors, paths[1],
                     "канал уже занят другим чекпоинтом (уникальность per-device)")
        for key, paths in used_do.items():
            if len(paths) > 1:
                _err(errors, paths[1],
                     "канал уже занят другим чекпоинтом (уникальность per-device)")

        lg = c.get("logic") or {}
        if not isinstance(lg, dict):
            _err(errors, f"{p}.logic", "объект")
            continue
        _check_range(errors, p + ".logic", lg, "max_open_s", 1, 86400)
        _check_range(errors, p + ".logic", lg, "dedupe_s", 0, 86400,
                     lo_excl=True)
        _check_range(errors, p + ".logic", lg, "capture_ttl_s", 0, 86400,
                     lo_excl=True)
        _check_range(errors, p + ".logic", lg, "cooldown_s", 0, 3600)
        mo, ds = lg.get("max_open_s"), lg.get("dedupe_s")
        if _is_num(mo) and _is_num(ds) and not (0 < ds < mo):
            _err(errors, p + ".logic", "0 < dedupe_s < max_open_s")
        if "auto_open" in lg and not isinstance(lg["auto_open"], bool):
            _err(errors, f"{p}.logic.auto_open", "bool")
        for key, allowed in (
                ("open_on", ("plate", "manual")),
                ("stray_after", ("alarm", "log", "ignore")),
                ("second_before", ("ignore", "alarm")),
                ("exit_without_entry", ("alarm", "log")),
                ("entry_no_plate", ("log", "alarm")),
                # ФАЗА 7.8: кто открывает шлагбаум (device — modbus-реле,
                # camera_do — DO камеры, both — оба)
                ("do_action", ("device", "camera_do", "both"))):
            v = lg.get(key)
            if v is not None and v not in allowed:
                _err(errors, f"{p}.logic.{key}", " | ".join(allowed))


# ------------------------------------------------------------------ cameras 7.8
# Каталог действий I/O (TASK-06): что можно назначить на порты камеры.
IO_ACTIONS_DO = ("barrier_open", "barrier_close", "light_on", "light_off",
                 "custom")
IO_ACTIONS_DI = ("barrier_trigger", "manual_button", "custom")


def _validate_v3_cam_ext(errors: list, cams: dict) -> None:
    """ФАЗА 7.8: cameras.<id>.{plugin_id, capabilities, io_mapping,
    lpr_priority} — валидация плагинных полей (additive к _validate_cameras).
    Порт-нумерация: 1..N (как на устройстве). Несуществующий порт (по
    capabilities-кэшу) или действие вне каталога — ошибка."""
    if not isinstance(cams, dict):
        return
    for name, c in cams.items():
        if not isinstance(c, dict):
            continue
        p = f"cameras.{name}"
        pid = c.get("plugin_id")
        if pid is not None and (not isinstance(pid, str)
                                or (pid and not pid.replace("_", "").isalnum())):
            _err(errors, f"{p}.plugin_id",
                 "vendor из реестра (напр. hikvision) или пусто (legacy url)")
            pid = ""
        lp = c.get("lpr_priority")
        if lp is not None and lp not in ("on", "off"):
            _err(errors, f"{p}.lpr_priority", "on | off")
        caps = c.get("capabilities")
        di_n = do_n = 0
        if caps is not None:
            if not isinstance(caps, dict):
                _err(errors, f"{p}.capabilities", "объект (кэш из discovery)")
            else:
                for k in ("di_ports", "do_ports"):
                    v = caps.get(k)
                    if v is not None and (not _is_int(v) or v < 0 or v > 64):
                        _err(errors, f"{p}.capabilities.{k}", "целое 0..64")
                di_n = caps.get("di_ports") or 0
                do_n = caps.get("do_ports") or 0
        iom = c.get("io_mapping")
        if iom is not None:
            if not isinstance(iom, dict):
                _err(errors, f"{p}.io_mapping",
                     "объект {di: {порт: триггер}, do: {порт: действие}}")
            else:
                for side, actions, cap_n in (
                        ("di", IO_ACTIONS_DI, di_n),
                        ("do", IO_ACTIONS_DO, do_n)):
                    m = iom.get(side)
                    if m is None:
                        continue
                    if not isinstance(m, dict):
                        _err(errors, f"{p}.io_mapping.{side}", "объект порт→действие")
                        continue
                    for port, action in m.items():
                        if (not isinstance(port, str) or not port.isdigit()
                                or not 1 <= int(port) <= 64):
                            _err(errors, f"{p}.io_mapping.{side}.{port!r}",
                                 "порт — целое 1..64 (как на устройстве)")
                            continue
                        if action not in actions:
                            _err(errors, f"{p}.io_mapping.{side}.{port}",
                                 f"действие из каталога: {', '.join(actions)}")
                        if cap_n and int(port) > cap_n:
                            _err(errors, f"{p}.io_mapping.{side}.{port}",
                                 f"порт не существует на камере "
                                 f"(capabilities: {side.upper()}×{cap_n})")
            if iom and not pid:
                _err(errors, f"{p}.io_mapping",
                     "I/O без плагина: заполните plugin_id")


def validate_config_v3(cfg: dict) -> tuple[bool, list[str]]:
    """Валидация config v3. errors — только имена ключей (без значений)."""
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return False, ["config: объект"]
    if cfg.get("schema") != SCHEMA_V3:
        _err(errors, "schema", f"ожидалась {SCHEMA_V3}")

    site = cfg.get("site")
    if site is not None:
        if not isinstance(site, dict):
            _err(errors, "site", "объект")
        else:
            for k in ("id", "label"):
                if k in site and (not isinstance(site[k], str)
                                  or not site[k]):
                    _err(errors, f"site.{k}", "непустая строка")

    if "dry_run" in cfg and not isinstance(cfg["dry_run"], bool):
        _err(errors, "dry_run", "bool")
    if "dev_cams" in cfg and not isinstance(cfg["dev_cams"], bool):
        _err(errors, "dev_cams", "bool")

    if "integrations" in cfg:
        from .config_schema import _validate_integrations
        _validate_integrations(errors, cfg["integrations"])
    if "lpr" in cfg:
        lpr = cfg["lpr"]
        if not isinstance(lpr, dict):
            _err(errors, "lpr", "объект")
        else:
            if "active" in lpr and \
                    lpr["active"] not in ("fastplate", "paddle"):
                _err(errors, "lpr.active", "fastplate | paddle")
            v = lpr.get("ab_test")
            if v is not None:
                ok = False
                if isinstance(v, str):
                    vs = v.strip().lower()
                    ok = vs in ("off", "false") or (
                        vs.isdigit() and 0 <= int(vs) <= 100)
                elif isinstance(v, int) and not isinstance(v, bool):
                    ok = 0 <= v <= 100
                if not ok:
                    _err(errors, "lpr.ab_test", "off | 0..100 (доля %)")
    if "api" in cfg:
        api = cfg["api"]
        if not isinstance(api, dict):
            _err(errors, "api", "объект {enabled, rate_limit_per_min}")
        else:
            if "enabled" in api and not isinstance(api["enabled"], bool):
                _err(errors, "api.enabled", "bool")
            r = api.get("rate_limit_per_min")
            if r is not None and (not _is_int(r) or not 1 <= r <= 100000):
                _err(errors, "api.rate_limit_per_min", "целое 1..100000")
    if "dwell" in cfg:
        dw = cfg["dwell"]
        if not isinstance(dw, dict):
            _err(errors, "dwell", "объект {overstay_minutes, policy}")
        else:
            m = dw.get("overstay_minutes")
            if m is not None and (not _is_int(m) or not 0 <= m <= 100000):
                _err(errors, "dwell.overstay_minutes",
                     "целое 0..100000 (0 — выкл)")
            if "policy" in dw and dw["policy"] not in ("last", "ignore"):
                _err(errors, "dwell.policy", "last | ignore")

    devices = cfg.get("devices") or {}
    if not isinstance(devices, dict):
        _err(errors, "devices", "объект (обязательно)")
        devices = {}
    _validate_v3_devices(errors, devices)

    if "cameras" in cfg:
        _validate_cameras(errors, cfg["cameras"])
        _validate_v3_cam_ext(errors, cfg["cameras"])
        for name, c in cfg["cameras"].items():
            if not isinstance(c, dict):
                continue
            ck = c.get("checkpoint")
            # checkpoint: v3-id (cp1) или v2-имя (entry/exit) — оба OK
            if ck is not None and ck not in (cfg.get("checkpoints") or {}) \
                    and ck not in _V2_KEY_TO_ID:
                _err(errors, f"cameras.{name}.checkpoint",
                     f"неизвестный чекпоинт "
                     f"(есть: {', '.join(sorted(cfg.get('checkpoints') or {}))})")
    if "rtsp_creds_file" in cfg and \
            not isinstance(cfg["rtsp_creds_file"], str):
        _err(errors, "rtsp_creds_file", "имя файла (стр)")

    _validate_v3_checkpoints(errors, cfg.get("checkpoints"), devices)

    # repo/ui/dry_run/anpr/shadow/rtsp_creds_file — правила v2 без изменений:
    # вызываем v2-валидатор и берём только те секции, что не
    # пересчитаны выше по v3-правилам (cameras/checkpoints/modbus)
    from .config_schema import validate_config as _v2
    _ok2, err2 = _v2({**cfg, "schema": SCHEMA_VERSION})
    for e in err2:
        top = e.split(":", 1)[0].split(".", 1)[0]
        if top in ("cameras", "checkpoints", "modbus", "dwell"):
            continue        # v3-форме — проверено выше (dwell — фАЗА 7.4)
        errors.append(e)
    return (not errors), errors


def v3_creds_engine_keys(cfg3: dict) -> dict:
    """cam id (v3) → v2-view имя (entry/exit) для движка: первая камера
    чекпоинта (sorted). Только cp с kind entry/exit (остальные — 7.1b+)."""
    out: dict = {}
    for cam_id in sorted(cfg3.get("cameras") or {}):
        c = cfg3["cameras"].get(cam_id)
        vk = _ID_TO_V2_KEY.get(c.get("checkpoint")) if isinstance(c, dict) \
            else None
        if vk and vk not in out:
            out[cam_id] = vk
    return out


def v2_creds_mapping(cfg2: dict) -> dict:
    """Ключи rtsp-creds.txt v2 (entry/exit) → id камер v3 (cam1/cam2).

    Позиционный маппинг (sorted v2-ключи камер) — как в migrate_v2_to_v3.
    Только те ключи, что реально есть в cameras.
    """
    cams = cfg2.get("cameras") or {}
    mapping: dict = {}
    for i, k in enumerate(sorted(cams), start=1):
        if k in ("entry", "exit"):  # только именованные креды; default-строка без префикса
            mapping[k] = f"cam{i}"
    return mapping


def migrate_creds_file(path: str, mapping: dict) -> bool:
    """Идемпотентный rename ключей rtsp-creds.txt (entry→cam1, exit→cam2).

    Строка без префикса (default) — не трогается. Возвращает: было ли
    переименование.
    """
    from .creds import read_file, write_file
    if not os.path.exists(path) or not mapping:
        return False
    parsed = read_file(path)
    renames = {old: new for old, new in mapping.items()
               if old in parsed and new not in parsed}
    if not renames:
        return False
    out: dict = {}
    for k, v in parsed.items():
        out[renames.get(k, k)] = v
    write_file(path, out, backup=False)
    return True


def ensure_v3_file(path: str, creds_path: str | None = None,
                   log: Callable = print) -> bool:
    """Авто-миграция config-файла при старте (фаза 7.1b, решение заказчика):

    schema < 3 → идемпотентный migrate_v2_to_v3 + бэкап .bak-v2 (создаётся
    только при ПЕРВОЙ миграции — повторные запуски не затирают точку
    отката) + rename ключей rtsp-creds.txt (entry/exit → cam1/cam2) +
    лог-строка. schema == 3 → ничего (idempotency). Возвращает: была ли
    миграция.
    """
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"config auto-migrate: файл не читается ({type(e).__name__}) — пропуск")
        return False
    if not isinstance(cfg, dict):
        return False
    if cfg.get("schema") == SCHEMA_V3:
        return False
    if cfg.get("schema") != SCHEMA_VERSION:
        log(f"config auto-migrate: schema={cfg.get('schema')} (ожидалась 2) — пропуск")
        return False
    res = migrate_config_file(path, dry_run=False)
    if creds_path:
        migrate_creds_file(creds_path, v2_creds_mapping(cfg))
    log(f"config auto-migrate: v2→v3 применено "
        f"(бэкап: {res['backup']}, ключей изменено: {len(res['changed'])})")
    return True


# ------------------------------------------------------------------ файл/CLI
def migrate_config_file(path: str, dry_run: bool = False) -> dict:
    """Миграция config-файла v2→v3: бэкап config.json.bak-v2, запись v3.

    dry_run — без записи, возвращает diff-пути.
    Возврат: {backup, schema_from, schema_to, changed: [paths], dry_run}.
    """
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    if cfg.get("schema") == SCHEMA_V3:
        return {"backup": None, "schema_from": 3, "schema_to": 3,
                "changed": [], "dry_run": dry_run, "note": "уже v3"}
    cfg3 = migrate_v2_to_v3(cfg)
    ok, errors = validate_config_v3(cfg3)
    if not ok:
        raise ValueError("migrate_config_file: v3 невалиден: "
                         + "; ".join(errors[:5]))
    from .config_schema import changed_paths
    changed = changed_paths(cfg, cfg3)
    result = {"backup": None, "schema_from": 2, "schema_to": 3,
              "changed": changed, "dry_run": dry_run}
    if dry_run:
        return result
    bak = f"{path}.bak-v2"
    import shutil
    if os.path.exists(bak):
        # точка отката = ПЕРВЫЙ v2-файл: повторные миграции её не затирают
        pass
    else:
        shutil.copy2(path, bak)
    mode = os.stat(path).st_mode & 0o777 or 0o600
    tmp = f"{path}.tmp-v3"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg3, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    result["backup"] = bak
    return result


def restore_config_file(path: str, backup: str | None = None) -> str:
    """Откат: restore из бэкапа (1 команда)."""
    import shutil
    bak = backup or f"{path}.bak-v2"
    shutil.copy2(bak, path)
    return bak


def main(argv: list[str] | None = None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Миграция config КПП v2→v3")
    ap.add_argument("--config", default="config.json",
                    help="путь к config.json (default: config.json)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--migrate", action="store_true",
                   help="мигрировать (с бэкапом .bak-v2)")
    g.add_argument("--dry-run", action="store_true",
                   help="показать diff без записи")
    g.add_argument("--restore", action="store_true",
                   help="откат из бэкапа (.bak-v2)")
    g.add_argument("--backup", default=None, help="путь бэкапа (restore)")
    a = ap.parse_args(argv)
    if a.restore:
        bak = restore_config_file(a.config, a.backup)
        print(f"восстановлено: {a.config} ← {bak}")
        return 0
    if a.migrate or a.dry_run:
        r = migrate_config_file(a.config, dry_run=a.dry_run)
        if r.get("note"):
            print(r["note"])
            return 0
        print(f"diff (сменено ключей: {len(r['changed'])}):")
        for p in r["changed"][:60]:
            print("  " + p)
        if r["dry_run"]:
            print("dry-run: файл НЕ изменён")
        else:
            print(f"перенесено → schema 3; бэкап: {r['backup']}")
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    import sys
    sys.exit(main())

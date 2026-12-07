# -*- coding: utf-8 -*-
"""Валидатор config v2 КПП (design.md §2, чистая функция, без I/O).

validate_config(dict) -> (ok: bool, errors: list[str])

Правила (ключевое):
  * типы/диапазоны: порты 1..65535, 0 < dedupe_s < max_open_s, pulse_ms >= 0,
    0 < poll_s <= 10, 0 < motion_thresh < 0.5, 1 <= decimate <= 10,
    0.05 < tl_w/br_x/tl_h/br_y < 0.95, ui.pass >= 8 символов;
  * HANDS-OFF (жёстко, DI4–5 / R4–5 запрещены):
    checkpoints.*.open_relay/close_relay/di_before/di_after ∈ {0,1,2,3}
    и уникальны среди ВСЕХ чекпоинтов; modbus.di_count <= 4;
  * anpr.formats: каждый код из реестра SUPPORTED_FORMATS;
  * cameras.*.source ∈ {rtsp, http}, URL соответствует source;
    в rtsp-URL ПАРОЛЬ запрещён (креды только в rtsp-creds.txt: rtsp://@host/...);
  * ошибки — ТОЛЬКО имена ключей и правила, НИКАКИХ значений (секреты не в
    сообщениях).
Неизвестные ключи — игнорируются (forward-compat, v3+).
"""
from __future__ import annotations

import re

SCHEMA_VERSION = 2

# Реестр форматов anpr-postprocess (envs/anpr: anpr/postprocess/formats.py)
SUPPORTED_FORMATS: tuple[str, ...] = (
    "ru", "kz", "by", "de", "fr", "it", "es", "be", "pt", "tr")

# hands-off: только DI0–3 / R0–3 (DI4–5, R4–5 запрещены)
HANDS_OFF_NUMBERS: frozenset[int] = frozenset({0, 1, 2, 3})

_OSD_KEYS = ("tl_w", "tl_h", "br_x", "br_y")
_RTSP_PASSWORD = re.compile(r"^[a-z+][a-z0-9+.-]*://[^/@:]+:.*@", re.I)


def _err(errors: list, path: str, msg: str):
    errors.append(f"{path}: {msg}")


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


def _check_port(errors, path, sec, key="port"):
    v = sec.get(key)
    if not isinstance(v, int) or isinstance(v, bool) or not (1 <= v <= 65535):
        _err(errors, f"{path}.{key}", "порт 1..65535")


def _check_range(errors, path, sec, key, lo, hi, kind="float", lo_excl=False,
                 hi_excl=False):
    v = sec.get(key)
    if v is None:
        return
    if not _is_num(v):
        _err(errors, f"{path}.{key}", "число")
        return
    bad = ((v <= lo if lo_excl else v < lo) or
           (v >= hi if hi_excl else v > hi))
    if bad:
        _err(errors, f"{path}.{key}",
             f"диапазон ({'(' if lo_excl else '['}{lo}, {hi}{' )' if hi_excl else ']'}")


def _validate_cameras(errors, cams):
    if not isinstance(cams, dict):
        _err(errors, "cameras", "объект имя->настройки")
        return
    for name, c in cams.items():
        p = f"cameras.{name}"
        if isinstance(c, str):
            _err(errors, p, "config v2: объект {url, source, ...}, не строка")
            continue
        if not isinstance(c, dict):
            _err(errors, p, "объект")
            continue
        # ФАЗА 7.8: плагинная камера (plugin_id) — url не обязателен
        # (источник = RTSP, собранный плагином из host + кред vault)
        pid = c.get("plugin_id")
        if isinstance(pid, str) and pid:
            _check_range(errors, p, c, "snap_width", 16, 3840, "int")
            _check_range(errors, p, c, "quality", 1, 100, "int")
            continue
        url = c.get("url", "")
        source = c.get("source", "rtsp")
        if source not in ("rtsp", "http", "onvif"):
            _err(errors, f"{p}.source",
                 f"«{source}» не поддерживается — выберите rtsp, http или onvif")
            continue
        if not isinstance(url, str) or "://" not in url:
            _err(errors, f"{p}.url",
                 "в URL нет схемы. Введите адрес вида rtsp://@host/path "
                 "или http://host/path, либо добавьте камеру из ONVIF-поиска")
            continue
        if source == "rtsp" and not url.startswith("rtsp://"):
            _err(errors, f"{p}.url",
                 "Источник выбран «RTSP», а URL начинается не с rtsp://. "
                 "Для RTSP введите адрес вида rtsp://@host:554/path "
                 "(без пароля) или верните источник HTTP")
        if source in ("rtsp", "onvif") and _RTSP_PASSWORD.match(url):
            _err(errors, f"{p}.url",
                 "В URL указан пароль. Не вставляйте пароль в URL — "
                 "введите логин/пароль в полях кредов этой камеры ниже "
                 "(хранятся в rtsp-creds.txt)")
        if source == "onvif" and not url.startswith("rtsp://"):
            _err(errors, f"{p}.url",
                 "Источник «ONVIF»: URL должен быть RTSP-URI из ONVIF-профиля "
                 "(rtsp://...). Заполните его кнопкой «Добавить из ONVIF»")
        if source == "http":
            if not url.lower().startswith(("http://", "https://")):
                _err(errors, f"{p}.url",
                     "Источник выбран «HTTP», а URL начинается с rtsp://. "
                     "Для HTTP введите адрес вида http://host/path (MJPEG) "
                     "или верните источник RTSP")
        _check_range(errors, p, c, "snap_width", 16, 3840, "int")
        _check_range(errors, p, c, "quality", 1, 100, "int")
        om = c.get("osd_mask")
        if om is not None:
            if not isinstance(om, dict):
                _err(errors, f"{p}.osd_mask", "объект")
                continue
            for k in _OSD_KEYS:
                _check_range(errors, f"{p}.osd_mask", om, k,
                             0.05, 0.95, lo_excl=True, hi_excl=True)


def _validate_checkpoints(errors, cps):
    if not isinstance(cps, dict) or not cps:
        _err(errors, "checkpoints", "объект имя->настройки (обязательно)")
        return
    used_relays: list[int] = []
    used_dis: list[int] = []
    for name, c in cps.items():
        p = f"checkpoints.{name}"
        if not isinstance(c, dict):
            _err(errors, p, "объект")
            continue
        if c.get("kind") not in ("entry", "exit"):
            _err(errors, f"{p}.kind", "entry | exit")
        for k in ("open_relay", "close_relay", "di_before", "di_after"):
            v = c.get(k)
            if not isinstance(v, int) or isinstance(v, bool) \
                    or v not in HANDS_OFF_NUMBERS:
                _err(errors, f"{p}.{k}",
                     f"значение {sorted(HANDS_OFF_NUMBERS)} (DI4–5/R4–5 — hands-off)")
        for k in ("open_relay", "close_relay"):
            v = c.get(k)
            if isinstance(v, int) and not isinstance(v, bool) \
                    and v in HANDS_OFF_NUMBERS:
                if v in used_relays:
                    _err(errors, f"{p}.{k}",
                         "реле уже занято другим чекпоинтом (уникальность)")
                else:
                    used_relays.append(v)
        for k in ("di_before", "di_after"):
            v = c.get(k)
            if isinstance(v, int) and not isinstance(v, bool) \
                    and v in HANDS_OFF_NUMBERS:
                if v in used_dis:
                    _err(errors, f"{p}.{k}",
                         "DI уже занят другим чекпоинтом (уникальность)")
                else:
                    used_dis.append(v)
        _check_range(errors, p, c, "max_open_s", 1, 86400)
        _check_range(errors, p, c, "dedupe_s", 0, 86400, lo_excl=True)
        _check_range(errors, p, c, "capture_ttl_s", 0, 86400, lo_excl=True)
        _check_range(errors, p, c, "cooldown_s", 0, 3600)
        mo, ds = c.get("max_open_s"), c.get("dedupe_s")
        if _is_num(mo) and _is_num(ds) and not (0 < ds < mo):
            _err(errors, p, "0 < dedupe_s < max_open_s")
        if "auto_open" in c and not isinstance(c["auto_open"], bool):
            _err(errors, f"{p}.auto_open", "bool")
        # фаза 4: enum-поведения логики проезда (design §3)
        for key, allowed in (
                ("open_on", ("plate", "manual")),
                ("stray_after", ("alarm", "log", "ignore")),
                ("second_before", ("ignore", "alarm")),
                ("exit_without_entry", ("alarm", "log")),
                ("entry_no_plate", ("log", "alarm"))):
            v = c.get(key)
            if v is not None and v not in allowed:
                _err(errors, f"{p}.{key}", " | ".join(allowed))


def validate_config(cfg: dict) -> tuple[bool, list[str]]:
    """Валидация config v2. errors — только имена ключей (без значений)."""
    errors: list[str] = []
    if not isinstance(cfg, dict):
        return False, ["config: объект"]
    if cfg.get("schema") != SCHEMA_VERSION:
        _err(errors, "schema", f"ожидалась {SCHEMA_VERSION}")

    if "dry_run" in cfg and not isinstance(cfg["dry_run"], bool):
        _err(errors, "dry_run", "bool")
    if "dev_cams" in cfg and not isinstance(cfg["dev_cams"], bool):
        _err(errors, "dev_cams", "bool")
    if "di_poll" in cfg and not isinstance(cfg["di_poll"], bool):
        _err(errors, "di_poll", "bool (включение DI-контуром)")
    if "api" in cfg:
        api = cfg["api"]
        if not isinstance(api, dict):
            _err(errors, "api", "объект {enabled, rate_limit_per_min}")
        else:
            if "enabled" in api and not isinstance(api["enabled"], bool):
                _err(errors, "api.enabled", "bool")
            r = api.get("rate_limit_per_min")
            if r is not None and (not isinstance(r, int)
                                  or not 1 <= r <= 100000):
                _err(errors, "api.rate_limit_per_min", "целое 1..100000")
    if "dwell" in cfg:
        # фАЗА 7.4: dwell (hot: overstay-порог + политика повторного entry)
        dw = cfg["dwell"]
        if not isinstance(dw, dict):
            _err(errors, "dwell", "объект {overstay_minutes, policy}")
        else:
            m = dw.get("overstay_minutes")
            if m is not None and (not isinstance(m, int)
                                  or not 0 <= m <= 100000):
                _err(errors, "dwell.overstay_minutes",
                     "целое 0..100000 (0 — выкл)")
            if "policy" in dw and dw["policy"] not in ("last", "ignore"):
                _err(errors, "dwell.policy", "last | ignore")

    # --- integrations (Faza 7.6: webhooks out + telegram + заглушки) ---
    _validate_integrations(errors, cfg.get("integrations"))

    # --- repo
    repo = cfg.get("repo", {})
    if not isinstance(repo, dict):
        _err(errors, "repo", "объект")
    elif repo.get("backend") == "firebird":
        _check_port(errors, "repo", repo)
        for k in ("database", "user", "password"):
            v = repo.get(k)
            if not isinstance(v, str) or not v:
                _err(errors, f"repo.{k}", "обязательный")
        _check_range(errors, "repo", repo, "timeout", 1, 600, "int")

    # --- ui
    ui = cfg.get("ui", {})
    if not isinstance(ui, dict):
        _err(errors, "ui", "объект")
    else:
        _check_port(errors, "ui", ui)
        for k in ("user",):
            if not isinstance(ui.get(k), str) or not ui.get(k):
                _err(errors, f"ui.{k}", "обязательный")
        pw = ui.get("pass")
        if not isinstance(pw, str) or len(pw) < 8:
            _err(errors, "ui.pass", "мин. длина 8")

    # --- cameras
    if "cameras" in cfg:
        _validate_cameras(errors, cfg["cameras"])
    if "rtsp_creds_file" in cfg and \
            not isinstance(cfg["rtsp_creds_file"], str):
        _err(errors, "rtsp_creds_file", "имя файла (стр)")

    # --- modbus
    mb = cfg.get("modbus", {})
    if not isinstance(mb, dict):
        _err(errors, "modbus", "объект")
    else:
        _check_port(errors, "modbus", mb)
        unit = mb.get("unit")
        if unit is not None and (not isinstance(unit, int) or
                                 isinstance(unit, bool) or not 1 <= unit <= 247):
            _err(errors, "modbus.unit", "1..247")
        _check_range(errors, "modbus", mb, "poll_s", 0, 10, lo_excl=True)
        _check_range(errors, "modbus", mb, "pulse_ms", 0, 60000, "int")
        dc = mb.get("di_count")
        if dc is not None and (not isinstance(dc, int) or
                               isinstance(dc, bool) or not 1 <= dc <= 4):
            _err(errors, "modbus.di_count", "1..4 (DI4–5 — hands-off)")

    # --- checkpoints
    _validate_checkpoints(errors, cfg.get("checkpoints"))

    # --- anpr
    anpr = cfg.get("anpr")
    if anpr is not None:
        if not isinstance(anpr, dict):
            _err(errors, "anpr", "объект")
        else:
            fmts = anpr.get("formats", "")
            if isinstance(fmts, str):
                codes = [x.strip() for x in fmts.split(",") if x.strip()]
            elif isinstance(fmts, list):
                codes = fmts
            else:
                codes = None
            if codes is None:
                _err(errors, "anpr.formats", "строка 'a,b' или список")
            else:
                for c in codes:
                    if c not in SUPPORTED_FORMATS:
                        _err(errors, "anpr.formats",
                             f"неизвестный код (реестр: {', '.join(SUPPORTED_FORMATS)})")
            _check_range(errors, "anpr", anpr, "detector_conf_threshold",
                         0, 1, lo_excl=True, hi_excl=True)
            feed = anpr.get("feed")
            if feed is not None:
                if not isinstance(feed, dict):
                    _err(errors, "anpr.feed", "объект")
                else:
                    dec = feed.get("decimate")
                    if dec is not None and (not isinstance(dec, int) or
                                            isinstance(dec, bool)
                                            or not 1 <= dec <= 10):
                        _err(errors, "anpr.feed.decimate", "целое 1..10")
                    for k in ("ws_url", "view_url"):
                        if k in feed and not isinstance(feed[k], str):
                            _err(errors, f"anpr.feed.{k}", "строка")

    # --- shadow
    sh = cfg.get("shadow")
    if sh is not None:
        if not isinstance(sh, dict):
            _err(errors, "shadow", "объект")
        else:
            _check_range(errors, "shadow", sh, "poll_s", 0, 10, lo_excl=True)
            _check_range(errors, "shadow", sh, "motion_check_s", 0, 3600,
                         lo_excl=True)
            _check_range(errors, "shadow", sh, "motion_thresh", 0, 0.5,
                         lo_excl=True, hi_excl=True)
            _check_range(errors, "shadow", sh, "lpr_dedup_s", 0, 86400)
            _check_range(errors, "shadow", sh, "car_session_gap_s", 0, 86400)
            _check_range(errors, "shadow", sh, "max_snaps_day", 1, 100000, "int")
            _check_range(errors, "shadow", sh, "snap_width", 16, 3840, "int")
            _check_range(errors, "shadow", sh, "lpr_scale", 0.1, 4)
            if "crossings_source" in sh and \
                    sh["crossings_source"] not in ("shadow", "di", "both"):
                _err(errors, "shadow.crossings_source", "shadow | di | both")

    # --- lpr (Faza 7.5: LPR-таб — активный reader + A/B)
    lpr = cfg.get("lpr")
    if lpr is not None:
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

    return (not errors), errors


def changed_paths(old: dict, new: dict, prefix: str = "") -> list[str]:
    """Пунктирные пути изменённых ключей (для аудита cfg_change).

    Только ИМЯ ключей — значения не возвращаются (секреты не в аудите).
    """
    out: list[str] = []
    if not isinstance(old, dict) or not isinstance(new, dict):
        if old != new:
            out.append(prefix or "config")
        return out
    for k in sorted(set(old) | set(new)):
        p = f"{prefix}.{k}" if prefix else k
        if k not in old or k not in new:
            out.append(p)
        else:
            out.extend(changed_paths(old[k], new[k], p))
    return out


# ------------------------------------------------------------------ integrations
def _validate_integrations(errors: list, integ) -> None:
    """Faza 7.6: integrations.webhooks[] / telegram / bitrix24 / onec.
    Секреты (webhook-secret, tg-token) — НЕ в конфиге (vault), валидатор
    их не принимает."""
    if integ is None:
        return
    if not isinstance(integ, dict):
        _err(errors, "integrations", "объект")
        return
    from .webhooks import _CATEGORY_NAMES
    whs = integ.get("webhooks")
    if whs is not None:
        if not isinstance(whs, list):
            _err(errors, "integrations.webhooks", "массив")
        else:
            seen = set()
            for i, w in enumerate(whs):
                p = f"integrations.webhooks[{i}]"
                if not isinstance(w, dict):
                    _err(errors, p, "объект")
                    continue
                name = w.get("name")
                if not isinstance(name, str) or not (1 <= len(name) <= 64) \
                        or not name.strip():
                    _err(errors, f"{p}.name", "строка 1-64")
                elif name in seen:
                    _err(errors, f"{p}.name", "дубликат")
                else:
                    seen.add(name)
                url = w.get("url")
                if not isinstance(url, str) or not url.lower().startswith(
                        ("http://", "https://")):
                    _err(errors, f"{p}.url", "http(s)-URL")
                evs = w.get("events")
                if evs is not None:
                    if not isinstance(evs, list) or any(
                            e not in _CATEGORY_NAMES for e in evs):
                        _err(errors, f"{p}.events",
                             "список из: " + ", ".join(_CATEGORY_NAMES))
                if "secret" in w:
                    _err(errors, f"{p}.secret",
                         "секрет только в vault (UI write-only)")
    tg = integ.get("telegram")
    if tg is not None:
        if not isinstance(tg, dict):
            _err(errors, "integrations.telegram", "объект")
        else:
            if "enabled" in tg and not isinstance(tg["enabled"], bool):
                _err(errors, "integrations.telegram.enabled", "bool")
            cid = tg.get("chat_id")
            if cid is not None and (not isinstance(cid, str)
                                    or not cid.strip()):
                _err(errors, "integrations.telegram.chat_id", "непустая строка")
            if "token" in tg:
                _err(errors, "integrations.telegram.token",
                     "токен только в vault (UI write-only)")
    for key in ("bitrix24", "onec"):
        v = integ.get(key)
        if v is not None and (not isinstance(v, dict)
                              or "enabled" in v
                              and not isinstance(v["enabled"], bool)):
            _err(errors, f"integrations.{key}",
                 "объект {enabled: bool} (заглушка)")

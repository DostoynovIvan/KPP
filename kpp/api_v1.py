# -*- coding: utf-8 -*-
"""Публичный REST /v1 (ФАЗА 7.3, design §3 «API-токены»).

Авторизация ТОЛЬКО токеном (Bearer); локальная UI-basic на /v1 не
принимается (кроме /v1/admin/* — basic ИЛИ bearer с scope admin;
/v1/health — без токена, только liveness).

Scopes: read:crossings / read:analytics / read:vehicles / read:db /
write:config / control:actuator / admin. Ошибки: 401 (без деталей),
403 (scope), 429 (rate-limit, Retry-After), 404/422 — человекочитаемые.
/v1 включается конфигом api.enabled (hot, дефолт true); откат — false.
"""
from __future__ import annotations

import time
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .tokens import TokenError, TokenStore, DEFAULT_RATE_PER_MIN


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _car_dict(c) -> dict:
    """Карточка машины (то же, что /api/cars)."""
    return {
        "plate": c.plate, "driver": c.driver, "org": c.car_model,
        "pass_no": c.passport_no, "region": c.region,
        "allowed": c.allowed, "notes": c.notes,
        "valid_until": c.valid_until,
    }


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _bearer(request: Request) -> Optional[str]:
    h = request.headers.get("authorization") or ""
    if h.lower().startswith("bearer "):
        return h[7:].strip() or None
    return None


def _basic(request: Request) -> bool:
    import base64
    h = request.headers.get("authorization") or ""
    if not h.lower().startswith("basic "):
        return False
    try:
        user, _, password = base64.b64decode(
            h[6:].strip()).decode().partition(":")
    except Exception:  # noqa: BLE001
        return False
    return (user, password) == (request.app.state.app.user,
                                request.app.state.app.password)


def _unauthorized():
    raise HTTPException(401, "unauthorized")


def _forbidden(scope: str):
    return JSONResponse(status_code=403, content={
        "error": "forbidden",
        "detail": f"нужен scope «{scope}» — пересоздайте токен с ним"})


def _not_found(detail: str):
    return JSONResponse(status_code=404, content={"error": detail})


def _cp_name(app, cp: str) -> str:
    """cp1/cp2 (v3-id) и entry/exit (движковые) — оба принимаются."""
    if cp in app.engine.cfgs:
        return cp
    if app._disk_schema == 3:
        cps3 = (app.current_config().get("checkpoints") or {})
        c = cps3.get(cp) or {}
        if c.get("kind") in ("entry", "exit"):
            from .config_v3 import _ID_TO_V2_KEY
            v2k = _ID_TO_V2_KEY.get(cp)
            if v2k in app.engine.cfgs:
                return v2k
    return cp


def make_v1_routes(api: FastAPI, app) -> None:
    """app — AppState (app.state.app). state.tokens — TokenStore|None."""

    def _api_cfg() -> dict:
        raw = app.current_config().get("api") or {}
        return raw if isinstance(raw, dict) else {}

    def _enabled() -> bool:
        st = getattr(app, "v1_enabled", True)
        if st:  # hot-флаг из on_config_reload
            return True
        raw = _api_cfg()
        return bool(raw.get("enabled", True))

    def _rate_limit(ip: str):
        per_min = int(_api_cfg().get("rate_limit_per_min",
                                     DEFAULT_RATE_PER_MIN) or
                      DEFAULT_RATE_PER_MIN)
        tokens = getattr(app, "tokens", None)
        if tokens is None:
            return
        ok, remaining, retry = tokens.rate_check(ip, per_min)
        if not ok:
            raise HTTPException(429, "rate limit",
                                headers={"Retry-After": str(retry)})

    def _auth(request: Request, scope: str,
              allow_basic_admin: bool = False) -> Optional[dict]:
        """Bearer-токен с нужным scope. allow_basic_admin (для /v1/admin):
        UI-basic или bearer-admin. Возврат: токен-мета (для audit) | None
        (basic — без audit-записи)."""
        tok = _bearer(request)
        if tok:
            store = getattr(app, "tokens", None)
            if store is not None:
                row = store.verify(tok)
                if row is not None and scope in row["scopes"]:
                    return row
                # 401 без деталей (нет/битый/просрочен) или 403 (scope)
                if row is not None:
                    store.touch(row["id"], _client_ip(request))
                    store.add_call(row["id"], request.method,
                                   request.url.path, _client_ip(request),
                                   scope, 403)
                    raise HTTPException(
                        403, f"forbidden: нужен scope «{scope}»",
                        headers={"X-Required-Scope": scope})
        elif allow_basic_admin and _basic(request):
            return None
        ip = _client_ip(request)
        store = getattr(app, "tokens", None)
        if store is not None and tok:
            store.add_call("_unknown_", request.method, request.url.path,
                           ip, scope, 401)
        _unauthorized()

    def _audit(row: Optional[dict], request: Request, scope: str,
               status: int = 200):
        store = getattr(app, "tokens", None)
        if store is not None and row is not None:
            store.add_call(row["id"], request.method, request.url.path,
                           _client_ip(request), scope, status)
            store.touch(row["id"], _client_ip(request))

    def _closed(detail: str = "публичный API /v1 отключён (api.enabled=false)"):
        return _not_found(detail)

    # ------------------------------------------------------------ health
    @api.get("/v1/health")
    def v1_health():
        return {"status": "ok", "ts": _iso(time.time()),
                "api_enabled": _enabled()}

    # ------------------------------------------------------------ crossings
    @api.get("/v1/crossings")
    def v1_crossings(request: Request, from_: Optional[str] = None,
                     to: Optional[str] = None,
                     checkpoint: Optional[str] = None,
                     limit: int = 50, offset: int = 0):
        if not _enabled():
            return _closed()
        row = _auth(request, "read:crossings")
        _rate_limit(_client_ip(request))
        limit = min(max(int(limit), 1), 500)
        offset = max(int(offset), 0)
        t1 = time.time()
        if from_:
            t0 = _parse_ts(from_)
        else:
            t0 = t1 - 7 * 86400
        cp = _cp_name(app, checkpoint) if checkpoint else None
        rows = app.repo.query_crossings(t0, t1, cp=cp, limit=10000)
        rows = rows[offset:offset + limit]
        out = [{
            "ts": _iso(c.ts), "checkpoint": c.cp, "plate": c.plate,
            "plate_format": _plate_format(c.plate), "kind": c.cp,
            "conf": c.conf, "in_db": c.in_db, "driver": c.driver,
            "source": c.source, "dwell_s": None,
        } for c in reversed(rows)]
        _audit(row, request, "read:crossings")
        return out

    # ------------------------------------------------------------ analytics
    @api.get("/v1/analytics/summary")
    def v1_analytics_summary(request: Request,
                             day: Optional[str] = None,
                             days: float = 7):
        return _v1_analytics(request, "read:analytics", "summary",
                             day=day, days=days)

    @api.get("/v1/analytics/dwell")
    def v1_analytics_dwell(request: Request,
                           day: Optional[str] = None,
                           days: float = 7):
        return _v1_analytics(request, "read:analytics", "dwell",
                             day=day, days=days)

    @api.get("/v1/analytics/incidents")
    def v1_analytics_incidents(request: Request,
                               day: Optional[str] = None,
                               days: float = 7):
        return _v1_analytics(request, "read:analytics", "incidents",
                             day=day, days=days)

    def _v1_analytics(request: Request, scope: str, section: str,
                      day: Optional[str] = None, days: float = 7):
        if not _enabled():
            return _closed()
        row = _auth(request, scope)
        _rate_limit(_client_ip(request))
        from .analytics import analytics as _an
        now = time.time()
        if day:
            t0 = _parse_ts(day)
            t1 = t0 + 86400
        else:
            days = min(max(float(days), 0.25), 92)
            t1, t0 = now, now - days * 86400
        res = _an(app.repo, t0, t1, cp=None, in_db=None, top_n=10, now=now)
        pick = {
            "summary": {k: res.get(k) for k in
                        ("m1_flows", "m2_known_unknown", "m3_top_plates",
                         "m4_quality")},
            "dwell": {"m5_stays": res.get("m5_stays"),
                      "m5_dwell": res.get("m5_dwell"),
                      "m6_passes": res.get("m6_passes")},
            "incidents": {"m7_incidents": res.get("m7_incidents"),
                          "m8_di": res.get("m8_di")},
        }[section]
        pick["t0"] = t0
        pick["t1"] = t1
        _audit(row, request, scope)
        return pick

    # ------------------------------------------------------------ vehicles
    @api.get("/v1/vehicles")
    def v1_vehicles(request: Request, limit: int = 200):
        if not _enabled():
            return _closed()
        row = _auth(request, "read:vehicles")
        _rate_limit(_client_ip(request))
        cars = app.repo.all_cars()
        _audit(row, request, "read:vehicles")
        return [_car_dict(c) for c in cars[:max(1, min(int(limit), 1000))]]

    @api.get("/v1/vehicles/{plate}")
    def v1_vehicle_plate(request: Request, plate: str):
        if not _enabled():
            return _closed()
        row = _auth(request, "read:vehicles")
        _rate_limit(_client_ip(request))
        from .plate import normalize_plate
        p = normalize_plate(plate)
        car = app.repo.find_car(p) if p else None
        if car is None:
            _audit(row, request, "read:vehicles", 404)
            return _not_found(f"машина {plate} не найдена в базе КПП")
        _audit(row, request, "read:vehicles")
        return _car_dict(car)

    # ------------------------------------------------------------ read:db
    @api.get("/v1/db/{table}")
    def v1_db(request: Request, table: str,
              from_: Optional[str] = None, to: Optional[str] = None,
              limit: int = 50):
        """KPP_*-данные read-only через наш слой (НЕ прямой Firebird).
        Таблицы: kpp_crossings, kpp_events, kpp_di_events, kpp_passes
        (KPP_VISITS), kpp_cars. Алиасы без префикса тоже проходят."""
        if not _enabled():
            return _closed()
        row = _auth(request, "read:db")
        _rate_limit(_client_ip(request))
        limit = min(max(int(limit), 1), 1000)
        t1 = _parse_ts(to) if to else time.time()
        t0 = _parse_ts(from_) if from_ else t1 - 7 * 86400
        t = table.lower().lstrip()
        if t in ("kpp_crossings", "crossings"):
            rows = app.repo.query_crossings(t0, t1, limit=10000)
            out = [{"ts": _iso(c.ts), "cp": c.cp, "plate": c.plate,
                    "conf": c.conf, "in_db": c.in_db, "driver": c.driver,
                    "source": c.source} for c in rows[-limit:]]
        elif t in ("kpp_events", "events"):
            rows = app.repo.events_between(t0, t1)
            out = [{"ts": _iso(e.ts), "kind": e.kind, "cp": e.cp,
                    "actor": e.actor, "plate": e.plate,
                    "detail": e.detail} for e in rows[-limit:]]
        elif t in ("kpp_di_events", "di_events"):
            rows = app.repo.di_events_between(t0, t1, limit=10000)
            out = [{"ts": _iso(e.ts), "di": e.di, "state": e.state}
                   for e in rows[-limit:]]
        elif t in ("kpp_passes", "passes", "kpp_visits", "visits"):
            rows = app.repo.visits_between(t0, t1)
            out = [{"id": v.id, "plate": v.plate, "source": v.source,
                    "entry_ts": _iso(v.entry_ts) if v.entry_ts else None,
                    "exit_ts": _iso(v.exit_ts) if v.exit_ts else None,
                    "entry_cp": v.entry_cp, "exit_cp": v.exit_cp,
                    "status": v.status}
                   for v in rows[-limit:]]
        elif t in ("kpp_cars", "cars"):
            out = [_car_dict(c) for c in app.repo.all_cars()[:limit]]
        else:
            _audit(row, request, "read:db", 404)
            return _not_found(
                f"таблица «{table}» недоступна: kpp_crossings, kpp_events,"
                " kpp_di_events, kpp_passes, kpp_cars")
        _audit(row, request, "read:db")
        return out

    # ------------------------------------------------------------ config
    @api.put("/v1/config")
    async def v1_config(request: Request):
        return await _v1_config_save(request)

    @api.post("/v1/config")
    async def v1_config_post(request: Request):
        return await _v1_config_save(request)

    async def _v1_config_save(request: Request):
        if not _enabled():
            return _closed()
        row = _auth(request, "write:config")
        _rate_limit(_client_ip(request))
        try:
            body = await request.json()
        except Exception:
            _audit(row, request, "write:config", 422)
            return JSONResponse(status_code=422, content={
                "error": "config: нужен JSON-объект"})
        ok, errors, extra = app.apply_config(body)
        if not ok:
            _audit(row, request, "write:config", 422)
            return JSONResponse(status_code=422, content={
                "error": "config: ошибки валидации (на диск не записано)",
                "details": errors})
        _audit(row, request, "write:config")
        return {"ok": True, **extra}

    # ------------------------------------------------------------ actuate
    @api.post("/v1/actuate")
    async def v1_actuate(request: Request):
        if not _enabled():
            return _closed()
        row = _auth(request, "control:actuator")
        _rate_limit(_client_ip(request))
        try:
            body = await request.json()
        except Exception:
            _audit(row, request, "control:actuator", 422)
            return JSONResponse(status_code=422, content={
                "error": "actuate: нужен JSON {checkpoint, action}"})
        cp = str(body.get("checkpoint") or "").strip()
        action = str(body.get("action") or "").strip()
        if not cp:
            _audit(row, request, "control:actuator", 422)
            return JSONResponse(status_code=422, content={
                "error": "actuate: checkpoint обязателен (cp1|cp2|entry|exit)"})
        if action not in ("open", "close"):
            _audit(row, request, "control:actuator", 422)
            return JSONResponse(status_code=422, content={
                "error": "actuate: action — open|close"})
        eng_cp = _cp_name(app, cp)
        if eng_cp not in app.engine.cfgs:
            _audit(row, request, "control:actuator", 404)
            return _not_found(f"чекпоинт «{cp}» не найден")
        actor = "api:" + (row["name"] if row else "?")
        res = (app.engine.manual_open(eng_cp, actor=actor, reason="v1")
               if action == "open"
               else app.engine.manual_close(eng_cp, actor=actor))
        _audit(row, request, "control:actuator")
        return {"ok": res != "noop", "result": res,
                "checkpoint": eng_cp, "dry_run": app.dry_run}

    # ------------------------------------------------------------ admin
    @api.get("/v1/admin/tokens")
    def v1_tokens_list(request: Request):
        if not _enabled():
            return _closed()
        row = _auth(request, "admin", allow_basic_admin=True)
        store = getattr(app, "tokens", None)
        if store is None:
            return _not_found("токены: хранилище не настроено (cfg_path)")
        _audit(row, request, "admin")
        return {"tokens": store.list()}

    @api.post("/v1/admin/tokens")
    async def v1_tokens_create(request: Request):
        if not _enabled():
            return _closed()
        row = _auth(request, "admin", allow_basic_admin=True)
        store = getattr(app, "tokens", None)
        if store is None:
            return _not_found("токены: хранилище не настроено (cfg_path)")
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(status_code=422, content={
                "error": "tokens: нужен JSON {name, scopes, ttl}"})
        try:
            res = store.create(str(body.get("name") or ""),
                               body.get("scopes"),
                               body.get("ttl"))
        except TokenError as e:
            _audit(row, request, "admin", 422)
            return JSONResponse(status_code=422,
                                content={"error": str(e)})
        _audit(row, request, "admin")
        app.repo.add_event("token_created", actor="api:v1-admin",
                           detail=f"токен {res['id']} "
                                  f"scopes={','.join(res['scopes'])}")
        return res

    @api.post("/v1/admin/tokens/{token_id}/revoke")
    def v1_tokens_revoke(request: Request, token_id: str):
        if not _enabled():
            return _closed()
        row = _auth(request, "admin", allow_basic_admin=True)
        store = getattr(app, "tokens", None)
        if store is None:
            return _not_found("токены: хранилище не настроено (cfg_path)")
        if not store.revoke(token_id):
            _audit(row, request, "admin", 404)
            return _not_found(f"токен {token_id} не найден или уже отозван")
        _audit(row, request, "admin")
        app.repo.add_event("token_revoked", actor="api:v1-admin",
                           detail=f"токен {token_id} отозван")
        return {"ok": True}

    @api.post("/v1/admin/tokens/{token_id}/rotate")
    def v1_tokens_rotate(request: Request, token_id: str):
        if not _enabled():
            return _closed()
        row = _auth(request, "admin", allow_basic_admin=True)
        store = getattr(app, "tokens", None)
        if store is None:
            return _not_found("токены: хранилище не настроено (cfg_path)")
        try:
            res = store.rotate(token_id)
        except TokenError as e:
            _audit(row, request, "admin", 422)
            return JSONResponse(status_code=422, content={"error": str(e)})
        _audit(row, request, "admin")
        app.repo.add_event("token_rotated", actor="api:v1-admin",
                           detail=f"{token_id} → {res['id']}")
        return res

    @api.get("/v1/admin/tokens/{token_id}/audit")
    def v1_tokens_audit(request: Request, token_id: str, limit: int = 200):
        if not _enabled():
            return _closed()
        row = _auth(request, "admin", allow_basic_admin=True)
        store = getattr(app, "tokens", None)
        if store is None:
            return _not_found("токены: хранилище не настроено (cfg_path)")
        if store.get(token_id) is None:
            _audit(row, request, "admin", 404)
            return _not_found(f"токен {token_id} не найден")
        _audit(row, request, "admin")
        return {"token": token_id,
                "calls": store.audit(token_id, limit=limit)}

    # ------------------------------------------------------------ helpers
    def _parse_ts(s: str) -> float:
        from datetime import datetime
        s = str(s).strip().rstrip("Z")
        for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(s, fmt).timestamp()
            except ValueError:
                continue
        raise HTTPException(422, f"дата «{s}»: YYYY-MM-DD "
                                 "[T HH:MM:SS]")

    def _plate_format(plate: str) -> str:
        try:
            from .plate import classify
            return classify(plate)
        except Exception:  # noqa: BLE001
            return "unknown"

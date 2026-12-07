# -*- coding: utf-8 -*-
"""Аналитика КПП (фаза 5, design.md §4). Чистые детерминированные функции
repo → dict: без I/O, без часов (now передаётся), без внешних зависимостей.

Источник истины (жёстко): KPP_CROSSINGS + KPP_VISITS + KPP_CARS +
KPP_DI_EVENTS + KPP_EVENTS. Чужая LPR-база НЕ используется.
"""
from __future__ import annotations

import statistics
import time

from .db import INCIDENT_KINDS
from .plate import classify

WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]

CONF_BINS = [("<0.4", 0.0, 0.4), ("0.4–0.7", 0.4, 0.7),
             ("0.7–0.9", 0.7, 0.9), ("≥0.9", 0.9, 1.01)]

STAY_BUCKETS = [("<1ч", 0.0, 3600.0), ("1–4ч", 3600.0, 4 * 3600.0),
                ("4–24ч", 4 * 3600.0, 24 * 3600.0), (">24ч", 24 * 3600.0, float("inf"))]


def _day(ts: float) -> str:
    return time.strftime("%d.%m.%Y", time.localtime(ts))


def _hour(ts: float) -> int:
    return time.localtime(ts).tm_hour


def _weekday(ts: float) -> int:
    # пн=0 … вс=6
    return (time.localtime(ts).tm_wday)


def _pct(part: int, total: int) -> float:
    return round(100.0 * part / total, 1) if total else 0.0


def _sorted_dict(d: dict) -> dict:
    return dict(sorted(d.items()))


# ---------------------------------------------------------------------------
def m1_flows(crossings) -> dict:
    """Метрика 1: потоки — по часам (0–23), дням недели, дням; entry/exit;
    баланс (вход−выход за период)."""
    by_hour = {h: {"entry": 0, "exit": 0} for h in range(24)}
    by_weekday = {i: {"entry": 0, "exit": 0} for i in range(7)}
    by_day: dict[str, dict] = {}
    n_entry = n_exit = 0
    for c in crossings:
        e = 1 if c.cp == "entry" else (0 if c.cp == "exit" else -1)
        if e == -1:
            continue
        n_entry += 1 if e else 0
        n_exit += 0 if e else 1
        h = _hour(c.ts)
        by_hour[h]["entry" if e else "exit"] += 1
        wd = _weekday(c.ts)
        by_weekday[wd]["entry" if e else "exit"] += 1
        d = by_day.setdefault(_day(c.ts), {"entry": 0, "exit": 0})
        d["entry" if e else "exit"] += 1
    return {
        "total": len(crossings),
        "entry": n_entry, "exit": n_exit,
        "balance": n_entry - n_exit,
        "by_hour": by_hour,
        "by_weekday": {WEEKDAYS[i]: by_weekday[i] for i in range(7)},
        "by_day": _sorted_dict(by_day),
    }


def m2_known_unknown(crossings, top_n: int = 10) -> dict:
    """Метрика 2: in_db по cp/дням; топ-N неизвестных."""
    total = len(crossings)
    known = sum(1 for c in crossings if c.in_db)
    by_cp: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    unknown: dict[str, dict] = {}
    for c in crossings:
        s = by_cp.setdefault(c.cp, {"total": 0, "known": 0})
        s["total"] += 1
        if c.in_db:
            s["known"] += 1
        d = by_day.setdefault(_day(c.ts), {"total": 0, "known": 0})
        d["total"] += 1
        if c.in_db:
            d["known"] += 1
        if not c.in_db and c.plate:
            u = unknown.setdefault(c.plate, {"plate": c.plate, "n": 0,
                                             "last": c.ts})
            u["n"] += 1
            u["last"] = max(u["last"], c.ts)
    return {
        "total": total, "known": known, "unknown": total - known,
        "known_pct": _pct(known, total),
        "by_cp": _sorted_dict(by_cp), "by_day": _sorted_dict(by_day),
        "top_unknown": sorted(unknown.values(),
                              key=lambda x: (-x["n"], -x["last"]))[:top_n],
    }


def m3_top_plates(crossings, top_n: int = 10) -> list[dict]:
    """Метрика 3: топ-N по кол-ву проездов (статус, водитель)."""
    cars: dict[str, dict] = {}
    for c in crossings:
        if not c.plate:
            continue
        s = cars.setdefault(c.plate, {"plate": c.plate, "n": 0,
                                      "in_db": False, "driver": "",
                                      "last": c.ts})
        s["n"] += 1
        s["in_db"] = s["in_db"] or c.in_db
        s["driver"] = s["driver"] or c.driver
        s["last"] = max(s["last"], c.ts)
    return sorted(cars.values(), key=lambda x: (-x["n"], -x["last"]))[:top_n]


def m4_quality(crossings) -> dict:
    """Метрика 4: % недочитов, распределение conf, форматы."""
    total = len(crossings)
    no_plate = sum(1 for c in crossings if not c.plate)
    bins = {label: 0 for label, _lo, _hi in CONF_BINS}
    formats: dict[str, int] = {}
    for c in crossings:
        if not c.plate:
            continue
        for label, lo, hi in CONF_BINS:
            if lo <= c.conf < hi:
                bins[label] += 1
                break
        fmt = classify(c.plate)
        formats[fmt] = formats.get(fmt, 0) + 1
    return {
        "total": total,
        "no_plate": no_plate,
        "no_plate_pct": _pct(no_plate, total),
        "conf_bins": bins,
        "formats": _sorted_dict(formats),
    }


def m5_stays(repo, t0: float, t1: float, now: float) -> dict:
    """Метрика 5: длительность пребывания (закрытые визиты), occupancy."""
    visits = [v for v in repo.visits_between(t0, t1) if v.exit_ts is not None]
    durs = sorted(v.duration_s for v in visits if v.duration_s > 0)
    buckets = {label: 0 for label, _lo, _hi in STAY_BUCKETS}
    for d in durs:
        for label, lo, hi in STAY_BUCKETS:
            if lo <= d < hi:
                buckets[label] += 1
                break
    open_now = repo.open_visits()
    return {
        "closed": len(durs),
        "median_s": statistics.median(durs) if durs else 0.0,
        "mean_s": (sum(durs) / len(durs)) if durs else 0.0,
        "max_s": max(durs) if durs else 0.0,
        "buckets": buckets,
        "occupancy": len(open_now),
        "on_site": [{"plate": v.plate, "since": v.entry_ts,
                     "driver": ""} for v in open_now],
    }


def dwell(repo, t0: float, t1: float, now: float,
          plate: Optional[str] = None, top_n: int = 10,
          limit: int = 500) -> dict:
    """ФАЗА 7.4: пребывание (dwell) — полный срез KPP_VISITS.

    on_site (in-progress, end=null), per-vehicle (сумма/среднее/макс/
    кол-во), per-day (среднее время присутствия + кол-во), top по
    суммарному времени, список визитов (для таблицы/экспорта).
    Orphan-визиты (повторный entry по dwell_policy=last) не входят в
    агрегаты закрытых, но видны в списке (status='orphan').
    """
    visits = repo.visits_between(t0, t1)
    if plate:
        visits = [v for v in visits if v.plate == plate.strip().upper()]
    closed = [v for v in visits if v.status == "closed" and v.duration_s > 0]
    by_vehicle: dict[str, dict] = {}
    by_day: dict[str, dict] = {}
    for v in closed:
        s = by_vehicle.setdefault(v.plate, {
            "plate": v.plate, "visits": 0, "total_s": 0.0, "max_s": 0.0,
            "first": v.entry_ts, "last": v.entry_ts, "driver": ""})
        s["visits"] += 1
        s["total_s"] += v.duration_s
        s["max_s"] = max(s["max_s"], v.duration_s)
        s["first"] = min(s["first"], v.entry_ts)
        s["last"] = max(s["last"], v.entry_ts)
        car = repo.find_car(v.plate)
        if car and not s["driver"]:
            s["driver"] = car.driver or ""
        d = _day(v.entry_ts)
        day = by_day.setdefault(d, {"visits": 0, "total_s": 0.0})
        day["visits"] += 1
        day["total_s"] += v.duration_s
    for d in by_day.values():
        d["mean_s"] = (d.pop("total_s") / d["visits"]) if d["visits"] else 0.0
    on_site = []
    for v in repo.open_visits():
        if plate and v.plate != plate.strip().upper():
            continue
        if not (t0 <= v.entry_ts < t1):
            continue
        on_site.append({"plate": v.plate, "since": v.entry_ts,
                        "dur_s": max(0.0, now - v.entry_ts),
                        "source": v.source})
    top = sorted(by_vehicle.values(), key=lambda x: -x["total_s"])[:top_n]
    for s in top:
        s["mean_s"] = s["total_s"] / s["visits"] if s["visits"] else 0.0
    rows = []
    for v in sorted(visits, key=lambda x: x.entry_ts, reverse=True)[:limit]:
        rows.append({
            "plate": v.plate, "entry_ts": v.entry_ts, "exit_ts": v.exit_ts,
            "dur_s": (v.duration_s if v.exit_ts is not None else
                      max(0.0, now - v.entry_ts)),
            "entry_cp": v.entry_cp, "exit_cp": v.exit_cp,
            "source": v.source, "status": v.status,
            "in_progress": v.exit_ts is None})
    return {
        "t0": t0, "t1": t1, "now": now,
        "on_site": on_site,
        "closed": len(closed),
        "mean_s": (sum(v.duration_s for v in closed) / len(closed))
                  if closed else 0.0,
        "max_s": max((v.duration_s for v in closed), default=0.0),
        "orphan": sum(1 for v in visits if v.status == "orphan"),
        "by_vehicle": _sorted_dict(by_vehicle),
        "by_day": _sorted_dict(by_day),
        "top": top,
        "visits": rows,
    }


def m6_passes(repo, t0: float, t1: float, now: float) -> dict:
    """Метрика 6: гостевые пропуски KPP-YYYY-NNNN."""
    issued = used = active = expired_unused = 0
    visited_plates = {v.plate for v in repo.visits_between(t0 - 24 * 365 * 86400, t1)}
    for car in repo.all_cars():
        if not car.passport_no.startswith("KPP-"):
            continue
        if not (t0 <= car.created_ts < t1):
            continue
        issued += 1
        has_visit = car.plate in visited_plates
        used += 1 if has_visit else 0
        if car.valid_until and car.valid_until > now:
            active += 1
        elif not has_visit:
            expired_unused += 1
    return {"issued": issued, "used": used, "active": active,
            "expired_unused": expired_unused}


def m7_incidents(repo, t0: float, t1: float, top_n: int = 30) -> dict:
    """Метрика 7: инциденты (KPP_EVENTS, INCIDENT_KINDS)."""
    evs = repo.events_between(t0, t1, kinds=set(INCIDENT_KINDS))
    by_kind: dict[str, int] = {k: 0 for k in sorted(INCIDENT_KINDS)}
    by_day: dict[str, int] = {}
    for e in evs:
        by_kind[e.kind] = by_kind.get(e.kind, 0) + 1
        by_day[_day(e.ts)] = by_day.get(_day(e.ts), 0) + 1
    last = evs[-top_n:]
    return {
        "total": len(evs),
        "by_kind": by_kind,
        "by_day": _sorted_dict(by_day),
        "last": [{"ts": e.ts, "kind": e.kind, "cp": e.cp,
                  "actor": e.actor, "plate": e.plate,
                  "detail": e.detail[:200]} for e in last],
    }


def m8_di(repo, t0: float, t1: float, now: float, max_di: int = 4) -> dict:
    """Метрика 8: DI-диагностика (KPP_DI_EVENTS). Замыкания по входу/дням,
    сработки без проезда (подозрение на ложный датчик), «светофор» 24ч."""
    evs = repo.di_events_between(t0, t1)
    closes: dict[int, int] = {d: 0 for d in range(max_di)}
    by_day: dict[str, int] = {}
    last_edge: dict[int, float] = {}
    for e in evs:
        if e.di < 0 or e.di >= max_di:
            continue  # <0 — виртуальные входы камер (7.8), не физический DI
        if e.state == 1:
            closes[e.di] += 1
            by_day[_day(e.ts)] = by_day.get(_day(e.ts), 0) + 1
        last_edge[e.di] = max(last_edge.get(e.di, 0.0), e.ts)
    return {
        "closes_total": sum(closes.values()),
        "closes_by_di": closes,
        "closes_by_day": _sorted_dict(by_day),
        "traffic_light": {d: (d in last_edge and now - last_edge[d] <= 24 * 3600)
                          for d in range(max_di)},
        "last_edge_ts": last_edge,
    }


def m8_false_triggers(repo, t0: float, t1: float, max_di: int = 4,
                      window_s: float = 60.0) -> list[dict]:
    """Метрика 8б: замыкания DI без проезда в окне window_s (кандидаты на
    ложный датчик). crossings подставляются из analytics()."""
    evs = [e for e in repo.di_events_between(t0, t1)
           if e.state == 1 and 0 <= e.di < max_di]  # <0 — DI камер (7.8)
    return evs


def analytics(repo, t0: float, t1: float, cp: str | None = None,
              in_db: str | None = None, top_n: int = 10,
              now: float | None = None) -> dict:
    """Все метрики 1–8 одним вызовом (агрегаты для /api/analytics и UI).

    now: фиксированное «сейчас» (детерминированность тестов); по умолчанию
    time.time(). Фильтры cp/in_db применяются к метрикам потоков (1–4);
    метрики 5–8 считаются без этих фильтров (по площадям/системе).
    """
    import time as _time
    now = float(now if now is not None else _time.time())
    crossings = repo.query_crossings(t0, t1, cp=cp, in_db=in_db, limit=20000)
    out = {
        "t0": t0, "t1": t1, "cp": cp, "in_db": in_db, "generated_ts": now,
        "m1_flows": m1_flows(crossings),
        "m2_known_unknown": m2_known_unknown(crossings, top_n),
        "m3_top_plates": m3_top_plates(crossings, top_n),
        "m4_quality": m4_quality(crossings),
        "m5_stays": m5_stays(repo, t0, t1, now),
        "m5_dwell": dwell(repo, t0, t1, now, top_n=top_n),
        "m6_passes": m6_passes(repo, t0, t1, now),
        "m7_incidents": m7_incidents(repo, t0, t1),
        "m8_di": m8_di(repo, t0, t1, now),
    }
    # 8б: сработки без проезда (только DI-маппинг через crossings di-полей)
    window_s = 60.0
    di_triggers = []
    for e in m8_false_triggers(repo, t0, t1):
        matched = any(c.ts - window_s <= e.ts <= c.ts + window_s
                      for c in crossings if e.di in (c.di or []))
        if not matched:
            di_triggers.append({"ts": e.ts, "di": e.di})
    out["m8_di"]["false_triggers"] = di_triggers
    out["m8_di"]["false_triggers_n"] = len(di_triggers)
    return out

# -*- coding: utf-8 -*-
"""ФАЗА 7.4: dwell (пребывание) — unit.

Pairing-политики (dwell_policy last/ignore), exit без entry (stray/orphan,
не visit), overstay (одно событие на visit, порог 0 = выкл, идемпотентность),
агрегаты dwell() (точные числа), config-валидация dwell-секции.
"""
from kpp.analytics import dwell
from kpp.config_v3 import migrate_v2_to_v3, validate_config_v3
from kpp.db import INCIDENT_KINDS, InMemoryRepo
from kpp.events import CPCfg, EventEngine

T0 = 1_700_000_000.0


class Ticker:
    def __init__(self, t: float):
        self.t = t

    def __call__(self) -> float:
        return self.t


def _engine(repo=None, policy="last", overstay_s=480 * 60.0,
            on_overstay=None):
    tick = Ticker(T0)
    repo = repo if repo is not None else InMemoryRepo(tick)
    cfgs = {
        "entry": CPCfg(name="entry", kind="entry", open_relay=1,
                       close_relay=0, di_before=0, di_after=1,
                       auto_open=True),
        "exit": CPCfg(name="exit", kind="exit", open_relay=2,
                      close_relay=3, di_before=2, di_after=3,
                      auto_open=True),
    }
    eng = EventEngine(repo, cfgs, clock=tick,
                      dwell_overstay_s=overstay_s, dwell_policy=policy,
                      on_overstay=on_overstay)
    eng._tickref = tick  # тесты двигают «сейчас» (ts событий в repo)
    return eng


def _now(eng, t: float):
    eng._tickref.t = t


def _edge(eng, cp, role, now, plate="A123BB196", open_gate=True):
    _now(eng, now)
    st = eng._st[cp]
    st["pending_plate"] = plate
    st["actor"] = "auto"
    st["last_captured"] = None
    if role == "after" and open_gate:
        # в живом потоке шлагбаум открыт между датчиками (auto_opened);
        # здесь симулируем (di_after-проход только в state=open)
        st["state"] = "open"
        st["open_ts"] = now
    return (eng.di_before(cp, now=now) if role == "before"
            else eng.di_after(cp, now=now))


def _pass_entry(eng, now, plate="A123BB196"):
    _edge(eng, "entry", "before", now, plate)
    return _edge(eng, "entry", "after", now, plate)


def _pass_exit(eng, now, plate="A123BB196", open_gate=True):
    _edge(eng, "exit", "before", now, plate)
    return _edge(eng, "exit", "after", now, plate, open_gate=open_gate)


def _kinds(repo):
    return [e.kind for e in repo._events]


# ------------------------------------------------------------------ pairing
def test_entry_exit_pairing_basic():
    repo = InMemoryRepo()
    eng = _engine(repo)
    assert _pass_entry(eng, T0) == "passed"
    v = repo.find_open_visit("A123BB196")
    assert v is not None and v.status == "open"
    assert _pass_exit(eng, T0 + 3600) == "passed"
    assert repo.find_open_visit("A123BB196") is None
    vs = repo.visits_between(0, T0 + 1e9)
    assert len(vs) == 1 and vs[0].status == "closed"
    assert vs[0].duration_s == 3600.0


def test_repeat_entry_policy_last():
    repo = InMemoryRepo()
    eng = _engine(repo, policy="last")
    _pass_entry(eng, T0)
    v1 = repo.find_open_visit("A123BB196")
    _pass_entry(eng, T0 + 100)  # повторный въезд без exit
    # старое → orphan, новое — open
    opens = repo.open_visits()
    assert len(opens) == 1
    assert opens[0].id != v1.id
    orphans = [v for v in repo.visits_between(0, T0 + 1e9)
               if v.status == "orphan"]
    assert len(orphans) == 1 and orphans[0].id == v1.id
    assert "repeat_entry_replaced" in _kinds(repo)
    # exit закрывает НОВЫЙ визит
    _pass_exit(eng, T0 + 200)
    closed = [v for v in repo.visits_between(0, T0 + 1e9)
              if v.status == "closed"]
    assert len(closed) == 1 and closed[0].id == opens[0].id
    assert closed[0].duration_s == 100.0


def test_repeat_entry_policy_ignore():
    repo = InMemoryRepo()
    eng = _engine(repo, policy="ignore")
    _pass_entry(eng, T0)
    v1 = repo.find_open_visit("A123BB196")
    _pass_entry(eng, T0 + 100)  # повторный — новый visit НЕ создаётся
    opens = repo.open_visits()
    assert len(opens) == 1 and opens[0].id == v1.id
    assert "repeat_entry_ignored" in _kinds(repo)
    # exit закрывает ПЕРВЫЙ (первоначальный) визит
    _pass_exit(eng, T0 + 500)
    closed = [v for v in repo.visits_between(0, T0 + 1e9)
              if v.status == "closed"]
    assert len(closed) == 1 and closed[0].id == v1.id
    assert closed[0].duration_s == 500.0


def test_exit_without_entry_is_not_visit():
    repo = InMemoryRepo()
    eng = _engine(repo)
    # выезд без заезда: шлагбаум закрыт (open_gate=False) → stray-ветка,
    # visit НЕ создаётся
    assert _pass_exit(eng, T0, open_gate=False) == "stray"
    assert repo.open_visits() == []
    assert repo.visits_between(0, T0 + 1e9) == []
    assert "stray_after" in _kinds(repo) or "orphan_exit" in _kinds(repo)


def test_revisits_are_new_rows():
    repo = InMemoryRepo()
    eng = _engine(repo)
    _pass_entry(eng, T0)
    _pass_exit(eng, T0 + 100)
    _pass_entry(eng, T0 + 1000)   # ревизит — новая строка
    _pass_exit(eng, T0 + 1300)
    vs = [v for v in repo.visits_between(0, T0 + 1e9) if v.status == "closed"]
    assert len(vs) == 2
    assert [v.duration_s for v in vs] == [100.0, 300.0]


# ------------------------------------------------------------------ overstay
def test_overstay_fires_once_per_visit():
    eng = _engine(None, overstay_s=60.0)
    repo = eng.repo
    _pass_entry(eng, T0)
    v = repo.open_visits()[0]
    # до порога — нет
    _now(eng, T0 + 30)
    assert eng.tick(now=T0 + 30) == []
    # за порогом — ровно одно событие (на последующих тиках — тишина)
    _now(eng, T0 + 61)
    assert eng.tick(now=T0 + 61) == ["overstay"]
    _now(eng, T0 + 120)
    assert eng.tick(now=T0 + 120) == []
    _now(eng, T0 + 3600)
    assert eng.tick(now=T0 + 3600) == []
    evs = [e for e in repo._events if e.kind == "overstay"]
    assert len(evs) == 1
    e = evs[0]
    assert e.plate == "A123BB196" and e.cp == "entry"
    assert f"visit#{v.id}" in e.detail and "на территории 1 мин" in e.detail
    # событие живёт в инцидентных видах (m7)
    assert "overstay" in INCIDENT_KINDS


def test_overstay_disabled_when_zero():
    eng = _engine(None, overstay_s=0.0)
    repo = eng.repo
    _pass_entry(eng, T0)
    _now(eng, T0 + 10 * 3600)
    assert eng.tick(now=T0 + 10 * 3600) == []
    assert [e for e in repo._events if e.kind == "overstay"] == []


def test_overstay_hot_reconfigure_and_hook():
    repo = InMemoryRepo()
    calls = []
    eng = _engine(None, overstay_s=0.0,
                  on_overstay=lambda v, m: calls.append((v.plate, m)))
    repo = eng.repo
    _pass_entry(eng, T0)
    _now(eng, T0 + 3600)
    assert eng.tick(now=T0 + 3600) == []   # выкл
    # hot-пересчёт порога: 60 с — сработает на следующем тике, хук вызван
    eng.set_dwell(overstay_s=60.0)
    _now(eng, T0 + 3700)
    fired = eng.tick(now=T0 + 3700)
    assert fired == ["overstay"]
    assert len(calls) == 1 and calls[0][0] == "A123BB196"
    # хук с ошибкой не роняет движок
    def bad(v, m):
        raise RuntimeError("webhook down")
    eng.on_overstay = bad
    _pass_exit(eng, T0 + 3800)
    _pass_entry(eng, T0 + 4000, plate="B456GG196")
    _now(eng, T0 + 4061)
    assert eng.tick(now=T0 + 4061) == ["overstay"]


def test_overstay_idempotent_across_restart():
    """Событие уже в KPP_EVENTS → новый движок (рестарт) не спамит."""
    eng = _engine(None, overstay_s=60.0)
    repo = eng.repo
    _pass_entry(eng, T0)
    _now(eng, T0 + 61)
    assert eng.tick(now=T0 + 61) == ["overstay"]
    # «рестарт»: новый EventEngine на том же repo
    eng2 = _engine(repo, overstay_s=60.0)
    _now(eng2, T0 + 7200)
    assert eng2.tick(now=T0 + 7200) == []
    assert len([e for e in repo._events if e.kind == "overstay"]) == 1


# ------------------------------------------------------------------ агрегаты
def _seed_visits(repo):
    repo.upsert_car("A123BB196", driver="Иванов", allowed=True)
    # два закрытых визита (день 1), один closed (день 2), один open (сейчас)
    v1 = repo.open_visit("A123BB196", 1, "auto", T0, "entry")
    repo.close_visit("A123BB196", T0 + 3600, "exit")       # 1 ч
    v2 = repo.open_visit("A123BB196", 1, "auto", T0 + 300, "entry")
    repo.close_visit("A123BB196", T0 + 300 + 1800, "exit")   # 30 мин
    repo.open_visit("B777OO196", None, "auto", T0 + 86400, "entry")
    repo.close_visit("B777OO196", T0 + 86400 + 1200, "exit")  # 20 мин
    repo.open_visit("C999XX196", None, "auto", T0 + 100000, "entry")
    return v1, v2


def test_dwell_aggregates_exact():
    repo = InMemoryRepo()
    _seed_visits(repo)
    now = T0 + 200000
    d = dwell(repo, 0, now, now)
    assert d["closed"] == 3
    # среднее/макс по закрытым: (3600 + 1800 + 1200) / 3
    assert abs(d["mean_s"] - (3600 + 1800 + 1200) / 3) < 1e-9
    assert d["max_s"] == 3600.0
    # on_site: один in-progress, время — до now
    assert len(d["on_site"]) == 1
    assert d["on_site"][0]["plate"] == "C999XX196"
    assert abs(d["on_site"][0]["dur_s"] - (now - (T0 + 100000))) < 1e-9
    # per-vehicle: A123BB196 — 2 визита, сумма 5400, макс 3600, водитель
    av = d["by_vehicle"]["A123BB196"]
    assert av["visits"] == 2 and abs(av["total_s"] - 5400.0) < 1e-9
    assert av["max_s"] == 3600.0 and av["driver"] == "Иванов"
    # top по суммарному: A123BB196 впереди
    assert d["top"][0]["plate"] == "A123BB196"
    assert abs(d["top"][0]["mean_s"] - 2700.0) < 1e-9
    # by_day: два дня с визитами (день0: 2 визита, день1: 1)
    assert len(d["by_day"]) == 2
    day0 = d["by_day"][sorted(d["by_day"])[0]]
    assert day0["visits"] == 2 and abs(day0["mean_s"] - 2700.0) < 1e-9
    # список визитов: 4 (3 closed + 1 open), open — in_progress
    assert len(d["visits"]) == 4
    open_row = [v for v in d["visits"] if v["in_progress"]]
    assert len(open_row) == 1 and open_row[0]["status"] == "open"


def test_dwell_plate_filter():
    repo = InMemoryRepo()
    _seed_visits(repo)
    now = T0 + 200000
    d = dwell(repo, 0, now, now, plate="b777oo196")
    assert d["closed"] == 1
    assert d["by_vehicle"]["B777OO196"]["visits"] == 1
    assert len(d["on_site"]) == 0
    assert all(v["plate"] == "B777OO196" for v in d["visits"])


def test_dwell_orphan_not_in_closed():
    repo = InMemoryRepo()
    v = repo.open_visit("A123BB196", None, "auto", T0, "entry")
    repo.abandon_open_visit("A123BB196", note="повторный въезд")
    assert v.status == "orphan"
    d = dwell(repo, 0, T0 + 10, T0 + 10)
    assert d["closed"] == 0
    assert d["orphan"] == 1
    assert repo.open_visits() == []


# ------------------------------------------------------------------ config
def _v3():
    return migrate_v2_to_v3({
        "schema": 2, "dry_run": True, "ui": {"port": 8090, "user": "u",
                                             "pass": "p-12345678"},
        "repo": {"backend": "memory"},
        "modbus": {"enabled": False, "host": "127.0.0.1", "port": 502,
                   "unit": 1, "poll_s": 1.0, "pulse_ms": 1000,
                   "di_count": 4},
        "checkpoints": {"entry": {"kind": "entry", "open_relay": 1,
                                  "close_relay": 0, "di_before": 0,
                                  "di_after": 1}},
        "cameras": {},
    })


def test_config_v3_dwell_defaults_and_validation():
    cfg = _v3()
    assert cfg["dwell"] == {"overstay_minutes": 480, "policy": "last"}
    ok, errs = validate_config_v3(cfg)
    assert ok, errs
    cfg["dwell"]["overstay_minutes"] = 0        # 0 = выкл — допустимо
    ok, errs = validate_config_v3(cfg)
    assert ok, errs
    cfg["dwell"]["overstay_minutes"] = -5
    ok, errs = validate_config_v3(cfg)
    assert not ok and any("overstay_minutes" in e for e in errs)
    cfg["dwell"]["overstay_minutes"] = 480
    cfg["dwell"]["policy"] = "always"
    ok, errs = validate_config_v3(cfg)
    assert not ok and any("policy" in e for e in errs)
    # идемпотентность миграции
    assert migrate_v2_to_v3(cfg)["dwell"]["policy"] == "last" or \
        migrate_v2_to_v3(cfg)["dwell"] == cfg["dwell"]

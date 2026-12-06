# -*- coding: utf-8 -*-
"""ФАЗА 4: mock-сценарии 1–11 (test-strategy.md, слой B).

In-process, без сети/живых систем: FakeModbus + DISimulator + LPRInjector
+ DIPoller (poll_once) + RelayManager (dry/live) + ShadowMonitor (гейт
crossings_source, внешности подменены).

DI-физика: close() — замыкание (0→1, срабатывание), open() — размыкание.
poll_once() — один цикл DIPoller'а (edge 0→1 → engine.di_before/di_after).
"""
import pytest

from kpp.db import InMemoryRepo
from kpp.events import CPCfg, EventEngine
from kpp.main import DIPoller
from kpp.plate import make_result
from kpp.relay import RelayManager
from kpp.shadow import ShadowMonitor
from kpp.config_schema import validate_config
from tests.conftest import Clock
from tests.fakes import DISimulator, FakeModbus, LPRInjector

PLATE = "A123BB196"


def _entry_cfg(**kw):
    base = dict(name="entry", kind="entry", open_relay=1, close_relay=0,
                di_before=0, di_after=1, max_open_s=120, dedupe_s=2,
                capture_ttl_s=30, auto_open=True)
    base.update(kw)
    return CPCfg(**base)


def _exit_cfg(**kw):
    base = dict(name="exit", kind="exit", open_relay=2, close_relay=3,
                di_before=2, di_after=3, max_open_s=120, dedupe_s=2,
                capture_ttl_s=30, auto_open=True)
    base.update(kw)
    return CPCfg(**base)


def _env(cfgs, dry_run=True, crossings_source="di", pulse_ms=0):
    """Полная связка: clock/repo/engine/relay/fake-modbus/dipoller/sim/lpr."""
    clock = Clock()
    repo = InMemoryRepo(clock)
    repo.upsert_car(PLATE, driver="Иванов И.И.", allowed=True)
    fake = FakeModbus()
    engine = EventEngine(repo, cfgs, clock=clock,
                         on_action=None,
                         crossings_source=crossings_source)
    relay = RelayManager(device=fake, dry_run=dry_run,
                         allowed_coils={0, 1, 2, 3},
                         on_audit=lambda a, cp, pl, d: repo.add_event(
                             "relay", cp=cp, actor=a, plate=pl, detail=d),
                         pulse_ms=pulse_ms)
    # как в kpp.main.build: open/close → relay, alarm → KPP_EVENTS
    def on_action(a):
        if a.kind in ("open", "close"):
            relay.command(a.relay, a.on, actor=a.actor, cp=a.cp,
                          plate=a.plate, reason=a.reason)
        elif a.kind == "alarm":
            repo.add_event("alarm", cp=a.cp, actor=a.actor, plate=a.plate,
                           detail=a.reason)
    engine.on_action = on_action
    dip = DIPoller(fake, cfgs, engine, poll_s=1.0)
    sim = DISimulator(fake, clock, repo=repo)
    lpr = LPRInjector()
    return dict(clock=clock, repo=repo, engine=engine, relay=relay,
                fake=fake, dip=dip, sim=sim, lpr=lpr)


def fire(e, cp, role, t):
    """Замыкание датчика + цикл опроса (edge 0→1)."""
    e["sim"].close(cp, role, t)
    e["dip"].poll_once()


def release(e, cp, role, t):
    """Размыкание датчика + цикл опроса (1→0 → KPP_DI_EVENTS)."""
    e["sim"].open(cp, role, t)
    e["dip"].poll_once()


def kinds(repo):
    return [ev.kind for ev in repo._events]


# ---------------------------------------------------------------------------
# 1. полный заезд через DI
def test_01_full_entry_di():
    e = _env({"entry": _entry_cfg()}, dry_run=False, crossings_source="di", pulse_ms=1)
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    fire(e, "entry", "before", clock.t)          # DI0 0→1 → capturing
    assert eng.status()["entry"]["state"] == "capturing"
    e["lpr"].inject(PLATE, 0.97)
    assert eng.plate_result("entry", e["lpr"].recognize(clock.t)) == "auto_opened"
    assert eng.status()["entry"]["state"] == "open"
    release(e, "entry", "before", clock.t + 5)
    clock.advance(15)
    fire(e, "entry", "after", clock.t)           # DI1 0→1 → подтверждение
    assert eng.status()["entry"]["state"] == "idle"     # закрылся
    rows = repo.query_crossings(clock.t - 100, clock.t + 100)
    assert len(rows) == 1
    assert rows[0].source == "di:entry" and rows[0].di == [0, 1]
    assert rows[0].plate == PLATE and rows[0].in_db is True
    # реле: open R1 и close R0 — pulse ON→OFF
    assert e["fake"].coils_written(1) == [True, False]
    assert e["fake"].coils_written(0) == [True, False]
    vs = repo.open_visits()                      # въезд открыл визит (закроет выезд)
    assert len(vs) == 1 and vs[0].plate == PLATE and vs[0].status == "open"
    k = kinds(repo)
    for want in ("di_before", "auto_open", "passed_entry"):
        assert want in k, want


# ---------------------------------------------------------------------------
# 2. полный выезд + orphan-ветка
def test_02_full_exit_di():
    e = _env({"exit": _exit_cfg()}, dry_run=False, crossings_source="di", pulse_ms=1)
    repo, clock, eng = e["repo"], e["clock"], e["engine"]
    repo.open_visit(PLATE, 1, source="тест", entry_ts=clock.t,
                    entry_cp="entry")
    fire(e, "exit", "before", clock.t)           # DI2 0→1
    assert eng.status()["exit"]["state"] == "capturing"
    e["lpr"].inject(PLATE, 0.95)
    assert eng.plate_result("exit", e["lpr"].recognize(clock.t)) == "auto_opened"
    clock.advance(15)
    fire(e, "exit", "after", clock.t)            # DI3 0→1
    rows = repo.query_crossings(clock.t - 100, clock.t + 100)
    assert len(rows) == 1 and rows[0].source == "di:exit" and rows[0].di == [2, 3]
    assert repo.find_open_visit(PLATE) is None   # visit закрыт
    assert e["fake"].coils_written(2) == [True, False]


def test_02b_orphan_exit_alarm():
    e = _env({"exit": _exit_cfg(exit_without_entry="alarm")},
             crossings_source="di")
    repo, clock, eng = e["repo"], e["clock"], e["engine"]
    # выезд БЕЗ въезда: датчик → оператор открыл с номером → подтверждение
    fire(e, "exit", "before", clock.t)
    eng.manual_open("exit", "оператор", plate=PLATE)
    clock.advance(10)
    fire(e, "exit", "after", clock.t)
    assert "orphan_exit" in kinds(repo)
    rows = repo.query_crossings(clock.t - 200, clock.t + 200)
    assert len(rows) == 1 and rows[0].source == "di:exit"
    assert rows[0].in_db is True and rows[0].plate == PLATE


def test_02c_exit_without_entry_auto_reject():
    e = _env({"exit": _exit_cfg(exit_without_entry="alarm")},
             crossings_source="di")
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    fire(e, "exit", "before", clock.t)
    e["lpr"].inject(PLATE, 0.95)
    r = eng.plate_result("exit", e["lpr"].recognize(clock.t))
    assert r == "exit_without_entry"
    assert eng.status()["exit"]["state"] == "idle"   # НЕ открыли (fail-closed)
    assert "alarm" in kinds(repo)


# ---------------------------------------------------------------------------
# 3. двойное срабатывание (dedupe)
def test_03_dedupe():
    e = _env({"entry": _entry_cfg(dedupe_s=2)}, crossings_source="di")
    clock, eng = e["clock"], e["engine"]
    fire(e, "entry", "before", clock.t)
    assert eng.status()["entry"]["state"] == "capturing"
    clock.advance(0.5)                            # < dedupe_s
    release(e, "entry", "before", clock.t)
    fire(e, "entry", "before", clock.t)           # повторный edge в окне
    assert eng.di_before("entry") == "deduped"    # (двойной вызов)
    assert eng.status()["entry"]["state"] == "capturing"  # не сбросился
    clock.advance(10)
    assert eng.di_before("entry") != "deduped"    # после окна — работает


# ---------------------------------------------------------------------------
# 4. watchdog: after не пришёл
def test_04_watchdog():
    e = _env({"entry": _entry_cfg(max_open_s=30)}, dry_run=False, pulse_ms=1, crossings_source="di")
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    fire(e, "entry", "before", clock.t)
    e["lpr"].inject(PLATE, 0.97)
    assert eng.plate_result("entry", e["lpr"].recognize(clock.t)) == "auto_opened"
    clock.advance(35)                             # > max_open_s, after не было
    assert "watchdog_open_timeout" in eng.tick()
    assert eng.status()["entry"]["state"] == "idle"
    assert "watchdog_open_timeout" in kinds(repo)
    assert repo.query_crossings(clock.t - 200, clock.t + 200) == []  # не подтверждён
    assert e["fake"].coils_written(0) == [True, False]   # автозакрытие → close R0


# ---------------------------------------------------------------------------
# 5. second_before при открытом
def test_05_second_before_ignore():
    e = _env({"entry": _entry_cfg(second_before="ignore")})
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    eng.manual_open("entry", "оператор")
    clock.advance(10)
    fire(e, "entry", "before", clock.t)
    assert eng.status()["entry"]["state"] == "open"   # повторного open нет
    assert "alarm" not in kinds(repo)


def test_05b_second_before_alarm():
    e = _env({"entry": _entry_cfg(second_before="alarm")})
    e["engine"].manual_open("entry", "оператор")
    e["clock"].advance(10)
    fire(e, "entry", "before", e["clock"].t)
    assert e["engine"].status()["entry"]["state"] == "open"
    assert "alarm" in kinds(e["repo"])


# ---------------------------------------------------------------------------
# 6. stray_after при закрытом
def test_06_stray_after():
    for flag, has_alarm in (("alarm", True), ("log", False), ("ignore", False)):
        e = _env({"entry": _entry_cfg(stray_after=flag)})
        fire(e, "entry", "after", e["clock"].t)
        k = kinds(e["repo"])
        assert ("alarm" in k) is has_alarm, flag
        if flag == "ignore":
            assert "stray_after" not in k
        else:
            assert "stray_after" in k
        assert e["engine"].status()["entry"]["state"] == "idle"


# ---------------------------------------------------------------------------
# 7. нет номера → fail-closed
def test_07_no_plate():
    e = _env({"entry": _entry_cfg(entry_no_plate="alarm")})
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    fire(e, "entry", "before", clock.t)
    assert eng.plate_result("entry", None) == "no_plate"
    assert eng.status()["entry"]["state"] == "idle"
    assert e["fake"].coils_written(1) == []           # шлагбаум НЕ открылся
    assert "alarm" in kinds(repo)


# ---------------------------------------------------------------------------
# 8. cooldown
def test_08_cooldown():
    e = _env({"entry": _entry_cfg(cooldown_s=20)})
    clock, eng = e["clock"], e["engine"]
    fire(e, "entry", "before", clock.t)
    e["lpr"].inject(PLATE, 0.97)
    assert eng.plate_result("entry", e["lpr"].recognize(clock.t)) == "auto_opened"
    release(e, "entry", "before", clock.t + 1)
    clock.advance(5)                                  # в cooldown (20 s)
    assert eng.di_before("entry") == "cooldown"       # edge игнорится
    clock.advance(20)                                 # cooldown открыт истёк
    fire(e, "entry", "after", clock.t)                # подтверждение → close
    clock.advance(25)                                 # cooldown после close истёк
    fire(e, "entry", "before", clock.t)
    assert eng.status()["entry"]["state"] == "capturing"  # работает


# ---------------------------------------------------------------------------
# 9. relay dry vs live (fake)
def test_09_relay_dry():
    e = _env({"entry": _entry_cfg()}, dry_run=True)
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    fire(e, "entry", "before", clock.t)
    e["lpr"].inject(PLATE, 0.97)
    assert eng.plate_result("entry", e["lpr"].recognize(clock.t)) == "auto_opened"
    assert e["fake"].coil_log == []                   # FC5-журнал пуст
    assert "relay" in kinds(repo)                     # но audit заполнен
    assert any("DRY-RUN" in (ev.detail or "") for ev in repo._events
               if ev.kind == "relay")


def test_09b_relay_live():
    e = _env({"entry": _entry_cfg()}, dry_run=False, pulse_ms=1)
    clock, eng = e["clock"], e["engine"]
    fire(e, "entry", "before", clock.t)
    e["lpr"].inject(PLATE, 0.97)
    assert eng.plate_result("entry", e["lpr"].recognize(clock.t)) == "auto_opened"
    assert e["fake"].coils_written(1) == [True, False]  # pulse ON→OFF на R1


# ---------------------------------------------------------------------------
# 10. hot-reload конфига
def test_10_config_hot_reload():
    e = _env({"entry": _entry_cfg(max_open_s=120, dedupe_s=2)})
    clock, eng = e["clock"], e["engine"]
    eng.manual_open("entry", "оператор")
    assert eng.status()["entry"]["state"] == "open"
    # max_open_s: 120 → 5 — новое поведение БЕЗ сброса состояния
    eng.reload_cfgs({"entry": _entry_cfg(max_open_s=5, dedupe_s=1)})
    assert eng.status()["entry"]["state"] == "open"
    clock.advance(6)
    assert "watchdog_open_timeout" in eng.tick()
    # невалидный (hands-off di=4) → отклонён валидатором до reload
    bad = {"schema": 2, "checkpoints": {"entry": {
        "kind": "entry", "open_relay": 1, "close_relay": 0,
        "di_before": 4, "di_after": 1}}}
    ok, errs = validate_config(bad)
    assert not ok and any("di_before" in x for x in errs)
    assert eng.cfgs["entry"].di_before == 0            # движок не тронут


# ---------------------------------------------------------------------------
# 11. crossings_source: кто пишет KPP_CROSSINGS
def _shadow(monkeypatch, tmp_path, repo, clock, source):
    monkeypatch.setattr("kpp.shadow.ModbusDevice",
                        lambda host, port, unit=1: FakeModbus())
    mon = ShadowMonitor("127.0.0.1", 502, 1, {"entry": object()}, str(tmp_path),
                        repo=repo, clock=clock, crossings_source=source,
                        log=lambda *a: None)
    mon._motion = lambda name: True
    mon._lpr = lambda path: {"plate": PLATE, "conf": 0.9,
                             "candidates": [{"plate": PLATE, "conf": 0.9}],
                             "plateimg": "crop.jpg"}
    mon._snap = lambda tag: {"entry": "/tmp/f.jpg"}
    return mon


def test_11_shadow_source_shadow(monkeypatch, tmp_path):
    clock = Clock()
    repo = InMemoryRepo(clock)
    mon = _shadow(monkeypatch, tmp_path, repo, clock, "shadow")
    mon._check_crossings([0, 0, 0, 0, 0, 0, 0, 0])
    rows = repo.query_crossings(clock.t - 10, clock.t + 10)
    assert len(rows) == 1 and rows[0].source == "camera-motion"


def test_11b_shadow_source_di_no_write(monkeypatch, tmp_path):
    clock = Clock()
    repo = InMemoryRepo(clock)
    mon = _shadow(monkeypatch, tmp_path, repo, clock, "di")
    mon._check_crossings([0, 0, 0, 0, 0, 0, 0, 0])
    assert repo.query_crossings(clock.t - 10, clock.t + 10) == []
    p = tmp_path / "events.jsonl"
    assert p.exists() and "motion_lpr" in p.read_text()  # audit остался


def test_11c_both_no_duplicates():
    """both: DI-контур пишет; строк без дублей (cp+ts уникальны)."""
    e = _env({"entry": _entry_cfg()}, crossings_source="both")
    clock, eng, repo = e["clock"], e["engine"], e["repo"]
    eng.set_capture_snaps("entry", "f.jpg", "p.jpg")
    eng.manual_open("entry", "тест", plate=PLATE)
    clock.advance(10)
    eng.di_after("entry")
    rows = repo.query_crossings(clock.t - 100, clock.t + 100)
    assert len(rows) == 1 and rows[0].source == "di:entry"
    keys = [(c.cp, int(c.ts)) for c in rows]
    assert len(keys) == len(set(keys))

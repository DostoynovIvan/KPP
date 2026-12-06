# -*- coding: utf-8 -*-
"""ФАЗА 4: unit по новым флагам CPCfg (design §3).

stray_after / second_before / exit_without_entry / entry_no_plate /
open_on / cooldown_s + crossings_source (кто пишет KPP_CROSSINGS).
Без I/O: FakeClock (Clock из conftest) + InMemoryRepo.
"""
from kpp.db import InMemoryRepo
from kpp.events import CPCfg, EventEngine
from kpp.plate import make_result
from tests.conftest import Clock


def _cfg(**kw):
    base = dict(name="entry", kind="entry", open_relay=1, close_relay=0,
                di_before=0, di_after=1, max_open_s=120, dedupe_s=2,
                capture_ttl_s=30)
    base.update(kw)
    return CPCfg(**base)


def _exit_cfg(**kw):
    base = dict(name="exit", kind="exit", open_relay=2, close_relay=3,
                di_before=2, di_after=3, max_open_s=120, dedupe_s=2,
                capture_ttl_s=30)
    base.update(kw)
    return CPCfg(**base)


def _env(cfgs, auto_open=False, crossings_source="shadow"):
    clock = Clock()
    repo = InMemoryRepo(clock)
    actions = []
    engine = EventEngine(repo, cfgs, clock=clock, auto_open=auto_open,
                         on_action=lambda a: actions.append(a),
                         crossings_source=crossings_source)
    return clock, repo, engine, actions


def _events_kinds(repo):
    return [e.kind for e in repo._events]


# ---------------------------------------------------------------- stray_after
def test_stray_after_alarm_default():
    clock, repo, eng, acts = _env({"entry": _cfg()})
    r = eng.di_after("entry", clock.t + 10)
    assert r == "stray"
    assert [a.kind for a in acts] == ["alarm"]
    assert "stray_after" in _events_kinds(repo)


def test_stray_after_log_only():
    clock, repo, eng, acts = _env({"entry": _cfg(stray_after="log")})
    r = eng.di_after("entry", clock.t + 10)
    assert r == "stray"
    assert [a.kind for a in acts] == []          # тревоги нет
    assert "stray_after" in _events_kinds(repo)  # но событие — есть


def test_stray_after_ignore():
    clock, repo, eng, acts = _env({"entry": _cfg(stray_after="ignore")})
    r = eng.di_after("entry", clock.t + 10)
    assert r == "stray"
    assert [a.kind for a in acts] == []
    assert "stray_after" not in _events_kinds(repo)  # тишина полная


# ----------------------------------------------------------- second_before
def test_second_before_ignore_default():
    clock, repo, eng, acts = _env({"entry": _cfg()})
    eng.manual_open("entry", "оператор")
    clock.advance(10)
    r = eng.di_before("entry")
    assert r == "ignored_open"
    assert [a.kind for a in acts] == ["open"]      # без повторного open и без alarm
    assert "second_before_while_open" not in _events_kinds(repo)


def test_second_before_alarm():
    clock, repo, eng, acts = _env({"entry": _cfg(second_before="alarm")})
    eng.manual_open("entry", "оператор")
    clock.advance(10)
    r = eng.di_before("entry")
    assert r == "ignored_open"
    assert [a.kind for a in acts] == ["open", "alarm"]
    assert "second_before_while_open" in _events_kinds(repo)


# -------------------------------------------------------- exit_without_entry
def test_exit_without_entry_alarm():
    cfgs = {"exit": _exit_cfg()}
    clock, repo, eng, acts = _env(cfgs, auto_open=True)
    repo.upsert_car("B777AA196", allowed=True)
    eng.di_before("exit")
    r = eng.plate_result("exit", make_result("B777AA196", 0.9))
    assert r == "exit_without_entry"
    assert eng.status()["exit"]["state"] == "idle"   # НЕ открыли (fail-closed)
    assert [a.kind for a in acts] == ["alarm"]


def test_exit_without_entry_log_only():
    cfgs = {"exit": _exit_cfg(exit_without_entry="log")}
    clock, repo, eng, acts = _env(cfgs, auto_open=True)
    repo.upsert_car("B777AA196", allowed=True)
    eng.di_before("exit")
    r = eng.plate_result("exit", make_result("B777AA196", 0.9))
    assert r == "exit_without_entry"
    assert [a.kind for a in acts] == []
    assert "exit_without_entry" in _events_kinds(repo)


# ------------------------------------------------------------- entry_no_plate
def test_entry_no_plate_log_default():
    clock, repo, eng, acts = _env({"entry": _cfg()}, auto_open=True)
    eng.di_before("entry")
    r = eng.plate_result("entry", None)
    assert r == "no_plate"
    assert [a.kind for a in acts] == []
    assert eng.status()["entry"]["state"] == "idle"   # fail-closed: не открыли


def test_entry_no_plate_alarm():
    clock, repo, eng, acts = _env({"entry": _cfg(entry_no_plate="alarm")},
                                  auto_open=True)
    eng.di_before("entry")
    r = eng.plate_result("entry", None)
    assert r == "no_plate"
    assert [a.kind for a in acts] == ["alarm"]


def test_entry_no_plate_unusable():
    clock, repo, eng, acts = _env({"entry": _cfg(entry_no_plate="alarm")},
                                  auto_open=True)
    eng.di_before("entry")
    r = eng.plate_result("entry", make_result("???", 0.05))
    assert r == "no_plate"
    assert [a.kind for a in acts] == ["alarm"]


# ------------------------------------------------------------------ open_on
def test_open_on_manual_blocks_auto():
    clock, repo, eng, acts = _env({"entry": _cfg(open_on="manual")},
                                  auto_open=True)
    repo.upsert_car("A123BB196", allowed=True)
    eng.di_before("entry")
    r = eng.plate_result("entry", make_result("A123BB196", 0.99))
    assert r == "captured_manual"
    assert eng.status()["entry"]["state"] == "idle"   # не открыли
    assert [a.kind for a in acts] == []


def test_open_on_plate_allows_auto():
    clock, repo, eng, acts = _env({"entry": _cfg(open_on="plate")},
                                  auto_open=True)
    repo.upsert_car("A123BB196", allowed=True)
    eng.di_before("entry")
    r = eng.plate_result("entry", make_result("A123BB196", 0.99))
    assert r == "auto_opened"
    assert eng.status()["entry"]["state"] == "open"


# ------------------------------------------------------------------ cooldown
def test_cooldown_after_open_blocks_before():
    clock, repo, eng, acts = _env({"entry": _cfg(cooldown_s=30)}, auto_open=True)
    eng.manual_open("entry", "оператор")
    clock.advance(5)                     # в cooldown (30 s)
    r = eng.di_before("entry")
    assert r == "cooldown"
    assert eng.status()["entry"]["state"] == "open"   # состояние не тронуто
    assert "cooldown" in _events_kinds(repo)


def test_cooldown_after_close_blocks_edges():
    clock, repo, eng, acts = _env({"entry": _cfg(cooldown_s=30)}, auto_open=True)
    repo.upsert_car("A123BB196", allowed=True)
    eng.manual_open("entry", "оператор")
    clock.advance(40)
    eng.di_after("entry")                # проход, close, cooldown 30 s
    clock.advance(5)
    assert eng.di_before("entry") == "cooldown"
    assert eng.di_after("entry") == "cooldown"


def test_cooldown_elapsed_edges_pass():
    clock, repo, eng, acts = _env({"entry": _cfg(cooldown_s=5)}, auto_open=True)
    eng.manual_open("entry", "оператор")
    clock.advance(10)
    eng.di_after("entry")                # close + cooldown 5 s
    clock.advance(6)
    assert eng.di_before("entry") == "capturing"


# ----------------------------------------------------------- crossings_source
def _entry_flow(engine, repo, clock):
    repo.upsert_car("A123BB196", allowed=True)
    engine.manual_open("entry", "тест", plate="A123BB196")
    clock.advance(10)
    return engine.di_after("entry")


def test_crossings_shadow_default_no_row():
    clock, repo, eng, acts = _env({"entry": _cfg()}, auto_open=True,
                                  crossings_source="shadow")
    _entry_flow(eng, repo, clock)
    assert repo.query_crossings(clock.t - 1000, clock.t + 1000) == []


def test_crossings_di_writes_row():
    clock, repo, eng, acts = _env({"entry": _cfg()}, auto_open=True,
                                  crossings_source="di")
    eng.set_capture_snaps("entry", "/snaps/f.jpg", "/crops/p.jpg")
    _entry_flow(eng, repo, clock)
    rows = repo.query_crossings(clock.t - 1000, clock.t + 1000)
    assert len(rows) == 1
    c = rows[0]
    assert c.source == "di:entry"
    assert c.di == [0, 1]
    assert c.plate == "A123BB196"
    assert c.frame == "/snaps/f.jpg" and c.plateimg == "/crops/p.jpg"
    assert c.in_db is True


def test_crossings_both_writes_row():
    clock, repo, eng, acts = _env({"entry": _cfg()}, auto_open=True,
                                  crossings_source="both")
    _entry_flow(eng, repo, clock)
    assert len(repo.query_crossings(clock.t - 1000, clock.t + 1000)) == 1


def test_crossings_source_hot_reload():
    clock, repo, eng, acts = _env({"entry": _cfg()}, auto_open=True)
    _entry_flow(eng, repo, clock)          # shadow — строки нет
    eng.reload_cfgs({"entry": _cfg()}, crossings_source="di")
    eng.set_capture_snaps("entry", "f.jpg", "")
    clock.advance(100)
    _entry_flow(eng, repo, clock)
    rows = repo.query_crossings(clock.t - 2000, clock.t + 2000)
    assert [c.source for c in rows] == ["di:entry"]

# -*- coding: utf-8 -*-
"""Тесты движка событий (чистая логика, injectable-часы)."""
import pytest

from kpp.plate import make_result
from tests.conftest import make_env, seed_allowed_car


# ------------------------------------------------------------------ ручной режим
def test_manual_open_close():
    clock, repo, engine, actions, _ = make_env()
    assert engine.manual_open("entry", "ui", plate="A123BB196") == "opened"
    assert actions[-1].kind == "open" and actions[-1].relay == 1
    st = engine.status()["entry"]
    assert st["state"] == "open" and st["pending_plate"] == "A123BB196"
    assert engine.manual_open("entry", "ui") == "noop"
    assert engine.manual_close("entry", "ui") == "closed"
    assert actions[-1].kind == "close" and actions[-1].relay == 0
    assert engine.status()["entry"]["state"] == "idle"


def test_manual_close_noop():
    _, _, engine, _, _ = make_env()
    assert engine.manual_close("exit", "ui") == "noop"


# ------------------------------------------------------------------ DI-сценарии
def test_entry_flow_manual_capture():
    """Датчик «перед» -> номер -> ручной open с номером -> датчик «после» -> визит."""
    clock, repo, engine, actions, _ = make_env()
    seed_allowed_car(repo)
    assert engine.di_before("entry") == "capturing"
    res = make_result("A123BB196", confidence=0.95, rect=(1, 2, 3, 4))
    assert engine.plate_result("entry", res) == "captured_manual"
    # ручной режим: номер запомнился, но НЕ открыл
    assert engine.status()["entry"]["state"] == "idle"
    assert engine.manual_open("entry", "ui", plate="A123BB196") == "opened"
    assert engine.di_after("entry") == "passed"
    v = repo.open_visits()
    assert len(v) == 1
    assert v[0].plate == "A123BB196" and v[0].source == "manual:ui"
    assert v[0].rect == "1,2,3,4"


def test_exit_flow_closes_visit():
    clock, repo, engine, actions, _ = make_env()
    seed_allowed_car(repo)
    engine.manual_open("entry", "ui", plate="A123BB196")
    clock.advance(10)
    engine.di_after("entry")  # зафиксировать визит
    assert len(repo.open_visits()) == 1
    clock.advance(3600)
    engine.manual_open("exit", "ui", plate="A123BB196")
    assert engine.di_after("exit") == "passed"
    closed = [v for v in repo.recent_visits(10) if v.status == "closed"]
    assert len(closed) == 1
    assert closed[0].duration_s == 3600.0


def test_dedupe_before():
    clock, repo, engine, _, _ = make_env()
    assert engine.di_before("entry") == "capturing"
    assert engine.di_before("entry") == "deduped"  # в пределах dedupe_s
    clock.advance(3)
    assert engine.di_before("entry") == "capturing"


def test_stray_after():
    clock, repo, engine, _, _ = make_env()
    assert engine.di_after("entry") == "stray"
    assert repo.recent_events(5)[0].kind == "stray_after"


def test_second_before_while_open():
    clock, repo, engine, _, _ = make_env()
    engine.manual_open("entry", "ui")
    clock.advance(10)  # cooldown_s (5) истёк
    assert engine.di_before("entry") == "ignored_open"


def test_no_plate_on_capturing():
    clock, repo, engine, _, _ = make_env()
    engine.di_before("entry")
    assert engine.plate_result("entry", None) == "no_plate"
    assert engine.status()["entry"]["state"] == "idle"


def test_plate_late_ignored():
    clock, repo, engine, _, rec = make_env()
    res = make_result("A123BB196", 0.9)
    assert engine.plate_result("entry", res) == "late"
    assert engine.status()["entry"]["last_captured"]["plate"] == "A123BB196"


# ------------------------------------------------------------------ auto-режим
def test_auto_open_allowed_car():
    clock, repo, engine, actions, _ = make_env(auto_open=True)
    seed_allowed_car(repo)
    engine.di_before("entry")
    assert engine.plate_result("entry", make_result("A123BB196", 0.9)) \
        == "auto_opened"
    assert engine.status()["entry"]["state"] == "open"


def test_auto_reject_unknown_car():
    clock, repo, engine, actions, _ = make_env(auto_open=True)
    engine.di_before("entry")
    assert engine.plate_result("entry", make_result("ZZZZZZ999", 0.9)) \
        == "rejected"
    assert engine.status()["entry"]["state"] == "idle"
    assert repo.recent_events(3)[0].kind == "rejected"


def test_auto_reject_disallowed_car():
    clock, repo, engine, _, _ = make_env(auto_open=True)
    repo.upsert_car("BAD123BAD", allowed=False)
    engine.di_before("entry")
    assert engine.plate_result("entry", make_result("BAD123BAD", 0.9)) \
        == "rejected"


def test_auto_exit_without_entry():
    clock, repo, engine, _, _ = make_env(auto_open=True)
    engine.di_before("exit")
    assert engine.plate_result("exit", make_result("A123BB196", 0.9)) \
        == "exit_without_entry"


def test_auto_exit_opens_for_open_visit():
    clock, repo, engine, _, _ = make_env(auto_open=True)
    seed_allowed_car(repo)
    engine.di_before("entry")
    engine.plate_result("entry", make_result("A123BB196", 0.9))
    clock.advance(10)
    engine.di_after("entry")  # визит открыт
    engine.di_before("exit")
    assert engine.plate_result("exit", make_result("A123BB196", 0.9)) \
        == "auto_opened"


def test_orphan_exit_manual():
    clock, repo, engine, _, _ = make_env()
    engine.manual_open("exit", "ui")
    assert engine.di_after("exit") == "passed"
    # номер неизвестен (не задан при ручном open) — событие «без номера»
    assert repo.recent_events(3)[0].kind == "exit_no_plate"


def test_orphan_exit_with_plate():
    clock, repo, engine, _, _ = make_env()
    engine.manual_open("exit", "ui", plate="A123BB196")
    assert engine.di_after("exit") == "passed"
    assert repo.recent_events(3)[0].kind == "orphan_exit"


# ------------------------------------------------------------------ watchdog
def test_watchdog_closes_open_barrier():
    clock, repo, engine, actions, _ = make_env()
    engine.cfgs["entry"].max_open_s = 60
    engine.manual_open("entry", "ui")
    clock.advance(59)
    assert engine.tick() == []
    clock.advance(2)
    fired = engine.tick()
    assert fired == ["watchdog_open_timeout"]
    assert engine.status()["entry"]["state"] == "idle"
    kinds = {e.kind for e in repo.recent_events(5)}
    assert "watchdog_open_timeout" in kinds


def test_capture_timeout():
    clock, repo, engine, _, _ = make_env()
    engine.cfgs["entry"].capture_ttl_s = 10
    engine.di_before("entry")
    clock.advance(11)
    fired = engine.tick()
    assert fired == ["capture_timeout"]
    assert engine.status()["entry"]["state"] == "idle"

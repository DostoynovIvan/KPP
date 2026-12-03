# -*- coding: utf-8 -*-
"""Тесты репозитория (InMemory; Firebird — те же методы, проверено интеграцией)."""
import pytest

from kpp.db import Car, InMemoryRepo, Visit
from tests.conftest import Clock


@pytest.fixture
def repo():
    return InMemoryRepo(Clock())


def test_upsert_and_find(repo):
    c = repo.upsert_car("a 123 вв 196", driver="Иванов")
    assert c.plate == "A123BB196"
    found = repo.find_car("a123bb196")
    assert found is not None and found.driver == "Иванов"


def test_upsert_updates(repo):
    repo.upsert_car("A123BB196", driver="Иванов")
    c = repo.upsert_car("A123BB196", driver="Петров")
    assert c.driver == "Петров"
    assert len(repo.all_cars()) == 1


def test_find_car_missing(repo):
    assert repo.find_car("NOPE") is None


def test_visit_open_close(repo):
    v = repo.open_visit("A123BB196", car_id=1, source="manual:ui",
                        entry_ts=1000.0, entry_cp="entry")
    assert v.status == "open"
    assert repo.find_open_visit("a123bb196") is v
    c = repo.close_visit("A123BB196", 3600.0, "exit")
    assert c.status == "closed"
    assert c.duration_s == 2600.0
    assert repo.find_open_visit("A123BB196") is None
    assert repo.open_visits() == []


def test_close_without_open(repo):
    assert repo.close_visit("NOPE", 1.0, "exit") is None


def test_visits_between(repo):
    repo.open_visit("A1", None, "auto", 1000.0, "entry")
    repo.open_visit("B2", None, "auto", 2000.0, "entry")
    out = repo.visits_between(999.0, 1500.0)
    assert [v.plate for v in out] == ["A1"]


def test_events(repo):
    repo.add_event("manual_open", cp="entry", actor="ui", plate="A1", detail="d")
    repo.add_event("watchdog_open_timeout", cp="entry")
    evs = repo.recent_events(10)
    assert len(evs) == 2
    assert repo.events_between(0, 2_000_000.0,
                               kinds={"watchdog_open_timeout"})[0].kind \
        == "watchdog_open_timeout"

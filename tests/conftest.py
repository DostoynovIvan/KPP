# -*- coding: utf-8 -*-
"""Заглушки для тестов: часы, Modbus, распознаватель."""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kpp.db import InMemoryRepo
from kpp.events import CPCfg, EventEngine
from kpp.plate import MockRecognizer


class Clock:
    def __init__(self, t0: float = 1_000_000.0):
        self.t = t0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float):
        self.t += s


def make_cfgs():
    return {
        "entry": CPCfg(name="entry", kind="entry", open_relay=1, close_relay=0,
                       di_before=0, di_after=1, max_open_s=120, dedupe_s=2,
                       capture_ttl_s=30),
        "exit": CPCfg(name="exit", kind="exit", open_relay=2, close_relay=3,
                      di_before=2, di_after=3, max_open_s=120, dedupe_s=2,
                      capture_ttl_s=30),
    }


def make_env(auto_open: bool = False, t0: float = 1_000_000.0):
    """(clock, repo, engine, actions, recognizer)"""
    clock = Clock(t0)
    repo = InMemoryRepo(clock)
    actions: list = []
    engine = EventEngine(repo, make_cfgs(), clock=clock, auto_open=auto_open,
                         on_action=lambda a: actions.append(a))
    rec = MockRecognizer()
    return clock, repo, engine, actions, rec


def seed_allowed_car(repo, plate="A123BB196"):
    repo.upsert_car(plate, driver="Иванов И.И.", allowed=True)


# ---------------------------------------------------------------------------
# Mark-слои (.docs/test-strategy.md): автоприсвоение по пути, без изменения
# логики тестов. Явные mark'и в файле имеют приоритет.
_SLOW_MARKS = ("lpr", "feed", "live", "e2e")


def pytest_collection_modifyitems(config, items):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for it in items:
        if any(it.get_closest_marker(m) for m in _SLOW_MARKS):
            continue
        rel = os.path.relpath(str(it.fspath), root)
        base = os.path.basename(str(it.fspath))
        if rel.replace(os.sep, "/").startswith("tests/e2e/") \
                or base.startswith("test_e2e"):
            it.add_marker("e2e")
        elif "test_integration_mock" in base:
            it.add_marker("mock")
        else:
            it.add_marker("unit")

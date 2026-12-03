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

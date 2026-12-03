# -*- coding: utf-8 -*-
"""Тесты shadow-монитора (мок Modbus/камеры, фикс-часы)."""
import json
import os
import tempfile

import pytest

from kpp.shadow import ShadowMonitor
from tests.conftest import Clock


class FakeDev:
    """Modbus-мока: DI меняются по сценарию, read_bits не пишет."""

    def __init__(self):
        self.bits = [0, 0, 0, 0, 0, 0, 0, 0]

    def read_bits(self, fc, addr, count):
        return self.bits


class FakeCam:
    name = "mock"

    def latest(self):
        import time
        return time.time(), b"\xff\xd8\xff\xe0JFIF-mock"

    def ok(self):
        return True


@pytest.fixture
def env(tmp_path):
    clock = Clock(1_700_000_000.0)
    dev = FakeDev()
    mon = ShadowMonitor(
        fb_cfg={},  # LPR poll будет fail (нет базы) — это ок, не crash
        mb_host="127.0.0.1", mb_port=1, mb_unit=1,
        cams={"entry": FakeCam(), "exit": FakeCam()},
        log_dir=str(tmp_path),
        poll_s=0.0, lpr_poll_s=99999, max_snaps_day=50,
        clock=clock, log=lambda *a: None)
    mon.dev = dev
    return mon, dev, clock, tmp_path


def test_di_edge_logged(env):
    mon, dev, clock, d = env
    mon._last = [0] * 8
    clock.advance(1)
    dev.bits = [1, 0, 0, 0, 0, 0, 0, 0]
    bits = mon._poll_di()
    assert bits == dev.bits
    cur = [bits[i] if i < len(bits) else 0 for i in range(8)]
    mon._append_di(clock(), cur)
    assert cur != mon._last
    mon._snap("edge")
    mon._event("di_edge", prev=mon._last, cur=cur)
    mon._last = cur
    ev = json.loads(open(d / "events.jsonl").read().strip())
    assert ev["kind"] == "di_edge" and ev["cur"][0] == 1
    assert os.path.exists(d / "di_log.csv")
    snaps = os.listdir(d / "snaps")
    assert snaps and all("_edge_" in s for s in snaps)


def test_snap_limit(env):
    mon, dev, clock, d = env
    mon.max_snaps_day = 2
    out1 = mon._snap("t1")
    out2 = mon._snap("t2")
    out3 = mon._snap("t3")
    assert out1 and out2 and out3 == {}
    assert mon.state()["snaps_today"] == 2


def test_di_log_csv_format(env):
    mon, dev, clock, d = env
    mon._append_di(clock(), [1, 0, 1, 0, 0, 0, 0, 0])
    line = open(d / "di_log.csv").read().strip().splitlines()[-1]
    parts = line.split(",")
    assert len(parts) == 10
    assert parts[2] == "1" and parts[3] == "0" and parts[4] == "1"

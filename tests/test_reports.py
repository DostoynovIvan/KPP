# -*- coding: utf-8 -*-
"""Тесты отчётов: docx + pdf генерируются, содержимое корректное."""
import os
import tempfile

from kpp.reports import build_report, write_report
from tests.conftest import make_env


def _seed(repo, t0):
    repo.upsert_car("A123BB196", driver="Иванов")
    repo.open_visit("A123BB196", 1, "manual:ui", t0, "entry")
    repo.close_visit("A123BB196", t0 + 7200, "exit")
    repo.open_visit("B777BB777", None, "auto", t0 + 100, "entry")  # ещё на площадке
    repo.add_event("watchdog_open_timeout", cp="entry", plate="A123BB196",
                   detail="test alarm")


def test_build_report_contents():
    clock, repo, engine, _, _ = make_env(t0=1_700_000_000.0)
    _seed(repo, 1_700_000_000.0)
    rd = build_report(repo, 1_700_000_000.0, 1_700_099_999.0)
    assert rd.entry_count == 2
    assert len(rd.closed_visits) == 1
    assert rd.closed_visits[0].duration_s == 7200.0
    assert len(rd.on_site_now) == 1
    assert rd.on_site_now[0].plate == "B777BB777"
    assert len(rd.incidents) == 1


def test_write_report_files():
    clock, repo, engine, _, _ = make_env(t0=1_700_000_000.0)
    _seed(repo, 1_700_000_000.0)
    with tempfile.TemporaryDirectory() as td:
        out = write_report(repo, 1_700_000_000.0, 1_700_099_999.0, td,
                           title="Отчёт КПП (тест)")
        for k in ("docx", "pdf"):
            assert os.path.exists(out[k]), f"{k} не создан"
            assert os.path.getsize(out[k]) > 500, f"{k} подозрительно мал"
        # docx — это zip; pdf — %PDF
        with open(out["docx"], "rb") as f:
            assert f.read(2) == b"PK"
        with open(out["pdf"], "rb") as f:
            assert f.read(4) == b"%PDF"


def test_report_empty_period():
    clock, repo, engine, _, _ = make_env()
    rd = build_report(repo, 0.0, 1.0)
    assert rd.entry_count == 0 and rd.closed_visits == []
    assert rd.incidents == []

# -*- coding: utf-8 -*-
"""Тесты пропусков (карточка, нумерация, запись в репо)."""
import time

import pytest

from kpp.passes import PassInput, make_pass, next_pass_no, render_sheet
from tests.conftest import Clock, make_env

T2026 = 1_768_500_000.0  # 2026-01-15 12:00 UTC


def test_pass_no_sequence():
    clock, repo, engine, _, _ = make_env(t0=T2026)
    repo.upsert_car("GUEST1", passport_no="KPP-2026-0001")
    repo.upsert_car("GUEST2", passport_no="KPP-2026-0003")
    assert next_pass_no(repo, clock()) == "KPP-2026-0004"
    clock2, repo2, _, _, _ = make_env(t0=T2026)
    assert next_pass_no(repo2, clock2()) == "KPP-2026-0001"


def test_make_pass_writes_repo():
    clock, repo, engine, _, _ = make_env(t0=T2026)
    out = make_pass(repo, PassInput(org="ООО Такси", driver="Сидоров",
                                    plate="о 75 ко 123", phone="+7 900 000-00-00",
                                    taxi=True), now=clock(), actor="ui")
    assert out["pass_no"].startswith("KPP-2026-")
    assert out["plate"] == "O75KO123"
    car = repo.find_car("O75KO123")
    assert car is not None and car.allowed and "Такси" in car.notes
    assert car.passport_no == out["pass_no"]
    # png: magic
    assert out["png"][:4] == b"\x89PNG"


def test_make_pass_requires_plate():
    clock, repo, engine, _, _ = make_env(t0=T2026)
    with pytest.raises(ValueError):
        make_pass(repo, PassInput(driver="X"), now=clock())


def test_render_sheet_multi():
    clock, repo, engine, _, _ = make_env(t0=T2026)
    pngs = [make_pass(repo, PassInput(plate=f"GUEST{i} {i}", org="Гость"),
                      now=clock())["png"] for i in range(4)]
    sheet = render_sheet(pngs)
    assert sheet[:4] == b"\x89PNG" and len(sheet) > 20000

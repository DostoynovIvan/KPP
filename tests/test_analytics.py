# -*- coding: utf-8 -*-
"""ФАЗА 5: unit — метрики аналитики 1–8 на фиксированном seed-наборе.

Детерминированно: все ts фиксированы, now = t1 (конец периода), локальная
ЧС машины (localtime) — один и тот же для кода и тестов.
"""
import time
from datetime import datetime

from kpp.analytics import analytics
from kpp.db import InMemoryRepo


def D(y, m, d, h=0, mi=0):
    return time.mktime(datetime(y, m, d, h, mi).timetuple())


class Ticker:
    """Управляемые часы для InMemoryRepo (created_ts/add_event)."""

    def __init__(self, t0: float):
        self.t = t0

    def __call__(self) -> float:
        return self.t

    def set(self, t: float):
        self.t = t


T0 = D(2026, 12, 1, 0, 0)
T1 = D(2026, 12, 8, 0, 0)


def _cross(repo, ts, cp, plate, conf, in_db, di):
    repo.add_crossing({"ts": ts, "cp": cp, "plate": plate, "conf": conf,
                       "in_db": in_db, "driver": "Иванов" if in_db else "",
                       "di": di, "source": "camera-motion"})


def _seed(tick):
    repo = InMemoryRepo(tick)
    tick.set(D(2026, 12, 1, 10))
    repo.upsert_car("A123BB196", driver="Иванов", allowed=True)
    tick.set(D(2026, 12, 2, 10))
    repo.upsert_car("GOST555", driver="Гость", allowed=True,
                    passport_no="KPP-2026-0001", valid_until=D(2026, 12, 9))
    tick.set(D(2026, 12, 3, 9))
    repo.upsert_car("OLD999", driver="Гость2", allowed=True,
                    passport_no="KPP-2026-0002", valid_until=D(2026, 12, 4))

    # --- проезды (9)
    _cross(repo, D(2026, 12, 1, 10, 0), "entry", "A123BB196", 0.95, True, [0, 1])
    _cross(repo, D(2026, 12, 1, 10, 5), "exit", "A123BB196", 0.90, True, [2, 3])
    _cross(repo, D(2026, 12, 2, 8, 30), "entry", "ZZ001ZZ196", 0.80, False, [0, 1])
    _cross(repo, D(2026, 12, 2, 9, 0), "entry", "", 0.0, False, [0, 1])
    _cross(repo, D(2026, 12, 3, 14, 0), "exit", "WW222WW999", 0.50, False, [2, 3])
    _cross(repo, D(2026, 12, 4, 23, 50), "entry", "A123BB196", 0.99, True, [0, 1])
    _cross(repo, D(2026, 12, 5, 7, 15), "entry", "1234AA", 0.75, False, [0, 1])
    _cross(repo, D(2026, 12, 7, 12, 0), "exit", "A123BB196", 0.92, True, [2, 3])
    _cross(repo, D(2026, 12, 7, 12, 10), "exit", "A123BB196", 0.88, True, [2, 3])

    # --- визиты: 2 закрытых (4ч, 8ч) + 1 открытый (occupancy)
    v1 = repo.open_visit("A123BB196", 1, "auto", D(2026, 12, 1, 10, 0), "entry")
    repo.close_visit("A123BB196", D(2026, 12, 1, 14, 0), "exit")
    repo.open_visit("A123BB196", 1, "auto", D(2026, 12, 4, 23, 50), "entry")
    repo.close_visit("A123BB196", D(2026, 12, 5, 7, 50), "exit")
    repo.open_visit("1234AA", None, "auto", D(2026, 12, 5, 7, 15), "entry")

    # --- инциденты (5) + один НЕ-инцидент (в метрику не попадает)
    for ts, kind, cp in (
            (D(2026, 12, 2, 9, 5), "capture_timeout", "entry"),
            (D(2026, 12, 3, 15, 0), "exit_without_entry", "exit"),
            (D(2026, 12, 4, 1, 0), "watchdog_open_timeout", "entry"),
            (D(2026, 12, 5, 8, 0), "relay_fail", "entry"),
            (D(2026, 12, 5, 8, 1), "stray_after", "exit"),
            (D(2026, 12, 6, 13, 0), "manual_open", "entry")):
        tick.set(ts)
        repo.add_event(kind, cp=cp)

    # --- DI-события (7 замыканий; di3@12-02 12:00 — без проезда = ложная)
    repo.add_di_event(D(2026, 12, 1, 10, 0), 0, 1)
    repo.add_di_event(D(2026, 12, 1, 10, 1), 1, 1)
    repo.add_di_event(D(2026, 12, 2, 8, 30), 0, 1)
    repo.add_di_event(D(2026, 12, 2, 12, 0), 3, 1)
    repo.add_di_event(D(2026, 12, 3, 14, 0), 2, 1)
    repo.add_di_event(D(2026, 12, 7, 12, 0), 2, 1)
    repo.add_di_event(D(2026, 12, 7, 12, 10), 3, 1)
    return repo


def _an():
    tick = Ticker(T0)
    repo = _seed(tick)
    return repo, analytics(repo, T0, T1, now=T1)


# ---------------------------------------------------------------- метрика 1
def test_m1_flows():
    repo, a = _an()
    m1 = a["m1_flows"]
    assert m1["total"] == 9
    assert m1["entry"] == 5 and m1["exit"] == 4
    assert m1["balance"] == 1                       # вход−выход
    assert m1["by_hour"][10] == {"entry": 1, "exit": 1}
    assert m1["by_hour"][8]["entry"] == 1
    assert m1["by_hour"][12]["exit"] == 2
    assert m1["by_hour"][23]["entry"] == 1
    assert m1["by_weekday"]["пт"]["entry"] == 1     # 04.12.2026 — пятница (1.12 — вт)
    days = m1["by_day"]
    assert len(days) == 6
    assert days["01.12.2026"] == {"entry": 1, "exit": 1}
    assert days["07.12.2026"] == {"entry": 0, "exit": 2}
    assert sum(v["entry"] + v["exit"] for v in days.values()) == 9


# ---------------------------------------------------------------- метрика 2
def test_m2_known_unknown():
    repo, a = _an()
    m2 = a["m2_known_unknown"]
    assert m2["total"] == 9 and m2["known"] == 5 and m2["unknown"] == 4
    assert m2["known_pct"] == 55.6
    assert m2["by_cp"]["entry"] == {"total": 5, "known": 2}
    assert m2["by_cp"]["exit"] == {"total": 4, "known": 3}
    tu = m2["top_unknown"]
    # топ неизвестных (пустой номер исключён); все по одному проезду
    assert {x["plate"] for x in tu} == {"ZZ001ZZ196", "WW222WW999", "1234AA"}
    assert len(tu) == 3


# ---------------------------------------------------------------- метрика 3
def test_m3_top_plates():
    repo, a = _an()
    top = a["m3_top_plates"]
    assert top[0]["plate"] == "A123BB196" and top[0]["n"] == 5
    assert top[0]["in_db"] is True and top[0]["driver"] == "Иванов"
    assert sum(1 for c in top if c["n"] == 1) == 3  # остальные по одному


# ---------------------------------------------------------------- метрика 4
def test_m4_quality():
    repo, a = _an()
    m4 = a["m4_quality"]
    assert m4["total"] == 9
    assert m4["no_plate"] == 1 and m4["no_plate_pct"] == 11.1
    assert m4["conf_bins"] == {"<0.4": 0, "0.4–0.7": 1, "0.7–0.9": 3, "≥0.9": 4}
    assert m4["formats"] == {"BY": 1, "OTHER": 2, "RU": 5}


# ---------------------------------------------------------------- метрика 5
def test_m5_stays():
    repo, a = _an()
    m5 = a["m5_stays"]
    assert m5["closed"] == 2
    assert m5["median_s"] == 6 * 3600
    assert m5["mean_s"] == 6 * 3600
    assert m5["max_s"] == 8 * 3600
    assert m5["buckets"] == {"<1ч": 0, "1–4ч": 0, "4–24ч": 2, ">24ч": 0}
    assert m5["occupancy"] == 1
    assert [v["plate"] for v in m5["on_site"]] == ["1234AA"]


# ---------------------------------------------------------------- метрика 6
def test_m6_passes():
    repo, a = _an()
    m6 = a["m6_passes"]
    assert m6 == {"issued": 2, "used": 0, "active": 1, "expired_unused": 1}


# ---------------------------------------------------------------- метрика 7
def test_m7_incidents():
    repo, a = _an()
    m7 = a["m7_incidents"]
    assert m7["total"] == 5
    assert m7["by_kind"]["watchdog_open_timeout"] == 1
    assert m7["by_kind"]["stray_after"] == 1
    assert m7["by_kind"]["orphan_exit"] == 0
    assert m7["by_day"] == {"02.12.2026": 1, "03.12.2026": 1,
                            "04.12.2026": 1, "05.12.2026": 2}
    assert [x["kind"] for x in m7["last"]] == [
        "capture_timeout", "exit_without_entry", "watchdog_open_timeout",
        "relay_fail", "stray_after"]
    # manual_open (не инцидент) не в списке
    assert all(x["kind"] != "manual_open" for x in m7["last"])


# ---------------------------------------------------------------- метрика 8
def test_m8_di():
    repo, a = _an()
    m8 = a["m8_di"]
    assert m8["closes_total"] == 7
    assert m8["closes_by_di"] == {0: 2, 1: 1, 2: 2, 3: 2}
    assert m8["closes_by_day"] == {"01.12.2026": 2, "02.12.2026": 2,
                                   "03.12.2026": 1, "07.12.2026": 2}
    # светофор 24ч от now=T1 (08.12): только DI2/DI3 (06.12) «зелёные»
    assert m8["traffic_light"] == {0: False, 1: False, 2: True, 3: True}
    # ложная сработка: di3 02.12 12:00 — проезда с di3 рядом нет
    assert m8["false_triggers_n"] == 1
    assert m8["false_triggers"][0]["di"] == 3


# ------------------------------------------------------------------ фильтры
def test_filters_cp_in_db():
    tick = Ticker(T0)
    repo = _seed(tick)
    a = analytics(repo, T0, T1, cp="exit", in_db="known", now=T1)
    m1 = a["m1_flows"]
    assert m1["total"] == 3 and m1["exit"] == 3 and m1["entry"] == 0
    assert a["m2_known_unknown"]["known"] == 3
    # метрики 5–8 без фильтров (по системе)
    assert a["m8_di"]["closes_total"] == 7

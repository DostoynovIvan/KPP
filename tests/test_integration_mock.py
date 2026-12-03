# -*- coding: utf-8 -*-
"""Интеграционный мок-прогон: полный сценарий заезд->выезд через движок + repo.

(Живые DI/Modbus появятся в фазе 2; здесь проверяется связка движка с
репозиторием и аудитом на InMemoryRepo.)
"""
from kpp.plate import make_result
from tests.conftest import make_env, seed_allowed_car


def test_full_entry_exit_scenario():
    clock, repo, engine, actions, _ = make_env()
    seed_allowed_car(repo)

    # 1. машина подходит, датчик «перед»
    assert engine.di_before("entry") == "capturing"
    # 2. распознавание (mock)
    assert engine.plate_result("entry", make_result("A123BB196", 0.97,
                                                    rect=(10, 20, 110, 60))) \
        == "captured_manual"
    # 3. оператор открывает
    assert engine.manual_open("entry", "оператор", plate="A123BB196") == "opened"
    # 4. машина проехала — датчик «после»
    clock.advance(20)
    assert engine.di_after("entry") == "passed"
    open_v = repo.open_visits()
    assert len(open_v) == 1 and open_v[0].source == "manual:оператор"

    # 5. через час — выезд: оператор открывает, датчик «после»
    clock.advance(3600)
    engine.manual_open("exit", "оператор", plate="A123BB196")
    clock.advance(15)
    assert engine.di_after("exit") == "passed"
    closed = [v for v in repo.recent_visits(10) if v.status == "closed"]
    assert len(closed) == 1
    assert closed[0].duration_s == 3615.0

    # 6. аудит: все события сценария (в тесте relay не пишет repo-событий —
    # это делает на_audit в main.py; команды реле проверяются через actions)
    kinds = [e.kind for e in repo.recent_events(50)]
    for k in ("di_before", "captured", "manual_open", "passed_entry",
              "passed_exit"):
        assert k in kinds, f"нет события {k}"
    opens = [a for a in actions if a.kind == "open"]
    closes = [a for a in actions if a.kind == "close"]
    assert len(opens) == 2 and len(closes) == 2  # ручной open + авто-закрытие
    assert all(a.kind in ("open", "close", "alarm") for a in actions)


def test_watchdog_and_reopen_scenario():
    clock, repo, engine, actions, _ = make_env()
    engine.cfgs["entry"].max_open_s = 30
    engine.manual_open("entry", "оператор")
    clock.advance(31)
    assert engine.tick() == ["watchdog_open_timeout"]
    assert engine.status()["entry"]["state"] == "idle"
    # после watchdog можно открыть снова
    assert engine.manual_open("entry", "оператор") == "opened"


def test_doubled_car_no_double_visit():
    """Одна и та же машина дважды срабатывает «перед» (разворот) — один визит."""
    clock, repo, engine, actions, _ = make_env()
    seed_allowed_car(repo)
    engine.di_before("entry")
    engine.plate_result("entry", make_result("A123BB196", 0.9))
    engine.manual_open("entry", "оператор", plate="A123BB196")
    clock.advance(5)
    engine.di_after("entry")
    assert len(repo.open_visits()) == 1

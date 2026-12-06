# -*- coding: utf-8 -*-
"""E2E UI (headless playwright): дымные сценарии вкладки (слой C).

Фаза 2: auth, вкладки, ручное открытие/закрытие, DI-вкладка.
(Настройки/Аналитика — фазы 3/5.)
"""
import time

import pytest

pytestmark = pytest.mark.e2e


def test_auth(page, kpp_server):
    base = kpp_server["auth"]
    no_auth = page.context.request.get(kpp_server["base_url"] + "/")
    assert no_auth.status == 401, "без basic-auth ожидается 401"
    ok = page.context.request.get(
        kpp_server["base_url"] + "/api/state",
        headers={"Authorization": base})
    assert ok.status == 200
    j = ok.json()
    assert j["dry_run"] is True


def test_tabs_render(page, kpp_server):
    page.goto(kpp_server["base_url"] + "/")
    page.wait_for_selector(".tabs .tab")
    tabs = page.eval_on_selector_all(
        ".tabs .tab", "els => els.map(e => e.textContent.trim())")
    assert tabs[:4] == ["Камеры", "База", "Проезды", "DI"]
    # режим dry-run виден
    page.wait_for_selector("#mode")
    assert "DRY-RUN" in (page.text_content("#mode") or "").upper()
    assert not page._test_errors, f"pageerror: {page._test_errors}"


def test_manual_open_close(page, kpp_server):
    base = kpp_server["base_url"]
    auth = {"Authorization": kpp_server["auth"]}
    page.goto(base + "/")
    page.wait_for_selector("button:has-text('Открыть въезд')")
    page.click("button:has-text('Открыть въезд')")

    def state_entry():
        r = page.context.request.get(base + "/api/state", headers=auth)
        return r.json()["checkpoints"]["entry"]["state"]

    deadline = time.time() + 10
    while time.time() < deadline:
        if state_entry() == "open":
            break
        time.sleep(0.3)
    assert state_entry() == "open", "после ручной команды состояние open"

    page.click("button:has-text('Закрыть въезд')")
    deadline = time.time() + 10
    while time.time() < deadline:
        if state_entry() == "idle":
            break
        time.sleep(0.3)
    assert state_entry() == "idle", "после закрытия состояние idle"


def test_di_tab(page, kpp_server):
    base = kpp_server["base_url"]
    page.goto(base + "/")
    page.click(".tabs .tab:has-text('DI')")
    page.wait_for_selector("#di-table")
    rows = page.eval_on_selector_all(
        "#di-table tr.di-row",
        "els => els.map(e => e.textContent)")
    assert len(rows) == 4 and any("DI0" in r for r in rows)
    r = page.context.request.get(
        base + "/api/di", headers={"Authorization": kpp_server["auth"]})
    j = r.json()
    # dev-конфиг: modbus disabled -> ok:false, биты нули (живой .58 НЕ трогаем)
    assert j["ok"] is False and j["bits"] == [0, 0, 0, 0]

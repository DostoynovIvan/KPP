# -*- coding: utf-8 -*-
"""E2E ФАЗА 4: вкладка DI (назначение из config) + «Настройки → Логика проезда».

Dev-конфиг (conftest): живой Modbus/камеры НЕ включены.
"""
import pytest

pytestmark = pytest.mark.e2e


def test_e2e_di_tab_roles(page, kpp_server):
    base = kpp_server["base_url"]
    page.goto(base + "/")
    page.click(".tabs .tab:has-text('DI')")
    page.wait_for_selector("#di-table")
    # назначение ролей из config: dev-конфиг entry=DI0/DI1, exit=DI2/DI3
    roles = page.eval_on_selector_all(
        "#di-table tr.di-row td:nth-child(3)",
        "els => els.map(e => e.textContent.trim())")
    assert roles[0] == "entry · перед"
    assert roles[1] == "entry · после"
    assert roles[2] == "exit · перед"
    assert roles[3] == "exit · после"
    # API отдаёт мапу ролей
    r = page.context.request.get(
        base + "/api/di", headers={"Authorization": kpp_server["auth"]})
    j = r.json()
    assert j["roles"]["0"] == {"cp": "entry", "role": "перед"}
    assert j["roles"]["3"] == {"cp": "exit", "role": "после"}
    assert not page._test_errors, f"pageerror: {page._test_errors}"


def test_e2e_settings_logic_hot(page, kpp_server):
    base = kpp_server["base_url"]
    auth = {"Authorization": kpp_server["auth"]}
    page.goto(base + "/")
    page.locator(".tabs .tab").nth(4).click()
    page.wait_for_function(
        "document.querySelector('input[data-path=\\'shadow.motion_thresh\\']') "
        "&& document.querySelector('input[data-path=\\'shadow.motion_thresh\\']') "
        ".value !== ''", timeout=8000)

    # смена cooldown_s (hot, engine.reload_cfgs) — без рестарта
    page.locator('input[data-path="checkpoints.entry.cooldown_s"]').fill("7")
    # crossings_source остаётся shadow (статус-кво фазы 4)
    src = page.locator('select[data-path="shadow.crossings_source"]').input_value()
    assert src == "shadow"
    page.locator('#tab4 button:has-text("Сохранить")').click()
    page.wait_for_function(
        "document.getElementById('cfg-msg').textContent.includes('Сохранено')",
        timeout=10000)
    msg = page.locator("#cfg-msg").text_content()
    assert "без рестарта" in msg, msg
    # hot-применение: engine видит новое cooldown_s
    j = page.context.request.get(base + "/api/state", headers=auth).json()
    assert j["crossings_source"] == "shadow"
    cfg = page.context.request.get(base + "/api/config", headers=auth).json()
    assert cfg["config"]["checkpoints"]["entry"]["cooldown_s"] == 7


def test_e2e_settings_hands_off_400(page, kpp_server):
    """DI4/R4 из UI недоступны (select'ы только 0–3), валидатор — 400."""
    base = kpp_server["base_url"]
    auth = {"Authorization": kpp_server["auth"]}
    page.goto(base + "/")
    page.locator(".tabs .tab").nth(4).click()
    page.wait_for_function(
        "document.querySelector('input[data-path=\\'shadow.motion_thresh\\']') "
        "&& document.querySelector('input[data-path=\\'shadow.motion_thresh\\']') "
        ".value !== ''", timeout=8000)
    opts = page.eval_on_selector(
        'select[data-path="checkpoints.entry.di_before"]',
        "el => Array.from(el.options).map(o => o.value)")
    assert opts == ["0", "1", "2", "3"], "select DI: только 0–3 (hands-off)"
    # прямой POST с di=4 → 400, диск не меняется
    cfg = page.context.request.get(base + "/api/config", headers=auth).json()
    body = cfg["config"]
    body["checkpoints"]["entry"]["di_before"] = 4
    r = page.context.request.post(
        base + "/api/config",
        headers={**auth, "Content-Type": "application/json"},
        data=__import__("json").dumps(body))
    assert r.status == 400
    after = page.context.request.get(base + "/api/config", headers=auth).json()
    assert after["config"]["checkpoints"]["entry"]["di_before"] == 0
    assert "hands-off" in r.text()

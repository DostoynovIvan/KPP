# -*- coding: utf-8 -*-
"""E2E ФАЗА 7.4: пребывание (dwell) — живая dev-сборка.

Pairing (через DI-движок: entry/exit edges), overstay (тик движка +
KPP_EVENTS + UI «Инциденты»), /api/analytics (m5_dwell — точные числа),
UI-секция «Пребывание» (карточки + таблица + фильтр), /v1/analytics/dwell
(read:analytics-токен), экспорт xlsx/csv (лист/секция «Визиты»).
"""
import time

import pytest

pytestmark = pytest.mark.e2e


def _edge(page, srv, cp, role, now, plate="A123BB196", open_gate=True):
    """DI-edge через живой движок (тот же путь, что DIPoller/live)."""
    eng = srv["engine"]
    st = eng._st[cp]
    st["pending_plate"] = plate
    st["actor"] = "auto"
    st["last_captured"] = None
    if role == "after" and open_gate:
        st["state"] = "open"
        st["open_ts"] = now
    return (eng.di_before(cp, now=now) if role == "before"
            else eng.di_after(cp, now=now))


def _pass(page, srv, kind, now, plate="A123BB196", open_gate=True):
    cp = "entry" if kind == "entry" else "exit"
    _edge(page, srv, cp, "before", now, plate)
    return _edge(page, srv, cp, "after", now, plate, open_gate=open_gate)


def _auth(srv):
    return {"Authorization": srv["auth"]}


def test_e2e_dwell_pairing_api_ui_export(page, kpp_server):
    base, repo, engine = kpp_server["base_url"], kpp_server["repo"], \
        kpp_server["engine"]
    H = _auth(kpp_server)
    ctx = page.context.request
    now = time.time()
    t0 = now - 3 * 3600

    # --- pairing через живой движок: закрытый визит (2ч) + in-progress
    assert _pass(page, kpp_server, "entry", t0) == "passed"
    assert _pass(page, kpp_server, "exit", t0 + 2 * 3600) == "passed"
    assert _pass(page, kpp_server, "entry", now - 1800) == "passed"

    j = ctx.get(f"{base}/api/analytics?days=1", headers=H).json()
    dw = j["m5_dwell"]
    # on_site: ровно один in-progress, ~30 мин
    assert len(dw["on_site"]) == 1
    assert dw["on_site"][0]["plate"] == "A123BB196"
    assert 1500 < dw["on_site"][0]["dur_s"] < 1900
    # закрытый: один визит 2 ч
    assert dw["closed"] == 1
    assert abs(dw["mean_s"] - 2 * 3600) < 1
    av = dw["by_vehicle"]["A123BB196"]
    assert av["visits"] == 1 and abs(av["total_s"] - 2 * 3600) < 1
    assert dw["top"][0]["plate"] == "A123BB196"
    # визиты: 2 строки (closed + open)
    assert len(dw["visits"]) == 2
    assert [v["status"] for v in dw["visits"]].count("open") == 1

    # --- UI: секция «Пребывание» в Аналитике
    page.goto(base + "/")
    page.click(".tabs .tab:has-text('Аналитика')")
    page.wait_for_selector("#an-dwell", state="visible")
    assert page.locator("#an-dwell-onsite").text_content() == "1"
    assert "A123BB196" in \
        page.locator("#an-dwell-onsite-who").text_content()
    assert page.locator("#an-dwell-closed").text_content() == "1"
    rows = page.locator("#an-dwell tbody tr, #an-dwell tr")
    assert "на территории" in page.locator("#an-dwell").text_content()
    # фильтр по машине: чужой номер — пусто
    page.fill("#an-dwell-plate", "ZZZZ0000")
    page.wait_for_timeout(200)
    assert "A123BB196" not in page.locator("#an-dwell").text_content()
    page.fill("#an-dwell-plate", "")
    assert not page._test_errors, f"pageerror: {page._test_errors}"

    # --- экспорт xlsx: лист «Визиты» + «По машинам (время)»
    import os
    import tempfile
    from openpyxl import load_workbook
    r = ctx.get(f"{base}/api/analytics/export?fmt=xlsx&days=1", headers=H)
    assert r.ok
    p = os.path.join(tempfile.mkdtemp(prefix="kpp-dw-"), "a.xlsx")
    open(p, "wb").write(r.body())
    wb = load_workbook(p)
    assert "Визиты" in wb.sheetnames
    assert "По машинам (время)" in wb.sheetnames
    ws = wb["Визиты"]
    assert ws.max_row >= 3  # заголовок + 2 визита
    plates = [row[0] for row in ws.iter_rows(min_row=2, values_only=True)]
    assert "A123BB196" in plates
    # csv: разделы «# Пребывание»
    r = ctx.get(f"{base}/api/analytics/export?fmt=csv&days=1", headers=H)
    csv_text = r.text()
    assert "# Пребывание: визиты" in csv_text
    assert "# Пребывание: по машинам" in csv_text


def test_e2e_dwell_overstay_and_v1(page, kpp_server):
    base, repo = kpp_server["base_url"], kpp_server["repo"]
    H = _auth(kpp_server)
    ctx = page.context.request
    now = time.time()

    # --- порог 1 мин (hot через UI-сохранение) → overstay на живом тике
    cfg = ctx.get(f"{base}/api/config", headers=H).json()["config"]
    cfg["dwell"] = {"overstay_minutes": 1, "policy": "last"}
    r = ctx.post(f"{base}/api/config", headers={**H, "Content-Type":
                                                "application/json"},
                 data=__import__("json").dumps(cfg))
    assert r.ok, r.text()
    assert abs(kpp_server["engine"].dwell_overstay_s - 60.0) < 1e-9

    # open-визит, въезд 30 мин назад (seed в repo — как в живом потоке)
    v = repo.open_visit("OV777ST196", None, "auto", now - 1800, "entry")
    # тик движка живёт (2с): ждём ровно ОДНО overstay-событие
    deadline = time.time() + 15
    while time.time() < deadline:
        evs = [e for e in repo.events_between(now - 1900, time.time() + 5,
                                              kinds={"overstay"})
               if e.plate == "OV777ST196"]
        if evs:
            break
        time.sleep(0.5)
    else:
        pytest.fail("overstay-событие не появилось за 15 с")
    # ровно одно (не спамит): ещё 5 с ждём — количество не растёт
    time.sleep(5)
    evs = [e for e in repo.events_between(now - 1900, time.time() + 5,
                                          kinds={"overstay"})
           if e.plate == "OV777ST196"]
    assert len(evs) == 1
    assert f"visit#{v.id}" in evs[0].detail and "entry" == evs[0].cp
    # событие видно в инцидентах аналитики (KPP_EVENTS)
    j = ctx.get(f"{base}/api/analytics?days=1", headers=H).json()
    assert j["m7_incidents"]["by_kind"].get("overstay", 0) >= 1
    # and in UI: «Инциденты» table
    page.goto(base + "/")
    page.click(".tabs .tab:has-text('Аналитика')")
    page.wait_for_selector("#an-dwell", state="visible")
    assert "overstay" in page.locator("#an-inc").text_content()

    # --- /v1/analytics/dwell (read:analytics-токен)
    r = ctx.post(f"{base}/api/tokens", headers={**H, "Content-Type":
                                                "application/json"},
                 data=__import__("json").dumps(
                     {"name": "dwell-e2e",
                      "scopes": ["read:analytics"], "ttl": "1d"}))
    assert r.ok, r.text()
    tok = r.json()["token"]
    try:
        r = ctx.get(f"{base}/v1/analytics/dwell?days=1",
                    headers={"Authorization": f"Bearer {tok}"})
        assert r.ok, r.text()
        j = r.json()
        assert "m5_dwell" in j
        assert j["m5_dwell"]["on_site"]  # OV777ST196 на территории
        # scope-нарушение: без read:analytics — 403
        r = ctx.post(f"{base}/api/tokens", headers={**H,
                                                    "Content-Type":
                                                    "application/json"},
                     data=__import__("json").dumps(
                         {"name": "dwell-e2e-x", "scopes": ["read:crossings"],
                          "ttl": "1d"}))
        tok2 = r.json()["token"]
        r = ctx.get(f"{base}/v1/analytics/dwell?days=1",
                    headers={"Authorization": f"Bearer {tok2}"})
        assert r.status == 403
    finally:
        pass  # dev-сервер сессионный; токены живут в tmp tokens.db

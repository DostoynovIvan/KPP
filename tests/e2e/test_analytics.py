# -*- coding: utf-8 -*-
"""E2E ФАЗА 5: вкладка «Аналитика» + GET /api/analytics + экспорт.

Dev-конфиг (conftest): InMemoryRepo пустой — проверяем рендер, структуру
API и что файлы экспорта открываются.
"""
import io
import zipfile

import pytest

pytestmark = pytest.mark.e2e


def test_e2e_analytics_tab_renders(page, kpp_server):
    base = kpp_server["base_url"]
    page.goto(base + "/")
    page.locator(".tabs .tab").nth(5).click()     # 6-й таб — «Аналитика»
    page.wait_for_function(
        "document.getElementById('an-status').textContent.includes('обновлено')",
        timeout=10000)
    # карточки метрик (пустые данные: 0)
    assert page.locator("#an-total").inner_text() == "0"
    # SVG-графики без внешних JS
    for cid in ("an-chart-hour", "an-chart-day"):
        html = page.locator(f"#{cid}").inner_html()
        assert "<svg" in html
    # таблицы существуют (пустые данные — только шапка)
    for tid in ("an-top", "an-unk", "an-inc", "an-di"):
        assert page.locator(f"#{tid} th").count() >= 2
    assert not page._test_errors, f"pageerror: {page._test_errors}"


def test_e2e_analytics_api(kpp_server):
    import json
    import urllib.request

    base = kpp_server["base_url"]
    auth = {"Authorization": kpp_server["auth"]}
    req = urllib.request.Request(
        base + "/api/analytics?days=7&cp=all&in_db=all",
        headers=auth)
    j = json.load(urllib.request.urlopen(req, timeout=10))
    for k in ("m1_flows", "m2_known_unknown", "m3_top_plates", "m4_quality",
              "m5_stays", "m6_passes", "m7_incidents", "m8_di"):
        assert k in j, k
    assert j["m1_flows"]["total"] == 0          # dev-repo пустой
    # фильтры не ломают
    req2 = urllib.request.Request(
        base + "/api/analytics?days=1&cp=exit&in_db=known", headers=auth)
    j2 = json.load(urllib.request.urlopen(req2, timeout=10))
    assert j2["m1_flows"]["entry"] == 0


def test_e2e_analytics_export_files(kpp_server):
    import io
    import urllib.request
    import zipfile

    base = kpp_server["base_url"]
    auth = {"Authorization": kpp_server["auth"]}

    def fetch(url):
        req = urllib.request.Request(base + url,
                                     headers={"Authorization":
                                              auth["Authorization"]})
        return urllib.request.urlopen(req, timeout=20).read()

    xlsx = fetch("/api/analytics/export?fmt=xlsx&days=7")
    assert xlsx[:2] == b"PK"                     # zip-контейнер
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(xlsx))
    assert {"Сводка", "Часы", "Инциденты", "DI", "Пропуски"} <= set(wb.sheetnames)

    csv_bytes = fetch("/api/analytics/export?fmt=csv&days=7")
    text = csv_bytes.decode("utf-8")
    assert text.splitlines()[0].startswith("time,")
    assert "conf_bin" in text.splitlines()[0]

    docx = fetch("/api/analytics/export?fmt=docx&days=7")
    assert zipfile.is_zipfile(io.BytesIO(docx))
    pdf = fetch("/api/analytics/export?fmt=pdf&days=7")
    assert pdf[:5] == b"%PDF-"

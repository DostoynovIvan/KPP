# -*- coding: utf-8 -*-
"""Faza 7.5: LPR-таб E2E (dev-сервер, ничего живого).

Покрытие: UI-вкладка (cards, active-смена, ab-настройка, paddle «не
установлен» graceful), датасет (создание из подтверждённых проездов,
валидный экспорт zip: csv-формат + кропы + README, без секретов),
config lpr.* через /api/config (hot, без рестарта).
"""
import csv
import io
import json
import os
import sys
import time
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

pytestmark = pytest.mark.e2e


def _seed_confirmed(repo, tmp_crop_dir):
    """Подтверждённый проезд с кропом (in_db=1 + plateimg на диске)."""
    now = time.time()
    car = repo.upsert_car("E2E777LPR196", driver="LPR E2E")
    assert car is not None
    crop = os.path.join(str(tmp_crop_dir),
                        f"e2e-lpr-{int(now*1000)}.jpg")
    with open(crop, "wb") as f:
        f.write(b"\xff\xd8\xff\xdb fakejpeg-for-lpr-e2e")
    c = repo.add_crossing({"ts": now - 30, "cp": "entry",
                           "plate": "E2E777LPR196", "conf": 0.91,
                           "in_db": True, "driver": "LPR E2E",
                           "source": "camera-motion", "frame": "",
                           "plateimg": crop})
    return c, crop


# ------------------------------------------------------------------ API
def test_lpr_api_cards_and_graceful(kpp_server):
    base, auth = kpp_server["base_url"], kpp_server["auth"]
    H = {"Authorization": auth}
    j = kpp_server  # не используем
    import requests
    r = requests.get(f"{base}/api/lpr", headers=H)
    assert r.status_code == 200
    j = r.json()
    assert j["active"] == "fastplate"           # дефолт (config без lpr)
    assert j["ab_test"] == 0
    assert j["env_model"]                       # env KPP_LPR_MODEL или дефолт
    assert j["second_reader"] == "paddle"
    ids = {rd["id"] for rd in j["readers"]}
    assert ids == {"fastplate", "paddle"}
    by_id = {rd["id"]: rd for rd in j["readers"]}
    assert by_id["fastplate"]["active"] is True
    assert by_id["fastplate"]["status"]["available"] is True
    # PaddleOCR не установлен в anpr-venv — graceful «не установлен»
    assert by_id["paddle"]["status"]["available"] is False
    assert "не установлен" in by_id["paddle"]["status"]["detail"]
    assert isinstance(j["stats"], dict) and j["stats"]["n_main"] == 0
    assert j["ab_report"]["n"] == 0
    assert j["datasets"] == []


def test_lpr_api_config_hot(kpp_server):
    import requests
    base, auth = kpp_server["base_url"], kpp_server["auth"]
    H = {"Authorization": auth, "Content-Type": "application/json"}
    cfg = requests.get(f"{base}/api/config", headers=H).json()["config"]
    # ab_test + active — hot (restart_required не содержит kpp-shadow/kpp)
    cfg.setdefault("lpr", {})["ab_test"] = "50"
    cfg["lpr"]["active"] = "paddle"
    r = requests.post(f"{base}/api/config", headers=H,
                      data=json.dumps(cfg))
    assert r.status_code == 200, r.text
    j = r.json()
    assert "kpp-shadow" not in j.get("restart_required", [])
    assert "kpp" not in j.get("restart_required", [])
    j = requests.get(f"{base}/api/lpr", headers=H).json()
    assert j["active"] == "paddle" and j["ab_test"] == 50
    # невалидное значение — 400, диск не изменился
    cfg2 = requests.get(f"{base}/api/config", headers=H).json()["config"]
    cfg2["lpr"]["active"] = "nope"
    r = requests.post(f"{base}/api/config", headers=H,
                      data=json.dumps(cfg2))
    assert r.status_code == 400
    j = requests.get(f"{base}/api/lpr", headers=H).json()
    assert j["active"] == "paddle"
    # откат на дефолт
    cfg3 = requests.get(f"{base}/api/config", headers=H).json()["config"]
    cfg3["lpr"]["active"] = "fastplate"
    cfg3["lpr"]["ab_test"] = "off"
    r = requests.post(f"{base}/api/config", headers=H,
                      data=json.dumps(cfg3))
    assert r.status_code == 200, r.text
    j = requests.get(f"{base}/api/lpr", headers=H).json()
    assert j["active"] == "fastplate" and j["ab_test"] == 0


def test_lpr_api_dataset_and_export(kpp_server, tmp_path):
    import requests
    base, auth, repo = kpp_server["base_url"], kpp_server["auth"], \
        kpp_server["repo"]
    H = {"Authorization": auth, "Content-Type": "application/json"}
    # кроп — в shadow/crops (media-корень /media), как в живом shadow
    media_crop = os.path.join(ROOT, "shadow", "crops")
    os.makedirs(media_crop, exist_ok=True)
    c, crop = _seed_confirmed(repo, media_crop)
    try:
        r = requests.post(f"{base}/api/lpr/dataset", headers=H,
                          data=json.dumps(
                              {"name": "e2e-lpr-ds", "days": 1,
                               "cp": "entry"}))
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["ok"] and j["n"] == 1 and j["plates"] == 1, j
        # в списке
        j = requests.get(f"{base}/api/lpr", headers=H).json()
        ds = [x for x in j["datasets"] if x["name"] == "e2e-lpr-ds"]
        assert ds and ds[0]["n_crops"] == 1 and ds[0]["plates"] == 1
        # дубль — 400
        r = requests.post(f"{base}/api/lpr/dataset", headers=H,
                          data=json.dumps({"name": "e2e-lpr-ds", "days": 1}))
        assert r.status_code == 400
        # невалидное имя — 400
        r = requests.post(f"{base}/api/lpr/dataset", headers=H,
                          data=json.dumps(
                              {"name": "bad name", "days": 1}))
        assert r.status_code == 400
        # экспорт zip: валидный, csv-формат, кропы, README, без секретов
        r = requests.get(f"{base}/api/lpr/dataset/export?name=e2e-lpr-ds",
                         headers=H)
        assert r.status_code == 200
        assert "application/zip" in r.headers["Content-Type"]
        zf = zipfile.ZipFile(io.BytesIO(r.content))
        names = zf.namelist()
        assert "e2e-lpr-ds/README.md" in names
        assert "e2e-lpr-ds/dataset.csv" in names
        crops = [n for n in names if n.startswith("e2e-lpr-ds/crops/")]
        assert len(crops) == 1
        rows = list(csv.DictReader(io.StringIO(
            zf.read("e2e-lpr-ds/dataset.csv").decode("utf-8"))))
        assert len(rows) == 1
        assert set(rows[0].keys()) == \
            {"image_path", "plate_text", "plate_region"}
        assert rows[0]["plate_text"] == "E2E777LPR196"
        assert rows[0]["plate_region"] == "OTHER"   # RU
        assert zf.read(crops[0]).startswith(b"\xff\xd8")
        readme = zf.read("e2e-lpr-ds/README.md").decode("utf-8")
        assert "fast-plate-ocr train" in readme
        # grep: секреты/URL-камер в экспорт не попадают
        text = (zf.read("e2e-lpr-ds/dataset.csv").decode("utf-8") + readme)
        for bad in ("rtsp://", "e2e-pass-12345", "kpp-dev", "password=",
                    "api_key", "@127.0.0.1:8554"):
            assert bad not in text, bad
        # удаление
        r = requests.delete(f"{base}/api/lpr/dataset?name=e2e-lpr-ds",
                            headers=H)
        assert r.status_code == 200
        j = requests.get(f"{base}/api/lpr", headers=H).json()
        assert all(x["name"] != "e2e-lpr-ds" for x in j["datasets"])
    finally:
        try:
            os.remove(crop)
        except OSError:
            pass


def test_lpr_api_export_missing(kpp_server):
    import requests
    base, auth = kpp_server["base_url"], kpp_server["auth"]
    r = requests.get(f"{base}/api/lpr/dataset/export?name=ghost",
                     headers={"Authorization": auth})
    assert r.status_code == 404


# ------------------------------------------------------------------ UI
def test_lpr_ui_tab(kpp_server, page):
    """Вкладка LPR: карточки, active, paddle «не установлен», A/B."""
    base = kpp_server["base_url"]
    import requests
    H = {"Authorization": kpp_server["auth"],
         "Content-Type": "application/json"}
    # seed датасета для списка в UI
    repo = kpp_server["repo"]
    media_crop = os.path.join(ROOT, "shadow", "crops")
    os.makedirs(media_crop, exist_ok=True)
    _c, crop = _seed_confirmed(repo, media_crop)
    r = requests.post(f"{base}/api/lpr/dataset", headers=H,
                      data=json.dumps({"name": "e2e-ui-ds", "days": 1}))
    assert r.status_code == 200, r.text
    try:
        page.goto(f"{base}/")
        page.locator(".tabs .tab").nth(6).click()
        page.wait_for_function(
            "document.querySelector('#lpr-cards').innerText.indexOf"
            "('fast-plate-ocr') >= 0 && "
            "document.querySelector('#lpr-cards').innerText.indexOf"
            "('PaddleOCR') >= 0", timeout=30000)
        cards = page.locator("#lpr-cards").inner_text()
        assert "активная" in cards                      # fast-plate-ocr
        assert "не установлен" in cards                 # paddle graceful
        assert "KPP_LPR_MODEL" in page.locator("#lpr-env").inner_text()
        # A/B-селект и отчёт
        assert page.locator("#lpr-ab").count() == 1
        assert "A/B" in page.locator("#lpr-ab-report").inner_text()
        # live-статистика (dev-сервер без shadow — пусто)
        stats = page.locator("#lpr-stats").inner_text()
        assert "LPR-прогонов" in stats and "0" in stats
        # датасеты: e2e-ui-ds в списке + кнопки
        page.wait_for_function(
            "document.querySelector('#ds-list').rows.length > 1",
            timeout=5000)
        ds_rows = page.locator("#ds-list").inner_text()
        assert "e2e-ui-ds" in ds_rows
        assert page.locator("#ds-list button").count() >= 2
        # active-смена через UI (paddle — «задел», смена без рестарта)
        page.on("dialog", lambda d: d.accept())
        page.locator("[data-lpr-act='paddle']").click()
        page.wait_for_function(
            "document.querySelector('#lpr-ab-status').innerText.indexOf"
            "('Активная модель: paddle') >= 0", timeout=10000)
        # A/B-настройка через UI
        page.select_option("#lpr-ab", "50")
        page.locator("#lpr-ab-report").locator("xpath=..")  # noqa
        # кнопка «Применить» — рядом с селектом
        page.locator(".card", has_text="A/B-тест").get_by_role("button",
                                                               name="Применить") \
            .click()
        page.wait_for_function(
            "document.querySelector('#lpr-ab-status').innerText.indexOf"
            "('50%') >= 0", timeout=10000)
        # проверка config на диске
        cfg = requests.get(f"{base}/api/config",
                           headers={"Authorization":
                                    kpp_server["auth"]}).json()["config"]
        assert cfg["lpr"]["active"] == "paddle"
        assert str(cfg["lpr"]["ab_test"]) == "50"
        # скрин
        page.locator("#tab6").screenshot(
            path=os.path.join(ROOT, ".docs", "shots", "lpr_tab.png"))
        # откат (чтобы другие тесты видели дефолты)
        cfg["lpr"]["active"] = "fastplate"
        cfg["lpr"]["ab_test"] = "off"
        r = requests.post(f"{base}/api/config", headers=H,
                          data=json.dumps(cfg))
        assert r.status_code == 200, r.text
    finally:
        try:
            os.remove(crop)
        except OSError:
            pass
        requests.delete(f"{base}/api/lpr/dataset?name=e2e-ui-ds",
                        headers={"Authorization": kpp_server["auth"]})

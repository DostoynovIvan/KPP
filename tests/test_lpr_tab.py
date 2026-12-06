# -*- coding: utf-8 -*-
"""Faza 7.5: LPR-таб — unit (readers/A-B/датасеты/статистика/конфиг).

Живых LPR-запусков нет: readers — graceful-пути; A/B — логика +
ShadowMonitor._ab_second с mock read_crop. Кропы — фиктивные jpg-байты.
"""
import csv
import hashlib
import io
import json
import os
import sys
import time
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kpp.config_schema import validate_config  # noqa: E402
from kpp.config_v3 import validate_config_v3  # noqa: E402
from kpp.db import InMemoryRepo  # noqa: E402
from kpp.lpr import (  # noqa: E402
    CATALOG, SECOND_READER, LPRStats, ab_share, active_reader,
    create_dataset, delete_dataset, env_model, export_zip, list_datasets,
    pick_second, read_crop, reader_status)
from kpp.webui import classify_restart  # noqa: E402

CFG2 = {"schema": 2}
CFG3 = {"schema": 3}


def _full_cfg2() -> dict:
    """Полностью валидный v2-конфиг (как dev-сервер e2e)."""
    sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))
    from conftest import dev_config
    return dev_config(8780)


def _full_cfg3() -> dict:
    from kpp.config_v3 import migrate_v2_to_v3
    return migrate_v2_to_v3(_full_cfg2())


# ------------------------------------------------------------------ config
def test_lpr_config_v2_valid():
    ok, e = validate_config({**_full_cfg2(), "lpr": {"active": "paddle",
                                                     "ab_test": "50"}})
    assert ok, e
    ok, e = validate_config({**_full_cfg2(), "lpr": {"ab_test": 100}})
    assert ok, e
    ok, e = validate_config(_full_cfg2())  # без lpr — ок (forward-compat)
    assert ok, e


def test_lpr_config_v2_invalid():
    ok, e = validate_config({**_full_cfg2(), "lpr": {"active": "zzz"}})
    assert not ok and any("lpr.active" in x for x in e), e
    ok, e = validate_config({**_full_cfg2(), "lpr": {"ab_test": "banana"}})
    assert not ok and any("lpr.ab_test" in x for x in e), e
    ok, e = validate_config({**_full_cfg2(), "lpr": {"ab_test": 101}})
    assert not ok and any("lpr.ab_test" in x for x in e), e
    ok, e = validate_config({**_full_cfg2(), "lpr": "off"})
    assert not ok and any("lpr" in x for x in e), e


def test_lpr_config_v3_valid_invalid():
    ok, e = validate_config_v3({**_full_cfg3(), "lpr": {"active":
                                                        "fastplate",
                                                        "ab_test": 50}})
    assert ok, e
    ok, e = validate_config_v3({**_full_cfg3(), "lpr": {"active": "nope"}})
    assert not ok and any("lpr.active" in x for x in e), e
    ok, e = validate_config_v3({**_full_cfg3(), "lpr": {"ab_test": -1}})
    assert not ok and any("lpr.ab_test" in x for x in e), e


def test_lpr_hot_no_restart():
    assert classify_restart({"lpr": {}},
                            {"lpr": {"active": "paddle",
                                     "ab_test": 50}}) == []


# ------------------------------------------------------------------ readers
def test_catalog():
    assert "fastplate" in CATALOG and "paddle" in CATALOG
    assert CATALOG["fastplate"]["default"] is True
    assert SECOND_READER == "paddle"
    for rid in CATALOG:
        assert CATALOG[rid]["formats"]
        assert CATALOG[rid]["license"] in ("MIT", "Apache-2.0")


def test_active_reader_default_and_invalid():
    assert active_reader(None) == "fastplate"
    assert active_reader({"lpr": {"active": "paddle"}}) == "paddle"
    assert active_reader({"lpr": {"active": "zzz"}}) == "fastplate"


def test_env_model(monkeypatch):
    monkeypatch.setenv("KPP_LPR_MODEL", "cct-xs-v2-global-model")
    assert env_model() == "cct-xs-v2-global-model"
    monkeypatch.delenv("KPP_LPR_MODEL")
    assert env_model() == "cct-s-v2-global-model"


def test_reader_status_graceful(monkeypatch):
    # venv в репозитории есть — статус должен вернуться (fastplate доступен)
    st = reader_status(force=True)
    assert set(st) == set(CATALOG)
    assert st["fastplate"]["available"] is True
    # paddle в venv НЕ установлен (задел) — available=false, «не установлен»
    assert st["paddle"]["available"] is False
    assert "не установлен" in st["paddle"]["detail"]
    # venv отсутствует — graceful
    from kpp.lpr import readers as R
    monkeypatch.setattr(R, "LPR_PY", "/nonexistent/python")
    st2 = R.reader_status(force=True)
    assert st2["fastplate"]["available"] is False
    assert "anpr-venv" in st2["fastplate"]["detail"]


def test_read_crop_graceful():
    r = read_crop("/nonexistent/crop.jpg", "paddle")
    assert r["available"] is False and "кроп" in r["detail"]
    r = read_crop("/x.jpg", "zzz")
    assert r["available"] is False and "неизвестный" in r["detail"]


# ------------------------------------------------------------------ A/B
def test_ab_share_parsing():
    assert ab_share(None) == 0
    assert ab_share({}) == 0
    assert ab_share({"lpr": {"ab_test": "off"}}) == 0
    assert ab_share({"lpr": {"ab_test": "50"}}) == 50
    assert ab_share({"lpr": {"ab_test": 50}}) == 50
    assert ab_share({"lpr": {"ab_test": 0}}) == 0
    assert ab_share({"lpr": {"ab_test": 100}}) == 100
    assert ab_share({"lpr": {"ab_test": 101}}) == 100
    assert ab_share({"lpr": {"ab_test": -5}}) == 0
    assert ab_share({"lpr": {"ab_test": "banana"}}) == 0
    assert ab_share({"lpr": {"ab_test": True}}) == 0


def test_pick_second_stable_and_bounded():
    # стабильность: один номер — один ответ всегда
    for _ in range(10):
        assert len(set(pick_second("A123BB196", 50) for _ in range(5))) == 1
    # 0% и 100%
    plates = ["A123BB196", "B456CC196", "E789FF196", "K101LL196",
              "M202NN196", "O303PP196", "P404RR196", "C505SS196"]
    assert not any(pick_second(p, 0) for p in plates)
    assert all(pick_second(p, 100) for p in plates)
    # 50%: по 8 номерам — не все и не никто (вероятность ~1.5%)
    half = [pick_second(p, 50) for p in plates]
    assert any(half) and not all(half)
    # пустой номер — всегда False
    assert not pick_second("", 100)
    assert not pick_second("   ", 100)
    # кириллица и латиница одного номера — в одну группу
    assert pick_second("А123ВС196", 50) == pick_second("A123BB196", 50)


# ------------------------------------------------------------------ stats
def test_lpr_stats():
    s = LPRStats()
    assert s.summary()["n_main"] == 0
    s.on_main(12.0, 0.9, "fastplate")
    s.on_main(8.0, 0.7, "fastplate")
    s.on_ab(30.0, 0.8, True)
    s.on_ab(50.0, 0.4, False)
    j = s.summary()
    assert j["n_main"] == 2 and j["main_avg_latency_ms"] == 10.0
    assert j["main_avg_conf"] == 0.8 and j["last_main_reader"] == "fastplate"
    assert j["n_ab"] == 2 and j["ab_avg_latency_ms"] == 40.0
    assert j["ab_match"] == 1


def test_shadow_ab_second(monkeypatch):
    """ShadowMonitor._ab_second: mock read_crop → second_result в rec."""
    from kpp.shadow import ShadowMonitor
    mon = ShadowMonitor(mb_host="127.0.0.1", mb_port=1, mb_unit=1,
                        cams={}, log_dir="/tmp/kpp-lpr-test",
                        ab_share=100, active_reader="fastplate",
                        lpr_stats=LPRStats())
    calls = []

    def fake_read_crop(path, reader, timeout=60):
        calls.append((path, reader))
        return {"available": True, "text": "A123BB196", "conf": 0.88,
                "latency_ms": 42.0, "reader": reader, "detail": ""}

    from kpp.lpr import readers as R
    monkeypatch.setattr(R, "read_crop", fake_read_crop)
    # read_crop импортируется в _ab_second из .lpr — патчим там
    import kpp.lpr as lpr_pkg
    monkeypatch.setattr(lpr_pkg, "read_crop", fake_read_crop)
    rec = {}
    mon._ab_second(rec, "A123BB196", "/tmp/crop.jpg")
    assert calls == [("/tmp/crop.jpg", SECOND_READER)]
    sr = json.loads(rec["second_result"])
    assert sr["match"] is True and sr["text"] == "A123BB196"
    assert sr["conf"] == 0.88 and sr["latency_ms"] == 42.0
    assert mon.lpr_stats.summary()["n_ab"] == 1
    # несовпадение (кириллица/нормализация)
    monkeypatch.setattr(lpr_pkg, "read_crop",
                        lambda p, r, timeout=60: {
                            "available": True, "text": "B999XX196",
                            "conf": 0.5, "latency_ms": 10.0,
                            "reader": r, "detail": ""})
    rec2 = {}
    mon._ab_second(rec2, "A123BB196", "/tmp/crop.jpg")
    assert json.loads(rec2["second_result"])["match"] is False
    # доля 0 — не вызывается
    mon.ab_share = 0
    calls.clear()
    monkeypatch.setattr(lpr_pkg, "read_crop", fake_read_crop)
    rec3 = {}
    mon._ab_second(rec3, "A123BB196", "/tmp/crop.jpg")
    assert calls == [] and "second_result" not in rec3
    # ошибка read_crop — crash нет, rec чист
    def boom(p, r, timeout=60):
        raise RuntimeError("x")
    monkeypatch.setattr(lpr_pkg, "read_crop", boom)
    rec4 = {}
    mon._ab_second(rec4, "A123BB196", "/tmp/crop.jpg")
    assert rec4 == {}


# ------------------------------------------------------------------ датасеты
@pytest.fixture()
def ds_env(tmp_path, monkeypatch):
    """Repo с подтверждёнными проездами + кропы; датасеты — в tmp."""
    from kpp.lpr import datasets as D
    root = str(tmp_path / "datasets")
    monkeypatch.setattr(D, "dataset_root", lambda: root)
    os.makedirs(root, exist_ok=True)
    repo = InMemoryRepo()
    repo.upsert_car("A123BB196", driver="Тест")
    repo.upsert_car("M202NN196", driver="Второй")
    now = time.time()
    crops = {}
    for i, (plate, in_db) in enumerate([("A123BB196", True),
                                        ("M202NN196", True),
                                        ("B111AA196", False),   # не в базе
                                        ("A123BB196", True)]):
        crop = tmp_path / f"crop{i}.jpg"
        crop.write_bytes(b"\xff\xd8\xff\xdb fakejpeg" + str(i).encode())
        crops[plate] = str(crop)
        repo.add_crossing({"ts": now - 100 + i, "cp": "entry" if i % 2
                           else "exit", "plate": plate, "conf": 0.9,
                           "in_db": in_db, "plateimg": str(crop)})
    # подтверждённый без кропа — пропускается
    repo.add_crossing({"ts": now - 50, "cp": "entry", "plate": "M202NN196",
                       "conf": 0.9, "in_db": True, "plateimg": ""})
    return repo, now, crops


def test_dataset_create(ds_env):
    repo, now, _ = ds_env
    res = create_dataset(repo, "ds1", now - 3600, now)
    assert res["ok"] and res["n"] == 3 and res["plates"] == 2, res
    lst = list_datasets()
    assert any(x["name"] == "ds1" and x["n_crops"] == 3
               and x["plates"] == 2 for x in lst), lst
    # CSV в формате fpo: image_path,plate_text,plate_region
    import kpp.lpr.datasets as D
    ddir = os.path.join(D.dataset_root(), "ds1")
    with open(os.path.join(ddir, "dataset.csv"), encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 3
    assert set(rows[0].keys()) == {"image_path", "plate_text", "plate_region"}
    assert all(r["plate_text"] in ("A123BB196", "M202NN196") for r in rows)
    assert all(os.path.exists(os.path.join(ddir, r["image_path"]))
               for r in rows)
    # BY → Belarus, RU → OTHER (region-маппинг)
    repo2 = InMemoryRepo()
    repo2.upsert_car("1234AA")  # BY: 1234AA
    c2 = repo2.add_crossing({"ts": time.time() - 10, "cp": "entry",
                             "plate": "1234AA", "conf": 0.9, "in_db": True,
                             "plateimg": _tmp_crop(repo2)})
    res2 = create_dataset(repo2, "dsby", time.time() - 3600, time.time())
    assert res2["ok"]
    with open(os.path.join(D.dataset_root(), "dsby", "dataset.csv"),
              encoding="utf-8") as f:
        rows2 = list(csv.DictReader(f))
    assert rows2[0]["plate_region"] == "Belarus"
    assert res2["n"] == 1


def _tmp_crop(repo):
    import tempfile
    p = os.path.join(tempfile.gettempdir(),
                     f"kpp_ds_crop_{int(time.time()*1000)}{os.urandom(2).hex()}.jpg")
    with open(p, "wb") as f:
        f.write(b"\xff\xd8\xff\xdb x")
    return p


def test_dataset_errors(ds_env):
    repo, now, _ = ds_env
    res = create_dataset(repo, "bad name!", now - 3600, now)
    assert not res["ok"]
    assert create_dataset(repo, "ds1", now - 3600, now)["ok"]
    res = create_dataset(repo, "ds1", now - 3600, now)  # дубль
    assert not res["ok"] and "существует" in res["error"]
    res = create_dataset(repo, "empty", now + 3600, now + 7200)
    assert not res["ok"]
    lst = [x["name"] for x in list_datasets()]
    assert "empty" not in lst


def test_dataset_cp_filter(ds_env):
    repo, now, _ = ds_env
    res = create_dataset(repo, "dsentry", now - 3600, now, cp="entry")
    # entry подтверждённые: M202NN (i=1), A123BB (i=3); B111 (не в базе) — нет
    assert res["ok"] and res["n"] == 2, res


def test_dataset_export_zip_no_secrets(ds_env):
    repo, now, _ = ds_env
    create_dataset(repo, "dz", now - 3600, now)
    z = export_zip("dz")
    assert z is not None
    zf = zipfile.ZipFile(io.BytesIO(z))
    names = zf.namelist()
    assert f"dz/README.md" in names and "dz/dataset.csv" in names
    assert sum(1 for n in names if n.startswith("dz/crops/")) == 3
    content = b"".join(zf.read(n) for n in names if not n.endswith(".jpg"))
    text = content.decode("utf-8")
    assert "image_path,plate_text,plate_region" in text
    assert "fast-plate-ocr train" in text
    # grep: секреты/URL-камер в экспорт не попадают
    low = text.lower()
    for bad in ("rtsp://", "password", "e2e-pass", "kpp-dev", "@:", "api-key"):
        assert bad not in low, bad
    assert export_zip("nope") is None
    assert delete_dataset("dz")
    assert not any(x["name"] == "dz" for x in list_datasets())


def test_dataset_delete_missing(ds_env):
    assert delete_dataset("ghost") is False

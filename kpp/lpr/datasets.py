# -*- coding: utf-8 -*-
"""ФАЗА 7.5: датасет-коллектор из подтверждённых проездов.

Подтверждённый проезд = строка KPP_CROSSINGS с in_db=1 (номер в KPP_CARS,
т.е. человек подтвердил машину) + сохранённый кроп (plateimg; кропы
пишет shadow при LPR: shadow/crops).

Формат датасета — канон fast-plate-ocr fine-tune:
  kpp/datasets/<name>/
    crops/<epochms>_<plate>.jpg   (кроп, копия из shadow/crops)
    dataset.csv                   (image_path,plate_text,plate_region)

Экспорт — zip: dataset.csv + crops/ + README.md (как гонять fine-tune CLI).
В экспорт НЕ попадают секреты/URL-камер (только кропы + CSV + README).
"""
from __future__ import annotations

import csv
import io
import os
import re
import shutil
import time
import zipfile
from typing import Optional

from ..plate import classify, normalize_plate

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# region-маппинг kpp.plate.classify → метки fast-plate-ocr (region-head:
# «Belarus» есть в метках; RU/KZ — в метках вендора нет, ставим «OTHER»
# как «текст решает формат» — док .docs/lpr-training.md §4).
_REGION_MAP = {"RU": "OTHER", "KZ": "OTHER", "BY": "Belarus",
               "EU": "OTHER", "OTHER": "OTHER", "UNKNOWN": "OTHER"}


def dataset_root() -> str:
    """Корень датасетов: <root>/kpp/datasets (рядом с пакетом)."""
    d = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "datasets")
    os.makedirs(d, exist_ok=True)
    return d


def _valid(name: str) -> bool:
    return bool(NAME_RE.match(name or ""))


def _dataset_dir(name: str) -> Optional[str]:
    if not _valid(name):
        return None
    d = os.path.join(dataset_root(), name)
    return d if os.path.isdir(d) else None


def create_dataset(repo, name: str, t0: float, t1: float,
                   cp: Optional[str] = None) -> dict:
    """Собрать датасет из подтверждённых проездов за [t0, t1).

    Возвращает: {"ok": bool, "error": str, "name", "n": int,
    "plates": int, "skipped": int}.
    """
    if not _valid(name):
        return {"ok": False, "error": "name: 1-64 символа [A-Za-z0-9._-]",
                "n": 0, "plates": 0, "skipped": 0}
    d = os.path.join(dataset_root(), name)
    if os.path.exists(d):
        return {"ok": False, "error": f"датасет «{name}» уже существует",
                "n": 0, "plates": 0, "skipped": 0}
    crops_dir = os.path.join(d, "crops")
    os.makedirs(crops_dir, exist_ok=True)
    try:
        rows = repo.query_crossings(t0, t1, cp=cp, in_db="known",
                                    limit=5000)
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(d, ignore_errors=True)
        return {"ok": False, "error": f"query: {type(e).__name__}",
                "n": 0, "plates": 0, "skipped": 0}
    rows = [r for r in rows if r and r.plate]
    n_crops, n_plates, n_skip = 0, 0, 0
    seen_plates: set = set()
    tmp_csv = os.path.join(d, "dataset.csv.tmp")
    for r in sorted(rows, key=lambda x: x.ts):
        norm = normalize_plate(r.plate)
        if not norm or not r.plateimg or not os.path.exists(r.plateimg):
            n_skip += 1
            continue
        ext = os.path.splitext(r.plateimg)[1] or ".jpg"
        fn = f"{int(r.ts * 1000)}_{norm}{ext}"
        try:
            shutil.copy2(r.plateimg, os.path.join(crops_dir, fn))
        except OSError:
            n_skip += 1
            continue
        with open(tmp_csv, "a", newline="", encoding="utf-8") as f:
            if n_crops == 0:
                f.write("image_path,plate_text,plate_region\n")
            region = _REGION_MAP.get(classify(norm), "OTHER")
            csv.writer(f).writerow([f"crops/{fn}", norm, region])
        n_crops += 1
        if norm not in seen_plates:
            seen_plates.add(norm)
            n_plates += 1
    if n_crops:
        os.replace(tmp_csv, os.path.join(d, "dataset.csv"))
    elif os.path.exists(tmp_csv):
        os.remove(tmp_csv)
    if not n_crops:
        os.rmdir(crops_dir)
        os.rmdir(d)
        return {"ok": False,
                "error": "подтверждённых проездов с кропом за период нет",
                "n": 0, "plates": 0, "skipped": n_skip}
    # метка создания (для list_datasets)
    with open(os.path.join(d, ".created"), "w", encoding="utf-8") as f:
        f.write(str(int(time.time())))
    return {"ok": True, "error": "", "name": name, "n": n_crops,
            "plates": n_plates, "skipped": n_skip}


def list_datasets() -> list[dict]:
    """Список датасетов: [{name, n_crops, plates, created_ts}] (по новизне)."""
    out = []
    for name in sorted(os.listdir(dataset_root()), reverse=True):
        d = _dataset_dir(name)
        if d is None:
            continue
        csv_path = os.path.join(d, "dataset.csv")
        n_crops = 0
        plates: set = set()
        if os.path.exists(csv_path):
            with open(csv_path, encoding="utf-8") as f:
                for row in csv.DictReader(f):
                    n_crops += 1
                    if row.get("plate_text"):
                        plates.add(row["plate_text"])
        created = 0
        cf = os.path.join(d, ".created")
        if os.path.exists(cf):
            try:
                created = int(open(cf, encoding="utf-8").read().strip())
            except (ValueError, OSError):
                pass
        out.append({"name": name, "n_crops": n_crops,
                    "plates": len(plates), "created_ts": created})
    return out


README = """# Датасет для fine-tune fast-plate-ocr (КПП LPR)

Состав:
  dataset.csv  — image_path,plate_text,plate_region (формат fine-tune CLI)
  crops/       — кропы номеров (JPG) из подтверждённых проездов KPP
                 (номер в базе KPP_CARS + кроп из shadow/crops)

Подтверждение: только проезды с in_db=1 (машина подтверждена в базе) —
неподтверждённые/недочитанные номера в датасет НЕ попали.
Регион: BY → «Belarus» (метка region-head), RU/KZ/EU → «OTHER»
(формат решает текст; region-head RU/KZ в метках вендора нет).

## Дообучение (CLI fast-plate-ocr, из .docs/lpr-training.md)

1. Разбейте датасет на train/val (80/20 по строкам CSV):
   head -n $(( $(wc -l < dataset.csv) * 8 / 10 )) dataset.csv > train.csv
   tail -n +$(( $(wc -l < dataset.csv) * 8 / 10 + 1 )) dataset.csv > val.csv
2. Fine-tune от pretrain-веса (hub-модель cct-s-v2-global-model):
   fast-plate-ocr train \\
     --annotations train.csv \\
     --val-annotations val.csv \\
     --weights-path <hub-веса cct-s-v2-global-model.onnx> \\
     --model-config-file <cct_s_v2_global_model_config.yaml> \\
     --plate-config-file <cct_s_v2_global_plate_config.yaml>
   (конфиги — из release-ассетов hub-модели; полный CLI — в доках
   fast-plate-ocr, раздел Training)
3. Валидация → экспорт ONNX → кастомная модель появляется в LPR-табе
   (config lpr.active + env KPP_LPR_MODEL) и проверяется A/B-тестом
   (lpr.ab_test) на своих проездах.

После дообучения: A/B-тест (LPR-таб) сравнивает кастомную модель с
текущей на подтверждённых номерах (accuracy + latency).

Датасет собран автоматически KPP LPR-табом; секреты/URL-камер в него
не попадают.
"""


def export_zip(name: str) -> Optional[bytes]:
    """zip: dataset.csv + crops/ + README.md. None — датасет не найден."""
    d = _dataset_dir(name)
    if d is None:
        return None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{name}/README.md", README)
        csv_path = os.path.join(d, "dataset.csv")
        if os.path.exists(csv_path):
            z.write(csv_path, f"{name}/dataset.csv")
        for fn in sorted(os.listdir(os.path.join(d, "crops"))):
            p = os.path.join(d, "crops", fn)
            if os.path.isfile(p):
                z.write(p, f"{name}/crops/{fn}")
    return buf.getvalue()


def delete_dataset(name: str) -> bool:
    d = _dataset_dir(name)
    if d is None:
        return False
    shutil.rmtree(d, ignore_errors=True)
    return True

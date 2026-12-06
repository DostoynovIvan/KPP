# -*- coding: utf-8 -*-
"""ФАЗА 7.5: плагинные LPR-readers (LPR-таб).

Интерфейс: reader = {id, name, ...} из CATALOG; статус и чтение кропа —
subprocess'ом под anpr-venv (envs/anpr/bin/python), т.е. «смена reader'а
без правки ядра»: ядро anpr-pipeline (site-packages) не модифицируется,
a p1-путь (scripts/lpr_snap.py + FastPlateOcr) остаётся активным дефолтом.

KPP_LPR_MODEL (env live-сервиса) — текущая live-модель fast-plate-ocr
(hub-модель); показывается в карточке (readers.env_model).
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Optional

# <root>/kpp/lpr/readers.py -> root
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
LPR_PY = os.path.join(ROOT, "envs", "anpr", "bin", "python")

# Каталог readers (LPR-таб, карточки). Статус (доступен/версия) — из
# reader_status(); «active» — из config lpr.active (по умолчанию fastplate).
CATALOG: dict[str, dict] = {
    "fastplate": {
        "id": "fastplate",
        "name": "fast-plate-ocr",
        "license": "MIT",
        "engine": "ONNX Runtime · cct-s-v2-global-model",
        "formats": ["RU", "KZ", "BY", "EU"],
        "fine_tune": "CLI `fast-plate-ocr train` (CSV image_path,plate_text,"
                     "plate_region) — см. .docs/lpr-training.md",
        "default": True,
        "desc": "Активный дефолт (p1-путь): миллисекунды на кроп, "
                "region-head 60 стран (Belarus в метках).",
    },
    "paddle": {
        "id": "paddle",
        "name": "PaddleOCR (PP-OCRv6)",
        "license": "Apache-2.0",
        "engine": "Paddle → ONNX/OpenVINO · кастомный charset",
        "formats": ["RU"],
        "fine_tune": "полный тренинг-пайплайн PaddleOCR (character_dict) — "
                     "см. .docs/lpr-training.md",
        "default": False,
        "desc": "Задел (A/B): независимый от fast-plate-ocr путь; детектор "
                "общий (fast-alpr), распознаватель — PP-OCRv6-recognition.",
    },
}

# ------------------------------------------------------------------ статус
_STATUS_TTL = 300.0          # сек, кэш статуса readers
_status_cache: dict = {"ts": 0.0, "value": None}


def reader_status(force: bool = False) -> dict:
    """Статус readers из anpr-venv (subprocess, кэш 300 c).

    Возвращает: {reader_id: {"available": bool, "version": str,
    "detail": str}}. При недоступности venv — fastplate available=false
    (честный статус, crash нет).
    """
    now = time.time()
    if (not force and _status_cache["value"] is not None
            and now - _status_cache["ts"] < _STATUS_TTL):
        return _status_cache["value"]
    out: dict = {rid: {"available": False, "version": "",
                       "detail": ""} for rid in CATALOG}
    if not os.path.exists(LPR_PY):
        for v in out.values():
            v["detail"] = "anpr-venv не найден (envs/anpr)"
        _status_cache.update(ts=now, value=out)
        return out
    try:
        r = subprocess.run(
            [LPR_PY, os.path.join(ROOT, "scripts", "lpr_readers.py"),
             "--check"],
            capture_output=True, text=True, timeout=90)
        data = json.loads(r.stdout.strip().splitlines()[-1])
        for rid, v in data.items():
            if rid in out:
                out[rid] = {"available": bool(v.get("available")),
                            "version": str(v.get("version") or ""),
                            "detail": str(v.get("detail") or "")}
    except Exception as e:  # noqa: BLE001 — статус, не падение
        for v in out.values():
            v["detail"] = v["detail"] or f"проверка недоступна: " \
                                       f"{type(e).__name__}"
    _status_cache.update(ts=now, value=out)
    return out


def active_reader(cfg: Optional[dict]) -> str:
    """Активный reader из config: lpr.active ∈ {fastplate, paddle};
    дефолт — fastplate (p1-путь). Некорректное значение → fastplate."""
    lpr = (cfg or {}).get("lpr")
    v = lpr.get("active", "fastplate") if isinstance(lpr, dict) else "fastplate"
    return v if v in CATALOG else "fastplate"


def env_model() -> str:
    """Текущая live-модель fast-plate-ocr из env KPP_LPR_MODEL
    (hub-модель; пусто — дефолт cct-s-v2-global-model)."""
    return os.environ.get("KPP_LPR_MODEL", "") or "cct-s-v2-global-model"


# ------------------------------------------------------------------ чтение
def read_crop(crop_path: str, reader_id: str, timeout: int = 60) -> dict:
    """OCR кропа данным reader'ом (subprocess anpr-venv).

    Возвращает: {"available": bool, "text": str, "conf": float,
    "latency_ms": float, "detail": str, "reader": str}.
    PaddleOCR-неустановлен → available=false + detail «не установлен»
    (crash нет). Секреты/URL в ответ не попадают (только текст номера).
    """
    if reader_id not in CATALOG:
        return {"available": False, "text": "", "conf": 0.0,
                "latency_ms": 0.0, "reader": reader_id,
                "detail": "неизвестный reader"}
    if not os.path.exists(crop_path):
        return {"available": False, "text": "", "conf": 0.0,
                "latency_ms": 0.0, "reader": reader_id,
                "detail": "кроп не найден"}
    if not os.path.exists(LPR_PY):
        return {"available": False, "text": "", "conf": 0.0,
                "latency_ms": 0.0, "reader": reader_id,
                "detail": "anpr-venv не найден (envs/anpr)"}
    t0 = time.monotonic()
    try:
        r = subprocess.run(
            [LPR_PY, os.path.join(ROOT, "scripts", "lpr_crop.py"),
             str(crop_path), "--reader", reader_id],
            capture_output=True, text=True, timeout=timeout)
        data = json.loads(r.stdout.strip().splitlines()[-1])
        return {"available": bool(data.get("available", False)),
                "text": str(data.get("text") or ""),
                "conf": float(data.get("conf") or 0.0),
                "latency_ms": float(data.get("latency_ms") or
                                    (time.monotonic() - t0) * 1000.0),
                "reader": reader_id,
                "detail": str(data.get("detail") or "")}
    except subprocess.TimeoutExpired:
        return {"available": False, "text": "", "conf": 0.0,
                "latency_ms": (time.monotonic() - t0) * 1000.0,
                "reader": reader_id, "detail": f"таймаут >{timeout}s"}
    except Exception as e:  # noqa: BLE001
        return {"available": False, "text": "", "conf": 0.0,
                "latency_ms": (time.monotonic() - t0) * 1000.0,
                "reader": reader_id,
                "detail": f"{type(e).__name__}"}

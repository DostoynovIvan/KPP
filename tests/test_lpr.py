# -*- coding: utf-8 -*-
"""Слой D: ONNX-инференс anpr-pipeline на СИНТЕТИКЕ (без живых систем).

Только под python venv:  scripts/test_product.py --lpr
(внутренне envs/anpr/bin/python -m pytest tests/test_lpr.py -m lpr).

Проверяем:
  1. КZ/BY-форматы (патч deploy/anpr-format-patch): парсинг + порядок vs es;
  2. настоящий конвейер (YOLO-детектор + cct-s-v2 OCR + postprocess) на
     синтетических табличках RU/KZ/BY;
  3. OSD-кадр (таймкод + «Camera 01»): после kpp.osd_mask маска табличку в
     центре не трогает, а OSD-зоны детектором не выдаются как таблички.
"""
from __future__ import annotations

import os
import sys

import numpy as np
import pytest

pytestmark = pytest.mark.lpr

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

cv2 = pytest.importorskip("cv2")
pytest.importorskip("anpr")

from anpr.detector.fast_alpr import FastAlprDetector        # noqa: E402
from anpr.ocr.fast_plate import FastPlateOcr                # noqa: E402
from anpr.pipeline import infer_image                       # noqa: E402
from anpr.postprocess.formats import FORMATS, parse_plate   # noqa: E402

from kpp.osd_mask import mask_osd                           # noqa: E402

FMTS = (FORMATS["ru"], FORMATS["kz"], FORMATS["by"])

# зоны OSD (те же дефолты, что kpp.osd_mask.DEFAULTS)
TL_W, TL_H, BR_X, BR_Y = 0.62, 0.085, 0.65, 0.915


# ---------------------------------------------------------------- unit: форматы

def test_format_kz_parse():
    p, s = parse_plate("B777B", (FORMATS["kz"],))
    assert p is not None and p.country == "kz"
    assert p.canonical == "B777B" and p.letters == "BB" and p.digits == "777"


def test_format_by_parse():
    for t in ("1234AA", "1234AAA"):
        p, _ = parse_plate(t, (FORMATS["by"],))
        assert p is not None and p.country == "by", t
        assert p.canonical == t


def test_format_by_vs_es_order():
    # 3 буквы (все согласные) подходит и BY, и ES — решает порядок .env
    p, _ = parse_plate("1234BDF", (FORMATS["by"], FORMATS["es"]))
    assert p.country == "by"
    p, _ = parse_plate("1234BDF", (FORMATS["es"], FORMATS["by"]))
    assert p.country == "es"


def test_format_ru_untouched():
    p, _ = parse_plate("A123BC196", (FORMATS["ru"],))
    assert p is not None and p.country == "ru" and p.canonical == "A123BC196"


# ------------------------------------------------------------------ синтетика

def plate_img(text: str, h: int = 160, w: int = 560) -> np.ndarray:
    """Синтетическая табличка: белая плашка, тёмная рамка, текст ~88% ширины."""
    img = np.full((h, w, 3), 245, np.uint8)
    cv2.rectangle(img, (4, 4), (w - 5, h - 5), (20, 20, 20), 6)
    scale = 3.0
    tw = th = 0
    for scale in (3.0, 2.8, 2.6, 2.4, 2.2, 2.0, 1.8, 1.6):
        tw, th = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, scale, 8)[0]
        if tw <= 0.88 * (w - 20) and th <= 0.8 * (h - 20):
            break
    cv2.putText(img, text, ((w - tw) // 2, (h + th) // 2),
                cv2.FONT_HERSHEY_SIMPLEX, scale, (15, 15, 15), 8)
    return img


def osd_frame() -> np.ndarray:
    """Кадр 640x360 как у Hikvision: тёмный фон, таймкод TL, «Camera 01» BR,
    синтетическая RU-табличка по центру."""
    img = np.full((360, 640, 3), 60, np.uint8)
    img[180:, :] = 90                                   # «дорога»
    cv2.putText(img, "12.06.2026 01:23:45", (10, 26),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (250, 250, 250), 2)
    cv2.putText(img, "Camera 01", (640 - 110, 348),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (250, 250, 250), 2)
    p = plate_img("A123BC196", h=110, w=330)
    y0, x0 = (360 - 110) // 2, (640 - 330) // 2
    img[y0:y0 + 110, x0:x0 + 330] = p
    return img


@pytest.fixture(scope="module")
def models():
    return FastAlprDetector(), FastPlateOcr()


def _center_plate(reads):
    W, H = 640, 360
    cands = []
    for pr in reads:
        d = pr.detection
        cx, cy = (d.bbox.x1 + d.bbox.x2) / 2, (d.bbox.y1 + d.bbox.y2) / 2
        in_tl = cx < TL_W * W and cy < TL_H * H
        in_br = cx > BR_X * W and cy > BR_Y * H
        cands.append((in_tl, in_br, pr))
    return cands


# ----------------------------------------------------------------- ONNX: RU/KZ/BY

@pytest.mark.parametrize("text,country", [
    ("A123BC196", "ru"),
    ("B777B", "kz"),
    ("1234AA", "by"),
])
def test_onnx_synth_plate(models, text, country):
    det, ocr = models
    reads = infer_image(plate_img(text), det, ocr, formats=FMTS)
    assert reads, f"{text}: детектор ничего не нашёл"
    pr = reads[0]
    assert pr.is_valid, f"{text}: raw={pr.raw_text!r} не распознано"
    assert pr.parsed.country == country, f"{text}: country={pr.parsed.country}"
    assert pr.parsed.canonical == text, f"{text}: {pr.parsed.canonical!r}"


# ------------------------------------------------------------- ONNX: OSD-маска

def test_onnx_osd_frame_mask(models):
    det, ocr = models
    frame = osd_frame()
    before = infer_image(frame, det, ocr, formats=FMTS)
    print(f"\n[OSD] без маски: {[(pr.raw_text, pr.parsed.country if pr.parsed else None) for pr in before]}")
    for in_tl, in_br, pr in _center_plate(before):
        if in_tl or in_br:
            print(f"[OSD] бЕЗ маски OSD-текст детектится как табличка: {pr.raw_text!r}")
    assert any(not in_tl and not in_br for in_tl, in_br, _ in _center_plate(before)), \
        "без маски: центральная табличка не обнаружена"

    masked = mask_osd(frame)
    # центр (табличка) не задет маской
    assert masked[120:240, 155:485].mean() > 100
    after = infer_image(masked, det, ocr, formats=FMTS)
    print(f"[OSD] с маской:  {[(pr.raw_text, pr.parsed.country if pr.parsed else None) for pr in after]}")
    assert after, "с маской: табличка в центре пропала"
    for in_tl, in_br, pr in _center_plate(after):
        assert not (in_tl or in_br), \
            f"с маской: OSD-зона выдаёт детект {pr.raw_text!r} — маска не сработала"
    center = [pr for in_tl, in_br, pr in _center_plate(after) if not (in_tl or in_br)]
    assert any(pr.is_valid and pr.raw_text and pr.raw_text.startswith("A123")
               for pr in center), \
        f"с маской: табличка в центре не распознана: {[(p.raw_text) for p in center]}"

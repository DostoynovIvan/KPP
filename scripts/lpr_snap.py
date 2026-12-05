#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""LPR v2: anpr-pipeline (YOLOv9-t ONNX детектор + fast-plate-ocr) -> номер.

Запуск:  envs/anpr/bin/python scripts/lpr_snap.py <frame.jpg> [--scale 1.5]
Вывод:   JSON {plate, conf, candidates:[{text, conf, rect}]}  (plate=null если нет).

Точность доводим по реальным проездам (shadow снапит при движении; кадр
1280px из конфига shadow.snap_width). Нормализация — kpp.plate.normalize_plate.
Провод детектора: табличка ~>=200px по ширине в кадре (проверено 2026-12-05).
"""
import sys, os, json, argparse, dataclasses
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# anpr-pipeline требует pepper в настройках (у нас storage/HMAC не используется)
os.environ.setdefault("ANPR_PLATE_HMAC_PEPPER", "0" * 64)


def _build_models():
    from anpr.config import Settings
    from anpr.detector.fast_alpr import FastAlprDetector
    from anpr.ocr.fast_plate import FastPlateOcr
    settings = Settings(plate_hmac_pepper="0" * 64)
    det = FastAlprDetector(model_name=settings.detector_model,
                           conf_threshold=settings.detector_conf_threshold)
    reader = FastPlateOcr(model_name=settings.ocr_model, device=settings.device)
    return det, reader, settings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("frame")
    ap.add_argument("--scale", type=float, default=1.0,
                    help="апскейл малого кадра (совместимость со старым easyocr-вызовом)")
    args = ap.parse_args()

    import cv2
    img = cv2.imread(args.frame)
    if img is None:
        print(json.dumps({"plate": None, "conf": 0.0, "candidates": []}))
        return
    h, w = img.shape[:2]
    # детектор не видит таблички <~200px: апскейлим малые кадры до >=960px
    target = int(w * max(args.scale, 1.0))
    if w < 960 and target > w:
        img = cv2.resize(img, (target, int(h * target / w)),
                         interpolation=cv2.INTER_CUBIC)

    det, reader, settings = _build_models()
    from anpr.pipeline import infer_image
    reads = infer_image(img, det, reader, formats=settings.plate_format_list)

    cands = []
    for r in reads:
        d = dataclasses.asdict(r)
        o = d.get("ocr") or {}
        bbox = (d.get("detection") or {}).get("bbox") or {}
        text = o.get("text") or ""
        p = None
        try:
            from kpp.plate import normalize_plate
            p = normalize_plate(text)
        except Exception:
            pass
        cands.append({"text": text, "plate": p, "conf": round(float(o.get("confidence") or 0), 4),
                      "rect": (bbox.get("x1"), bbox.get("y1"), bbox.get("x2"), bbox.get("y2"))})
    cands.sort(key=lambda c: c["conf"], reverse=True)
    best = cands[0] if cands else None
    # нормализованный номер: лучший кандидат с непустым plate
    plate = None
    conf = 0.0
    if best:
        for c in cands:
            if c["plate"]:
                plate, conf = c["plate"], c["conf"]
                break
        if plate is None:
            conf = best["conf"]
    print(json.dumps({"plate": plate, "conf": conf, "candidates": cands},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()

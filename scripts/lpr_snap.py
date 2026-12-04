#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""LPR v1: OCR кадра -> номер (easyocr ru, env `ocr`, CPU).

Запуск:  envs/ocr/bin/python scripts/lpr_snap.py <frame.jpg> [--scale 1.6]
Вывод:   JSON {plate, conf, candidates:[{text,conf}]}  (plate=null если нет).

Точность доведём по реальным проездам (shadow складывает кадры при
канте DI). Нормализация — kpp.plate.normalize_plate.
"""
import sys, os, json, argparse
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import re
import cv2
from kpp.plate import normalize_plate

PLATE_RE = re.compile(
    r"^\s*([A-ZА-ЯЁ0-9]{1,3}[\s-]?[0-9]{2,4}[\s-]?[0-9]{0,3})\s*$")
# допустимые символы для белого списка OCR
WHITELIST = "АВЕКМНОРСТУХ0123456789"


def find_plates(img, scale=1.6):
    import easyocr
    reader = easyocr.Reader(["ru"], gpu=False, verbose=False,
                            model_storage_directory="/home/ivan/.cache/easyocr")
    img = cv2.resize(img, None, fx=scale, fy=scale,
                     interpolation=cv2.INTER_CUBIC)
    h, w = img.shape[:2]
    # зона поиска: нижние 75% кадра (номер не в небе)
    roi = img[int(h * 0.05):int(h * 0.95), :]
    res = reader.readtext(roi, paragraph=False,
                          text_threshold=0.4, low_text=0.3, min_size=16)
    out = []
    for box, text, conf in res:
        t = re.sub(r"\s+", "", text.upper())
        if re.fullmatch(r"[A-ZА-ЯЁ0-9]{6,12}", t):
            norm = normalize_plate(t)
            if norm:
                out.append({"text": t, "plate": norm, "conf": round(float(conf), 3)})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("frame")
    ap.add_argument("--scale", type=float, default=1.6)
    a = ap.parse_args()
    img = cv2.imread(a.frame)
    if img is None:
        print(json.dumps({"plate": None, "error": "no frame"}))
        return 1
    cands = find_plates(img, a.scale)
    best = max(cands, key=lambda c: c["conf"]) if cands else None
    print(json.dumps({"plate": best["plate"] if best else None,
                      "conf": best["conf"] if best else 0.0,
                      "candidates": cands[:10]}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

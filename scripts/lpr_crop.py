#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""LPR 7.5: OCR одного кропа выбранным reader'ом (anpr-venv).

Запуск:  envs/anpr/bin/python scripts/lpr_crop.py <crop.jpg> --reader R
Вывод:   JSON {available, text, conf, latency_ms, detail, reader}.

Reader'ы:
  fastplate — p1-путь (anpr.ocr.fast_plate.FastPlateOcr; модель из env
              KPP_LPR_MODEL, иначе дефолт anpr.config.Settings).
  paddle    — PaddleOCR (задел A/B): при отсутствии пакета —
              available=false, detail «не установлен» (crash нет).

Ядро anpr-pipeline не модифицируется — только публичный API библиотек.
"""
import argparse
import json
import os
import sys
import time


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("crop")
    ap.add_argument("--reader", default="fastplate")
    args = ap.parse_args()

    out = {"available": False, "text": "", "conf": 0.0, "latency_ms": 0.0,
           "detail": "", "reader": args.reader}
    if not os.path.exists(args.crop):
        out["detail"] = "кроп не найден"
        print(json.dumps(out, ensure_ascii=False))
        return

    t0 = time.monotonic()
    try:
        import cv2
        img = cv2.imread(args.crop)
        if img is None:
            out["detail"] = "кроп не читается (cv2)"
            print(json.dumps(out, ensure_ascii=False))
            return
        if args.reader == "fastplate":
            from anpr.config import Settings
            from anpr.ocr.fast_plate import FastPlateOcr
            settings = Settings(plate_hmac_pepper="0" * 64)
            model = os.environ.get("KPP_LPR_MODEL") or settings.ocr_model
            reader = FastPlateOcr(model_name=model,
                                  device=settings.device)
            r = reader.read(img)
            if r is None:
                out["detail"] = "нет результата OCR"
            else:
                out.update(available=True, text=r.text,
                           conf=float(r.confidence))
        elif args.reader == "paddle":
            try:
                from paddleocr import PaddleOCR
            except ImportError:
                out["detail"] = ("не установлен (pip install paddleocr — "
                                 "в anpr-venv)")
                print(json.dumps(out, ensure_ascii=False))
                return
            ocr = PaddleOCR(lang="ru", use_angle_cls=False)
            res = ocr.predict(args.crop)
            best = None
            for page in res or []:
                rec_texts = getattr(page, "rec_texts", None) or []
                rec_scores = getattr(page, "rec_scores", None) or []
                for txt, sc in zip(rec_texts, rec_scores):
                    if txt and (best is None or sc > best[1]):
                        best = (txt, float(sc))
            if best is None:
                out["detail"] = "нет результата OCR"
            else:
                out.update(available=True, text=best[0], conf=best[1])
        else:
            out["detail"] = f"неизвестный reader: {args.reader}"
    except Exception as e:  # noqa: BLE001 — статус, не падение
        out["detail"] = f"{type(e).__name__}: {str(e)[:200]}"
    out["latency_ms"] = round((time.monotonic() - t0) * 1000.0, 1)
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()

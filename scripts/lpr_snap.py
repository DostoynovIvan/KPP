#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""LPR v3: anpr-pipeline (YOLOv9-t ONNX + fast-plate-ocr) -> номер + кропы.

Запуск:  envs/anpr/bin/python scripts/lpr_snap.py <frame.jpg> [--out-dir DIR]
Вывод:   JSON {plate, conf, candidates:[{text, conf, rect, crop}], plateimg}.
  crop    - путь к сохранённому кропу номера (если --out-dir и есть bbox)
  plateimg- кроп ЛУЧШЕГО кандидата (для вкладки Проезды)

Точность доводим по реальным проездам (shadow снапит при движении; кадр
1280px из конфига shadow.snap_width). Нормализация — kpp.plate.normalize_plate.
Провод детектора: табличка ~>=200px по ширине в кадре (проверено 2026-12-05).
"""
import sys, os, json, argparse, dataclasses
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# anpr-pipeline требует pepper в настройках (у нас storage/HMAC не используется)
os.environ.setdefault("ANPR_PLATE_HMAC_PEPPER", "0" * 64)


def _build_models(reader_id="fastplate"):
    from anpr.config import Settings
    from anpr.detector.fast_alpr import FastAlprDetector
    from anpr.ocr.fast_plate import FastPlateOcr
    settings = Settings(plate_hmac_pepper="0" * 64)
    det = FastAlprDetector(model_name=settings.detector_model,
                           conf_threshold=settings.detector_conf_threshold)
    note = ""
    if reader_id == "paddle":
        try:
            reader = _PaddleReader()
            note = "paddle (задел A/B)"
        except ImportError:
            reader = FastPlateOcr(model_name=settings.ocr_model,
                                  device=settings.device)
            note = ("paddle не установлен — fallback на fast-plate-ocr; "
                    "pip install paddleocr в anpr-venv")
    else:
        reader = FastPlateOcr(model_name=settings.ocr_model,
                              device=settings.device)
    return det, reader, settings, note


class _PaddleReader:
    """Faza 7.5: PaddleOCR-адаптер (протокол PlateReader: read/read_batch).
    Ядро anpr-pipeline не модифицируется — только публичный API."""

    def __init__(self):
        from paddleocr import PaddleOCR
        self._ocr = PaddleOCR(lang="ru", use_angle_cls=False)

    def _one(self, crop):
        from anpr.ocr.base import OcrResult
        res = self._ocr.predict(crop)
        best = None
        for page in res or []:
            rec_texts = getattr(page, "rec_texts", None) or []
            rec_scores = getattr(page, "rec_scores", None) or []
            for txt, sc in zip(rec_texts, rec_scores):
                if txt and (best is None or sc > best[1]):
                    best = (txt, float(sc))
        if best is None:
            return None
        return OcrResult(text=best[0], confidence=best[1])

    def read(self, crop):
        return self._one(crop)

    def read_batch(self, crops):
        return [self._one(c) for c in crops]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("frame")
    ap.add_argument("--scale", type=float, default=1.0,
                    help="апскейл малого кадра (совместимость со старым easyocr-вызовом)")
    ap.add_argument("--out-dir", default=None,
                    help="каталог для кропов номера (без него кропы не пишутся)")
    ap.add_argument("--reader", default=os.environ.get("KPP_LPR_READER",
                                                       "fastplate"),
                    help="fastplate (p1, дефолт) | paddle (задел A/B)")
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
    scale = 1.0
    if args.out_dir:
        # кропы сохраняем в исходных координатах кадра (для UI)
        scale = 1.0

    det, reader, settings, reader_note = _build_models(args.reader)
    from anpr.pipeline import infer_image
    # MASK OSD: камеры КПП (Hikvision) рисуют таймкод (верх-лево) и
    # "Camera 01" (низ-право) поверх картинки — детектор читал их как таблички
    # (доказано 2026-12-05: "114954" = таймкод 11:49:54). Маска — общая функция
    # (kpp/osd_mask.py, та же, что в anpr-фидере); дефолтные пропорции.
    from kpp.osd_mask import mask_osd
    m = mask_osd(img)
    reads = infer_image(m, det, reader, formats=settings.plate_format_list)

    os.makedirs(args.out_dir, exist_ok=True) if args.out_dir else None
    base = os.path.splitext(os.path.basename(args.frame))[0]
    cands = []
    det_max = 0.0
    for i, r in enumerate(reads):
        d = dataclasses.asdict(r)
        o = d.get("ocr") or {}
        bbox = (d.get("detection") or {}).get("bbox") or {}
        detc = float((d.get("detection") or {}).get("confidence") or 0)
        det_max = max(det_max, detc)
        text = o.get("text") or ""
        p = None
        try:
            from kpp.plate import normalize_plate
            p = normalize_plate(text)
        except Exception:
            pass
        crop = None
        if args.out_dir and bbox:
            x1, y1, x2, y2 = (int(v) for v in
                              (bbox.get("x1"), bbox.get("y1"),
                               bbox.get("x2"), bbox.get("y2")))
            x1, y1 = max(0, int(x1 / scale) - 10), max(0, int(y1 / scale) - 10)
            x2, y2 = min(w, int(x2 / scale) + 10), min(h, int(y2 / scale) + 10)
            if x2 - x1 > 10 and y2 - y1 > 6:
                cpath = os.path.join(args.out_dir, f"{base}_c{i}.jpg")
                cv2.imwrite(cpath, img[y1:y2, x1:x2])
                crop = cpath
        cands.append({"text": text, "plate": p,
                      "conf": round(float(o.get("confidence") or 0), 4),
                      "rect": (bbox.get("x1"), bbox.get("y1"),
                               bbox.get("x2"), bbox.get("y2")),
                      "crop": crop})
    cands.sort(key=lambda c: c["conf"], reverse=True)
    best = cands[0] if cands else None
    # нормализованный номер: лучший кандидат с непустым plate
    plate, conf = None, 0.0
    plateimg = None
    if best:
        for c in cands:
            if c["plate"]:
                plate, conf = c["plate"], c["conf"]
                plateimg = c.get("crop")
                break
        if plate is None:
            conf = best["conf"]
            plateimg = best.get("crop")
    print(json.dumps({"plate": plate, "conf": conf,
                      "det": round(det_max, 4), "reader": args.reader,
                      "reader_note": reader_note,
                      "candidates": cands, "plateimg": plateimg},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()

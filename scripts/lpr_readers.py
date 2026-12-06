#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""LPR 7.5: статус readers (anpr-venv). Запуск: envs/anpr/bin/python
scripts/lpr_readers.py --check
Вывод: JSON {reader_id: {available, version, detail}}.

fastplate — fast-plate-ocr (p1-путь, активный дефолт).
paddle — PaddleOCR (задел A/B): при отсутствии пакета — available=false,
detail «не установлен» (crash нет).
"""
import json
import importlib.metadata as md


def _ver(dist: str) -> str:
    try:
        return md.version(dist)
    except Exception:  # noqa: BLE001
        return ""


def main() -> None:
    out = {}
    try:
        import fast_plate_ocr  # noqa: F401
        out["fastplate"] = {"available": True,
                            "version": _ver("fast-plate-ocr"),
                            "detail": ""}
    except Exception as e:  # noqa: BLE001
        out["fastplate"] = {"available": False, "version": "",
                            "detail": f"не импортируется: {type(e).__name__}"}
    try:
        import paddleocr  # noqa: F401
        v = _ver("paddleocr") or getattr(paddleocr, "__version__", "")
        out["paddle"] = {"available": True, "version": v, "detail": ""}
    except ImportError:
        out["paddle"] = {"available": False, "version": "",
                         "detail": "не установлен (pip install paddleocr — "
                                   "в anpr-venv, см. .docs/lpr-training.md)"}
    except Exception as e:  # noqa: BLE001
        out["paddle"] = {"available": False, "version": "",
                         "detail": f"недоступен: {type(e).__name__}"}
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    main()

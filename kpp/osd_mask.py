# -*- coding: utf-8 -*-
"""OSD-маска: камеры Hikvision КПП рисуют поверх картинки таймкод
(верх-лево) и «Camera 01» (низ-право). Детектор LPR «подтверждал» этот текст
как таблички (114954 = таймкод 11:49:54; XO-79-KB country=pt = строка
«Camera 01»). Маска — ДО отправки кадра детектору (наш фидер anpr-линии и
shadow-снапы), не оверлей на стороне anpr.

Чистые функции без I/O — unit-тестируемы. Пропорции — доля от размера кадра
(масштабируется под любую резолюцию).
"""
from __future__ import annotations

# Дефолты (измерены на Hikvision .60/.64, 2026-12-05; см. scripts/lpr_snap.py)
DEFAULTS: dict = {
    "enabled": True,
    "tl_w": 0.62,     # верх-лево: ширина зоны (доля W)
    "tl_h": 0.085,    # верх-лево: высота зоны (доля H) — таймкод
    "br_x": 0.65,     # низ-право: от сюда по X (доля W)
    "br_y": 0.915,    # низ-право: от сюда по Y (доля H) — «Camera 01»
}


def mask_osd(img, enabled: bool = True,
             tl_w: float = 0.62, tl_h: float = 0.085,
             br_x: float = 0.65, br_y: float = 0.915):
    """Зачернить OSD-зоны на КОПИИ кадра (вход не мутируется).

    enabled=False или img=None — вернуть как есть (тот же объект).
    """
    if img is None or not enabled:
        return img
    H, W = img.shape[:2]
    m = img.copy()
    m[0:int(H * tl_h), 0:int(W * tl_w)] = 0       # таймкод: верх-лево
    m[int(H * br_y):, int(W * br_x):] = 0         # «Camera 01»: низ-право
    return m


def mask_cfg_from_config(cfg: dict, camera: str | None = None) -> dict:
    """Параметры маски из config: ключ «osd_mask» (плоский dict либо
    per-camera) поверх DEFAULTS. F3 (config v2) переносит в cameras.<n>."""
    out = dict(DEFAULTS)
    sec = (cfg or {}).get("osd_mask")
    if not isinstance(sec, dict):
        return out
    if camera and isinstance(sec.get(camera), dict):
        sec = sec[camera]
    for k in ("enabled", "tl_w", "tl_h", "br_x", "br_y"):
        if k in sec:
            out[k] = sec[k]
    return out


def apply_mask_to_jpeg(data: bytes, cfg: dict | None = None) -> bytes:
    """JPEG-кадр: decode → mask_osd → re-encode (JPEG q85).

    Ошибка decode / disabled — вернуть исходные data.
    """
    import cv2
    import numpy as np
    c = cfg if cfg is not None else dict(DEFAULTS)
    if not c.get("enabled", True):
        return data
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return data
    m = mask_osd(img, enabled=True,
                 tl_w=c.get("tl_w", 0.62), tl_h=c.get("tl_h", 0.085),
                 br_x=c.get("br_x", 0.65), br_y=c.get("br_y", 0.915))
    ok, enc = cv2.imencode(".jpg", m, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
    return enc.tobytes() if ok else data

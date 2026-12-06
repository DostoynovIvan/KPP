# -*- coding: utf-8 -*-
"""Unit: OSD-маска (kpp/osd_mask.py). Чистый numpy/cv2, без сети."""
import numpy as np
import pytest

from kpp.osd_mask import (DEFAULTS, apply_mask_to_jpeg, mask_cfg_from_config,
                          mask_osd)


def _img(w=640, h=360):
    img = np.zeros((h, w, 3), dtype=np.uint8)
    img[:] = 200                      # фон, чтобы «нетронутые» были отличимы
    return img


def test_mask_zones_blacked():
    img = _img()
    m = mask_osd(img)
    tl_h, tl_w = int(360 * 0.085), int(640 * 0.62)
    br_y, br_x = int(360 * 0.915), int(640 * 0.65)
    assert m[0:tl_h, 0:tl_w].max() == 0, "таймкод-зона (TL) должна быть 0"
    assert m[br_y:, br_x:].max() == 0, "«Camera 01»-зона (BR) должна быть 0"


def test_mask_outside_untouched():
    img = _img()
    m = mask_osd(img)
    tl_h, tl_w = int(360 * 0.085), int(640 * 0.62)
    br_y, br_x = int(360 * 0.915), int(640 * 0.65)
    # центр кадра — нетронут
    assert m[180, 320, :].tolist() == [200, 200, 200]
    # левый нижний угол (вне BR-зоны) — нетронут
    assert m[350, 10, :].tolist() == [200, 200, 200]
    # правый верхний (вне TL-зоны) — нетронут
    assert m[10, 630, :].tolist() == [200, 200, 200]


def test_input_not_mutated():
    img = _img()
    m = mask_osd(img)
    assert m is not img
    assert img[0, 0, :].tolist() == [200, 200, 200], "вход не мутируется"


def test_disabled_returns_same():
    img = _img()
    m = mask_osd(img, enabled=False)
    assert m is img


def test_none_returns_none():
    assert mask_osd(None) is None


@pytest.mark.parametrize("w,h", [(1280, 720), (640, 360), (320, 240),
                                 (1920, 1080)])
def test_scales_with_resolution(w, h):
    img = _img(w, h)
    m = mask_osd(img)
    assert m[0:int(h * 0.085), 0:int(w * 0.62)].max() == 0
    assert m[int(h * 0.915):, int(w * 0.65):].max() == 0
    # пропорции зон стабильны
    tl = m[0:int(h * 0.085), 0:int(w * 0.62)]
    assert tl.shape == (int(h * 0.085), int(w * 0.62), 3)


def test_custom_rects():
    img = _img()
    m = mask_osd(img, tl_w=0.5, tl_h=0.1, br_x=0.5, br_y=0.9)
    assert m[0:int(360 * 0.1), 0:int(640 * 0.5)].max() == 0
    assert m[int(360 * 0.9):, int(640 * 0.5):].max() == 0
    # x=200 внутри TL-зоны (ширина 320), x=400 вне её
    assert m[10, 200, :].max() == 0
    assert m[10, 400, :].tolist() == [200, 200, 200]


def test_cfg_from_config_defaults():
    cfg = mask_cfg_from_config({})
    assert cfg == DEFAULTS


def test_cfg_from_config_flat_override():
    cfg = mask_cfg_from_config({"osd_mask": {"tl_w": 0.5, "enabled": False}})
    assert cfg["enabled"] is False and cfg["tl_w"] == 0.5
    assert cfg["tl_h"] == DEFAULTS["tl_h"]  # остальное — дефолты


def test_cfg_from_config_per_camera():
    osd = {"entry": {"tl_w": 0.5}, "exit": {"br_y": 0.95}}
    a = mask_cfg_from_config({"osd_mask": osd}, camera="entry")
    b = mask_cfg_from_config({"osd_mask": osd}, camera="exit")
    c = mask_cfg_from_config({"osd_mask": osd})
    assert a["tl_w"] == 0.5 and a["br_y"] == DEFAULTS["br_y"]
    assert b["br_y"] == 0.95 and b["tl_w"] == DEFAULTS["tl_w"]
    assert c == DEFAULTS  # без камеры — плоский dict не применяется


def _jpeg(w=640, h=360, text_tl="12-05-2026 Sat 17:17:41",
          text_br="Camera 01"):
    import cv2
    img = np.full((h, w, 3), 120, dtype=np.uint8)
    if text_tl:
        cv2.putText(img, text_tl, (8, 30), cv2.FONT_HERSHEY_SIMPLEX,
                    0.8, (255, 255, 255), 2)
    if text_br:
        cv2.putText(img, text_br, (w - 200, h - 16),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2)
    ok, enc = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    assert ok
    return enc.tobytes()


def test_apply_mask_to_jpeg():
    import cv2
    data = _jpeg()
    out = apply_mask_to_jpeg(data)
    assert out[:2] == b"\xff\xd8", "результат — валидный JPEG"
    img = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    h, w = img.shape[:2]
    assert img[0:int(h * 0.085), 0:int(w * 0.62)].mean() < 8
    assert img[int(h * 0.915):, int(w * 0.65):].mean() < 8
    # центр нетронут (фон 120 +- jpeg)
    assert abs(int(img[h // 2, w // 2, 0]) - 120) < 12


def test_apply_mask_disabled_passthrough():
    data = _jpeg()
    assert apply_mask_to_jpeg(data, {"enabled": False}) == data


def test_apply_mask_garbage_passthrough():
    data = b"not a jpeg"
    assert apply_mask_to_jpeg(data) == data

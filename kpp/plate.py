# -*- coding: utf-8 -*-
"""Нормализация и классификация госномеров.

Поддержка (база, фазы 1-2; расширение — фаза 3 вместе с распознавателем):
  * RU  : А123ВС196 / A123BC196 (включая новые 3-значные коды регионов)
  * KZ  : AA123A
  * BY  : 1234АА
  * EU  : страна-приставка + 3-8 символов
  * OTHER: прочее 3-10 буквенно-цифровых (иностранцев ловим как OTHER, не UNKNOWN)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# Кириллица -> латиница (визуальные эквиваленты, как в LPR-системах)
_CYR = {
    "А": "A", "В": "B", "Е": "E", "К": "K", "М": "M", "Н": "H",
    "О": "O", "Р": "P", "С": "C", "Т": "T", "У": "Y", "Х": "X",
    "Ь": "L",  # часто путают; оставляем как L, классификатор всё равно OTHER
}

_ALNUM = re.compile(r"[^A-Z0-9]")

RU_RE = re.compile(r"^[A-Z][0-9]{3}[A-Z]{2}[0-9]{2,3}$")
KZ_RE = re.compile(r"^[A-Z]{2}[0-9]{3}[A-Z]$")
BY_RE = re.compile(r"^[0-9]{4}[A-Z]{2}$")
EU_COUNTRIES = {"EU", "DE", "FR", "IT", "ES", "PL", "NL", "CZ", "SK", "HU", "AT", "BE", "PT", "GR", "RO", "BG"}


def cyr_to_lat(s: str) -> str:
    return "".join(_CYR.get(c, c) for c in s)


def normalize_plate(raw: Optional[str]) -> str:
    """-> верхний регистр, латиница, без пробелов/дефисов/прочего. Пусто если мусор."""
    if not raw:
        return ""
    s = raw.strip().upper().replace("–", "-").replace("—", "-")
    s = cyr_to_lat(s)
    s = _ALNUM.sub("", s)
    return s


@dataclass
class PlateResult:
    """Результат распознавания (из любого распознавателя)."""
    plate: str                      # нормализованный
    country: str = "RU"             # RU|KZ|BY|EU|OTHER|UNKNOWN
    confidence: float = 0.0
    rect: Optional[tuple] = None    # (x0, y0, x1, y1) в пикселях кадра
    ts: float = 0.0
    source: str = ""                # имя распознавателя
    raw: str = field(default="", repr=False)

    @property
    def usable(self) -> bool:
        return len(self.plate) >= 3


def classify(plate: str) -> str:
    """Класс нормализованного номера: RU|KZ|BY|EU|OTHER|UNKNOWN."""
    if not plate or not plate.isalnum() or len(plate) < 3:
        return "UNKNOWN"
    if RU_RE.match(plate):
        return "RU"
    if KZ_RE.match(plate):
        return "KZ"
    if BY_RE.match(plate):
        return "BY"
    # EU: 2-буквенная приставка-страна + остаток 3-8 alnum
    m = re.match(r"^([A-Z]{2})([A-Z0-9]{3,8})$", plate)
    if m and m.group(1) in EU_COUNTRIES:
        return "EU"
    if 3 <= len(plate) <= 10:
        return "OTHER"
    return "UNKNOWN"


def make_result(raw: str, confidence: float = 0.0, rect: Optional[tuple] = None,
                ts: float = 0.0, source: str = "") -> PlateResult:
    p = normalize_plate(raw)
    return PlateResult(plate=p, country=classify(p), confidence=confidence,
                       rect=rect, ts=ts, source=source, raw=raw or "")


class MockRecognizer:
    """Детерминированный распознаватель для dev/тестов: очередь готовых ответов.

    Пустая очередь -> None (машины «не видно»). push() можно вызывать из UI
    (dev-эндпоинт) или из тестов, имитируя распознанный номер в кадре.
    """

    name = "mock"

    def __init__(self):
        from collections import deque
        self._q: deque = deque()

    def push(self, raw: str, confidence: float = 0.99,
             rect: Optional[tuple] = None):
        self._q.append(make_result(raw, confidence, rect, source=self.name))

    def recognize(self, frame_ts: float) -> Optional[PlateResult]:
        if not self._q:
            return None
        res = self._q.popleft()
        res.ts = frame_ts
        return res


class HikAnprRecognizer:
    """Плейсхолдер фазы 3: native ANPR Hikvision (ISAPI event subscription).

    Камеры .60/.64 умеют распознавать номера (судя по LPREVENTS 2018 в
    LegacyDB: confidence, rect, FRAMEJPG). Реализация: подписка на
    http://<cam>/ISAPI/Event/notification/alertStream (LPR event) и парсинг
    plate/region/rect из XML-событий. До фазы 3 не использовать.
    """

    name = "hik-anpr"

    def __init__(self, *args, **kwargs):
        raise NotImplementedError(
            "hik-anpr не реализован (фаза 3); см. PLAN.md §Фаза 3")

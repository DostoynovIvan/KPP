# -*- coding: utf-8 -*-
"""ФАЗА 7.5: A/B-тест LPR — доля проездов вторым reader'ом.

Правило: config lpr.ab_test: "off" | 0..100 (доля %). Если доля > 0, то
для НОВОЙ строки проезда с номером и кропом: hash(номера) % 100 < доля →
кроп прогоняется вторым reader'ом (paddle-задел), результат хранится
рядом (Crossing.second_result, JSON {reader,text,conf,latency_ms}).

hash-номера → стабильно: один и тот же номер всегда в A или в B
(детерминированно, без состояния).
"""
from __future__ import annotations

import hashlib
from typing import Optional

from ..plate import normalize_plate

# A/B: основной reader — активный (lpr.active), второй — paddle (задел).
SECOND_READER = "paddle"


def ab_share(cfg: Optional[dict]) -> int:
    """Доля A/B из config: lpr.ab_test: "off" | "50" | 50 -> 0..100.
    Некорректное значение → 0 (A/B выключено, crash нет)."""
    lpr = (cfg or {}).get("lpr")
    v = lpr.get("ab_test", "off") if isinstance(lpr, dict) else "off"
    try:
        if isinstance(v, bool):
            return 0
        if isinstance(v, int):
            share = v
        elif isinstance(v, str):
            v = v.strip().lower()
            if v in ("off", "", "false", "0"):
                return 0
            share = int(v)
        else:
            return 0
    except (TypeError, ValueError):
        return 0
    return max(0, min(100, share))


def pick_second(plate: str, share: int) -> bool:
    """Стабильный выбор: hash(нормализованного номера) % 100 < share."""
    if share <= 0 or not plate:
        return False
    norm = normalize_plate(plate)
    if not norm:
        return False
    h = int(hashlib.sha256(norm.encode("utf-8")).hexdigest()[:8], 16) % 100
    return h < share

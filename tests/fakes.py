# -*- coding: utf-8 -*-
"""Моки для тестов: Modbus, DI, LPR, камеры. См. .docs/test-strategy.md (слой B).

Интерфейсы совпадают с реальными:
  * FakeModbus       — kpp.modbus.ModbusDevice (read_bits/write_coil/read_coil)
  * DISimulator      — сценарный генератор edge'ов на FakeModbus (фото-датчики)
  * LPRInjector      — kpp.plate.MockRecognizer (инжект распознанного номера)
  * FakeCameraSource — kpp.cameras.FrameSource (детерминированный JPEG, cv2)
Без I/O/сети/живых систем.
"""
from __future__ import annotations

import time


class FakeModbus:
    """In-memory ModbusDevice: DI0-7 биты + журнал coil-записей (FC5)."""

    def __init__(self, di_bits: list[int] | None = None):
        self.di = list(di_bits or [0] * 8)
        self.coil_log: list[tuple[int, bool]] = []
        self.reads = 0

    # ---- интерфейс ModbusDevice
    def read_bits(self, fc: int, addr: int, count: int):
        if fc not in (1, 2):
            raise ValueError("fc must be 1|2")
        self.reads += 1
        return [self.di[addr + i] if addr + i < len(self.di) else 0
                for i in range(count)]

    def read_coil(self, addr: int):
        bits = self.read_bits(1, addr, 1)
        return bits[0] if bits else None

    def write_coil(self, addr: int, on: bool) -> bool:
        self.coil_log.append((addr, bool(on)))
        return True

    # ---- тест-хелперы
    def set_di(self, di: int, state: int):
        self.di[di] = 1 if state else 0

    def coils_written(self, coil: int) -> list[bool]:
        return [on for a, on in self.coil_log if a == coil]

    def reset_coils(self):
        self.coil_log.clear()


class DISimulator:
    """Сценарный генератор DI-edge'ов (фото-датчики) на FakeModbus.

    Разводка по умолчанию (conftest.make_cfgs / config.example.json):
      entry: before=DI0, after=DI1;  exit: before=DI2, after=DI3.
    Состояние пишется в FakeModbus.di; при repo — строка KPP_DI_EVENTS.
    """

    def __init__(self, fake: FakeModbus, clock, repo=None, mapping: dict | None = None):
        self.fake = fake
        self.clock = clock
        self.repo = repo
        self.mapping = mapping or {
            ("entry", "before"): 0, ("entry", "after"): 1,
            ("exit", "before"): 2, ("exit", "after"): 3,
        }

    def _edge(self, di: int, state: int, t: float):
        self.fake.set_di(di, state)
        if self.repo is not None:
            try:
                self.repo.add_di_event(t, di, state)
            except Exception:
                pass

    def close(self, cp: str, role: str, t: float):
        """Замыкание: 0 -> 1."""
        self._edge(self.mapping[(cp, role)], 1, t)

    def open(self, cp: str, role: str, t: float):
        """Размыкание: 1 -> 0."""
        self._edge(self.mapping[(cp, role)], 0, t)

    def trigger(self, cp: str, role: str, t: float, hold_s: float = 5.0):
        """Сработка датчика: замыкание на hold_s, затем размыкание."""
        self.close(cp, role, t)
        self.open(cp, role, t + hold_s)

    def enter(self, t: float, hold_s: float = 5.0):
        self.trigger("entry", "before", t, hold_s)

    def enter_confirmed(self, t: float, hold_s: float = 5.0):
        """Полный заезд: «перед» + подтверждение «после»."""
        self.enter(t, hold_s)
        self.trigger("entry", "after", t + 2 * hold_s, hold_s)

    def exit(self, t: float, hold_s: float = 5.0):
        self.trigger("exit", "before", t, hold_s)

    def exit_confirmed(self, t: float, hold_s: float = 5.0):
        self.exit(t, hold_s)
        self.trigger("exit", "after", t + 2 * hold_s, hold_s)

    def stuck_before(self, cp: str, t: float):
        """Датчик заблокирован: «перед» замкнуто, «после» не приходит."""
        self.close(cp, "before", t)

    def double(self, cp: str, role: str, t: float, gap_s: float = 0.5,
               hold_s: float = 5.0):
        """Два срабатывания подряд (тест дебаунса)."""
        self.trigger(cp, role, t, hold_s)
        self.trigger(cp, role, t + hold_s + gap_s, hold_s)


class LPRInjector:
    """Инжектор LPR-событий: очередь результатов (обёртка MockRecognizer).

    inject() — положить результат в очередь (следующее capture-окно движка).
    Не inject — «машина не видна» (recognize -> None).
    """

    def __init__(self):
        from kpp.plate import MockRecognizer
        self._rec = MockRecognizer()

    def inject(self, plate: str, conf: float = 0.99, rect=None):
        self._rec.push(plate, conf, rect)

    def recognize(self, frame_ts: float):
        return self._rec.recognize(frame_ts)

    @property
    def pending(self) -> int:
        return len(self._rec._q)


class FakeCameraSource:
    """FrameSource с детерминированным JPEG (cv2): «камера» с табличкой,
    опционально с OSD (таймкод TL, «Camera 01» BR — как у Hikvision КПП)."""

    def __init__(self, label: str = "FAKE", plate: str = "", osd: bool = False,
                 width: int = 1280, height: int = 720):
        import cv2
        self._cv2 = cv2
        self.name = f"fake:{label}"
        self.label = label
        self.plate = plate
        self.osd = osd
        self._ts = 0.0
        self._data = self._make()

    def _make(self) -> bytes:
        import numpy as np
        cv2 = self._cv2
        h, w = self.height, self.width
        frame = np.full((h, w, 3), 95, dtype=np.uint8)
        cv2.rectangle(frame, (40, 40), (w - 40, h - 40), (60, 60, 60), -1)
        cv2.putText(frame, self.label, (40, 90),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.4, (200, 200, 200), 3)
        if self.plate:
            px1, py1 = int(w * 0.37), int(h * 0.45)
            px2, py2 = int(w * 0.63), int(h * 0.60)
            cv2.rectangle(frame, (px1, py1), (px2, py2), (245, 245, 245), -1)
            cv2.rectangle(frame, (px1, py1), (px2, py2), (10, 10, 10), 3)
            scale = 2.2
            (tw, th), _ = cv2.getTextSize(self.plate, cv2.FONT_HERSHEY_SIMPLEX,
                                          scale, 3)
            cv2.putText(frame, self.plate,
                        (px1 + (px2 - px1 - tw) // 2, py1 + (py2 - py1 + th) // 2),
                        cv2.FONT_HERSHEY_SIMPLEX, scale, (10, 10, 10), 3)
        if self.osd:
            cv2.putText(frame, "12-05-2026 Sat 17:17:41", (12, 40),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
            cv2.putText(frame, "Camera 01", (w - 220, h - 24),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
        ok, enc = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        return enc.tobytes() if ok else b""

    def latest(self):
        self._ts = time.time()
        return self._ts, self._data

    def ok(self) -> bool:
        return bool(self._data)

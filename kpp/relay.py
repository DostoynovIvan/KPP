# -*- coding: utf-8 -*-
"""Управление реле через Driver-слой (ФАЗА 7.1c).

Dry-run по умолчанию: команды — только в аудит-лог. LIVE: команда уходит
в драйвер устройства (ipcon-modbus — импульс FC5 как раньше 1-в-1;
dry/webhook/onvif/modbus-rtu — см. kpp/drivers.py). Whitelist COIL и
аудит — как раньше. Legacy: device= (сырой ModbusDevice) оборачивается
во внутренний pulse-драйвер — поведение 1-в-1 для старых вызовов.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

log = logging.getLogger("kpp.relay")

AuditFn = Callable[[str, str, str, str], None]  # actor, cp, plate, detail


class _LegacyModbusDriver:
    """Обёртка над сырым device (write_coil) с пульсом ON→OFF —
    точное старое поведение RelayManager (совместимость unit-тестов)."""

    kind = "modbus-device"
    name = "legacy ModbusDevice"

    def __init__(self, device, pulse_ms: int):
        self.device = device
        self.pulse_ms = max(0, int(pulse_ms))
        self.calls: list[dict] = []

    def open(self, coil: int):
        self._pulse(coil)

    def close(self, coil: int):
        self._pulse(coil)

    def _pulse(self, coil: int):
        import time as _time
        ok = self.device.write_coil(coil, True)
        ok_off = True
        if ok and self.pulse_ms > 0:
            _time.sleep(self.pulse_ms / 1000.0)
            ok_off = self.device.write_coil(coil, False)
        if not ok:
            raise RuntimeError("modbus write fail")
        if not ok_off:
            raise RuntimeError("pulse OFF fail")

    def health(self) -> dict:
        return {"ok": True, "detail": "legacy device"}


class RelayManager:
    """Команды актуатора через driver. both записи в аудит."""

    def __init__(self, device=None, dry_run: bool = True,
                 allowed_coils: Optional[set] = None,
                 on_audit: Optional[AuditFn] = None,
                 pulse_ms: int = 1000, driver=None):
        self.driver = driver
        self.device = device
        self.dry_run = dry_run
        self.allowed_coils = allowed_coils if allowed_coils is not None else {0, 1, 2, 3}
        self.on_audit = on_audit
        self.pulse_ms = max(0, int(pulse_ms))
        self.calls: list[dict] = []   # журнал (в dev — и для тестов)
        if self.driver is None and device is not None:
            self.driver = _LegacyModbusDriver(device, self.pulse_ms)

    def command(self, coil: int, on: bool, actor: str, cp: str = "",
                plate: str = "", reason: str = "", action: str = "open") -> dict:
        if coil not in self.allowed_coils:
            res = {"coil": coil, "on": on, "applied": False, "dry_run": self.dry_run,
                   "error": f"coil {coil} не в whitelist {sorted(self.allowed_coils)}"}
        elif self.dry_run:
            res = {"coil": coil, "on": on, "applied": False, "dry_run": True,
                   "error": None}
        elif self.driver is None:
            res = {"coil": coil, "on": on, "applied": False, "dry_run": False,
                   "error": "device не задан"}
        else:
            try:
                if action == "close":
                    self.driver.close(coil)
                else:
                    self.driver.open(coil)
                res = {"coil": coil, "on": on, "applied": True,
                       "dry_run": False, "error": None}
            except Exception as e:  # noqa: BLE001 — аудит важнее
                res = {"coil": coil, "on": on, "applied": False, "dry_run": False,
                       "error": repr(e)}
        if not res["applied"] and res["error"] and not res["dry_run"]:
            kind = "relay_fail"
        else:
            kind = "relay"
        detail = (f"coil{coil} PULSE{' ' + str(self.pulse_ms) + 'ms' if self.pulse_ms else ''} "
                  f"cp={cp} {'DRY-RUN' if res['dry_run'] else ''} {reason or ''} "
                  f"{res['error'] or ''}")
        self.calls.append(res)
        log.info("relay: %s", detail)
        if self.on_audit:
            self.on_audit(actor, cp, plate, detail)
        return res

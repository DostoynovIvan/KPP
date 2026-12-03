# -*- coding: utf-8 -*-
"""Управление реле. Dry-run по умолчанию: команды — только в аудит-лог.

LIVE (dry_run=False): FC5 запись в Modbus .58. Разрешены только 4 реле
× 2 состояния; адрес проверяется по whitelist из config.
"""
from __future__ import annotations

import logging
from typing import Callable, Optional

log = logging.getLogger("kpp.relay")

AuditFn = Callable[[str, str, str, str], None]  # actor, cp, plate, detail


class RelayManager:
    """LIVE: импульсный режим по умолчанию (пульс pulse_ms, затем OFF) —
    как триггеры ipCON (1000мс, сброс в 0). both записи в аудит."""

    def __init__(self, device, dry_run: bool = True,
                 allowed_coils: Optional[set] = None,
                 on_audit: Optional[AuditFn] = None,
                 pulse_ms: int = 1000):
        self.device = device          # ModbusDevice | None
        self.dry_run = dry_run
        self.allowed_coils = allowed_coils if allowed_coils is not None else {0, 1, 2, 3}
        self.on_audit = on_audit
        self.pulse_ms = max(0, int(pulse_ms))
        self.calls: list[dict] = []   # журнал (в dev — и для тестов)

    def command(self, coil: int, on: bool, actor: str, cp: str = "",
                plate: str = "", reason: str = "") -> dict:
        import time as _time
        if coil not in self.allowed_coils:
            res = {"coil": coil, "on": on, "applied": False, "dry_run": self.dry_run,
                   "error": f"coil {coil} не в whitelist {sorted(self.allowed_coils)}"}
        elif self.dry_run:
            res = {"coil": coil, "on": on, "applied": False, "dry_run": True,
                   "error": None}
        elif self.device is None:
            res = {"coil": coil, "on": on, "applied": False, "dry_run": False,
                   "error": "device не задан"}
        else:
            try:
                ok = self.device.write_coil(coil, on)
                # импульс: ON -> задержка -> OFF (карта ждёт импульс, не latch)
                ok_off = True
                if ok and self.pulse_ms > 0:
                    _time.sleep(self.pulse_ms / 1000.0)
                    ok_off = self.device.write_coil(coil, False)
                res = {"coil": coil, "on": on, "applied": bool(ok and ok_off),
                       "dry_run": False,
                       "error": None if (ok and ok_off) else
                              ("modbus write fail" if not ok else "pulse OFF fail")}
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

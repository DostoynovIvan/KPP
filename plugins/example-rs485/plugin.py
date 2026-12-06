# -*- coding: utf-8 -*-
"""Пример плагина КПП (design-commercial.md §2.3): RS-485 реле, сухой
контакт, импульс. Модуль регистрирует драйвер при импорте (декоратор
@driver из kpp.drivers). pyserial — LAZY import: без pyserial плагин
деградирует в status-card (discover), сервис стартует.

Тесты подменяют `serial` фейком в sys.modules (mock serial).
"""
from kpp.drivers import Driver, DriverError, driver


class _PluginDriverRegistrar:
    """Служит и как @driver-реестр (класс), и как функция-обёртка для
    discover: _registrar(cls) — регистрация в гл. DRIVER_REGISTRY."""

    kind = "rs485-relay"
    name = "Пример: RS-485 реле (сухой контакт, импульс)"
    params = [("port", "COM-порт (/dev/ttyUSB0)", "text", "/dev/ttyUSB0"),
              ("baud", "Скорость", "number", 9600),
              ("unit", "Unit", "number", 1),
              ("pulse_ms", "Импульс, ms", "number", 1000)]


class RelayBoardRtu(Driver):
    """FC5-импульс на реле + FC2 DI (RTU-кадры unit+PDU+CRC16)."""

    kind = _PluginDriverRegistrar.kind
    name = _PluginDriverRegistrar.name
    supports_di = True

    def __init__(self, dev, cfg):
        super().__init__(dev, cfg)
        try:
            import serial
        except ImportError:
            raise DriverError(
                "rs485-relay: не найден pyserial — pip install pyserial")
        self.s = serial.Serial(str(dev.get("port") or "/dev/ttyUSB0"),
                               int(dev.get("baud") or 9600),
                               bytesize=8, parity="N", stopbits=1, timeout=1.0)
        self.unit = int(dev.get("unit") or 1)
        self.pulse_ms = max(0, int(dev.get("pulse_ms") or 1000))

    @staticmethod
    def _crc(data: bytes) -> bytes:
        crc = 0xFFFF
        for b in data:
            crc ^= b
            for _ in range(8):
                crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
        return bytes([crc & 0xFF, (crc >> 8) & 0xFF])

    def _tx(self, pdu: bytes) -> bytes:
        frame = bytes([self.unit]) + pdu
        frame += self._crc(frame)
        self.s.reset_input_buffer()
        self.s.write(frame)
        return self.s.read(256)

    def write_coil(self, addr: int, on: bool) -> bool:
        r = self._tx(bytes([0x05, (addr >> 8) & 0xFF, addr & 0xFF])
                     + (b"\xff\x00" if on else b"\x00\x00"))
        return len(r) >= 8 and r[1] == 0x05

    def read_bits(self, fc: int, addr: int, count: int):
        r = self._tx(bytes([0x02, (addr >> 8) & 0xFF, addr & 0xFF,
                            (count >> 8) & 0xFF, count & 0xFF]))
        if len(r) < 5 or r[1] != 0x02:
            return None
        n = r[2]
        if len(r) < 3 + n:
            return None
        out = []
        for i in range(count):
            out.append(1 if (r[3 + i // 8] >> (i % 8)) & 1 else 0)
        return out

    def _pulse(self, ch: int):
        import time as _time
        try:
            if not self.write_coil(ch, True):
                raise DriverError(f"rs485-relay: coil{ch}: ON не подтверждён")
            if self.pulse_ms > 0:
                _time.sleep(self.pulse_ms / 1000.0)
                if not self.write_coil(ch, False):
                    raise DriverError(f"rs485-relay: coil{ch}: OFF не выполнен")
        except DriverError:
            raise
        except Exception as e:  # noqa: BLE001
            raise DriverError(f"rs485-relay: coil{ch}: {type(e).__name__}") from e

    def open(self, channel: int) -> None:
        self._pulse(channel)

    def close(self, channel: int) -> None:
        self._pulse(channel)

    def read_di(self, channel: int):
        bits = self.read_bits(2, channel, 1)
        return bool(bits[0]) if bits else None

    def health(self) -> dict:
        try:
            bits = self.read_bits(2, 0, 1)
            return ({"ok": True, "detail": "rs485-relay: DI OK"}
                    if bits is not None else
                    {"ok": False, "detail": "rs485-relay: нет ответа"})
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"rs485-relay: {type(e).__name__}"}


# регистрация в DRIVER_REGISTRY при импорте модуля (discover_plugins)
driver(_PluginDriverRegistrar.kind,
       name=_PluginDriverRegistrar.name,
       params=_PluginDriverRegistrar.params)(RelayBoardRtu)


def _ensure_registered():
    """Импортирован как плагин (не через кпп.drivers) — регистрируем."""
    from kpp.drivers import DRIVER_REGISTRY
    if "rs485-relay" not in DRIVER_REGISTRY:
        driver(_PluginDriverRegistrar.kind,
               name=_PluginDriverRegistrar.name,
               params=_PluginDriverRegistrar.params)(RelayBoardRtu)


_ensure_registered()

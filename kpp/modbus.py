# -*- coding: utf-8 -*-
"""Modbus TCP для ICP DAS ET-7060 (.58).

Устройство НЕ-конформное: MBAP len может вречь — декодируем defensive
(проверено на живом .58 в shlagbaum/server.py). Читаем FC1/FC2, пишем FC5
(запись — только через RelayManager, только 4 реле × 2 состояния).
"""
from __future__ import annotations

import socket
import struct
from typing import Optional


class ModbusError(Exception):
    pass


def _read_all(s: socket.socket, timeout: float) -> bytes:
    """Читаем до «тишины» (устройство не конформное — не доверяем len)."""
    buf = b""
    t0 = s.gettimeout()
    s.settimeout(timeout)
    while True:
        try:
            c = s.recv(4096)
        except socket.timeout:
            break
        if not c:
            break
        buf += c
        s.settimeout(2.0)
    try:
        s.settimeout(t0)
    except Exception:
        pass
    return buf


def parse_bits_response(raw: bytes) -> Optional[list[int]]:
    """Defensive-разбор ответа FC1/FC2. Стандартная раскладка (проверено на
    живом .58, 2026-12-03): MBAP(6) + unit(raw[6]) + fc(raw[7]); на успешном
    ответе устройство может врать в len — данные берём «хвостом»."""
    if len(raw) < 9:
        return None
    fc = raw[7]
    if fc not in (1, 2):
        return None
    bytecount = raw[8]
    data = raw[9:]
    if bytecount and abs(len(data) - bytecount) > 1:
        data = data[:bytecount] if len(data) >= bytecount else data
    bits = []
    for b in data:
        for j in range(8):
            bits.append((b >> j) & 1)
    return bits


def build_fc5_frame(tid: int, unit: int, addr: int, on: bool) -> bytes:
    """Запрос FC5 (write single coil)."""
    if not (0 <= addr <= 65535):
        raise ValueError("coil address out of range")
    val = b"\xff\x00" if on else b"\x00\x00"
    pdu = b"\x05" + struct.pack(">H", addr) + val
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


def check_fc5_response(raw: bytes) -> bool:
    """Ответ FC5: эхо запроса (OK) либо исключение (fc | 0x80)."""
    if len(raw) < 9:
        return False
    fc = raw[7]
    if fc == 0x85:
        return False  # исключение
    return fc == 5


class ModbusDevice:
    def __init__(self, host: str, port: int = 502, unit: int = 1,
                 timeout: float = 4.0):
        self.host = host
        self.port = port
        self.unit = unit
        self.timeout = timeout
        self._tid = 0

    def _request(self, pdu: bytes) -> bytes:
        self._tid = (self._tid + 1) & 0xFFFF
        # Стандартный MBAP: trans(2) proto(2) len(2) unit(1) + PDU.
        # Проверено на .58 (2026-12-03): 2-байтовый len отвечает стабильно;
        # 1-байтовый (предыдущая версия) — устройство молчит.
        frame = struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, self.unit) + pdu
        s = socket.create_connection((self.host, self.port), timeout=10)
        try:
            s.sendall(frame)
            return _read_all(s, self.timeout)
        finally:
            s.close()

    def read_bits(self, fc: int, addr: int, count: int) -> Optional[list[int]]:
        """fc: 1=coil read, 2=discrete input read."""
        if fc not in (1, 2):
            raise ValueError("fc must be 1 or 2")
        pdu = bytes([fc]) + struct.pack(">HH", addr, count)
        raw = self._request(pdu)
        return parse_bits_response(raw)

    def read_coil(self, addr: int) -> Optional[int]:
        bits = self.read_bits(1, addr, 1)
        return bits[0] if bits else None

    def write_coil(self, addr: int, on: bool) -> bool:
        """FC5 write single coil. PDU без MBAP (шапку собирает _request).
        Ответ .58 (проверено 2026-12-04): эхо запроса 12 байт = OK."""
        val = b"\xff\x00" if on else b"\x00\x00"
        pdu = b"\x05" + struct.pack(">H", addr) + val
        raw = self._request(pdu)
        return check_fc5_response(raw)

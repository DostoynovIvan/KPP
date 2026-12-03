# -*- coding: utf-8 -*-
"""Тесты Modbus-кадров и RelayManager (dry-run/whitelist/ошибки)."""
import pytest

from kpp.modbus import (build_fc5_frame, check_fc5_response,
                        parse_bits_response)
from kpp.relay import RelayManager


class FakeDevice:
    def __init__(self, ok=True):
        self.ok = ok
        self.writes = []

    def write_coil(self, addr, on):
        self.writes.append((addr, on))
        if not self.ok:
            raise OSError("conn reset")
        return True


def test_fc5_frame_on():
    frame = build_fc5_frame(1, 3, 1, on=True)
    # MBAP(6): trans(00 01) proto(00 00) len(00 06) + unit(3) + PDU(5)
    # FC5 ON-value по спецификации = 0xFF00
    assert frame == bytes.fromhex("0001 0000 0006 03 05 0001 ff00".replace(" ", ""))
    assert frame[6] == 3            # unit
    assert frame[7] == 0x05         # fc
    assert frame[8:10] == b"\x00\x01"
    assert frame[10:12] == b"\xff\x00"


def test_fc5_frame_off():
    frame = build_fc5_frame(2, 3, 0, on=False)
    assert frame[10:12] == b"\x00\x00"


def test_fc5_bad_addr():
    with pytest.raises(ValueError):
        build_fc5_frame(1, 3, 999999, on=True)


def test_parse_bits_ok():
    # MBAP(6) + unit(3) + fc(2) + bytecount(01) + data(0b00000010)
    raw = b"\x00\x01\x00\x00\x00\x03" + bytes([3, 2, 1, 0b00000010])
    bits = parse_bits_response(raw)
    assert bits == [0, 1, 0, 0, 0, 0, 0, 0]


def test_parse_bits_bad_fc():
    raw = b"\x00\x01\x00\x00\x00\x05" + bytes([3, 5, 0])
    assert parse_bits_response(raw) is None


def test_parse_bits_short():
    assert parse_bits_response(b"\x00\x01") is None


def test_fc5_response_ok_and_exc():
    ok = b"\x00\x01\x00\x00\x00\x09" + bytes([3, 5, 0, 1, 0xff, 0])
    assert check_fc5_response(ok) is True
    exc = b"\x00\x01\x00\x00\x00\x05" + bytes([3, 0x85, 1, 0x02])
    assert check_fc5_response(exc) is False


def test_parse_live_exception_frame():
    # живой .58, 2026-12-03: FC1 unit3 addr0 -> исключение ILLEGAL DATA ADDRESS
    raw = bytes.fromhex("00010000 06 03 01 80 01".replace(" ", ""))
    assert parse_bits_response(raw) is None


def test_relay_dry_run_no_write():
    dev = FakeDevice()
    audits = []
    rm = RelayManager(dev, dry_run=True, allowed_coils={0, 1, 2, 3},
                      on_audit=lambda a, cp, pl, d: audits.append((a, d)))
    res = rm.command(1, True, actor="ui", cp="entry", plate="A1", reason="test")
    assert res["applied"] is False and res["dry_run"] is True
    assert dev.writes == []          # в Modbus НИЧЕГО не записано
    assert audits and "DRY-RUN" in audits[0][1]


def test_relay_live_write_pulse():
    dev = FakeDevice()
    rm = RelayManager(dev, dry_run=False, allowed_coils={0, 1, 2, 3}, pulse_ms=1)
    res = rm.command(2, True, actor="ui")
    assert res["applied"] is True
    # импульс: ON, затем OFF (как триггеры ipCON)
    assert dev.writes == [(2, True), (2, False)]


def test_relay_pulse_off_fail():
    class Dev:
        def __init__(self):
            self.n = 0

        def write_coil(self, addr, on):
            self.n += 1
            return self.n == 1  # ON ок, OFF фейл

    dev = Dev()
    rm = RelayManager(dev, dry_run=False, allowed_coils={0, 1, 2, 3}, pulse_ms=1)
    res = rm.command(2, True, actor="ui")
    assert res["applied"] is False and "OFF" in res["error"]


def test_relay_whitelist_blocks():
    dev = FakeDevice()
    rm = RelayManager(dev, dry_run=False, allowed_coils={0, 1, 2, 3})
    res = rm.command(7, True, actor="ui")
    assert res["applied"] is False and "whitelist" in res["error"]
    assert dev.writes == []


def test_relay_fail_audited():
    dev = FakeDevice(ok=False)
    audits = []
    rm = RelayManager(dev, dry_run=False, allowed_coils={0, 1, 2, 3},
                      on_audit=lambda a, cp, pl, d: audits.append(d))
    res = rm.command(1, True, actor="ui")
    assert res["applied"] is False and "error" in str(res)
    assert audits  # сбой записан в аудит

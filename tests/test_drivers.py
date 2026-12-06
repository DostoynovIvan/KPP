# -*- coding: utf-8 -*-
"""ФАЗА 7.1c: Driver-слой — registry/изоляция/встроенные/RTU-mock/plugins.

Поведение 1-в-1: ipcon-modbus = старый RelayManager-пульс (ON→OFF pulse_ms).
Изоляция: сломанный плагин/init/команда не роняет сервис — DriverError
с человекочитаемым текстом.
"""
import importlib
import json
import os
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kpp.drivers import (DRIVER_REGISTRY, DriverError, ModbusRtuDriver,  # noqa: E402
                         _rtu_crc16, build_driver, check_plugins,
                         discover_plugins, manifest)
from kpp.relay import RelayManager  # noqa: E402


# ---------------------------------------------------------------- fixture

class FakeModbus:
    """Замена ModbusDevice: write_coil/read_bits — журнал."""

    def __init__(self, ok=True):
        self.ok = ok
        self.writes = []
        self.bits = [1, 0, 1, 0]
        self.host, self.port = "127.0.0.1", 502

    def write_coil(self, addr, on):
        self.writes.append((addr, on))
        if not self.ok:
            raise OSError("conn reset")
        return True

    def read_bits(self, fc, addr, count):
        if not self.ok:
            raise OSError("no route")
        return self.bits[addr:addr + count] or None


@pytest.fixture
def ipcon_dev(monkeypatch):
    """IpconModbusDriver с подменённым ModbusDevice (без сети)."""
    fake = FakeModbus()
    monkeypatch.setattr("kpp.modbus.ModbusDevice", lambda **kw: fake)
    drv = build_driver({"kind": "ipcon-modbus", "host": "127.0.0.1",
                        "port": 502, "unit": 1, "pulse_ms": 1}, {})
    drv.device = fake  # на всякий — уже подменён в __init__
    return drv, fake


# ---------------------------------------------------------------- registry

def test_registry_builtins():
    for k in ("ipcon-modbus", "dry", "webhook", "onvif", "modbus-rtu"):
        assert k in DRIVER_REGISTRY
    m = manifest()
    kinds = [x["kind"] for x in m]
    assert kinds == sorted(kinds)
    ip = [x for x in m if x["kind"] == "ipcon-modbus"][0]
    assert [p[0] for p in ip["params"]] == \
        ["host", "port", "unit", "poll_s", "pulse_ms", "di_count"]


def test_build_unknown_kind_human_error():
    with pytest.raises(DriverError) as e:
        build_driver({"kind": "телепорт"}, {})
    assert "неизвестный kind" in str(e.value)
    assert "ipcon-modbus" in str(e.value)  # список доступных


def test_build_init_error_wrapped():
    with pytest.raises(DriverError) as e:
        build_driver({"kind": "webhook", "url": ""}, {})
    assert "webhook" in str(e.value)


# ---------------------------------------------------------------- 1-в-1 ipcon

def test_ipcon_pulse_1_to_1(ipcon_dev):
    drv, fake = ipcon_dev
    drv.open(3)
    # как старый RelayManager: ON, задержка, OFF — те же write_coil
    assert fake.writes == [(3, True), (3, False)]
    assert drv.state(3) == "unknown"


def test_ipcon_pulse_off_fail(ipcon_dev):
    drv, fake = ipcon_dev
    state = {"n": 0}

    class Flaky:
        def write_coil(self, addr, on):
            state["n"] += 1
            return state["n"] == 1

    drv.device = Flaky()
    with pytest.raises(DriverError) as e:
        drv.open(2)
    assert "OFF" in str(e.value)


def test_ipcon_write_fail(ipcon_dev):
    drv, _ = ipcon_dev
    drv.device = FakeModbus(ok=False)
    with pytest.raises(DriverError) as e:
        drv.open(0)
    assert "не отвечает" in str(e.value)


def test_ipcon_read_di(ipcon_dev):
    drv, fake = ipcon_dev
    fake.bits = [1, 0, 1, 0]
    assert drv.read_di(0) is True
    assert drv.read_di(1) is False
    assert drv.read_di_bits(4) == [1, 0, 1, 0]
    h = drv.health()
    assert h["ok"] is True


def test_relay_manager_legacy_device_1_to_1():
    """Старый вызов RelayManager(device) — поведение 1-в-1 (pulse)."""
    fake = FakeModbus()
    rm = RelayManager(fake, dry_run=False, allowed_coils={0, 1, 2, 3},
                      pulse_ms=1)
    res = rm.command(2, True, actor="ui")
    assert res["applied"] is True
    assert fake.writes == [(2, True), (2, False)]


def test_relay_manager_with_driver():
    drv = build_driver({"kind": "dry", "enabled": True}, {})
    rm = RelayManager(driver=drv, dry_run=False, allowed_coils={1},
                      pulse_ms=1)
    res = rm.command(1, True, actor="ui", action="open")
    assert res["applied"] is True and drv.state(1) == "open"
    rm.command(1, True, actor="ui", action="close")
    assert drv.state(1) == "closed"


def test_relay_manager_whitelist_and_dry_unchanged():
    drv = build_driver({"kind": "dry"}, {})
    rm = RelayManager(driver=drv, dry_run=False, allowed_coils={0}, pulse_ms=1)
    res = rm.command(7, True, actor="ui")
    assert res["applied"] is False and "whitelist" in res["error"]
    rm2 = RelayManager(driver=drv, dry_run=True, allowed_coils={0})
    res2 = rm2.command(0, True, actor="ui")
    assert res2["dry_run"] is True and drv.state(0) == "unknown"


def test_relay_manager_driver_error_audited():
    class Boom:
        kind = "boom"

        def open(self, ch):
            raise DriverError("boom: упало")

    audits = []
    rm = RelayManager(driver=Boom(), dry_run=False, allowed_coils={1},
                      on_audit=lambda a, cp, pl, d: audits.append(d))
    res = rm.command(1, True, actor="ui")
    assert res["applied"] is False and "boom" in res["error"]
    assert audits  # сбой в аудите, движок жив


# ---------------------------------------------------------------- dry

def test_dry_driver():
    drv = build_driver({"kind": "dry"}, {})
    assert drv.state(0) == "unknown"
    drv.open(0)
    assert drv.state(0) == "open"
    drv.close(0)
    assert drv.state(0) == "closed"
    assert drv.health()["ok"] is True


# ---------------------------------------------------------------- webhook

class _WhHandler(BaseHTTPRequestHandler):
    got = []
    code = 200
    key = "secret-key-123"

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        type(self).got.append((body, self.headers.get("X-KPP-Key"),
                               self.headers.get("Content-Type")))
        self.send_response(type(self).code)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *a):
        pass


@pytest.fixture
def webhook_srv():
    srv = HTTPServer(("127.0.0.1", 0), _WhHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    _WhHandler.got = []
    _WhHandler.code = 200
    yield "http://127.0.0.1:%d" % srv.server_port
    srv.shutdown()
    srv.server_close()


def test_webhook_ok_body_and_key(webhook_srv):
    drv = build_driver({"kind": "webhook", "id": "web1",
                        "url": webhook_srv, "key": "secret-key-123",
                        "timeout": 3}, {})
    drv.open(2)
    body, key, ctype = _WhHandler.got[0]
    assert body["actuator"] == "web1"
    assert body["action"] == "open"
    assert body["channel"] == 2
    assert isinstance(body["ts"], int)
    assert key == "secret-key-123"
    assert ctype == "application/json"
    drv.close(3)
    assert _WhHandler.got[1][0]["action"] == "close"


def test_webhook_unreachable_human_error(webhook_srv):
    _WhHandler.code = 500
    drv = build_driver({"kind": "webhook", "url": webhook_srv,
                        "timeout": 3}, {})
    with pytest.raises(DriverError) as e:
        drv.open(1)
    assert "недоступно" in str(e.value) and "500" in str(e.value)
    with pytest.raises(DriverError):
        drv.open(1)  # команда изолирована — повтор не роняет


def test_webhook_network_fail_human_error():
    drv = build_driver({"kind": "webhook", "url": "http://127.0.0.1:1",
                        "timeout": 1}, {})
    with pytest.raises(DriverError) as e:
        drv.open(1)
    assert "недоставка" in str(e.value)
    assert drv.health()["ok"] is False


# ---------------------------------------------------------------- RTU

class FakeSerial:
    """Mock pyserial: записывает кадры, отвечает очередью RTU-ответов."""

    def __init__(self, port, baud, **kw):
        self.port, self.baud = port, baud
        self.timeout = kw.get("timeout")
        self.frames = []
        self.responses = []       # очередь ответов (по одному на write)
        self._buf = b""

    def reset_input_buffer(self):
        self._buf = b""

    def write(self, data):
        self.frames.append(bytes(data))
        if self.responses:
            self._buf = self.responses.pop(0)

    def read(self, n):
        out, self._buf = self._buf[:n], self._buf[n:]
        return out


def _rtu_ok_coil(unit=1, addr=0):
    body = bytes([unit, 0x05, (addr >> 8) & 0xFF, addr & 0xFF,
                  0xFF, 0x00])
    from kpp.drivers import _rtu_crc16
    return body + _rtu_crc16(body)


def _rtu_bits(unit=1, bits=0b00000011, addr=0):
    body = bytes([unit, 0x02, 1, bits & 0xFF])
    from kpp.drivers import _rtu_crc16
    return body + _rtu_crc16(body)


def _install_fake_serial(monkeypatch):
    fake = FakeSerial("/dev/ttyUSB0", 9600)
    mod = types.ModuleType("serial")
    mod.Serial = lambda *a, **k: fake
    monkeypatch.setitem(sys.modules, "serial", mod)
    return fake


def test_rtu_coil_frame_and_crc():
    fake = FakeSerial("x", 9600)
    mod = types.ModuleType("serial")
    mod.Serial = lambda *a, **k: fake
    drv = ModbusRtuDriver.__new__(ModbusRtuDriver)
    drv.dev, drv.cfg, drv.dry = {}, {}, True
    drv.calls, drv.s, drv.unit, drv.pulse_ms = [], fake, 7, 0
    fake.responses = [_rtu_ok_coil(unit=7, addr=3)]
    assert drv.write_coil(3, True) is True
    frame = fake.frames[0]
    assert frame[0] == 7 and frame[1] == 0x05 and frame[2:4] == b"\x00\x03"
    assert frame[-2:] == _rtu_crc16(frame[:-2])


def test_rtu_pulse_via_build(monkeypatch):
    fake = _install_fake_serial(monkeypatch)
    fake.responses = [_rtu_ok_coil(unit=1, addr=1), _rtu_ok_coil(unit=1, addr=1)]
    drv = build_driver({"kind": "modbus-rtu", "port": "/dev/ttyUSB0",
                        "baud": 9600, "unit": 1, "pulse_ms": 0}, {})
    drv.open(1)
    assert len(fake.frames) == 2  # ON + OFF
    assert fake.frames[1][2:4] == b"\x00\x01" and fake.frames[1][4:6] == b"\x00\x00"


def test_rtu_read_bits(monkeypatch):
    fake = _install_fake_serial(monkeypatch)
    fake.responses = [_rtu_bits(bits=0b00000011)]
    drv = build_driver({"kind": "modbus-rtu", "port": "/dev/ttyUSB0",
                        "unit": 1, "di_count": 2}, {})
    assert drv.read_di_bits(2) == [1, 1]
    fake.responses = [_rtu_bits(bits=0b00000011)]
    assert drv.read_di(1) is True
    fake.responses = [_rtu_bits(bits=0b00000011)]
    assert drv.health()["ok"] is True


def test_rtu_no_pyserial_lazy_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", None)  # import → ImportError
    try:
        with pytest.raises(DriverError) as e:
            build_driver({"kind": "modbus-rtu", "port": "/dev/ttyUSB0"}, {})
        assert "pyserial" in str(e.value)
    finally:
        sys.modules.pop("serial", None)


def test_crc16_check_value():
    # CRC-16/MODBUS (poly 0x8005, init 0xFFFF, refin/refout): check value
    assert int.from_bytes(_rtu_crc16(b"123456789"), "little") == 0x4B37


# ---------------------------------------------------------------- onvif

def test_onvif_driver_no_open_close():
    drv = build_driver({"kind": "onvif", "onvif_ip": "10.0.0.5"}, {})
    with pytest.raises(DriverError) as e:
        drv.open(0)
    assert "нет open/close" in str(e.value)
    with pytest.raises(DriverError):
        drv.onvif("teleport")
    with pytest.raises(DriverError):
        drv.onvif("goto_preset")  # нет preset_token


# ---------------------------------------------------------------- plugins

def _mk_plugin(tmp_path, slug="broken", kind="broken-kind", code="raise RuntimeError('boom at import')"):
    d = tmp_path / "plugins" / slug
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps(
        {"kind": kind, "version": "0.1", "module": "plugin.py"}))
    (d / "plugin.py").write_text(code)
    return str(tmp_path / "plugins")


GOOD_PLUGIN = '''
from kpp.drivers import Driver, driver


class _T(Driver):
    def open(self, ch): pass
    def close(self, ch): pass


driver("{kind}", name="test plugin",
       params=[("p1", "P1", "text", "x")])(_T)
'''


def test_plugin_discovery_ok(tmp_path):
    root = _mk_plugin(tmp_path, slug="okplug", kind="plug-kind",
                      code=GOOD_PLUGIN.format(kind="plug-kind"))
    st = discover_plugins(root)
    assert len(st) == 1 and st[0]["ok"] is True
    assert "plug-kind" in DRIVER_REGISTRY
    assert DRIVER_REGISTRY["plug-kind"]["origin"] == "plugins/okplug"
    m = [x for x in manifest() if x["kind"] == "plug-kind"][0]
    assert m["builtin"] is False
    # драйвер доступен через build
    drv = build_driver({"kind": "plug-kind"}, {})
    drv.open(1)
    assert drv.state(1) == "unknown"


def test_plugin_broken_import_does_not_break(tmp_path):
    root = _mk_plugin(tmp_path, slug="broken", kind="broken-kind")
    st = discover_plugins(root)
    assert st[0]["ok"] is False
    assert "RuntimeError" in st[0]["error"]
    assert "broken-kind" not in DRIVER_REGISTRY  # не зарегистрировался


def test_plugin_missing_dep_degrades(tmp_path):
    d = tmp_path / "plugins" / "depmiss"
    d.mkdir(parents=True)
    (d / "manifest.json").write_text(json.dumps(
        {"kind": "depmiss", "module": "plugin.py", "deps": ["definitely-not-a-pkg-xyz"]}))
    (d / "plugin.py").write_text("x = 1")
    st = discover_plugins(str(tmp_path / "plugins"))
    assert st[0]["ok"] is False
    assert "definitely-not-a-pkg-xyz" in st[0]["error"]


def test_plugin_no_manifest_skipped(tmp_path):
    d = tmp_path / "plugins" / "noman"
    d.mkdir(parents=True)
    (d / "plugin.py").write_text("x = 1")
    assert discover_plugins(str(tmp_path / "plugins")) == []


def test_plugin_bad_manifest(tmp_path):
    d = tmp_path / "plugins" / "badman"
    d.mkdir(parents=True)
    (d / "manifest.json").write_text("{не json")
    st = discover_plugins(str(tmp_path / "plugins"))
    assert st[0]["ok"] is False


def test_check_plugins_cli(tmp_path, capsys):
    root = _mk_plugin(tmp_path, slug="okplug2", kind="plug-kind2",
                      code=GOOD_PLUGIN.format(kind="plug-kind2"))
    rc = check_plugins(root)
    out = capsys.readouterr().out
    assert rc == 0 and "OK" in out and "plug-kind2" in out
    root2 = _mk_plugin(tmp_path, "broken2", "broken-kind2")
    rc2 = check_plugins(root2)
    out2 = capsys.readouterr().out
    assert rc2 == 1 and "FAIL" in out2


def test_example_plugin_rs485(tmp_path, monkeypatch):
    """Реальный плагин-пример из репо: discovery + build + mock-serial."""
    fake = FakeSerial("/dev/ttyUSB0", 9600)
    mod = types.ModuleType("serial")
    mod.Serial = lambda *a, **k: fake
    monkeypatch.setitem(sys.modules, "serial", mod)
    repo_root = os.path.join(ROOT, "plugins")
    st = discover_plugins(repo_root)
    ex = [s for s in st if s["slug"] == "example-rs485"]
    assert ex and ex[0]["ok"] is True, st
    assert "rs485-relay" in DRIVER_REGISTRY
    drv = build_driver({"kind": "rs485-relay", "port": "/dev/ttyUSB0",
                        "baud": 9600, "unit": 1, "pulse_ms": 0}, {})
    fake.responses = [_rtu_ok_coil(unit=1, addr=2)] * 2
    drv.open(2)
    assert len(fake.frames) == 2  # RTU-кадры ON+OFF на шину


def test_example_plugin_no_pyserial_degrades(tmp_path, monkeypatch):
    """Без pyserial: discovery проходит (lazy), но выбор драйвера —
    человекочитаемая DriverError (не crash при старте)."""
    monkeypatch.setitem(sys.modules, "serial", None)
    try:
        st = discover_plugins(os.path.join(ROOT, "plugins"))
        ex = [s for s in st if s["slug"] == "example-rs485"]
        assert ex and ex[0]["ok"] is True  # импорт без pyserial ок
        with pytest.raises(DriverError) as e:
            build_driver({"kind": "rs485-relay", "port": "/dev/ttyUSB0"}, {})
        assert "pyserial" in str(e.value)
    finally:
        sys.modules.pop("serial", None)


# ---------------------------------------------------------------- сквозной unit

def test_engine_full_flow_dry_actuator():
    """Сквозной (engine-уровень): проезд → auto_open → dry-драйвер
    state=open → подтверждение «после» → close (state=closed)."""
    from kpp.db import InMemoryRepo
    from kpp.events import CPCfg, EventEngine
    from kpp.plate import make_result

    drv = build_driver({"kind": "dry", "enabled": True}, {"dry_run": False})
    rm = RelayManager(driver=drv, dry_run=False,
                      allowed_coils={0, 1}, pulse_ms=1)
    repo = InMemoryRepo()
    repo.upsert_car("A123BC199", allowed=True)
    engine = EventEngine(
        repo=repo,
        cfgs={
            "entry": CPCfg(name="entry", kind="entry", open_relay=0,
                           close_relay=1, di_before=0, di_after=1,
                           auto_open=True, open_on="plate"),
        },
        auto_open=True,
        on_action=lambda act: rm.command(act.relay, act.on,
                                         actor=act.actor, cp=act.cp,
                                         plate=act.plate,
                                         reason=act.reason,
                                         action=act.kind),
        crossings_source="none")
    now = 1000.0
    assert engine.di_before("entry", now=now) == "capturing"
    res = engine.plate_result(
        "entry", make_result("A123BC199", 0.92, rect=(1, 2, 3, 4)), now=now + 0.5)
    assert res == "auto_opened"
    assert drv.state(0) == "open"          # dry-актуатор открыл реле 0
    assert engine.di_after("entry", now=now + 3.0) == "passed"
    assert drv.state(1) == "closed"        # подтверждение → закрытие (реле 1)
    # watchdog жив: через max_open_s автозакрытие срабатывает
    engine.di_before("entry", now=now + 10.0)
    engine.plate_result("entry", make_result("A123BC199", 0.9), now=now + 11.0)
    fired = engine.tick(now + 1000.0)
    assert "watchdog_open_timeout" in fired
    assert drv.state(1) == "closed"

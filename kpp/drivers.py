# -*- coding: utf-8 -*-
"""Driver-абстракция актуаторов (ФАЗА 7.1c, design-commercial.md §2).

Один интерфейс для всех «железок» шлагбаума:
  Driver: open/close/state/health + read_di (опц.) + onvif (опц.)
Registry: встроенные (ipcon-modbus, dry, webhook, onvif, modbus-rtu)
+ плагины из plugins/ (isolated import, manifest.json).

Изоляция:
  * плагин не импортируется/сломан — сервис стартует (discover_plugins —
    только status-card в лог/API, исключений наружу не бросает);
  * init драйвера упал — DriverError (человекочитаемый), main.py логирует
    и продолжает без актуатора;
  * open/close упали — DriverError с human-ошибкой; RelayManager фиксирует
    в аудит и НЕ роняет движок.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Callable, Optional

log = logging.getLogger("kpp.drivers")


class DriverError(Exception):
    """Человекочитаемая ошибка драйвера (без stack-трейса наружу)."""


class Driver:
    """Базовый интерфейс драйвера устройства.

    dev  — devices.<id> из config v3 (dict: kind + параметры);
    cfg  — полный конфиг (v2-view), если нужен;
    dry  — cfg.dry_run (информационно: команды всё равно не пишут
           «в железо», если драйвер сам не «сухой»).
    """

    kind: str = "driver"
    name: str = ""
    supports_di: bool = False   # read_bits() работает
    supports_onvif: bool = False

    def __init__(self, dev: Optional[dict], cfg: Optional[dict]):
        self.dev = dict(dev or {})
        self.cfg = dict(cfg or {})
        self.dry = bool(self.cfg.get("dry_run", True))
        self.calls: list[dict] = []

    # ---- команды (обязательные) ----
    def open(self, channel: int) -> None:
        raise DriverError(f"{self.kind}: open() не реализовано")

    def close(self, channel: int) -> None:
        raise DriverError(f"{self.kind}: close() не реализовано")

    def state(self, channel: int) -> str:
        """open | closed | unknown"""
        return "unknown"

    def health(self) -> dict:
        """{"ok": bool, "detail": str}"""
        return {"ok": True, "detail": f"{self.kind}: OK"}

    # ---- опциональные ----
    def read_di(self, channel: int) -> Optional[bool]:
        return None

    def read_di_bits(self, count: int) -> Optional[list]:
        return None

    def read_bits(self, fc: int, addr: int, count: int) -> Optional[list]:
        """FC1/FC2 — для DIPoller (только у DI-поддерживающих)."""
        return None

    def onvif(self, op: str, **kw):
        raise DriverError(f"{self.kind}: нет ONVIF-операций")

    def _call(self, action: str, channel: int, err: Optional[str] = None):
        self.calls.append({"action": action, "channel": channel,
                           "ts": time.time(), "error": err})


# =====================================================================
# Registry
# =====================================================================

DRIVER_REGISTRY: dict[str, dict] = {}


def driver(kind: str, name: str = "", params=()):
    """Декоратор регистрации драйвера: @driver("ipcon-modbus", name=...,
    params=[(key, label, type, default), ...]) — params-схема для UI."""
    def deco(cls):
        cls.kind = kind
        if name:
            cls.name = name
        DRIVER_REGISTRY[kind] = {
            "cls": cls,
            "name": cls.name or kind,
            "params": [list(p) for p in params],
            "builtin": True,
            "origin": "kpp.drivers",
        }
        return cls
    return deco


def build_driver(dev: dict, cfg: dict) -> Driver:
    """Создать драйвер из devices.<id>-конфига. Неизвестный kind —
    DriverError со списком доступных (валидатор/CLI/UI показывают)."""
    kind = str((dev or {}).get("kind") or "")
    meta = DRIVER_REGISTRY.get(kind)
    if meta is None:
        avail = ", ".join(sorted(DRIVER_REGISTRY)) or "—"
        raise DriverError(
            f"неизвестный kind устройства «{kind or '?'}»: "
            f"доступны: {avail} (свои — plugins/<slug>/)")
    try:
        drv = meta["cls"](dev or {}, cfg or {})
    except DriverError:
        raise
    except Exception as e:  # noqa: BLE001 — изоляция init
        raise DriverError(
            f"драйвер «{kind}»: инициализация: {type(e).__name__}: {e}") from e
    drv.calls = getattr(drv, "calls", []) or []
    return drv


def manifest() -> list[dict]:
    """/api/drivers + UI: список доступных kind и их params-схема."""
    out = []
    for kind in sorted(DRIVER_REGISTRY):
        m = DRIVER_REGISTRY[kind]
        out.append({
            "kind": kind,
            "name": m["name"],
            "params": [list(p) for p in m["params"]],
            "builtin": bool(m.get("builtin")),
            "origin": m.get("origin", ""),
        })
    return out


# =====================================================================
# Встроенные драйверы
# =====================================================================

@driver("ipcon-modbus",
        name="ipCON Modbus TCP (контроллер .58)",
        params=[("host", "Адрес (IP)", "text", "127.0.0.1"),
                ("port", "Порт", "number", 502),
                ("unit", "Unit", "number", 1),
                ("poll_s", "Опрос, c", "number", 1),
                ("pulse_ms", "Импульс реле, ms", "number", 1000),
                ("di_count", "DI-входов", "number", 4)])
class IpconModbusDriver(Driver):
    """Текущая IP CON-логика 1-в-1: FC5 COIL, импульс ON→OFF pulse_ms,
    FC2 DI. Те же регистры/тайминги, что были в RelayManager+ModbusDevice."""

    supports_di = True

    def __init__(self, dev, cfg):
        super().__init__(dev, cfg)
        from .modbus import ModbusDevice  # lazy — без сети при импорте
        self.device = ModbusDevice(host=str(dev.get("host") or "127.0.0.1"),
                                   port=int(dev.get("port") or 502),
                                   unit=int(dev.get("unit") or 1))
        self.pulse_ms = max(0, int(dev.get("pulse_ms") or 1000))

    def _pulse(self, ch: int):
        try:
            ok = self.device.write_coil(ch, True)
            ok_off = True
            if ok and self.pulse_ms > 0:
                time.sleep(self.pulse_ms / 1000.0)
                ok_off = self.device.write_coil(ch, False)
        except DriverError:
            raise
        except Exception as e:  # noqa: BLE001 — OSError и пр. → human
            raise DriverError(
                f"ipcon-modbus: coil{ch}: {type(e).__name__} "
                f"(устройство не отвечает: {self.device.host}:{self.device.port})") from e
        if not ok:
            raise DriverError(
                f"ipcon-modbus: coil{ch}: запись ON не подтверждена "
                f"(устройство не отвечает: {self.device.host}:{self.device.port})")
        if not ok_off:
            raise DriverError(f"ipcon-modbus: coil{ch}: сброс OFF не выполнен")

    def open(self, channel: int) -> None:
        self._pulse(channel)

    def close(self, channel: int) -> None:
        # карточка ждёт именно импульс (не latch) — поведение 1-в-1
        self._pulse(channel)

    def state(self, channel: int) -> str:
        return "unknown"

    def read_di(self, channel: int) -> Optional[bool]:
        bits = self.device.read_bits(2, channel, 1)
        return bool(bits[0]) if bits else None

    def read_di_bits(self, count: int) -> Optional[list]:
        return self.device.read_bits(2, 0, count)

    def read_bits(self, fc: int, addr: int, count: int) -> Optional[list]:
        return self.device.read_bits(fc, addr, count)

    def health(self) -> dict:
        try:
            bits = self.device.read_bits(2, 0, 1)
            if bits is None:
                return {"ok": False,
                        "detail": "ipcon-modbus: нет ответа (DI-чтение)"}
            return {"ok": True, "detail": "ipcon-modbus: DI-чтение OK"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "detail": f"ipcon-modbus: {type(e).__name__}"}


@driver("dry", name="dry (демо: команды в журнал, без железа)",
        params=[])
class DryDriver(Driver):
    """Ничего не пишет. State — в памяти (open/closed/unknown).
    Для тестов и новых инсталляций без контроллера."""

    def __init__(self, dev, cfg):
        super().__init__(dev, cfg)
        self._st: dict[int, str] = {}

    def open(self, channel: int) -> None:
        self._st[channel] = "open"

    def close(self, channel: int) -> None:
        self._st[channel] = "closed"

    def state(self, channel: int) -> str:
        return self._st.get(channel, "unknown")

    def health(self) -> dict:
        return {"ok": True, "detail": "dry: state в памяти"}


@driver("webhook", name="webhook (произвольное HTTP-устройство)",
        params=[("url", "Адрес (URL)", "text", ""),
                ("key", "Ключ (заголовок X-KPP-Key)", "text", ""),
                ("timeout", "Таймаут, c", "number", 5)])
class WebhookDriver(Driver):
    """POST {actuator, action, channel, ts} на url. 2xx — ок;
    иначе — человекочитаемая ошибка недоставки."""

    def __init__(self, dev, cfg):
        super().__init__(dev, cfg)
        self.url = str(dev.get("url") or "")
        self.key = str(dev.get("key") or "")
        self.timeout = float(dev.get("timeout") or 5)
        if not self.url:
            raise DriverError("webhook: параметр «Адрес (URL)» пуст")

    def _actuator(self) -> str:
        return str(self.dev.get("id") or self.dev.get("label") or "device")

    def _post(self, action: str, channel: int):
        body = json.dumps({
            "actuator": self._actuator(), "action": action,
            "channel": channel, "ts": int(time.time()),
        }).encode()
        req = urllib.request.Request(self.url, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        if self.key:
            req.add_header("X-KPP-Key", self.key)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                code = getattr(r, "status", 200)
        except urllib.error.HTTPError as e:
            raise DriverError(
                f"webhook: устройство недоступно (HTTP {e.code}, {self.url})")
        except Exception as e:  # noqa: BLE001 — URLError/timeout
            raise DriverError(
                f"webhook: недоставка ({type(e).__name__}, {self.url})")
        if code >= 400:
            raise DriverError(f"webhook: устройство недоступно (HTTP {code})")

    def open(self, channel: int) -> None:
        self._post("open", channel)

    def close(self, channel: int) -> None:
        self._post("close", channel)

    def health(self) -> dict:
        try:
            req = urllib.request.Request(self.url, method="GET")
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return {"ok": True,
                        "detail": f"webhook: HTTP {getattr(r, 'status', 200)}"}
        except urllib.error.HTTPError as e:
            return {"ok": True,
                    "detail": f"webhook: сервер отвечает (HTTP {e.code})"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "detail": f"webhook: недоставка ({type(e).__name__}, {self.url})"}


@driver("onvif", name="ONVIF (PTZ / snapshot)",
        params=[("onvif_ip", "Адрес камеры (IP)", "text", ""),
                ("onvif_port", "ONVIF-порт", "number", 80),
                ("onvif_profile", "ONVIF-профиль", "text", "")])
class OnvifDriver(Driver):
    """PTZ goto-preset/home + snapshot через kpp/onvif.py.
    open/close не применимы (шлагбаум не ONVIF)."""

    supports_onvif = True

    def __init__(self, dev, cfg):
        super().__init__(dev, cfg)
        from .onvif import OnvifCamera  # lazy (urllib, без сети)
        self._Cam = OnvifCamera

    def open(self, channel: int) -> None:
        raise DriverError("onvif: нет open/close — PTZ через onvif()")

    def close(self, channel: int) -> None:
        raise DriverError("onvif: нет open/close — PTZ через onvif()")

    def state(self, channel: int) -> str:
        return "na"

    def _cam(self):
        ip = str(self.dev.get("onvif_ip") or "")
        if not ip:
            raise DriverError("onvif: «Адрес камеры (IP)» не задан")
        return self._Cam(ip, port=int(self.dev.get("onvif_port") or 80))

    def onvif(self, op: str, **kw):
        cam = self._cam()
        prof = str(self.dev.get("onvif_profile") or "")
        if op == "home":
            cam.ptz_home(prof)
        elif op == "goto_preset":
            token = str(kw.get("preset_token") or "")
            if not token:
                raise DriverError("onvif: goto_preset: нет preset_token")
            cam.ptz_goto_preset(prof, token)
        elif op == "snapshot":
            uri = cam.snapshot_uri(prof)
            if not uri:
                raise DriverError("onvif: snapshot недоступен (нет VideoSource?)")
            return uri
        raise DriverError(f"onvif: неизвестная операция «{op}»")

    def health(self) -> dict:
        try:
            cap = self._cam().capabilities()
            return {"ok": True,
                    "detail": f"onvif: vendor={cap.get('Manufacturer', '?')}"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"onvif: {type(e).__name__}"}


def _rtu_crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return bytes([crc & 0xFF, (crc >> 8) & 0xFF])


@driver("modbus-rtu", name="Modbus RTU (RS-485)",
        params=[("port", "COM-порт (например /dev/ttyUSB0)", "text", "/dev/ttyUSB0"),
                ("baud", "Скорость", "number", 9600),
                ("unit", "Unit", "number", 1),
                ("pulse_ms", "Импульс реле, ms", "number", 1000),
                ("di_count", "DI-входов", "number", 4)])
class ModbusRtuDriver(Driver):
    """Регистровая карта как у ipcon (FC5 COIL / FC2 DI), но RTU-кадры
    (unit+PDU+CRC16) по RS-485. pyserial — LAZY import: ошибка — при
    выборе драйвера, не при старте сервиса."""

    supports_di = True

    def __init__(self, dev, cfg):
        super().__init__(dev, cfg)
        try:
            import serial
        except ImportError:
            raise DriverError(
                "modbus-rtu: не найден pyserial — установите: pip install pyserial")
        self.s = serial.Serial(str(dev.get("port") or "/dev/ttyUSB0"),
                               int(dev.get("baud") or 9600),
                               bytesize=8, parity="N", stopbits=1, timeout=1.0)
        self.unit = int(dev.get("unit") or 1)
        self.pulse_ms = max(0, int(dev.get("pulse_ms") or 1000))

    def _tx(self, pdu: bytes) -> bytes:
        frame = bytes([self.unit]) + pdu
        frame += _rtu_crc16(frame)
        self.s.reset_input_buffer()
        self.s.write(frame)
        return self.s.read(256)

    def write_coil(self, addr: int, on: bool) -> bool:
        val = b"\xff\x00" if on else b"\x00\x00"
        r = self._tx(bytes([0x05, (addr >> 8) & 0xFF, addr & 0xFF]) + val)
        if len(r) < 8 or r[1] != 0x05:
            return False
        return True

    def read_bits(self, fc: int, addr: int, count: int) -> Optional[list]:
        r = self._tx(bytes([0x02, (addr >> 8) & 0xFF, addr & 0xFF,
                            (count >> 8) & 0xFF, count & 0xFF]))
        if len(r) < 5 or r[1] != 0x02:
            return None
        n = r[2]
        if len(r) < 3 + n:
            return None
        bits = []
        for i in range(count):
            byte_i, bit_i = i // 8, i % 8
            bits.append(1 if (r[3 + byte_i] >> bit_i) & 1 else 0)
        return bits

    def _pulse(self, ch: int):
        try:
            ok = self.write_coil(ch, True)
            ok_off = True
            if ok and self.pulse_ms > 0:
                time.sleep(self.pulse_ms / 1000.0)
                ok_off = self.write_coil(ch, False)
        except DriverError:
            raise
        except Exception as e:  # noqa: BLE001 — serial errors → human
            raise DriverError(f"modbus-rtu: coil{ch}: {type(e).__name__}") from e
        if not ok:
            raise DriverError(f"modbus-rtu: coil{ch}: ON не подтверждён")
        if not ok_off:
            raise DriverError(f"modbus-rtu: coil{ch}: сброс OFF не выполнен")

    def open(self, channel: int) -> None:
        self._pulse(channel)

    def close(self, channel: int) -> None:
        self._pulse(channel)

    def read_di(self, channel: int) -> Optional[bool]:
        bits = self.read_bits(2, channel, 1)
        return bool(bits[0]) if bits else None

    def read_di_bits(self, count: int) -> Optional[list]:
        return self.read_bits(2, 0, count)

    def health(self) -> dict:
        try:
            bits = self.read_bits(2, 0, 1)
            if bits is None:
                return {"ok": False, "detail": "modbus-rtu: нет ответа (FC2)"}
            return {"ok": True, "detail": "modbus-rtu: DI-чтение OK"}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "detail": f"modbus-rtu: {type(e).__name__}"}


# =====================================================================
# Plugins
# =====================================================================

# pip-имя → импортное имя модуля
_DEP_ALIASES = {"pyserial": "serial"}


def _dep_available(dep: str) -> bool:
    name = _DEP_ALIASES.get(dep, dep)
    if name in sys.modules:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _registry_view() -> dict:
    """Реестр, в который пишут плагины.

    При `python -m kpp.drivers` этот код живёт в __main__, а плагин импортирует
    канонический модуль «kpp.drivers» (отдельный объект) — смотрим туда."""
    canon = sys.modules.get("kpp.drivers")
    if canon is not None and getattr(canon, "__name__", "") != __name__:
        return canon.DRIVER_REGISTRY
    return DRIVER_REGISTRY


def discover_plugins(root: str, cfg: Optional[dict] = None) -> list[dict]:
    """plugins/*/manifest.json → isolated import + регистрация.

    Сломанный плагин/missing deps — status-card в лог, сервис не роняет.
    Возврат: [{"slug","kind","ok","error","version","origin"}, ...]
    """
    status: list[dict] = []
    if not root or not os.path.isdir(root):
        return status
    for slug in sorted(os.listdir(root)):
        d = os.path.join(root, slug)
        man_p = os.path.join(d, "manifest.json")
        if not os.path.isdir(d) or not os.path.exists(man_p):
            continue
        entry = {"slug": slug, "kind": None, "ok": False, "error": None,
                 "version": "", "origin": f"plugins/{slug}"}
        try:
            with open(man_p, encoding="utf-8") as f:
                man = json.load(f)
            kind = str(man.get("kind") or slug)
            if not kind:
                raise ValueError("manifest: нет «kind»")
            if kind == "camera":
                # ФАЗА 7.8: camera-плагины — другой слой
                # (kpp.cam_plugins.discover_camera_plugins)
                status.append({"slug": slug, "kind": kind, "ok": True,
                               "error": None, "version": str(man.get("version") or ""),
                               "origin": f"plugins/{slug}"})
                continue
            entry["kind"] = kind
            entry["version"] = str(man.get("version") or "")
            reg = _registry_view()
            if kind in reg:
                entry["ok"] = True  # уже зарегистрирован (повторный discover)
                status.append(entry)
                continue
            mod = str(man.get("module") or "plugin.py")
            mod_p = os.path.join(d, mod)
            if not os.path.isfile(mod_p):
                raise ValueError(f"manifest: модуль {mod} не найден")
            for dep in (man.get("deps") or []):
                if not _dep_available(str(dep)):
                    raise ImportError(
                        f"зависимость «{dep}» не найдена "
                        f"(установите: pip install {dep})")
            mname = f"kpp_plugin_{slug.replace('-', '_')}"
            sys.modules.pop(mname, None)
            spec = importlib.util.spec_from_file_location(mname, mod_p)
            if spec is None or spec.loader is None:
                raise ImportError(f"импорт {mod} невозможен")
            modu = importlib.util.module_from_spec(spec)
            sys.modules[mname] = modu
            spec.loader.exec_module(modu)
            reg = _registry_view()
            if kind in reg:
                meta = reg[kind]
                meta["builtin"] = False
                meta["origin"] = entry["origin"]
                entry["ok"] = True
                log.info("plugin %s: драйвер «%s» v%s зарегистрирован",
                         slug, kind, entry["version"] or "?")
            elif kind == "notifier":
                # Faza 7.6: плагин-уведомитель (register_notifier из
                # kpp.webhooks) — не драйвер, проверка по notifier_registry
                from .webhooks import notifier_registry
                nn = str(man.get("notifier") or slug)
                if nn not in notifier_registry():
                    raise ValueError(
                        f"плагин не зарегистрировал уведомитель «{nn}» "
                        "(register_notifier из kpp.webhooks)")
                entry["ok"] = True
                log.info("plugin %s: уведомитель «%s» v%s зарегистрирован",
                         slug, nn, entry["version"] or "?")
            else:
                raise ValueError(
                    f"плагин не зарегистрировал драйвер «{kind}» "
                    "(обёртка @driver из kpp.drivers)")
        except Exception as e:  # noqa: BLE001 — изоляция
            entry["error"] = f"{type(e).__name__}: {e}"
            log.warning("plugin %s: не загружен — %s", slug, entry["error"])
        status.append(entry)
    return status


def plugins_root_for(cfg_path: str) -> str:
    """Корень плагинов: plugins/ рядом с config.json."""
    base = os.path.dirname(os.path.abspath(cfg_path or ""))
    return os.path.join(base, "plugins")


def check_plugins(root: str) -> int:
    """CLI «plugins check»: валидность manifest + импорт + регистрация.
    Exit 0 — все плагины ок (или плагинов нет), 1 — есть сломанные."""
    out = discover_plugins(root)
    if not out:
        print(f"plugins: {root}: плагинов не найдено")
        return 0
    rc = 0
    for e in out:
        if e["ok"]:
            print(f"  OK   {e['slug']:<16} kind={e['kind']} "
                  f"v{e['version'] or '?'} ({e['origin']})")
        else:
            rc = 1
            print(f"  FAIL {e['slug']:<16} {e['error']}")
    return rc


def _main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="kpp-drivers",
                                 description="Driver-реестр и плагины КПП")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list", help="список доступных драйверов")
    pc = sub.add_parser("check", help="проверка plugins/ (manifest+импорт)")
    pc.add_argument("root", nargs="?", default=None,
                    help="каталог plugins/ (default: рядом с config.json)")
    a = ap.parse_args(argv)
    if a.cmd == "list":
        for m in manifest():
            tag = "builtin" if m["builtin"] else "plugin "
            print(f"[{tag}] {m['kind']:<14} {m['name']}  ({m['origin']})")
            for p in m["params"]:
                print(f"         {p[0]} = {p[1]} (default {p[3]!r})")
        return 0
    if a.cmd == "check":
        root = a.root or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "plugins")
        return check_plugins(root)
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))

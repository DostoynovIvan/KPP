# -*- coding: utf-8 -*-
"""ФАЗА 7.8: плагинная архитектура камер (design §4, tasklist-camera-plugins
TASK-01..09, адаптировано под нашу архитектуру — без Pydantic/ORM).

ICameraPlugin (ABC):
  - test_connection()  — {ok, detail, device: {model, serial, fw}} (read-only)
  - get_capabilities() — {embedded_anpr, di, do, ptz, snapshot,
                          di_ports: N, do_ports: N}
  - get_streams()      — {"main": rtsp_url, "sub": rtsp_url}
  - subscribe_events(cb) — фоновая подписка; cb(event_type, **data):
        ("anpr", plate, confidence, region), ("di", port),
        ("motion", ...), ("other", detail)
      Разрыв — reconnect-цикл (backoff), human-статус через status().
  - trigger_output(port_id, duration_s) — DO-команда (human-ошибка, если нет)
  - status() — {"state": "idle|subscribing|subscribed|error",
                "detail": human, "reconnects": n}
  - stop()

Креды: (user, password) — из vault per-cam (main._cred_for), в URL/логи
не светим (kpp.onvif.strip_creds). HTTP — stdlib urllib (как в onvif.py),
новых тяжёлых зависимостей нет.

Manifest (plugins/<slug>/manifest.json):
  {"kind": "camera", "vendor": "hikvision", "name": "...", "version": "...",
   "module": "plugin.py", "caps": {"embedded_anpr": true, "di": true,
   "do": true, "ptz": false, "snapshot": true},
   "io": {"di": 4, "do": 2}, "deps": []}

Реестр: built-in (onvif — из kpp/onvif.py) + плагины kind=camera из
plugins/ (discover: camera_registry). Сломанный плагин — log + status,
сервис стартует (как с driver'ами, 7.1c).
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Callable, Optional

log = None  # ставит kpp.main (logging.getLogger("kpp.cams"))

# событие-колбэк: cb(event_type: str, **data)
EventCb = Callable[..., None]


class CameraError(Exception):
    """Human-ошибка плагина (показывается в UI как есть)."""


class ICameraPlugin(ABC):
    """Интерфейс плагина камеры (TASK-02). Конструктор:
    (cfg: dict, user: str, password: str), cfg — camera-блок config v3.1
    (host, port, ...)."""

    vendor: str = "base"
    name: str = "base"

    def __init__(self, cfg: dict, user: str = "", password: str = ""):
        self.cfg = dict(cfg or {})
        self.user = user or ""
        self.password = password or ""
        self._cb: Optional[EventCb] = None
        self._stop_evt = threading.Event()
        self._reconnects = 0
        self._state = "idle"
        self._detail = ""

    # ------------------------------------------------------------- abstract
    @abstractmethod
    def test_connection(self) -> dict:
        """{ok: bool, detail: str, device: {model, serial, fw}} — read-only."""

    @abstractmethod
    def get_capabilities(self) -> dict:
        """{embedded_anpr, di, do, ptz, snapshot, di_ports, do_ports}."""

    @abstractmethod
    def get_streams(self) -> dict:
        """{"main": str, "sub": str} (rtsp-URL; пусто — если нет)."""

    @abstractmethod
    def subscribe_events(self, cb: EventCb) -> None:
        """Фоновая подписка (реконнект внутри). cb(event_type, **data)."""

    def trigger_output(self, port_id: int, duration_s: float = 1.0) -> str:
        """DO-команда → '' (ok) или human-ошибка."""
        raise CameraError(f"{self.vendor}: нет DO (trigger_output не поддерживается)")

    # ------------------------------------------------------------- helpers
    def status(self) -> dict:
        return {"state": self._state, "detail": self._detail,
                "reconnects": self._reconnects, "vendor": self.vendor}

    def stop(self) -> None:
        self._stop_evt.set()

    def set_status(self, state: str, detail: str = "") -> None:
        self._state = state
        if detail:
            self._detail = detail

    # ------------------------------------------------------------- HTTP
    def http(self, url: str, method: str = "GET", body: bytes = None,
             headers: Optional[dict] = None, timeout: float = 5.0,
             auth: bool = True) -> tuple[int, bytes]:
        """urllib-запрос → (status, body). auth — Basic (user/password)."""
        hdrs = dict(headers or {})
        if auth and self.user:
            import base64
            hdrs["Authorization"] = "Basic " + base64.b64encode(
                f"{self.user}:{self.password}".encode()).decode()
        req = urllib.request.Request(url, data=body, method=method,
                                     headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    @staticmethod
    def url(path: str = "", scheme: str = "http",
            port: Optional[int] = None) -> str:
        """Базовый URL из cfg ({host, port})."""
        return ""


def _manifest_caps(man: dict) -> dict:
    caps = man.get("caps") or {}
    return {
        "embedded_anpr": bool(caps.get("embedded_anpr")),
        "di": bool(caps.get("di")),
        "do": bool(caps.get("do")),
        "ptz": bool(caps.get("ptz")),
        "snapshot": bool(caps.get("snapshot")),
        "di_ports": int((man.get("io") or {}).get("di") or 0),
        "do_ports": int((man.get("io") or {}).get("do") or 0),
    }


# ------------------------------------------------------------------ registry
# vendor -> {"name","version","builtin","origin","caps","make": callable}
CAMERA_REGISTRY: dict[str, dict] = {}


def camera_plugin(vendor: str, name: str = "", caps: Optional[dict] = None,
                  make: Optional[Callable] = None):
    """Декоратор/функция регистрации vendor-плагина (manifest-driven make)."""
    def deco(cls):
        CAMERA_REGISTRY[getattr(cls, "vendor", vendor) or vendor] = {
            "name": getattr(cls, "name", name) or vendor,
            "version": getattr(cls, "version", "1.0"),
            "builtin": getattr(cls, "builtin", True),
            "origin": "builtin",
            "caps": caps or {k: False for k in
                             ("embedded_anpr", "di", "do", "ptz", "snapshot")}
                  | {"di_ports": 0, "do_ports": 0},
            "make": make or (lambda cfg, u, p: cls(cfg, u, p)),
            "cls": cls,
        }
        return cls
    return deco


def camera_registry() -> dict[str, dict]:
    return dict(CAMERA_REGISTRY)


# ------------------------------------------------------------------ discovery
def discover_camera_plugins(root: str) -> list[dict]:
    """plugins/*/manifest.json kind=camera → CAMERA_REGISTRY.

    Возврат: [{"slug","vendor","ok","error"}, ...]. Сломанный плагин —
    изоляция (log), сервис стартует."""
    out = []
    if not root or not os.path.isdir(root):
        return out
    for slug in sorted(os.listdir(root)):
        d = os.path.join(root, slug)
        man_p = os.path.join(d, "manifest.json")
        if not os.path.isdir(d) or not os.path.exists(man_p):
            continue
        entry = {"slug": slug, "vendor": None, "ok": False, "error": None}
        try:
            with open(man_p, encoding="utf-8") as f:
                man = json.load(f)
            if str(man.get("kind") or "") != "camera":
                continue  # чужой тип (notifier/driver) — не наш слой
            vendor = str(man.get("vendor") or slug)
            entry["vendor"] = vendor
            mod_p = os.path.join(d, str(man.get("module") or "plugin.py"))
            if not os.path.isfile(mod_p):
                raise CameraError(f"модуль {man.get('module')} не найден")
            import importlib.util
            mname = f"kpp_camplugin_{slug.replace('-', '_')}"
            sys_ = __import__("sys")
            sys_.modules.pop(mname, None)
            spec = importlib.util.spec_from_file_location(mname, mod_p)
            modu = importlib.util.module_from_spec(spec)
            sys_.modules[mname] = modu
            spec.loader.exec_module(modu)
            cls = getattr(modu, "plugin_class", None) or _find_class(modu)
            if cls is None:
                raise CameraError("плагин не экспортирует plugin_class "
                                  "(ICameraPlugin)")
            # ПЕРЕЗАПИСЬ: декоратор @camera_plugin при импорте мог уже
            # зарегистрировать vendor с builtin=True — manifest-данные
            # (origin/caps) приоритетнее.
            CAMERA_REGISTRY[vendor] = {
                "name": str(man.get("name") or vendor),
                "version": str(man.get("version") or "1.0"),
                "builtin": False,
                "origin": f"plugins/{slug}",
                "caps": _manifest_caps(man),
                "make": (lambda c, u, p, _cls=cls: _cls(c, u, p)),
                "cls": cls,
            }
            entry["ok"] = True
        except Exception as e:  # noqa: BLE001 — изоляция
            entry["error"] = f"{type(e).__name__}: {e}"
            if log:
                log.warning("camera plugin %s: %s", slug, entry["error"])
        out.append(entry)
    return out


def _find_class(modu):
    from abc import ABCMeta
    for v in vars(modu).values():
        if (isinstance(v, type) and issubclass(v, ICameraPlugin)
                and v is not ICameraPlugin
                and getattr(v, "__module__", "") == getattr(modu, "__name__", "")):
            return v
    return None


def make_camera(cfg: dict, user: str = "",
                password: str = "") -> tuple[Optional[ICameraPlugin], str]:
    """Создать плагин из camera-конфига (plugin_id/vendor). → (plugin, error)."""
    vendor = str((cfg or {}).get("plugin_id")
                 or (cfg or {}).get("vendor") or "onvif")
    meta = CAMERA_REGISTRY.get(vendor)
    if meta is None:
        return None, (f"плагин камеры «{vendor}» не найден в реестре "
                      f"(доступно: {', '.join(sorted(CAMERA_REGISTRY)) or '—'})")
    try:
        return meta["make"](cfg, user, password), ""
    except Exception as e:  # noqa: BLE001
        return None, f"плагин «{vendor}»: {type(e).__name__}: {e}"


# ------------------------------------------------------------------ onvif
@camera_plugin("onvif", "ONVIF (generic)",
               caps={"embedded_anpr": False, "di": False, "do": False,
                     "ptz": True, "snapshot": True},
               )
class OnvifPlugin(ICameraPlugin):
    """Базовый built-in: kpp/onvif.py (discovery/профили/RTSP/PTZ/snapshot).
    Событий у generic ONVIF нет (status «нет событий» — human), DO — нет."""

    vendor = "onvif"
    name = "ONVIF (generic)"
    builtin = True

    def __init__(self, cfg, user="", password=""):
        super().__init__(cfg, user, password)
        from .onvif import OnvifCamera, strip_creds
        self._cam = OnvifCamera(
            str(self.cfg.get("host") or ""),
            user=user or str(self.cfg.get("user") or "admin"),
            password=password or str(self.cfg.get("pass") or ""),
            port=int(self.cfg.get("port") or 80))
        self._strip = strip_creds

    def test_connection(self) -> dict:
        try:
            caps = self._cam.capabilities()
            return {"ok": True, "detail": "ONVIF: OK",
                    "device": {"model": caps.get("manufacturer", "")
                               + " " + caps.get("model", ""),
                               "serial": caps.get("serialNumber", ""),
                               "fw": caps.get("firmwareVersion", "")}}
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "detail": f"ONVIF недоступен: {type(e).__name__}: "
                              f"{str(e)[:100]}",
                    "device": {}}

    def get_capabilities(self) -> dict:
        return {"embedded_anpr": False, "di": False, "do": False,
                "ptz": True, "snapshot": True, "di_ports": 0, "do_ports": 0}

    def get_streams(self) -> dict:
        out = {"main": "", "sub": ""}
        try:
            for p in self._cam.profiles():
                uri = self._strip(self._cam.stream_uri(p["token"]))
                if not uri:
                    continue
                if not out["main"]:
                    out["main"] = uri
                elif p.get("fixed") or "sub" in (p.get("name") or "").lower():
                    out["sub"] = uri
                    break
        except Exception as e:  # noqa: BLE001
            self.set_status("error", f"профили: {e}")
        return out

    def subscribe_events(self, cb: EventCb) -> None:
        self.set_status("error",
                        "generic ONVIF: событий нет (нужен вендорный "
                        "плагин, напр. hikvision)")

    def stop(self) -> None:
        self._stop_evt.set()

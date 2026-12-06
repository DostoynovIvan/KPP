# -*- coding: utf-8 -*-
"""ONVIF-клиент КПП (stdlib-only, без внешних зависимостей).

Почему не библиотека (приводится в отчёте фазы 6): `onvif==0.2.0` (MIT)
тянет недекларированные suds/suds-passworddigest (не собираются на py3.14);
`pyonvif` — GPL (нарушает требование MIT/Apache). Поэтому —
свой тонкий SOAP/WS-Discovery клиент (design-settings-ux.md §5).

Read-only на живых камерах: probe (WS-Discovery), GetCapabilities,
GetServices, GetProfiles, GetStreamUri, GetSnapshotUri, GetPresets.
Write (PTZ) — ТОЛЬКО явным вызовом из UI (e2e — на mock-сервере).

Секреты: пароль не попадает в сообщения исключений (только IP/тип).
"""
from __future__ import annotations

import base64
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from typing import Optional

PROBE_ADDR = ("239.255.255.250", 3702)
NS_ENV = "http://www.w3.org/2003/05/soap-envelope"
NS_TDS = "http://www.onvif.org/ver10/device/wsdl"
NS_TMD = "http://www.onvif.org/ver10/media/wsdl"
NS_TPT = "http://www.onvif.org/ver20/ptz/wsdl"
NS_TT = "http://www.onvif.org/ver10/schema"

PROBE_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<env:Envelope xmlns:env="' + NS_ENV + '"'
    ' xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing"'
    ' xmlns:wsd="http://schemas.xmlsoap.org/ws/2005/04/discovery">'
    "<env:Header>"
    "<wsa:MessageID>uuid:{mid}</wsa:MessageID>"
    '<wsd:AppSequence MessageNumber="1"/>'
    "</env:Header>"
    "<env:Body>"
    "<wsd:Probe>"
    "<wsd:Types>onvif:Device/onvif:Media/onvif:PTZ</wsd:Types>"
    "</wsd:Probe>"
    "</env:Body>"
    "</env:Envelope>")


class OnvifError(Exception):
    """Сообщения — только IP/тип, НИКАКИХ значений (секреты)."""


def _strip_ns(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _local(elem: ET.Element, name: str) -> Optional[str]:
    for c in elem:
        if _strip_ns(c.tag) == name:
            return (c.text or "").strip()
    return None


def _esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _norm(addr: str) -> str:
    return (addr or "").strip().rstrip("/")


def strip_creds(uri: str) -> str:
    """rtsp://user:pass@host/... -> rtsp://@host/... (правило: пароль в URL
    запрещён; креды живут в rtsp-creds.txt)."""
    m = re.match(r"^([a-z+][a-z0-9+.-]*://)([^/@]*)@(.+)$", uri or "")
    return f"{m.group(1)}@{m.group(3)}" if m else (uri or "")


def user_from_uri(uri: str) -> str:
    """rtsp://user@host/... -> user (для записи в rtsp-creds.txt)."""
    m = re.match(r"^([a-z+][a-z0-9+.-]*://)([^/@]+)@(.+)$", uri or "")
    return m.group(2) if m else ""


def _parse_probe_match(data: bytes) -> list[dict]:
    out = []
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return out
    for el in root.iter():
        if _strip_ns(el.tag) != "ProbeMatch":
            continue
        xaddr = _local(el, "XAddr")
        if not xaddr:
            continue
        u = urllib.parse.urlsplit(xaddr)
        out.append({
            "ip": u.hostname or "",
            "vendor": _local(el, "Manufacturer") or "",
            "model": _local(el, "Model") or "",
            "firmware": _local(el, "FirmwareVersion") or "",
            "xaddrs": xaddr,
        })
    return out


class OnvifCamera:
    """Одна ONVIF-камера по IP. Все сетевые вызовы с таймаутом."""

    def __init__(self, ip: str, user: str = "admin", password: str = "",
                 port: int = 80, timeout: float = 6.0):
        self.ip = ip
        self.user = user
        self.password = password
        self.port = int(port or 80)
        self.timeout = float(timeout)
        self._media_url: Optional[str] = None
        self._ptz_url: Optional[str] = None

    # ------------------------------------------------------------ discovery
    @classmethod
    def discover(cls, timeout_s: float = 5.0,
                 src_ip: Optional[str] = None,
                 targets: Optional[list[tuple[str, int]]] = None
                 ) -> list[dict]:
        """WS-Discovery probe (UDP multicast + unicast к явным целям) ->
        [{ip, vendor, model, ...}]. targets = [(ip, port), ...] — unicast
        пробы (камеры отвечают на unicast-probe по 3702; на хостах без
        multicast это единственный способ)."""
        found: dict[str, dict] = {}
        targets = list(targets or [])
        sent = {"ok": False}

        def _run():
            # ОДИН сокет и на отправку, и на приём: камера отвечает
            # пробному пакету на адрес отправителя (src ip:port), поэтому
            # слушать нужно тот же сокет, который шлёт.
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM,
                                  socket.IPPROTO_UDP)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((src_ip or "0.0.0.0", 0))
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                if src_ip:
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF,
                                 socket.inet_aton(src_ip))
            except OSError:
                return
            s.settimeout(0.2)
            deadline = time.time() + timeout_s
            next_send = 0.0
            try:
                while time.time() < deadline:
                    now = time.time()
                    if now >= next_send:
                        probe = PROBE_XML.format(
                            mid=str(uuid.uuid4())).encode("utf-8")
                        try:
                            s.sendto(probe, PROBE_ADDR)
                        except OSError:
                            pass  # multicast недоступен — unicast ниже
                        for tgt in targets:
                            try:
                                s.sendto(probe,
                                         (tgt[0], int(tgt[1] or 3702)))
                                sent["ok"] = True
                            except OSError:
                                pass
                        if not targets:
                            sent["ok"] = True
                        next_send = now + max(timeout_s / 3.0, 0.5)
                    try:
                        data, _addr = s.recvfrom(65536)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    for d in _parse_probe_match(data):
                        found.setdefault(d["ip"], d)
            finally:
                s.close()

        th = threading.Thread(target=_run, daemon=True)
        th.start()
        th.join(timeout=timeout_s + 2.0)
        if not sent["ok"]:
            raise OnvifError("WS-Discovery: нет интерфейса для multicast")
        return sorted(found.values(), key=lambda d: d["ip"])

    # ------------------------------------------------------------- SOAP
    def _soap(self, url: str, body_xml: str) -> ET.Element:
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<env:Envelope xmlns:env="{NS_ENV}">'
            f"<env:Body>{body_xml}</env:Body></env:Envelope>")
        req = urllib.request.Request(url, data=envelope.encode("utf-8"),
                                     method="POST")
        req.add_header("Content-Type", "application/soap+xml; charset=utf-8")
        req.add_header("Authorization",
                       "Basic " + base64.b64encode(
                           f"{self.user}:{self.password}".encode()).decode())
        ctx = None
        if url.startswith("https"):
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            with urllib.request.urlopen(req, timeout=self.timeout,
                                        context=ctx) as r:
                data = r.read()
        except urllib.error.HTTPError as e:
            raise OnvifError(f"HTTP {e.code} ({self.ip})") from None
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise OnvifError(f"сеть: {type(e).__name__} ({self.ip})") from None
        try:
            root = ET.fromstring(data)
        except ET.ParseError:
            raise OnvifError("SOAP: не-XML ответ") from None
        fault = root.find(f".//{{{NS_ENV}}}Fault")
        if fault is not None:
            reason = fault.find(f".//{{{NS_ENV}}}Reason")
            txt = (reason.text or "fault") if reason is not None else "fault"
            raise OnvifError(f"SOAP fault: {txt[:120]} ({self.ip})")
        return root

    def _get_services(self):
        """Сканирует device-эндпоинты, извлекает Media/PTZ BaseAddress."""
        if self._media_url and self._ptz_url is not None:
            return
        base = f"http://{self.ip}:{self.port}"
        body = (f'<tds:GetCapabilities xmlns:tds="{NS_TDS}">'
                f'<tds:Category>All</tds:Category></tds:GetCapabilities>')
        for p in ("/onvif/device_service", "/onvif/device"):
            try:
                root = self._soap(base + p, body)
            except OnvifError:
                continue
            for caps in root.iter():
                if _strip_ns(caps.tag) != "Capabilities":
                    continue
                for cc in caps:
                    name = _strip_ns(cc.tag)
                    addr = (cc.findtext(".//{*}BaseAddress") or "").strip()
                    if not addr:
                        continue
                    if name == "Media":
                        self._media_url = _norm(addr)
                    elif name == "PTZ":
                        self._ptz_url = _norm(addr)
            if self._media_url:
                return
        raise OnvifError(
            f"ONVIF: эндпоинты не найдены ({self.ip} порт {self.port})")

    # -------------------------------------------------------- read-only
    def capabilities(self) -> dict:
        """GetCapabilities: {Media: url, PTZ: url, Device: url, ...}."""
        self._get_services()
        base = f"http://{self.ip}:{self.port}"
        for p in ("/onvif/device_service", "/onvif/device"):
            try:
                root = self._soap(base + p,
                                  (f'<tds:GetCapabilities xmlns:tds="{NS_TDS}">'
                                   f'<tds:Category>All'
                                   f'</tds:Category></tds:GetCapabilities>'))
            except OnvifError:
                continue
            out: dict = {}
            for caps in root.iter():
                if _strip_ns(caps.tag) != "Capabilities":
                    continue
                for cc in caps:
                    name = _strip_ns(cc.tag)
                    addr = (cc.findtext(".//{*}BaseAddress") or "").strip()
                    out[name] = _norm(addr) or None
            if out:
                return out
        raise OnvifError(f"ONVIF: GetCapabilities пуст ({self.ip})")

    def profiles(self) -> list[dict]:
        """GetProfiles: [{token, name, has_ptz}]."""
        self._get_services()
        if not self._media_url:
            raise OnvifError(f"ONVIF: нет media-эндпоинта ({self.ip})")
        root = self._soap(
            self._media_url,
            f'<tmd:GetProfiles xmlns:tmd="{NS_TMD}"/>')
        out = []
        for prof in root.iter():
            if _strip_ns(prof.tag) != "Profile":
                continue
            out.append({
                "token": _local(prof, "ProfileToken") or "",
                "name": _local(prof, "Name") or "",
                "has_ptz": prof.find(f".//{{{NS_TT}}}PTZConfiguration")
                           is not None,
            })
        return out

    def stream_uri_raw(self, profile_token: str) -> str:
        """GetStreamUri: сырой RTSP URI (может содержать креды)."""
        self._get_services()
        if not self._media_url:
            raise OnvifError(f"ONVIF: нет media-эндпоинта ({self.ip})")
        body = (
            f'<tmd:GetStreamUri xmlns:tmd="{NS_TMD}" xmlns:tt="{NS_TT}">'
            f"<tmd:SourceToken>{_esc(profile_token)}</tmd:SourceToken>"
            "<tmd:StreamSetup>"
            "<tt:Stream>RTSP</tt:Stream>"
            "<tt:Transport><tt:Protocol>RTSP</tt:Protocol></tt:Transport>"
            "</tmd:StreamSetup></tmd:GetStreamUri>")
        root = self._soap(self._media_url, body)
        el = root.find(f".//{{{NS_TMD}}}Uri")
        if el is None or not el.text:
            raise OnvifError(f"ONVIF: пустой RTSP URI ({self.ip})")
        return el.text.strip()

    def stream_uri(self, profile_token: str) -> str:
        """GetStreamUri -> RTSP URI без креды (rtsp://@host/...)."""
        return strip_creds(self.stream_uri_raw(profile_token))

    def snapshot_uri(self, profile_token: str) -> Optional[str]:
        """GetSnapshotUri (необязательная способность; None если нет)."""
        try:
            self._get_services()
            if not self._media_url:
                return None
            body = (f'<tmd:GetSnapshotUri xmlns:tmd="{NS_TMD}">'
                    f"<tmd:SourceToken>{_esc(profile_token)}"
                    f"</tmd:SourceToken></tmd:GetSnapshotUri>")
            root = self._soap(self._media_url, body)
            el = root.find(f".//{{{NS_TMD}}}Uri")
            return (el.text or "").strip() if el is not None and el.text else None
        except OnvifError:
            return None

    # ------------------------------------------------------------- PTZ
    def ptz_preset_tokens(self, profile_token: str) -> list[str]:
        """GetPresets (read-only)."""
        self._get_services()
        if not self._ptz_url:
            return []
        try:
            root = self._soap(
                self._ptz_url, f'<tpt:GetPresets xmlns:tpt="{NS_TPT}"/>')
        except OnvifError:
            return []
        toks = []
        for el in root.iter():
            if _strip_ns(el.tag) == "PresetToken":
                toks.append((el.text or "").strip())
        return toks

    def ptz_goto_preset(self, profile_token: str, preset_token: str) -> None:
        """WRITE: GotoPreset — только явный вызов из UI."""
        self._get_services()
        if not self._ptz_url:
            raise OnvifError("ONVIF: нет PTZ (у камеры нет PTZ)")
        body = (f'<tpt:GotoPreset xmlns:tpt="{NS_TPT}">'
                f"<tpt:ProfileToken>{_esc(profile_token)}</tpt:ProfileToken>"
                f"<tpt:PresetToken>{_esc(preset_token)}</tpt:PresetToken>"
                f"</tpt:GotoPreset>")
        self._soap(self._ptz_url, body)

    def ptz_home(self, profile_token: str) -> None:
        """WRITE: GotoHomePosition."""
        self._get_services()
        if not self._ptz_url:
            raise OnvifError("ONVIF: нет PTZ (у камеры нет PTZ)")
        body = (f'<tpt:GotoHomePosition xmlns:tpt="{NS_TPT}">'
                f"<tpt:ProfileToken>{_esc(profile_token)}"
                f"</tpt:ProfileToken></tpt:GotoHomePosition>")
        self._soap(self._ptz_url, body)

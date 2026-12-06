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
import traceback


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


class MockOnvifServer:
    """Mock-камера ONVIF для e2e: WS-Discovery (UDP multicast loopback) +
    SOAP-эндпоинты (device/media/ptz) на 127.0.0.1.

    Read-only операции отвечают "камерой"; write (GotoPreset/GotoHomePosition)
    логируются в ptz_log. Требует Basic-аутентификацию (mockuser:mockpass).
    """

    def __init__(self, user: str = "mockuser", password: str = "mockpass",
                 vendor: str = "MockVif", model: str = "MOCK-CAM-1"):
        import socket as _socket
        import threading as _th
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        self.user = user
        self.password = password
        self.vendor = vendor
        self.model = model
        self.ptz_log: list[dict] = []
        self.auth_seen: list[str] = []
        self._sock = None

        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):  # тишина
                pass

            def _send(self, body: bytes, code: int = 200):
                self.send_response(code)
                self.send_header("Content-Type", "application/soap+xml; charset=utf-8")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/snap.jpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.end_headers()
                    self.wfile.write(b"\xff\xd8\xff\xd9")  # минимальный JPEG
                    return
                self._send(b"not found", 404)

            def do_POST(self):
                srv.auth_seen.append(self.headers.get("Authorization", ""))
                import base64 as _b64
                want = "Basic " + _b64.b64encode(
                    f"{srv.user}:{srv.password}".encode()).decode()
                if self.headers.get("Authorization") != want:
                    self._send(_soap_fault("Unauthorized"), 401)
                    return
                ln = int(self.headers.get("Content-Length", 0))
                req = self.rfile.read(ln).decode("utf-8", "replace")
                import xml.etree.ElementTree as ET
                root = ET.fromstring(req)
                local = [t.tag.rsplit("}", 1)[-1] for t in root.iter()]
                NS_ENV = "http://www.w3.org/2003/05/soap-envelope"
                NS_TMD = "http://www.onvif.org/ver10/media/wsdl"
                NS_TPT = "http://www.onvif.org/ver20/ptz/wsdl"
                NS_TDS = "http://www.onvif.org/ver10/device/wsdl"
                base = f"http://127.0.0.1:{srv.http_port}"

                def wrap(inner: str) -> bytes:
                    return (f'<?xml version="1.0" encoding="UTF-8"?>'
                            f'<env:Envelope xmlns:env="{NS_ENV}">'
                            f'<env:Body>{inner}</env:Body></env:Envelope>').encode()

                if "GetCapabilities" in local:
                    caps = (
                        f'<tds:GetCapabilitiesResponse xmlns:tds="{NS_TDS}">'
                        f'<tds:Capabilities>'
                        f'<tds:Device><tds:Hostname>mock</tds:Hostname>'
                        f'<tds:BaseAddress>{base}/onvif/device_service</tds:BaseAddress></tds:Device>'
                        f'<tds:Media><tds:BaseAddress>{base}/onvif/media</tds:BaseAddress></tds:Media>'
                        f'<tds:PTZ><tds:BaseAddress>{base}/onvif/ptz</tds:BaseAddress></tds:PTZ>'
                        f'</tds:Capabilities></tds:GetCapabilitiesResponse>')
                    self._send(wrap(caps))
                elif "GetProfiles" in local:
                    prof = (
                        f'<tmd:GetProfilesResponse xmlns:tmd="{NS_TMD}" '
                        f'xmlns:tt="http://www.onvif.org/ver10/schema">'
                        f'<tmd:Profiles><tt:Profile><tt:Name>Main</tt:Name>'
                        f'<tt:ProfileToken>Profile1</tt:ProfileToken>'
                        f'<tt:PTZConfiguration><tt:SupportedPanTiltSpeedRange>'
                        f'<tt:Min>0</tt:Min><tt:Max>1</tt:Max>'
                        f'</tt:SupportedPanTiltSpeedRange></tt:PTZConfiguration>'
                        f'</tt:Profile></tmd:Profiles></tmd:GetProfilesResponse>')
                    self._send(wrap(prof))
                elif "GetStreamUri" in local:
                    uri = (f"rtsp://{srv.user}:{srv.password}"
                           f"@127.0.0.1:{srv.http_port}/Streaming/Channels/101")
                    body = (f'<tmd:GetStreamUriResponse xmlns:tmd="{NS_TMD}">'
                            f'<tmd:MediaUri><tmd:Uri>'
                            f'{uri}</tmd:Uri><tmd:ValidUntil>'
                            f'2030-01-01T00:00:00Z</tmd:ValidUntil></tmd:MediaUri>'
                            f'</tmd:GetStreamUriResponse>')
                    self._send(wrap(body))
                elif "GetSnapshotUri" in local:
                    body = (f'<tmd:GetSnapshotUriResponse xmlns:tmd="{NS_TMD}">'
                            f'<tmd:Uri>'
                            f'{base}/snap.jpg</tmd:Uri></tmd:GetSnapshotUriResponse>')
                    self._send(wrap(body))
                elif "GetPresets" in local:
                    body = (f'<tpt:GetPresetsResponse xmlns:tpt="{NS_TPT}">'
                            f'<tpt:Preset><tpt:PresetToken>P1</tpt:PresetToken>'
                            f'<tpt:Name>Home</tpt:Name></tpt:Preset>'
                            f'</tpt:GetPresetsResponse>')
                    self._send(wrap(body))
                elif "GotoPreset" in local or "GotoHomePosition" in local:
                    act = "goto_preset" if "GotoPreset" in local else "home"
                    import re as _re
                    m = _re.search(r"<tpt:PresetToken>([^<]+)</tpt:PresetToken>", req)
                    srv.ptz_log.append({"action": act,
                                        "preset": m.group(1) if m else None})
                    inner = (f'<tpt:GotoPresetResponse xmlns:tpt="{NS_TPT}"/>'
                             if act == "goto_preset" else
                             f'<tpt:GotoHomePositionResponse xmlns:tpt="{NS_TPT}"/>')
                    self._send(wrap(inner))
                else:
                    self._send(_soap_fault("NotImplemented"), 501)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.http_port = self._httpd.server_address[1]
        self._ht = _th.Thread(target=self._httpd.serve_forever, daemon=True)
        self._ht.start()

        # --- WS-Discovery listener: multicast-группа + unicast-сокет
        import socket as _socket2
        sock = _socket2.socket(_socket2.AF_INET, _socket2.SOCK_DGRAM,
                               _socket2.IPPROTO_UDP)
        sock.setsockopt(_socket2.SOL_SOCKET, _socket2.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", 0))
        try:
            ip_mreq = _socket2.inet_aton("239.255.255.250") + \
                _socket2.inet_aton(_default_iface_ip())
            sock.setsockopt(_socket2.IPPROTO_IP, _socket2.IP_ADD_MEMBERSHIP,
                            ip_mreq)
        except OSError:
            pass  # multicast недоступен — остаётся unicast
        sock.settimeout(0.25)
        self._sock = sock
        usock = _socket2.socket(_socket2.AF_INET, _socket2.SOCK_DGRAM)
        usock.bind(("127.0.0.1", 0))
        usock.settimeout(0.25)
        self._usock = usock
        self.discovery_port = usock.getsockname()[1]
        srv_sock, srv_usock = sock, usock
        srv_base = "http://127.0.0.1:" + str(self.http_port)

        def _reply(data: bytes) -> bytes:
            import re as _re3
            import uuid as _uuid3
            import xml.etree.ElementTree as ET3
            NS_ENV = "http://www.w3.org/2003/05/soap-envelope"
            WSD = "http://schemas.xmlsoap.org/ws/2005/04/discovery"
            try:
                mid = ET3.fromstring(data).findtext(
                    ".//{http://schemas.xmlsoap.org/ws/2004/08/addressing}"
                    "MessageID") or ("uuid:" + str(_uuid3.uuid4()))
            except ET3.ParseError:
                mid = "uuid:" + str(_uuid3.uuid4())
            mid = _re3.sub(r"^[^:]+:", "uuid:", mid)
            parts = [
                '<?xml version="1.0" encoding="UTF-8"?>',
                '<env:Envelope xmlns:env="' + NS_ENV + '" '
                'xmlns:wsa="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
                'xmlns:wsd="' + WSD + '">',
                '<env:Header>'
                '<wsa:To>urn:schemas-xmlsoap-org:ws:2005:04:discovery</wsa:To>',
                '<wsa:RelatesTo>' + mid + '</wsa:RelatesTo></env:Header>',
                '<env:Body><wsd:ProbeMatch>',
                '<wsa:Address>' + srv_base + '/onvif/device_service'
                '</wsa:Address>',
                '<wsd:Types>onvif:Device/onvif:Media/onvif:PTZ</wsd:Types>',
                '<wsd:XAddr>' + srv_base + '/onvif/device_service</wsd:XAddr>',
                '<tt:Manufacturer xmlns:tt="http://www.onvif.org/ver10/schema">'
                + srv.vendor + '</tt:Manufacturer>',
                '<tt:Model xmlns:tt="http://www.onvif.org/ver10/schema">'
                + srv.model + '</tt:Model>',
                '<tt:FirmwareVersion xmlns:tt="http://www.onvif.org/ver10/schema">'
                '1.0</tt:FirmwareVersion>',
                '<wsd:MatchPropertyList/></wsd:ProbeMatch></env:Body>'
                '</env:Envelope>']
            return "".join(parts).encode()

        def _loop():
            while not self._stop:
                for sk in (srv_sock, srv_usock):
                    try:
                        data, addr = sk.recvfrom(65536)
                    except _socket2.timeout:
                        continue
                    except OSError:
                        return
                    if b"Probe" not in data:
                        continue
                    try:
                        reply = _reply(data)
                    except Exception as e:  # noqa: BLE001
                        self._loop_err = traceback.format_exc()
                        continue
                    try:
                        out = _socket2.socket(_socket2.AF_INET,
                                              _socket2.SOCK_DGRAM)
                        out.sendto(reply, addr)
                        out.close()
                    except OSError:
                        self._loop_err = "sendto: " + repr(
                            OSError("e2e-mock sendto fail"))

        self._stop = False
        self._ut = _th.Thread(target=_loop, daemon=True)
        self._ut.start()

    def stop(self):
        self._stop = True
        for attr in ("_sock", "_usock"):
            try:
                getattr(self, attr).close()
            except (OSError, AttributeError):
                pass
        self._httpd.shutdown()
        self._httpd.server_close()


def _default_iface_ip() -> str:
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _soap_fault(reason: str) -> bytes:
    NS_ENV = "http://www.w3.org/2003/05/soap-envelope"
    return (f'<?xml version="1.0" encoding="UTF-8"?>'
            f'<env:Envelope xmlns:env="{NS_ENV}"><env:Body>'
            f'<env:Fault><env:Reason><env:Text xml:lang="en">'
            f'{reason}</env:Text></env:Reason></env:Fault>'
            f'</env:Body></env:Envelope>').encode()

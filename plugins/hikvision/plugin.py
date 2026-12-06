# -*- coding: utf-8 -*-
"""Плагин Hikvision (ISAPI, stdlib urllib). TASK-03.

ISAPI (read-only для discovery):
  GET  /ISAPI/Identity/deviceInfo          — model/serial/firmware
  GET  /ISAPI/System/IO/ports              — количество DI/DO
  GET  /ISAPI/Event/notification/alertStream — long-poll поток событий
       (ANPR: <anprEvent><plate>; DI: <alarmInput channelID state=on>)
DO (команда):
  PUT  /ISAPI/System/IO/outputs/<id>/trigger
RTSP (поток, cred из vault — в url для mediamtx, в логи не светим):
  rtsp://<user>:<pass>@<host>:554/Streaming/Channels/101 | 102
"""
import json
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET

from kpp.cam_plugins import (ICameraPlugin, CameraError, camera_plugin,
                             log as _log)


def _g(root, pattern):
    """Поиск атрибута/текста по локальному тегу (без ns)."""
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1].lower() == pattern.lower():
            return el
    return None


def _attr(root, tag, attr):
    el = _g(root, tag)
    return el.get(attr) if el is not None else None


def _text(root, tag):
    el = _g(root, tag)
    return (el.text or "").strip() if el is not None and el.text else ""


def _strip_ns(s: str) -> str:
    return re.sub(r"\{[^}]*\}", "", s)


def _xml_local(text: bytes) -> ET.Element:
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        # alertStream иногда присылает partial — игнорируем батч
        raise CameraError("bad XML from device")


@camera_plugin("hikvision", "Hikvision (ISAPI)",
               caps={"embedded_anpr": True, "di": True, "do": True,
                     "ptz": True, "snapshot": True},
               )
class HikvisionPlugin(ICameraPlugin):
    vendor = "hikvision"
    name = "Hikvision (ISAPI)"
    builtin = False

    # HTTP-порт ISAPI (отдельный от rtsp-порта)
    HTTP_PORT = 80
    RTSP_PORT = 554

    def __init__(self, cfg, user="", password=""):
        super().__init__(cfg, user, password)
        self._worker: threading.Thread | None = None
        self._subscribed = False
        self._last_anpr: dict = {}

    # ------------------------------------------------------------------ url
    def _base(self) -> str:
        host = str(self.cfg.get("host") or "").strip()
        if not host:
            raise CameraError("нет host в конфиге камеры")
        port = int(self.cfg.get("port") or self.HTTP_PORT)
        return f"http://{host}:{port}"

    def _rtsp(self, channel: int) -> str:
        host = str(self.cfg.get("host") or "").strip()
        port = int(self.cfg.get("rtsp_port") or self.RTSP_PORT)
        return (f"rtsp://{self.user}:{self.password}@{host}:{port}/"
                f"Streaming/Channels/{channel}")

    # ------------------------------------------------------------------ test
    def test_connection(self) -> dict:
        try:
            code, body = self.http(self._base() + "/ISAPI/Identity/deviceInfo")
        except Exception as e:  # noqa: BLE001
            return {"ok": False,
                    "detail": f"нет связи: {type(e).__name__}: {str(e)[:80]}",
                    "device": {}}
        if code == 401:
            return {"ok": False, "detail": "401 — неверный логин/пароль",
                    "device": {}}
        if code != 200:
            return {"ok": False, "detail": f"ISAPI HTTP {code}",
                    "device": {}}
        try:
            root = ET.fromstring(body)
        except ET.ParseError as e:
            return {"ok": False, "detail": f"bad XML: {e}", "device": {}}
        model = _text(root, "model")
        serial = _text(root, "deviceSerial")
        fw = _text(root, "firmwareVersion") or _text(root, "hardwareVersion")
        if not model and not serial:
            return {"ok": False, "detail": "ISAPI отвечает, но deviceInfo пуст",
                    "device": {}}
        return {"ok": True, "detail": "Hikvision: OK",
                "device": {"model": model, "serial": serial, "fw": fw}}

    # ------------------------------------------------------------- capab
    def get_capabilities(self) -> dict:
        caps = {"embedded_anpr": True, "di": False, "do": False,
                "ptz": True, "snapshot": True, "di_ports": 0, "do_ports": 0}
        try:
            code, body = self.http(
                self._base() + "/ISAPI/System/IO/ports", timeout=3.0)
            if code == 200:
                root = ET.fromstring(body)
                di = len([e for e in root.iter()
                          if _strip_ns(e.tag).lower() == "diport"])
                do = len([e for e in root.iter()
                          if _strip_ns(e.tag).lower() == "doport"])
                caps["di_ports"] = di
                caps["do_ports"] = do
                caps["di"] = di > 0
                caps["do"] = do > 0
            # ANPR: проверка модуля (не на всех камерах есть)
            code2, _ = self.http(self._base() +
                                 "/ISAPI/ANPR/generalInformation",
                                 timeout=3.0)
            caps["embedded_anpr"] = code2 == 200
        except Exception as e:  # noqa: BLE001 — capabilities best-effort
            if _log:
                _log.warning("hikvision capabilities: %r", e)
        return caps

    # ------------------------------------------------------------- streams
    def get_streams(self) -> dict:
        if not self.user:
            return {"main": "", "sub": ""}
        return {"main": self._rtsp(101), "sub": self._rtsp(102)}

    # ------------------------------------------------------------- outputs
    def trigger_output(self, port_id: int, duration_s: float = 1.0) -> str:
        try:
            code, body = self.http(
                f"{self._base()}/ISAPI/System/IO/outputs/{int(port_id)}/trigger",
                method="PUT", body=b"", timeout=5.0)
        except Exception as e:  # noqa: BLE001
            return f"нет связи: {type(e).__name__}: {str(e)[:80]}"
        if code == 200:
            return ""
        if code == 401:
            return "401 — неверный логин/пароль (DO)"
        return f"ISAPI HTTP {code} (DO {port_id})"

    # ------------------------------------------------------------- events
    def subscribe_events(self, cb) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop_evt.clear()
        self._worker = threading.Thread(
            target=self._events_loop, args=(cb,), daemon=True,
            name="cam-hikvision-events")
        self._worker.start()

    def _events_loop(self, cb) -> None:
        backoff = 1.0
        while not self._stop_evt.is_set():
            self.set_status("subscribing")
            try:
                code = self._alert_stream(cb)
                if code == 200 and not self._stop_evt.is_set():
                    # normal close — reconnect
                    pass
            except Exception as e:  # noqa: BLE001
                if self._stop_evt.is_set():
                    break
                self._reconnects += 1
                self.set_status("error",
                                f"alertStream: {type(e).__name__}: "
                                f"{str(e)[:80]} — reconnect")
                if _log:
                    _log.warning("hikvision alertStream: %r (reconnect)", e)
            if self._stop_evt.is_set():
                break
            self._stop_evt.wait(min(backoff, 10.0))
            backoff = min(backoff * 1.5, 10.0)
        self.set_status("idle")

    def _alert_stream(self, cb) -> int:
        """Читает alertStream (long-poll GET, HTTP/1.1 chunked). Возврат
        status (200 = поток закрыт нормально)."""
        url = (self._base() + "/ISAPI/Event/notification/alertStream")
        import base64
        auth = "Basic " + base64.b64encode(
            f"{self.user}:{self.password}".encode()).decode()
        req = urllib.request.Request(
            url, headers={"Authorization": auth,
                          "Accept": "application/xml"})
        # stream read с таймаутом: chunked-ответ читаем по кускам
        resp = urllib.request.urlopen(req, timeout=30.0)
        self._subscribed = True
        self.set_status("subscribed")
        try:
            buf = b""
            while not self._stop_evt.is_set():
                chunk = resp.read(4096)
                if not chunk:
                    break
                buf += chunk
                # ищем завершённые XML-доки (<...>...</...>)
                while b"?>\n" in buf or b"</Event>" in buf:
                    doc = self._extract_doc(buf)
                    if doc is None:
                        break
                    buf = buf[doc[1]:]
                    try:
                        root = ET.fromstring(doc[0])
                    except ET.ParseError:
                        continue
                    self._handle_event(root, cb)
        finally:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        return 200

    @staticmethod
    def _extract_doc(buf: bytes):
        """Извлекает первую завершённую XML-документацию из буфера.
        → (doc_bytes, consumed_len) или None."""
        # alertStream: docs идут подряд, каждая начинается <?xml
        starts = []
        i = 0
        while True:
            j = buf.find(b"<?xml", i)
            if j < 0:
                break
            starts.append(j)
            i = j + 1
        for s in starts:
            # ищем закрывающий корневой тег после начала
            k = buf.find(b"</", s + 5)
            if k < 0:
                continue
            # пробуем парсить до первого </Event> (корневой тег alertStream)
            m = re.search(rb"<Event[\s>]", buf[s:])
            if m:
                end = buf.find(b"</Event>", s + m.start())
                if end >= 0:
                    end += len(b"</Event>")
                    return buf[s:end], s + end
            else:
                # одиночная док (не Event) — до первого закрытия
                end = buf.find(b"</", k)
                if end >= 0:
                    # до конца тег-имени
                    end2 = buf.find(b">", end)
                    if end2 >= 0:
                        return buf[s:end2 + 1], s + end2 + 1
        return None

    @staticmethod
    def _attr_ci(el, name: str):
        """Атрибут без учёта регистра (ISAPI: channelID/state)."""
        for k, v in el.attrib.items():
            if k.lower() == name:
                return v
        return None

    def _handle_event(self, root, cb) -> None:
        """Разбирает один ISAPI-событие → cb(event_type, **data)."""
        # DI: <alarmInput channelID="1" state="on"/>
        for el in root.iter():
            tag = el.tag.rsplit("}", 1)[-1].lower()
            if tag in ("alarminput", "ioevent"):
                ch = self._attr_ci(el, "channelid") or self._attr_ci(el, "channel") or ""
                state = (self._attr_ci(el, "state") or "on").lower()
                if ch and state == "on":
                    cb("di", port=int(re.sub(r"\D", "", ch) or 0))
        # ANPR: <anprEvent><plate><text>..</text><confidence>..</confidence>
        for el in root.iter():
            if el.tag.rsplit("}", 1)[-1].lower() != "anprevent":
                continue
            plate = _text(el, "plate") or _text(el, "text")
            conf = _text(el, "confidence")
            region = _text(el, "region") or "0"
            if not plate:
                # plate может быть вложенным <plate><text>
                pel = _g(el, "plate")
                if pel is not None and pel.text:
                    plate = pel.text.strip()
            if plate:
                try:
                    conf_f = float(re.sub(r"[^\d.]", "", conf) or 0) / 100.0
                except ValueError:
                    conf_f = 0.0
                cb("anpr", plate=plate.upper(), confidence=conf_f,
                   region=region)

    def stop(self) -> None:
        self._stop_evt.set()

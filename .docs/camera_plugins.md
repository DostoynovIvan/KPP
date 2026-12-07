# Плагины камер — руководство (ФАЗА 7.8)

Как добавить поддержку нового вендора камер (например, Dahua) в KPP.
Понятно junior-разработчику: всё по шагам, с готовым минимальным примером.

## 1. Что такое плагин камеры

Плагин — это Python-модуль в `plugins/<slug>/`, который умеет:

1. **проверять соединение** с камерой (read-only, без side-эффектов);
2. **читать возможности** (capabilities): есть ли встроенный ANPR, DI/DO-порты;
3. **дать RTSP-URL** для основного/суб-потока;
4. **подписываться на события** камеры (ANPR-номера, DI-триггеры) — фоновый
   цикл с реконнектом;
5. **командовать DO** (реле выхода): открыть шлагбаун, включить свет.

Ядро (`kpp/camservice.py`) берёт события и мапит их по `io_mapping` из
конфига: `di_before/di_after` (DI-контур), `barrier_open/barrier_close/
light_on/light_off/custom` (DO-действия), ANPR → `engine.camera_plate`
(whitelist → open, fail-closed). Плагин НЕ знает про шлагбауны — он только
транслирует камеру.

## 2. Файлы плагина

```
plugins/dahua/
├── manifest.json   # описание (обязательно)
└── plugin.py       # код (обязательно)
```

### manifest.json

```json
{
  "kind": "camera",
  "vendor": "dahua",
  "name": "Dahua (HTTP/SDK-lite)",
  "version": "1.0",
  "module": "plugin.py",
  "caps": {"embedded_anpr": false, "di": true, "do": true,
           "ptz": false, "snapshot": true},
  "io": {"di": 4, "do": 2},
  "deps": []
}
```

| Поле | Значение |
|---|---|
| `kind` | всегда `"camera"` (иначе discovery пропустит/примет как driver) |
| `vendor` | id плагина: его выбирают в UI (`plugin_id: "dahua"`) |
| `module` | файл класса; должен экспортировать `plugin_class = MyPlugin` |
| `caps` | возможности (bool) + `io.di`/`io.do` — число портов (для UI-таблицы) |
| `deps` | pip-зависимости (лучше пусто: HTTP — stdlib `urllib`) |

`discover_camera_plugins()` (kpp/cam_plugins.py) читает все
`plugins/*/manifest.json` с `kind=camera`; **сломанный плагин не роняет
сервис** — запись в реестр с `ok: false, error: "human-текст"` (как с
driver'ами, 7.1c).

## 3. Интерфейс (ICameraPlugin)

```python
from kpp.cam_plugins import ICameraPlugin, CameraError

class DahuaPlugin(ICameraPlugin):
    """Конструктор: (cfg: dict, user: str, password: str).
    cfg — camera-блок config v3.1: {"host": "192.0.2.70", "port": 80, ...}.
    user/password — из vault (per-cam ключи cam:<id>:user/pass). НИКОГДА не
    светим их в URL и лог (уровень ядра: strip_creds)."""

    vendor = "dahua"
    name = "Dahua"

    def test_connection(self) -> dict:
        # read-only GET /device (или что у вендора)
        # успех: {"ok": True, "detail": "", "device": {"model": ..., "serial": ..., "fw": ...}}
        # ошибка: CameraError("недоступно: Connection refused") — текст покажут в UI
        ...

    def get_capabilities(self) -> dict:
        # {"embedded_anpr": False, "di": True, "do": True,
        #  "ptz": False, "snapshot": True, "di_ports": 4, "do_ports": 2}
        ...

    def get_streams(self) -> dict:
        # {"main": "rtsp://192.0.2.70:554/cam/realmonitor?...",
        #  "sub": "rtsp://..."} — cred в URL только если протокол требует;
        # лучше без (фид подставит cred сам)
        ...

    def subscribe_events(self, cb) -> None:
        """cb(event_type, **data):
          cb("anpr", plate="A123BB196", confidence=98.0, region=0)
          cb("di", port=1)
          cb("other", detail="что-то")
        Запустить фоновый поток и НЕ возвращаться, пока stop() не вызван.
        Разрыв/таймаут — reconnect-цикл с backoff (1..10 c), счётчик
        self._reconnects, self._state = "subscribing"|"subscribed"|"error".
        """
        ...

    def trigger_output(self, port_id: int, duration_s: float = 1.0) -> str:
        # DO-команда. "" — успех; иначе human-ошибка ("порт 1: 500 Internal")
        ...

plugin_class = DahuaPlugin   # ОБЯЗАТЕЛЬНО: discover ищет этот атрибут
```

Смотри эталонную реализацию: `plugins/hikvision/plugin.py` (ISAPI:
alertStream long-poll, chunked XML, reconnect) и built-in
`OnvifPlugin` (kpp/cam_plugins.py, на kpp/onvif.py).

## 4. Как события попадают в шлагбаун (io_mapping)

Камера в config v3.1:

```json
"cam3": {
  "plugin_id": "dahua", "host": "192.0.2.70", "port": 80,
  "capabilities": {"embedded_anpr": false, "di": true, "do": true,
                   "di_ports": 4, "do_ports": 2},
  "io_mapping": {
    "di": {"1": "barrier_trigger"},
    "do": {"1": "barrier_open"}
  },
  "lpr_priority": "off",
  "checkpoint": "cp1"
}
```

- **DI** (вход): `barrier_trigger` = «петля перед» (ди-контур `di_before`),
  `manual_button` = «кнопка после» (`di_after`), `custom` = только DI-таблица.
  В DI-истории событие видно с `source: "camera:cam3:1"` (не DI-номером).
- **DO** (выход): `barrier_open`/`barrier_close`/`light_on`/`light_off`/
  `custom`. При whitelist-хите (ANPR) срабатывает DO с действием
  `barrier_open` — но только если у чекпоинта `logic.do_action` =
  `camera_do` или `both` (`device` — как раньше, реле Modbus).
- **ANPR** (`embedded_anpr: true`): событие → `engine.camera_plate` —
  whitelist → open (actor `camera_lpr:cam3`), fail-closed. Дедупликация
  30 c на (камера, номер, чекпоинт). `lpr_priority: "on"` — камера
  первична; `"off"` — fallback (не дублирует, пока локальный контур
  читает кадр).

Валидация: порт вне `capabilities` → ошибка; действие вне каталога → ошибка;
`io_mapping` без `plugin_id` → ошибка.

## 5. Креды (важно)

- Креды камеры — **write-only в UI**: ввёл в мастере → в vault
  (`cam:<id>:user`/`cam:<id>:pass`, 0600) → дальше только маски.
- `GET /api/cameras` отдаёт `has_creds: true, cred_user: "admin"` — пароль
  никогда.
- `POST /api/cameras/test_connection` принимает user/pass в теле — **только
  для теста**, до сохранения.
- Плагин получает их в конструкторе (main: `cred_for`). Не логировать,
  не класть в ответы/URL (кроме случаев, когда протокол не умеет иначе —
  см. onvif: `strip_creds` для логов).

## 6. Минимальный пример плагина (можно скопировать)

`plugins/demo/manifest.json`:

```json
{"kind": "camera", "vendor": "demo", "name": "Demo (echo)",
 "version": "1.0", "module": "plugin.py",
 "caps": {"embedded_anpr": true, "di": false, "do": true,
          "ptz": false, "snapshot": false},
 "io": {"di": 0, "do": 1}, "deps": []}
```

`plugins/demo/plugin.py`:

```python
# -*- coding: utf-8 -*-
"""Минимальный плагин: echo-камера для разработки/тестов."""
import threading
import time
import urllib.request

from kpp.cam_plugins import ICameraPlugin, CameraError


class DemoPlugin(ICameraPlugin):
    vendor = "demo"
    name = "Demo"

    def test_connection(self):
        try:
            with urllib.request.urlopen(
                    f"http://{self.cfg.get('host')}:80/", timeout=3) as r:
                return {"ok": True, "detail": f"HTTP {r.status}",
                        "device": {"model": "DEMO", "serial": "D1", "fw": "1.0"}}
        except Exception as e:  # noqa: BLE001
            raise CameraError(f"нет связи: {e}") from e

    def get_capabilities(self):
        return {"embedded_anpr": True, "di": False, "do": True,
                "ptz": False, "snapshot": False, "di_ports": 0, "do_ports": 1}

    def get_streams(self):
        host = self.cfg.get("host", "127.0.0.1")
        return {"main": f"rtsp://{host}:554/demo/main", "sub": ""}

    def subscribe_events(self, cb):
        def run():
            while not self._stop_evt.is_set():
                self._state, self._detail = "subscribed", ""
                cb("anpr", plate="DEMO0001", confidence=99.0, region=0)
                self._stop_evt.wait(10)   # эмуляция: событие раз в 10 c
        t = threading.Thread(target=run, daemon=True)
        t.start()

    def trigger_output(self, port_id: int, duration_s: float = 1.0) -> str:
        if port_id != 1:
            return f"порт {port_id}: у демо только DO1"
        return ""

plugin_class = DemoPlugin
```

## 7. Проверка

1. **Unit** (как `tests/test_cam_plugins.py`): mock-HTTP-сервер (как
   `MockISAPIE2E` в tests/e2e/test_cameras.py), `make_camera({"plugin_id":
   "demo", "host": "127.0.0.1"}, user="u", password="p")` → test_connection/
   get_capabilities/get_streams; subscribe → событие; trigger_output.
2. **E2E** (Playwright): mock-устройство + wizard (vendor → IP → тест →
   capabilities → save) — шаблон `tests/e2e/test_cameras.py::test_wizard_ui`.
3. **Живое устройство** (read-only!): `test_connection` + `get_capabilities`
   + один `get_streams`. **На live-камеры (192.0.2.60/64) писать
   команды (DO/trigger) нельзя** до live-включения (задача 7.1d) — только
   read-only discovery.

## 8. Куда смотреть

| Вопрос | Где |
|---|---|
| интерфейс/реестр/discover | `kpp/cam_plugins.py` |
| обработка событий, дедж, do_open | `kpp/camservice.py` |
| ANPR-гейт (whitelist, auto_open) | `kpp/events.py: camera_plate` |
| config-поля/валидация/миграция | `kpp/config_v3.py` |
| API (CRUD, test_connection) | `kpp/webui.py` (/api/cameras*) |
| UI-мастер и I/O-вкладка | `kpp/webui.py` (openCamWizard, _camCardV3) |
| ONVIF (built-in) | `kpp/onvif.py`, `OnvifPlugin` |
| эталон ISAPI-плагина | `plugins/hikvision/plugin.py` |

# Дизайн коммерческого комплекса «КПП/въезд» — архитектура (фаза 7)

**Статус:** черновик для согласования. **Дата:** 06.12.2026.
**Контекст:** продукт перестаёт быть «системой под наш КПП» и становится
коммерческим комплексом, который заказчики ставят у себя: любые въезды,
КПП, парковки, склады. Всё настраивается: камеры, датчики, распознавание,
время пребывания, актуаторы. Текущая инсталляция (Тихорецкая 12) — первый
и эталонный клиент: миграция v2→v3 у неё должна быть прозрачной.

Принципы:
1. **Ничего не хардкодится под нашу установку** (2 чекпоинта, 2 камеры,
   контроллер .58, DI4–5 reserved) — всё per-site.
2. **Stdlib-first** (как в фазе 6 ONVIF): каждая новая внешняя зависимость
   — с аргументацией.
3. **Секреты не покидают установку** (тесты-греперы — часть приёмки).
4. **Расширяемость = плагин с manifest.json**, а не fork ядра.
5. **Откат** на каждом этапе фаз (бэкапы config/БД, старая версия пакета).

---

## 1. Домашняя модель (domain model)

### 1.1. Иерархия

```
Site (установка)
 ├── Checkpoint (N):  cp1 «Въезд», cp2 «Выезд», cp3 «Парковка», …
 │    ├── Camera (N на чекпоинт): url/source, creds-ref, ONVIF, OSD-маска, роли
 │    ├── Sensor DI (N): канал контроллера, роль (before/after/…)
 │    └── Actuator (N): протокол, канал, роль (open/close/lock/…)
 ├── Vehicle (N): госномер, форматы, confirmed/seen
 ├── Crossing (N): vehicle × checkpoint × направление × время (+ dwell-пары)
 └── Analytics: метрики, отчёты, dwell/overstay
```

Ключевое решение: **чекпоинт — первичная единица, а не «entry/exit»**.
`kind` (entry|exit|parking|gate|custom) — свойство чекпоинта, а не имя
ключа. У нас: `cp1 kind=entry` (бывший `entry`), `cp2 kind=exit` (бывший
`exit`). Имена («Въезд», «Выезд», «Парковка у ворот»…) — редактируемые
`label`-ы, не идентификаторы; идентификаторы — стабильные слитные
`id` (cp1, cp2), не меняются при переименовании.

**Почему N×N, а не 1:1.** Парковка/склад: несколько камер на один
чекпоинт (обзор + номер), несколько шлагбаумов на один пост (два
направления через одну точку), датчик может не быть (только камера +
аналитика). Привязка 1 камера = 1 чекпоинт (как сейчас) ломается на
втором же реальном объекте.

### 1.2. Конфиг v3 (config.json, `"schema": 3`)

```jsonc
{
  "schema": 3,
  "site": { "id": "tih12", "label": "Тихорецкая 12", "timezone": "Asia/Yekaterinburg" },

  "cameras": {                       // ключи = стабильные id; N на чекпоинт
    "cam1": { "label": "Въезд-камера", "checkpoint": "cp1",
              "url": "http://192.0.2.60", "source": "http",
              "creds_ref": "cam1",      // указатель в vault (см. §4)
              "roles": ["main"],        // main|overview|plate (много)
              "osd_mask": { … } },
    "cam2": { "label": "Выезд-камера", "checkpoint": "cp2",
              "url": "rtsp://@192.0.2.64:554/Streaming/Channels/101",
              "source": "rtsp", "creds_ref": "cam2", "roles": ["main"] }
  },

  "checkpoints": {
    "cp1": { "id": "cp1", "label": "Въезд", "kind": "entry",
             "camera": "cam1",             // основная (для номера)
             "sensors": {                  // был flat di_before/di_after
               "s1": { "device": "con", "channel": 0, "role": "before" },
               "s2": { "device": "con", "channel": 1, "role": "after" } },
             "actuators": {
               "a1": { "device": "con", "channel": 1, "role": "open" },
               "a2": { "device": "con", "channel": 0, "role": "close" } },
             "logic": { "open_on": "plate", "auto_open": false,
                        "cooldown_s": 5, "dedupe_s": 2, "max_open_s": 120,
                        "stray_after": "alarm", "second_before": "ignore",
                        "exit_without_entry": "alarm", "entry_no_plate": "log" } },
    "cp2": { … }
  },

  "devices": {                        // физика: контроллеры/реле-платы/ONVIF-камеры
    "con": { "kind": "ipcon-modbus", "host": "192.0.2.58", "port": 502,
             "unit": 1, "di_count": 4,
             "reserved": { "di": [4, 5], "do": [4, 5], "note": "автоматика заказчика" },
             "poll_s": 1, "pulse_ms": 1000 }
  },

  "anpr": { … }, "shadow": { … }, "ui": { … }, "security": { … }
}
```

**Что изменилось относительно v2 (и почему):**
- `cameras` — id-ключи + `checkpoint`-ссылка + `roles`; у нас `cameras.entry`
  → `cameras.cam1` (checkpoint cp1). Причина: N камер на чекпоинт.
- `checkpoints.*.di_before/di_after/open_relay/close_relay` →
  `sensors[]`/`actuators[]` с `role`. Причина: N датчиков/актуаторов,
  несколько физических устройств, протокол в `devices`, а не в чекпоинте.
- `modbus` (секция) → `devices.con` (`kind: ipcon-modbus`). Причина:
  устройство — физическая сущность, её могут использовать N чекпоинтов;
  и появится не только Modbus (см. §2).
- `reserved` — **per-site в `devices.con`**, а не хардкод валидатора.
  У нас DI4–5/R4–5 уходят туда; на других объектах их нет, и валидатор
  проверяет только «канал не занят другим чекпоинтом» + «не в reserved».
- `site` — новая секция (id, label, tz) для мультиобъектности отчётов
  и будущих multi-site.

### 1.3. Миграция v2→v3 (без потерь, автомат)

`migrate_v2_v3(cfg) -> cfg3` (детерминированная, идемпотентная, с
бэкапом как в фазе 3; dry-run-режим печатает diff):

| v2 | v3 | правило |
|---|---|---|
| `cameras.entry` / `cameras.exit` | `cameras.cam1`/`cam2` + `checkpoint: cp1/cp2` | entry→cam1, exit→cam2 (порядок вшит в таблицу миграции; для 99% инсталляций — ровно 2 камеры) |
| `checkpoints.entry` | `checkpoints.cp1` (kind=entry) | ключ entry→cp1, exit→cp2; всё `logic.*` копируется как есть |
| `di_before: i` | `sensors: {sN: {device: <modbus-устр>, channel: i, role: before}}` | device = единственный modbus-устрой v2 |
| `open_relay/close_relay` | `actuators: {aN: {… role: open/close}}` | аналогично |
| `modbus: {host,port,unit,…}` | `devices: {con: {kind: ipcon-modbus, …, reserved: {di:[4,5], do:[4,5]}}}` | reserved из констант inductor-валидатора (на нашей установке — DI4–5/R4–5; при переносе на чистую машину миграция не выполняется — только ручной wizard) |

Валидатор v3: уникальность каналов **per-device** (один канал — один
чекпоинт+роль), reserved-проверка per-device, `kind`-ограничения
(`entry`/`exit` требуют пару с counterpart только если включена
dwell-логика §6 — не жёстко).

**Риск:** миграция вшитая под «наш» объект. Митигация: миграция — только
для текущей live-инсталляции (она одна на v2); новые инсталляции ставятся
сразу в v3 через wizard (см. manual). Для v2-инсталляций, которых
окажутся >1, выносим таблицу маппинга в `site_migration.json`.

---

## 2. Слой актуаторов («это только начало»)

### 2.1. Интерфейс

```python
# kpp/drivers/base.py
class Driver(abc.ABC):
    kind: str                     # "ipcon-modbus", "modbus", "onvif", "webhook", "relay-board"
    @abc.abstractmethod
    def open(self, channel: int) -> None: …        # импульс/команда
    @abc.abstractmethod
    def close(self, channel: int) -> None: …
    @abc.abstractmethod
    def state(self, channel: int) -> str: …        # "open"|"closed"|"unknown"|"na"
    @abc.abstractmethod
    def health(self) -> dict: …                    # {"ok": bool, "detail": str}
    def read_di(self, channel: int) -> bool: …     # опционально (у ipcon-modbus есть)
    def onvif(self, op: str, **kw): …              # опционально (PTZ/snapshot)
```

Контракт: `open/close` — идемпотентны на уровне чекпоинта (cooldown/dedupe
уже в events.py, драйвер не думает об этом); `state` — best-effort
(`unknown` допустимо); `health` — вызывается poller-ом раз в 30 c,
падение драйвера не роняет сервис (отдельный health-статус в UI/API,
событие `actuator.health`).

### 2.2. Registry и discovery

- `DRIVER_REGISTRY: dict[str, type[Driver]]` — заполняется из встроенных
  модулей + из `plugins/` (см. ниже). Драйверы регистрируются декоратором
  `@driver("ipcon-modbus")`.
- Конфиг `devices.<id>.kind` выбирает класс; неизвестный kind → ошибка
  валидации со списком доступных (и подсказкой про plugins/).
- **plugins/ dir** (рядом с config.json, вне git):
  ```
  plugins/
   └── <slug>/
        manifest.json   {"kind": "dry-contact", "name": "RS-485 relay board",
                         "version": "1.0", "module": "plugin.py",
                         "driver": true, "hooks": ["on_crossing"],
                         "python": ">=3.10"}
        plugin.py       # класс Driver (или хук), регистрируется при импорте
  ```
  При старте `discover_plugins()`: чтение manifest, импорт модуля в
  изолированном namespace, регистрация. Ошибка импорта — лог + карточка
  «плагин сломан» в UI, **сервис стартует без него** (plugins —
  расширяемость, не критичность).
- **Пример плагина** (полный код в доке ниже, §2.4): dry-contact relay
  board по Modbus RTU — 8 реле, `open` = coil write, `state` = readback
  (если плата отчитывается), `health` = register read с таймаутом.

### 2.3. Встроенные драйверы (приоритет)

| kind | что покрывает | статус |
|---|---|---|
| `ipcon-modbus` | текущий контроллер .58 (DI+DO, Modbus TCP) | есть (kpp/modbus.py, relay.py — рефактор под Driver) |
| `modbus` | generic Modbus RTU (RS-485, pyserial — зависимость только для этого драйвера, lazy-import) / TCP: реле, терминалы, ИКМ | фазы 7.2–7.3 |
| `onvif` | PTZ/snapshot (кп. из фазы 6, `kpp/onvif.py`) — как актуатор «направить камеру» | обёртка в Driver — 7.2 |
| `webhook` | любой HTTP-устройство: POST {action, channel, payload} с подписью HMAC; ответ 2xx = ok | 7.2 (20 строк, закрывает 80% «у нас свой контроллер») |
| `dry-contact` | виртуальный: логирует команды (режим демонстрации/тестов, как dry_run сейчас, но на уровне чекпоинта) | 7.1 |

### 2.4. Пример плагина (dry-contact board, RS-485)

```python
# plugins/relayboard-rs485/plugin.py
import serial, time
from kpp.drivers.base import driver

@driver("relayboard-rs485")
class RelayBoardRtu:
    def __init__(self, dev: dict, cfg: dict):
        self.s = serial.Serial(dev["port"], 9600, bytesize=8, parity="N",
                               stopbits=1, timeout=1.0)
        self.unit = dev.get("unit", 1); self.rels = dev.get("channels", 8)
    def open(self, ch):  self._coil(ch, True)
    def close(self, ch): self._coil(ch, False)
    def _coil(self, ch, on):
        req = bytes([self.unit, 0x0F, 0, ch, 0, 1,
                     1 if on else 0, 0])
        self.s.write(req + self._crc(req)); time.sleep(0.05)
        self.s.flushInput()
    def state(self, ch): return "unknown"      # если readback не поддерживается
    def health(self):
        try:
            req = bytes([self.unit, 0x03, 0, 0, 0, 1]); self.s.write(req + self._crc(req))
            return {"ok": len(self.s.read(5)) >= 5, "detail": "rtu readback"}
        except Exception as e:
            return {"ok": False, "detail": type(e).__name__}
    @staticmethod
    def _crc(b):
        c = 0xFFFF
        for x in b:
            c ^= x
            for _ in range(8):
                c = c + (c & 1) << 15 if c & 1 else c >> 1
        return bytes([c & 0xFF, c >> 8])
```
(В manifest: `"python": ">=3.10"`, `"deps": ["pyserial"]` — менеджер
проверит наличие, при отсутствии плагин деградирует с подсказкой.)

### 2.5. Reserved channels

`devices.<id>.reserved.{di,do,note}` — per-site. Валидатор: канал из
reserved → ошибка «занят автоматикой заказчика (reserved), см. note».
UI: в DI-таблице такие каналы подписаны серым с note. Миграция v2→v3
переносит наши DI4–5/R4–5 в `reserved` (это и есть де-факто наш hands-off,
закреплённый в конфиге, а не в коде).

---

## 3. API-токены (публичный REST /v1)

### 3.1. Формат и хранение

- **Opaque-токен**: `kpp_<64 hex>` — `secrets.token_hex(32)`. Никакой
  структуры (не JWT): отозвать можно мгновенно, нет client-side секретов,
  payload в логах/URL-ах не несёт данных.
- **Хранение**: SHA-256(hmac с master-key установки) + метаданные
  (name, scopes, created, expires_at, revoked_at, last_used_at,
  last_ip). **One-time show**: полный токен возвращается один раз при
  создании (UI + `create` в CLI); в БД/ответах — только
  `prefix = kpp_<первые 8 hex>…`.
- Master-key установки — тот же Fernet-ключ из §4 (один ключ на
  инсталляцию, 0600, вне git).

### 3.2. Scopes

| scope | что даёт |
|---|---|
| `read:crossings` | GET /v1/crossings (пагинация, фильтры cp/vehicle/время) |
| `read:analytics` | GET /v1/analytics/summary, /dwell, /incidents |
| `read:vehicles` | GET /v1/vehicles, /v1/vehicles/{plate} |
| `read:db` | read-only данные КПП: KPP_*-таблицы Firebird + crossings + vehicles **через наш API** (GET /v1/db/{table}?…), НЕ прямой доступ к БД (firebird-креды клиенту не отдаются) |
| `write:config` | PUT /v1/config (та же валидация v3, hot/restart-классификация, аудит) |
| `control:actuator` | POST /v1/actuate {checkpoint, action: open\|close} (с dry-флагом установки) |
| `admin` | токены, vault, устройства, плагин-статусы, аудит-экспорт |

### 3.3. Жизненный цикл

- create (name, scopes[], ttl: 1d/30d/1y/never, ip_allow: [CIDR]?) →
  one-time show; **revoke** — мгновенно (flag, проверка на каждом
  запросе через кэш 5 c); **rotate** = create + revoke старого (атомарно
  по сессии); **renew** — продление ttl.
- **Audit per-token**: последние 200 вызовов (ts, method, path, ip,
  status) в ring-buffer SQLite; GET /v1/admin/tokens/{id}/audit.
- **Rate-limit per-IP**: token-bucket 30 req/min (admin — 60), заголовок
  `X-RateLimit-Remaining`; 429 с `Retry-After`. По IP, не по токену —
  проще и честнее против brute-force; per-token лимиты — опция later.

### 3.4. Разделение авторизации

- **/v1 (публичный REST)** — только токены. Локальная UI-авторизация
  (basic kpp/…) на /v1 **не принимается**.
- **Текущий UI и локальный API** — basic-auth как сейчас (это
  локальный интерфейс оператора, доступ только из LAN).
- Токены работают и из LAN, и извне (если заказчик пробросит порт) —
  поэтому scope `write:config`/`control:actuator` по умолчанию НЕ
  выдаются (чек-лист UI: подтверждение при создании таких токенов).

### 3.5. Примеры вызовов

```bash
# 1) создать токен (admin-токен уже есть / UI → Токены)
curl -su kpp:PASS http://gate.local:8780/v1/admin/tokens -d '{
  "name":"bitrix-integration","scopes":["read:crossings","read:vehicles"],"ttl":"1y"
}'
# → {"token":"kpp_9f2c…(64 hex, больше не покажем)","prefix":"kpp_9f2c31ab",…}

# 2) последние проезды
curl -H "Authorization: Bearer kpp_9f2c…" \
  'http://gate.local:8780/v1/crossings?from=2026-12-01&checkpoint=cp1&limit=50'
# → [{"plate":"B366CC77","plate_format":"ru","checkpoint":"cp1","kind":"entry",
#     "ts":"2026-12-05T10:22:41Z","dwell_s":null, …}, …]

# 3) сводка аналитики за день
curl -H "Authorization: Bearer kpp_…" \
  'http://gate.local:8780/v1/analytics/summary?day=2026-12-05'

# 4) read:db — данные KPP (read-only, через наш API)
curl -H "Authorization: Bearer kpp_…" \
  'http://gate.local:8780/v1/db/kpp_passes?limit=20'

# 5) управление (только если scope выдан)
curl -H "Authorization: Bearer kpp_…" -X POST \
  'http://gate.local:8780/v1/actuate' -d '{"checkpoint":"cp1","action":"open"}'

# 6) аудит токена (admin)
curl -su kpp:PASS -H "Authorization: Bearer kpp_admin…" \
  'http://gate.local:8780/v1/admin/tokens/kpp_9f2c31ab/audit'
```

---

## 4. Креды/секреты: in-product vault

### 4.1. Хранилище

- **SQLite** (`vault.db`, 0600, рядом с config.json, в .gitignore) —
  таблица `secrets(ref PK, ct BLOB, label, created, updated, version)`.
- Шифрование **Fernet** (AES-128-CBC + HMAC, `cryptography` — уже в
  env, используется в anpr-stack; stdlib-альтернативы без HMAC-аутентификации
  не тянут). Ключ: `secrets.key` (44 base64, **0600, генерируется при
  first-run, вне git**). Key-rotation: `rekey(old,new)` — рескрипт всех
  строк, ключи версии хранятся (old-ключ 0600-архив).
- **Что в vault**: креды камер (per-camera), firebird user/pass,
  ui pass, HMAC-ключи webhook-плагинов, master-key токенов (см. §3).
  `config.json` содержит только `*_ref`-указатели (`creds_ref`,
  `repo_ref`, …) — конфиг можно логировать/бэкапить без последствий.

### 4.2. UI

- Карточка камеры: **логин (видимый) + пароль (write-only, маска)** —
  как сделано в фазе 6/7 quick-fix, но запись идёт в vault, а не в
  rtsp-creds.txt. Пусто = не менять. В GET-ответах: `user` +
  `has_password: true` (значения нет никогда).
- Секция «Секреты установки» (admin): список ref-ов, маски, смена,
  «проверить соединение» (RTSP DESCRIBE / firebird connect — read-only).

### 4.3. Legacy-импорт и back-compat

План миграции (идемпотентный, при первом старте на новой версии):
1. Если `vault.db` нет, а `rtsp-creds.txt` есть → парсинг
   (per-camera строки + legacy-одна-строка = default для всех камер),
   запись в vault (ref `cam:<id>`), бэкап файла `rtsp-creds.txt.imported`.
2. Пока vault не создан (или `KPP_VAULT=off` для отката) — работа через
   kpp/creds.py как сейчас (двойной код-путь, `get_creds(ref)` — единая
   точка: vault → fallback rtsp-creds.txt → fallback default-строка).
3. После миграции `rtsp-creds.txt` не используется (остаётся на диске,
   не удаляем автоматически — пусть заказчик решает).
4. В UI после миграции — бейдж «креды импортированы из rtsp-creds.txt».

### 4.4. Тесты-гаранты (приёмка)

- Grep-тест: после любых операций с секретами `rg` по
  `config.json, *.log, vault.db-метаданным, API-ответам` (фиксированные
  секретные строки в e2e) — ноль совпадений.
- `rtsp-creds.txt`-fallback: vault отключён → система работает
  (откат). Повреждённый vault.db → graceful деградация в legacy + алерт.
- Key-rotation: rekey → старые строки читаются, новые записываются.

---

## 5. LPR-вкладка + обучение моделей

### 5.1. Model cards

UI-вкладка «LPR» (новая): карточки моделей — версия (название файла
ONNX), форматы (RU/KZ/BY/DE…), средняя conf на своих данных (считается
аналитикой по crossings с model-tag), latency p50/p95, статус
`active|inactive`, кнопка **swap** (переключение active). В config v3:
`anpr.models[]` + `anpr.active_model`.

### 5.2. Смена модели БЕЗ модификации anpr-pipeline core

anpr-pipeline — hands-off (чужой код, не трогать). Два допустимых
механизма (решение к фазе 8, по исследованию):
- **A. Documented-патч**: если в anpr-pipeline есть точка
  «путь к ONNX» в конфиге/.env — меняем только конфиг (патч
  документируется: файл, строка, как откатить). Это не модификация кода.
- **B. Отдельный model-server**: лёгкий сервис (FastAPI + onnxruntime,
  порт 8330), который anpr-web/наш shadow опрашивают как LPR-бэкенд
  (интерфейс: POST /recognize {crop} → {plate, format, conf, model}).
  Переключение модели = рестарт model-server с другим ONNX.
  Выбран, если A не реализуется; зависит от того, что покажет
  `.docs/research-lpr-models.md`.

**TODO (не выдумывать):** `.docs/research-lpr-models.md` пишется
параллельно (список кандидатов: PaddleOCR-plate, HyperLPR3, EasyOCR +
кастомные RU/KZ/BB; метрики по нашим кропам; latency на этом CPU).
До готовности рекомендации по выбору модели НЕ даём — только архитектуру
поддержки N моделей.

### 5.3. Система обучения

1. **Dataset collector** (встроенный): каждый **подтверждённый** проезд
   (оператор подтвердил номер в UI, либо номер прошёл валидацию формата +
   повторное совпадение) → кроп номера в `datasets/<plate>/<ts>.jpg` +
   `labels.jsonl` (plate, format, ts, cam, conf, model). Авто-фильтры:
   min-conf (настр.), дедупликация по bbox-сходству. Хранение — на месте
   (локальный диск), экспорт — вручную.
2. **Экспорт для fine-tuning**: `export` → zip (кропы + labels в форматах
   популярных фреймворков: jsonl/CSV/YOLO-адаптер); каталог
   `datasets/export/`.
3. **A/B-тест моделей**: два движка параллельно (active + challenger):
   challenger получает те же кропы (shadow-режим, не влияет на проезды),
   аналитика собирает сравнение: conf-распределения, расходимость
   (plate_active ≠ plate_challenger → ревью-очередь «подтвердите»),
   latency. Отчёт A/B в вкладке LPR; swap одной кнопкой.

---

## 6. Время пребывания (dwell time)

- **Pairing**: для пары чекпоинтов `(entry_cp, exit_cp)` (определяется в
  config v3: `site.pairs: [{entry: "cp1", exit: "cp2"}]`) сопоставляем
  crossings: один номер, exit-проезд в окне `(entry_ts + min_gap,
  entry_ts + max_gap]` (мин/макс — per-pair настраиваемые, дефолт 1 c /
  24 h), один номер в паре = одна сессия (FIFO, как car_session в
  shadow-логики).
- **Dwell** = exit_ts − entry_ts; агрегаты per-vehicle per-day
  (суммарное, max за сессию, n-сессий).
- **Overstay**: настраиваемый порог `site.pairs[].overstay_s` → событие
  `overstay` (vehicle, pair, elapsed) → в event bus (§7) → уведомления
  (Telegram и т.д.) + журнал + метка в аналитике.
- **Аналитика**: новая секция «Время пребывания» (таблица per-day,
  top-N задержанных, гистограмма); в отчётах (xlsx/csv) — раздел.
- Непарные проезды (entry без exit) — как сейчас `exit_without_entry`,
  но с dwell-статусом «open session» (не инцидент, пока не истёк
  overstay-порог).

---

## 7. Модули и интеграции

### 7.1. Event bus

- **Internal pub/sub**: в-процесс (kpp) очередь событий
  (`crossing`, `overstay`, `actuator.state`, `actuator.health`,
  `vehicle.confirmed`, `config.changed`, `token.created`, …) с
  подписчиками (аналитика, webhooks, UI live-лента, dataset collector).
- **Webhooks out**: `security.webhooks[]` = {id, url, events[],
  hmac_key (vault-ref), retry: 3 (1s/30s/300s)}. Событие → POST JSON
  `{event, site, ts, payload, sig: HMAC-SHA256(body, key)}`; non-2xx →
  retry с бэкоффом; статусы доставки в UI/аудит.

### 7.2. SDK для плагинов

`manifest.json` (§2.2) + lifecycle hooks (python-функции, регистрируются
декоратором):
```python
from kpp.sdk import plugin, hook
@plugin("tg-notifier", hooks=["on_crossing", "on_overstay"])
class TG:
    def init(self, cfg, bus): …           # старт (cfg — секция из config)
    @hook("on_crossing")
    def crossing(self, ev): …             # события из bus
    def stop(self): …                     # shutdown
```
Контракт: хуки не блокируют ядро (таймаут 5 c, изоляция ошибок),
плагин не имеет прямого доступа к БД/секретам — только API SDK
(`bus.emit`, `vault.get(ref)` по своему scope, `api.get_crossings`).

### 7.3. Примеры интеграций

- **Telegram** (плагин `tg-notifier`): bot token в vault; события
  crossing/overstay/health → сообщения (формат настраиваемый:
  «🚗 B366CC77 въезд, 10:22»). ~80 строк, шаблон в доке.
- **Bitrix24 / 1C**: generic-webhook (§7.1) — REST-эндпоинт CRM,
  маппинг полей в webhook-конфигурации; подпись HMAC. Для 1C: если
  нужен SOAP — плагин (пример кода в приложении).
- **Generic HTTP**: webhook без плагина — уже покрытие «половина
  задач интеграции».

### 7.4. Как пишется модуль (пошагово)

1. `plugins/<slug>/` + `manifest.json` (kind: name/version/hooks/deps).
2. `plugin.py`: `@plugin(...)` + hooks (см. §7.2); секция конфига
   `integrations.<slug>` в config.json (секреты — только vault-ref).
3. Проверка: `python -m kpp.plugins check <slug>` (импорт, манифест,
   deps) — без старта ядра.
4. UI: «Интеграции» — карточка (статус, последние события, лог,
   enable/disable).
5. Тест: фиктивный bus в unit-тесте (событие → ожидаемый вызов).

---

## 8. План фаз 7.1–10 (приёмка, зависимости, риски)

| фаза | содержимое | зависимость | приёмка | риски/откат |
|---|---|---|---|---|
| **7.1** | **Фундамент**: config v3 + миграция v2→v3 + валидатор + UI-рендер v3 (названия редактируемые); `devices` + Driver-интерфейс + рефактор modbus.py/relay.py под Driver; `dry`-драйвер; vault (SQLite+Fernet) + legacy-импорт rtsp-creds.txt + UI секреты | — | миграция live v2→v3 (бэкап, откат 1 cmd); e2e: UI v3, reserved per-site; grep-тесты секретов; test_product --full GREEN | **высокий риск** (касается всего); откат: config.bak + старая версия; live-миграция — в нерабочее время |
| **7.2** | **Драйверы**: webhook, modbus RTU (pyserial lazy), onvif-as-driver; plugins/ discovery + SDK + `plugins check`; dry-contact | 7.1 | плагин-пример проходит unit+e2e (mock); неизвестный kind — человекочитаемая ошибка; webhook-доставка e2e (mock-http) | низкий: драйверы изолированы; сломанный плагин не роняет сервис |
| **7.3** | **API-токены + /v1**: токены (scopes/ttl/revoke/audit/rate-limit), endpoints crossings/analytics/vehicles/db (read-only)/actuate; разделение auth (UI локально, /v1 токены) | 7.1 (vault для master-key) | e2e: токен-жизненный цикл, scope-нарушение 403, one-time show, аудит; curl-примеры из §3.5 проходят | средний: публичная поверхность → строгий scope-дефолт (read-only); откат: /v1 флагом отключается |
| **7.4** | **Dwell + overstay**: pairing, dwell-агрегаты, overstay-события, аналитика-секция, раздел в отчётах | 7.1 | e2e на seed: dwell-числа точные; overstay-порог → событие в bus + вебхук (mock) | низкий: additивная логика |
| **7.5** | **LPR-вкладка**: model cards, swap (механизм A/B по research), A/B-тест, dataset collector + экспорт | research-lpr-models.md (TODO) | UI: карточки, swap не меняет anpr-pipeline core (diff пуст); A/B-сравнение на e2e seed; экспорт zip валиден | **зависим от research**; без него — только карточки+collector (без рекомендаций) |
| **7.6** | **Интеграции**: event bus + webhooks out (HMAC, retry), плагин tg-notifier (пример), Bitrix24/1C-конфиги | 7.2 (SDK) | webhook-доставка e2e (mock + retry); telegram-плагин в доке как готовый пример | низкий |
| **7.7** | **Коммерческий packaging**: wizard-настройка (manual: установка на чистую машину), `install.sh`, smoke-test инсталляции, docs-пакет | 7.1–7.6 | чистая VM: установка + wizard → GREEN smoke (камеры mock, dry-драйверы) | **самый длинный путь**; риски — зависимости ОС (py3.14, ffmpeg); откат: пакетированная версия назад |

**Порядок**: 7.1 строго первая (всё на v3); 7.2–7.4 можно параллельно;
7.5 — как только готов research; 7.6 после 7.2; 7.7 последняя.
**Что НЕ меняем в 7.x**: anpr-pipeline core (hands-off, только
documented-патч A или model-server B), Firebird-схему (только чтение),
anpr-feed.
**Риски общего плана**: (1) 7.1 ломает live-инсталляцию → миграция в
нерабочее время + проверенный откат + dry-run; (2) pyserial как
единственная новая зависимость (RTU) — lazy, не в base; (3) публичный
/v1 → строгие scope-дефолты + rate-limit + аудит с первого дня.

# Дизайн обновления KPP «Тихорецкая 12»

Дата: 2026-12-06. Автор: smith-senior (фаза 1/3 — дизайн; код в фазах 2–5).
Сопутствующие документы: `research-analogues.md` (аналоги), `test-strategy.md`
(тесты без LLM), `plan.md` (фазовый план с критериями приёмки).

## 0. Границы (что трогаем / не трогаем)

**НЕ трогать (жёстко):**
- anpr-pipeline как движок: `anpr-web.service` (:8310), `anpr-view` (:8320),
  их UI/API — as-is. Единственное допустимое изменение в их
  site-packages — задокументированный патч форматов KZ/BY (design.md §6,
  фаза 2, страховка в git).
- `anpr.db` (sqlite, HMAC без plaintext) — чёрный ящик. **Аналитика на нём
  не строится**; источник истины = `KPP_CROSSINGS` (решение Ивана).
- Modbus .58: **DI4–5 и R4–5 — свободные, не использовать**; **Safe Value не
  менять** (написей в настройки контроллера FC16 у нас нет и не будет —
  только FC2-чтение DI и FC5-импульсы на R0–3).
- Чужие таблицы Firebird (CARS, LPREVENTS, COUNTRIES, …) — только наши
  KPP_* (KPP_CARS, KPP_VISITS, KPP_EVENTS, KPP_CROSSINGS, KPP_DI_EVENTS).
- Камеры Hikvision .60/.64 — как есть; прямые RTSP-сессии ограничены пулом,
  поэтому все потребители кадров идут через MJPEG kpp-сервиса :8780
  (anpr_feed, anpr_view) или mediamtx :8554.

**Единственный продуктовый UI = kpp :8780** (FastAPI, `kpp/webui.py`):
контролы, настройки, логика проезда, аналитика. К anpr :8310/:8320
конкурирующий интерфейс **не строится** (устоявшееся требование заказчика).
После обновления вкладки :8780: Камеры | База | Проезды | DI | **Настройки** |
**Аналитика**.

**Секреты (credential-routing, без изменений):**
- RTSP-пароль камеры — только в `rtsp-creds.txt` (0600, `user:pass`),
  инъекция in-process (`kpp/main.py`, `scripts/shadow_run.py`); в
  `config.json` — URL без пароля (`rtsp://@host:554/...`).
- `.env` (0600): ANPR_API_HOST, ANPR_API_PORT, ANPR_DATABASE_URL,
  ANPR_PLATE_HMAC_PEPPER, ANPR_API_KEY, ANPR_PLATE_FORMATS — значения только
  в файле, в UI/лог/отчёты не попадают (GET /api/config возвращает маски).
- `config.json` — 0600, в git не попадает (в репо `config.example.json`).
- В отчётах/документах — только имена переменных.

## 1. Требование 1 — OSD-маска на anpr-линии (фидер)

### Проблема
Камеры Hikvision рисуют OSD поверх картинки: таймкод вверху-слева
(`12-05-2026 Sat 17:17:41`) и подпись `Camera 01` внизу-справа.
`scripts/anpr_feed.py` шлёт кадры в anpr-pipeline как есть → детектор
«подтверждает» OSD-текст как таблички (доказано: `114954` = таймкод
11:49:54; `X079KB` → `XO-79-KB country=pt` — строка «Camera 01», формат pt
LLDDLL). Маска уже существует в `scripts/lpr_snap.py` (LPR shadow-линии):
- верх-лево: `img[0:8.5% H, 0:62% W] = 0` (таймкод);
- низ-право: `img[91.5%:100% H, 65%:100% W] = 0` («Camera 01»).

### Решение
Маска **в нашем фидере до отправки кадра** (не оверлей на anpr, не патч
anpr-pipeline):
- Новый модуль `kpp/osd_mask.py` (чистая функция, тестируема):
  ```python
  def mask_osd(img: np.ndarray, tl_w: float = 0.62, tl_h: float = 0.085,
               br_x: float = 0.65, br_y: float = 0.915) -> np.ndarray
  ```
  Пропорции — доля от размера кадра (масштабируется под любую резолюцию).
  Возвращает новый массив (вход не мутируем — кадры переиспользуются).
- Интеграция в `scripts/anpr_feed.py` → `mjpeg_frames()`: после вырезки
  JPEG-кадра — `cv2.imdecode → mask_osd → cv2.imencode(JPEG, q=85)` →
  кадр в очередь. Маскируется ТОЛЬКО линия, идущая в anpr; MJPEG на :8780
  (вкладки Камеры, anpr_view-прокси) — **не** маскируется (оператор видит
  исходный кадр с OSD).
- Параметры маски настраиваются в config (`cameras.<name>.osd_mask`:
  `enabled`, `tl_w`, `tl_h`, `br_x`, `br_y`, дефолты как в lpr_snap) —
  разные камеры могут рисовать OSD иначе.

### Почему здесь, а не в anpr-pipeline / lpr_snap
- anpr-pipeline не трогаем (кроме патча форматов).
- lpr_snap.py маскирует уже для shadow-линии (свои снапы) — остаётся как
  есть; маски в двух местах — два независимых потребителя, дублирование
  2 строк приемлемо (общую функцию берём из `kpp/osd_mask.py` в обоих).
- CPU-нагрузка: декод+маска+ре-энкод 1280×720 ~3 fps × 2 камеры (decimate
  1/2 из ~6) — десятки мс/кадр, фидер уже работает в executor-потоке.
  Измерить в фазе 2 (критерий: feed не отстаёт от MJPEG-источника,
  `q`-очередь не переполняется).

### Проверка (фазы 2)
- Unit: синтетический кадр (PIL: текст «12-05-2026 Sat 17:17:41» TL,
  «Camera 01» BR) → `mask_osd` → пиксели в зонах = 0, вне зон — нетронуты.
- E2E (mark "feed"): mock-WS-сервер (пишет кадры в файл) + mock-MJPEG-сервер
  (кадры с OSD) → настоящий `anpr_feed.py` → все отправленные кадры
  замазаны в OSD-зонах; события receiver уходят на /ingest как сейчас.
- Live: после рестарта anpr-feed.service в anpr_view-ленте (:8320)
  disappear-т «подтверждения» из OSD-зон (XO-79-KB/114954).

## 2. Требование 2 — меню настроек (полное)

### Где живёт что (решение)
| Хранение | Что | Почему |
|---|---|---|
| `config.json` (0600, вне git) | ВСЕ не-секретные параметры: камеры, modbus, checkpoints/DI, порогов shadow/motion, anpr-форматы/пороги, feed, ui host/port/user, dry_run/auto_open | единый source of truth для настроек; атомарная запись tmp+rename; бэкап `config.json.bak-<ts>` на каждое изменение |
| `.env` (0600) | секреты anpr-линии: ANPR_API_KEY, ANPR_DATABASE_URL, ANPR_PLATE_HMAC_PEPPER, ANPR_API_HOST/PORT; ANPR_PLATE_FORMATS (не секрет, но остаётся в .env — читает anpr Settings) | уже работает (anpr-web через pydantic-settings из CWD) |
| `rtsp-creds.txt` (0600) | RTSP-логин/пароль камеры (сейчас одна пара на обе камеры) | credential-routing: пароль никогда в config/URL/лог |
| Firebird (KPP_*) | ДАННЫЕ (машины, проезды, события), **не настройки** | настройки в БД — второй source of truth, усложняет восстановление |

### Схема config.json (целевая, версия `"schema": 2`)
```jsonc
{
  "schema": 2,
  "dry_run": true,                 // LIVE-режим реле (чек-лист PLAN.md §4)
  "repo":  { "backend": "firebird", "host": "...", "port": 3050,
             "database": "...", "user": "...", "password": "...",
             "page_size": 8192, "timeout": 30 },
  "ui":    { "host": "0.0.0.0", "port": 8780, "user": "kpp",
             "pass": "..." },      // pass — write-only в UI (GET: "••••")
  "cameras": {
    "entry": { "url": "rtsp://@192.0.2.60:554/Streaming/Channels/101",
               "source": "rtsp",            // rtsp | http (mjpeg)
               "snap_width": 1280, "quality": 80,
               "osd_mask": { "enabled": true, "tl_w": 0.62, "tl_h": 0.085,
                             "br_x": 0.65, "br_y": 0.915 } },
    "exit":  { "...": "..." }
  },
  "rtsp_creds_file": "rtsp-creds.txt",      // имя файла (не содержимое)
  "modbus": { "enabled": true, "host": "192.0.2.58", "port": 502,
              "unit": 1, "poll_s": 1.0, "pulse_ms": 1000, "di_count": 4 },
  "checkpoints": {
    "entry": { /* §3: полная data-driven модель */ },
    "exit":  { /* ... */ }
  },
  "anpr": {
    "formats": "ru,kz,by",        // коды из реестра anpr postprocess/formats.py
    "detector_conf_threshold": 0.4,
    "feed": { "ws_url": "ws://127.0.0.1:8310/ws/stream",
              "view_url": "http://127.0.0.1:8320",
              "decimate": 2 },    // 1 кадр из N (сейчас 2)
    "kpp_cam_urls": { "entry": "http://127.0.0.1:8780/cam/entry/stream",
                      "exit":  "http://127.0.0.1:8780/cam/exit/stream" }
  },
  "shadow": { "poll_s": 1.0, "motion_check_s": 5.0, "motion_thresh": 0.012,
              "lpr_dedup_s": 300.0, "car_session_gap_s": 60.0,
              "max_snaps_day": 300, "snap_width": 1280, "lpr_scale": 1.0,
              "crossings_source": "shadow" },  // shadow | di | both (§4.5)
  "dev_cams": false
}
```
`auto_open` становится per-checkpoint (§4); глобальный флаг убираем из
схемы (миграция: `auto_open` → `checkpoints.*.auto_open`).

**Протоколы подключения камер**: `source: rtsp | http`. RTSP direct —
основной (Hikvision, Digest, через rtsp-creds). ONVIF — **не в v1**: у нас
RTSP работает, ONVIF потребовал бы новый клиент (зависимость) и не даёт
кадров (только PTZ/метаданные) — окупаемость отрицательна (AGENTS.md §7).
HTTP MJPEG — для источников без RTSP (медiamtx :8554 — уже фолбэк).
Протокол выбора: `rtsp://@host/...` (креды из файла) → RTSPSource;
`http(s)://...` → HTTPSource. В UI — выбор source + URL.

### Валидация (`kpp/config_schema.py`, чистая функция)
`validate_config(dict) -> (ok: bool, errors: list[str])`, правила:
- типы/диапазоны: порты 1..65535, `0 < dedupe_s < max_open_s`,
  `pulse_ms >= 0`, `0 < poll_s <= 10`, `0 < motion_thresh < 0.5`,
  `1 <= decimate <= 10`, `0.05 < tl_w,br_x,tl_h,br_y < 0.95`;
- **hands-off (жёстко)**: `checkpoints.*.open_relay/close_relay ∈ {0,1,2,3}`
  и уникальны между checkpoints; `di_before/di_after ∈ {0,1,2,3}` и
  уникальны (DI4/5 — запрещены); `modbus.di_count <= 4`;
- `anpr.formats`: каждый код ∈ реестру поддерживаемых (ru,kz,by,de,fr,it,
  es,be,pt,tr) — неизвестный код → ошибка;
- `cameras.*.source ∈ {rtsp, http}`, URL соответствует source
  (rtsp:// при rtsp; http(s):// при http; для rtsp — `@` без пароля,
  пароль только в rtsp-creds.txt — валидатор падает, если в URL
  `scheme://user:pass@`);
- `ui.pass` мин. длина 8; `repo.password` — обязательный (в firebird-режиме).
Валидация НЕ прогоняет секреты в логи (только имена ключей в ошибках).

### Применение без перезапуска (hot) vs рестарт
| Параметр | Применение |
|---|---|
| thresholds: motion_thresh, motion_check_s, car_session_gap_s, lpr_dedup_s, max_snaps_day, snap_width (shadow — при следующем снапе) | hot: kpp-shadow перечитывает config при изменении mtime (watchdog в shadow_run, раз в 10 c) |
| checkpoints.*: dedupe_s, capture_ttl_s, max_open_s, auto_open, поведения (enums) | hot: кэш CPCfg в EventEngine обновляется (метод `engine.reload_cfgs(cfgs)` — атомарная замена, состояние чекпоинтов сохраняется) |
| anpr.feed.decimate, cameras.*.osd_mask.* | hot: anpr_feed перечитывает config (mtime) и применяет к следующему кадру |
| anpr.formats | требует рестарта `anpr-web.service` (Settings в момент старта) — UI помечает «после рестарта anpr» |
| cameras.*.url / source | hot-пересоздание FrameSource (manager: новый source, старый — gc; при ошибке подключения — старый источник остаётся + алерт в UI) |
| modbus.host/port/unit, repo.*, ui.host/port, anpr.host/port | рестарт kpp / kpp-shadow / anpr-web / anpr-feed (UI: кнопка «Перезапустить сервисы» с confirm + аудит) |

Механизм hot-apply: `kpp/config_reload.py` — `watch_config(path)`
(поток, mtime+size, 10 c) → `load_cfg` → `validate_config` → при ошибке:
**не применяем** + алерт в KPP_EVENTS (kind=cfg_reload_error) + баннер в UI
(«config невалиден, работают старые значения»). При успехе — callbacks по
секциям (engine.reload_cfgs, shadow.reload, feed — сам перечитывает).

### UI: вкладка «Настройки» (`kpp/webui.py`, API)
- API: `GET /api/config` (маски: `ui.pass` → `"••••"`, `repo.password` →
  `"••••"`, содержимое rtsp-creds → только логин + `"••••"`),
  `POST /api/config` (тело — полный объект; секреты: пустое/`"••••"` =
  «не менять»), `POST /api/config/restart` (рестарт маркированных сервисов,
  только после confirm-токена из GET), `GET /api/config/status`
  (последний reload: ok/error, mtime, schema-version).
- Форма по секциям: Камеры (URL, source, width, quality, OSD-маска с
  превью-прямоугольниками), Modbus, Логика проезда (таблица DI-маппинга —
  §4), ANPR (форматы — чекбоксы реестра, порог det, feed), Тень/движение
  (пороги), Безопасность (dry_run, авто-режим, UI-пароль).
- Кнопки: «Сохранить» (валидация на сервере → 400 с текстом ошибок, config
  не меняется), «Применить» (hot-секции), «Перезапустить» (для секций с
  рестартом; подтверждение; аудит).
- Аудит: каждое сохранение — `KPP_EVENTS kind=cfg_change` (detail: секции;
  НИКАКИХ значений секретов).
- Роли: один Basic-пользователь (статус-кво); «изменение пароля» — write-only.

### Миграция config v1 → v2
`scripts/migrate_config.py` (фаза 3): читает текущий config.json, добавляет
`schema: 2`, переносит `auto_open` → per-cp, `cameras.<n>` (строка URL) →
объект `{url, source: rtsp, snap_width: 1280, quality: 80, osd_mask: {...}}`,
`checkpoints.<n>.pulse_ms` → `modbus.pulse_ms`, создаёт `anpr`/`shadow.
crossings_source` секции; бэкап оригинала. Идемпотентен.

## 3. Требование 3 — логика проезда по фото-датчикам (DI0–3), data-driven

### Состояние
Движок `kpp/events.py` (EventEngine) — уже чистая state-machine с
injectable-часами: `idle → capturing → open → idle`, дедупликация,
watchdog, orphan/anti-passback, manual. Конфиг `CPCfg` — уже data-driven
(di_before/di_after/open_relay/close_relay/пороги из config.json).
Жёсткое остаётся:
- `DIPoller` (`kpp/main.py`): edge 0→1, маппинг di→(cp, before/after)
  строится из CPCfg (ок) — но poll-логика и `count` привязаны к 4 входу;
- `DI_LABELS` в `kpp/webui.py` — статические подписи;
- поведение (enum'ы) захардкожены: stray_after → только лог,
  second_before → ignore, exit без entry → orphan + лог, watchdog →
  auto-close + alarm.
- Запись KPP_CROSSINGS сейчас делает shadow (camera-motion); DI-контур
  проездов не пишет.

### Модель настроек (checkpoints.<name> — полная)
```jsonc
{
  "kind": "entry",                  // entry | exit (направление)
  "di_before": 0,                   // 0..3, фото-датчик ПЕРЕД шлагбаумом
  "di_after": 1,                    // 0..3, ПОСЛЕ (подтверждение прохода)
  "open_relay": 1, "close_relay": 0,// 0..3, импульс pulse_ms
  "pulse_ms": 1000,
  "max_open_s": 120,                // watchdog: автозакрытие
  "dedupe_s": 2,                    // дебаунс: edge < N c — игнор
  "capture_ttl_s": 30,              // нет результата LPR за TTL → idle+лог
  "auto_open": false,               // авто-открытие по whitelist (LIVE)
  "open_on": "plate",               // plate | manual (manual — только оператор)
  "stray_after": "alarm",           // "after" при закрытом: alarm | log | ignore
  "second_before": "ignore",        // "before" при открытом: ignore | alarm
  "exit_without_entry": "alarm",    // выезд без въезда: alarm | log
  "entry_no_plate": "log",          // въезд без номера: log | alarm
  "cooldown_s": 5                   // пауза на новые команды после открытия
}
```
Роль DI задаётся только через чекпоинты: DI, не назначенный ни в
di_before/di_after, — «свободный» (в UI-таблице DI показан как
«не назначен», лампочка и история — как сейчас). DI4–5 в модель не
входят (валидатор).

### Поведение движка (что параметризуем, что нет)
Параметризуем (в CPCfg + EventEngine): `auto_open`, `open_on`,
`stray_after`, `second_before`, `exit_without_entry`, `entry_no_plate`,
`cooldown_s` (после open/close игнорим новые edges cp до cooldown —
защита от дребезга и «повторного открытия»).
Не параметризуем (безопасность, жёстко): fail-closed (нет решения — нет
открытия), watchdog ОБЯЗАН закрывать (max_open_s > 0), audit всех
команд в KPP_EVENTS, whitelist relays {0..3}.

### Связь со шлагбаумами и KPP_CROSSINGS
- `di_after` (подтверждение прохода) → `repo.add_crossing(...)` — единый
  запись-путь: ts=момент di_after, cp, plate (из последнего
  `last_captured` или ""), conf, in_db, driver, di=[di_before, di_after],
  source=`"di:<cp>"`, frame/plateimg — из снапа capture (в LIVE-режиме
  capture-снап пишется в shadow/snaps как сейчас; до подтверждения
  DI-разводки — source остаётся "camera-motion", см. crossings_source).
- `di`-снапшот в строке проезда (текущее поле DI в KPP_CROSSINGS) —
  сохраняем: состояние всех 8 бит в момент срабатывания (диагностика).
- Режимы записи (`shadow.crossings_source`):
  - `shadow` (сейчас, дефолт): только shadow (camera-motion) пишет;
    DI-контур — только в events/audit, шлагбаум — dry_run;
  - `di`: пишет DI-контур (LIVE, после чек-листа PLAN.md §4), shadow —
    только в audit (не дублирует);
  - `both`: оба (переходный период сверки).
  Переход — только решением Ивана + чек-листом (PLAN.md §4, фаза 4 PLAN.md).

### DIPoller (перепишем по модели)
`di→(cp, role)`-мапа строится из config при reload; poll-s из config;
edge 0→1 → `engine.di_before/di_after(cp)`; edge 1→0 →
`repo.add_di_event` (как сейчас). `count = max(используемые di) + 1`,
но НЕ > 4 (DI4–5 не читаем — hands-off: не используем, не трогаем).
При reload config — мапа перестраивается без рестарта (hot).

### UI (вкладка DI — расширяем)
Таблица DI0–3: лампочка, состояние, **назначение** (роль из config:
«въезд · перед»/«выезд · после»/«свободен»), история (как сейчас).
Назначение меняется только через вкладку «Настройки» → «Логика проезда»
(таблица: DI → чекпоинт → роль, с валидацией уникальности).

### Сценарии отказов (тестами, см. test-strategy.md)
заезд/выезд/разворот (second_before)/двойное срабатывание (dedupe)/
заблокированный датчик (after не пришёл → watchdog → автозакрытие + alarm)/
stray_after/exit без въезда (anti-passback)/реле «залипло» (relay_fail →
alarm + audit).

## 4. Требование 4 — аналитика

### Источник истины (жёстко)
`KPP_CROSSINGS` (ts, cp, plate, conf, in_db, driver, di, source, frame,
plateimg) + `KPP_VISITS` (пребывания) + `KPP_CARS` (машины/пропуски) +
`KPP_DI_EVENTS` (состояния DI) + `KPP_EVENTS` (аудит/инциденты).
**anpr.db — НЕ использовать** (HMAC-хэши, plaintext-номеров нет; «подтв.»
в anpr_view — только для живой отладки LPR-линии).

### Метрики (модуль `kpp/analytics.py`, чистые функции repo→dict)
1. **Потоки**: проезды по часам (0–23), по дням недели, по дням;
   отдельно въезд/выезд; баланс (вход−выход за период = изменение
   occupancy). Графики: столбцы.
2. **Известные/неизвестные**: кол-во и % in_db по cp/по дням; **топ-N
   неизвестных** (безопасность: кто часто едет без пропуска).
3. **Топ-номера**: топ-N по кол-ву проездов (период), статус в базе,
   водитель (если в KPP_CARS).
4. **Качество распознавания**: % «недочитов» (пустой plate), распределение
   conf (bins: <0.4 / 0.4–0.7 / 0.7–0.9 / ≥0.9), распределение форматов
   (RU/KZ/BY/EU/OTHER/UNKNOWN через `kpp.plate.classify`).
5. **Длительность пребывания** (KPP_VISITS): медиана/среднее/макс,
   распределение (buckets <1ч / 1–4ч / 4–24ч / >24ч), **occupancy сейчас**
   (open_visits), «кто сейчас на площадке» (есть в отчётах reports.py —
   выносим в аналитику).
6. **Гостевые пропуски** (KPP_CARS с passport_no `KPP-YYYY-NNNN`):
   выдано (период), активных сейчас, использованы (есть visits),
   «просроченные без проезда» (истекает/истёк — без visits).
7. **Инциденты** (KPP_EVENTS, `INCIDENT_KINDS` из `kpp/db.py`): по видам
   (watchdog_open_timeout, exit_without_entry, orphan_exit,
   capture_timeout, relay_fail, stray_after), по дням, таблица последних.
8. **DI-диагностика** (KPP_DI_EVENTS): замыкания по входу/по дням
   (сработка без проезда → подозрение на ложный датчик), «светофор»
   датчиков (был ли edge за 24ч).
9. (идея, не v1) история occupancy, гео/регионы номеров (KPP_CARS.region),
   сверка «машина в базе, а пропуска нет».

### UI: вкладка «Аналитика»
- Фильтры: период (день / 7 дн / 30 дн / произвольный), cp (обе/въезд/
  выезд), in_db (все/известные/неизвестные).
- Графики: **inline SVG, без внешних JS-библиотек** (зависимостей нет;
  данные маленькие: ≤ 24 столбца/период). Карточки метрик (всего,
  known %, occupancy, недочиты %) + таблицы (топ-номера, топ-неизвестные,
  инциденты, DI).
- `GET /api/analytics?period=&cp=&in_db=` → JSON-агрегаты (Python-счётчик
  поверх `repo.query_crossings`/`visits_between`/`events_between` —
  Firebird-запрос с LIMIT, агрегация на стороне сервиса; 30 дней ≈ тысячи
  строк — ок без индексов).

### Экспорт
Через существующий `kpp/report_builder.py` (форматы docx/pdf/xlsx/csv):
- расширяем `summarize()` новыми разделами (метрики 1–8) и
  `write_*`-список листов xlsx (Сводка / Машины / Дни / **Часы** /
  **Инциденты** / **DI** / **Пропуски**);
- CSV — полный экспорт проездов (текущий + conf-бину, формат);
- кнопка «Экспорт» на вкладке «Аналитика» (выбор формата) → скачивание;
  CLI `scripts/report_build.py` — те же аргументы (уже есть --days/--cp/
  --plate/--in-db/--fmt).
- PII: отчёты с номерами/ФИО — только для уполномоченных (152-ФЗ,
  PLAN.md §4); в xlsx/pdf — номера нормализованные (как сейчас).

## 5. Требование 5 — mock/E2E тест-скрипты БЕЗ LLM

Полный документ: **`test-strategy.md`**. Кратко:
- слои: (a) unit чистой логики (plate/events/relay/modbus/osd_mask/
  config_schema/analytics/report_builder) — чистый pytest, 0 I/O;
  (b) интеграция с моками: **FakeModbus** (in-memory DI/coils),
  **DISimulator** (сценарии edge'ов), **LPRInjector** (MockRecognizer —
  уже есть), FakeClock (уже есть), InMemoryRepo (уже есть);
  (c) **E2E UI headless (Playwright, уже на машине)**: настоящий kpp-сервис
  (dev-config, mock-камеры, dry-run) + браузер: login, вкладки, кнопки,
  формы, настройки (в т.ч. 400 на невалидном), аналитика, экспорт;
  (d) LPR-слой (mark "lpr", **не LLM**): ONNX-инференс anpr-pipeline на
  **синтетических табличках** (PIL: RU/KZ/BY) + OSD-кадры; опциональный
  слой "feed" (mock WS + настоящий anpr_feed).
- единая точка: **`scripts/test_product.py [--quick|--full|--lpr]`**
  (запускает pytest по mark'ам + playwright-сценарии; табличный отчёт
  «слой: зелёное/красное», exit code ≠ 0 при красном; отчёт-файл
  `tests/report-<ts>.txt`).
- Живые Firebird/Modbus в тестах **не трогаем** (mark "fb"/"live" —
  выключены по умолчанию).

## 6. KZ/BY форматы для anpr + git-страховка патча

### Форматы
- `kpp/plate.py` уже знает KZ (`^[A-Z]{2}[0-9]{3}[A-Z]$`) и BY
  (`^[0-9]{4}[A-Z]{2}$`) — согласовываем с патчем anpr:
  - **kz: LLDDDL** (6 символов, напр. AA123A);
  - **by: DDDDLL** (6 символов, напр. 1234AA).
- Конфликты: RU — 8..10 символов, KZ/BY — 6, pt (LLDDLL) — 8 — пересечений
  нет. Порядок в `ANPR_PLATE_FORMATS` на точные совпадения не влияет
  (shape'ы различаются), но держим `ru,kz,by` первыми.
- **Рекомендация по списку**: `ANPR_PLATE_FORMATS=ru,kz,by` (сейчас
  `ru,de,fr,it,es,be,pt`). Причины убрать eu-форматы по умолчанию:
  (1) именно `pt` (LLDDLL) «подтверждал» OSD-строки — `XO-79-KB country=pt`
  (защиты больше: OSD-маска + меньше форматов); (2) EU-номера в нашей базе
  и на КПП единичны, а `kpp.plate.classify` их всё равно классифицирует по
  префиксу страны; (3) de/fr и пр. остаются доступными через настройки
  (чекбоксы форматов). Финальное решение — за Иваном (помечено).
- Применение: `.env` (ANPR_PLATE_FORMATS) + рестарт anpr-web.service;
  в меню настроек — чекбоксы (секция ANPR).

### Git-страховка (страховка от потери при пересоздании venv)
`deploy/anpr-format-patch/`:
- `formats_kz_by.diff` — unified-diff для
  `envs/anpr/lib/python3.14/site-packages/anpr/postprocess/formats.py`
  (добавление `_KZ`/`_BY` парсеров + PlateFormat("kz"/"by") в FORMATS;
  RU-патч — уже в venv, в diff фиксируем текущее состояние с RU+KZ+BY);
- `apply_format_patch.py` — идемпотентный apply: проверка «уже применено»
  (поиск `PlateFormat("kz"`), иначе `patch -p1`/ручной apply hunk'ов,
  затем self-test: `envs/anpr/bin/python -c "import anpr.postprocess.formats as f; assert 'kz' in f.FORMATS and 'by' in f.FORMATS and 'ru' in f.FORMATS"`;
- `README.md` — шаги после пересоздания venv:
  `python -m venv envs/anpr && pip install anpr-pipeline ...` →
  `envs/anpr/bin/python deploy/anpr-format-patch/apply_format_patch.py`.
- Тест (mark "lpr"): синтетические таблички KZ/BY → lpr_snap.py →
  корректный parsed-номер с country kz/by (проверяет весь путь
  ONNX → postprocess → форматы).
- Единственное изменение в site-packages anpr-pipeline — этот патч
  (задокументирован; фаза 2).

## 7. Что НЕ меняется (явные решения)
- Распознаватель shadow-линии — anpr-pipeline (lpr_snap.py) — как есть.
- Медiamtx/RTSP-инфраструктура — как есть.
- Shadow-монитор (read-only, di_log.csv, events.jsonl) — как есть
  (параметризуем пороги через config).
- Пропуска (passes.py, KPP-YYYY-NNNN, PNG-карточки) — как есть.
- anpr_view :8320 — as-is (живой монитор LPR-линии; не «конкурент» UI).

## 8. Риски и ограничения
1. **CPU фидера** после маски: замер в фазе 2; фолбэк — маска 1/2 кадров
   (через decimate) или отключение маски на одной камере.
2. **Hot-reload config**: ошибка валидации → работаем со старым конфигом +
   алерт (не падение сервиса); риск рассинхрона секций минимален
   (атомарный файл + validate до apply).
3. **DI4–5/R4–5/Safe Value**: защищено валидатором (hard whitelist) и
   кодом (DIPoller читает ≤4 бит; relay whitelist {0..3}); FC16 не
   используется.
4. **Дубли проездов** при переходе shadow→di: режим `crossings_source`
   (single source), период `both` только для сверки.
5. **PII** (152-ФЗ): аналитика/настройки с ПДн — один учётный пользователь
   (статус-кво); роль «оператор без прав на настройки» — не в v1 (идея).
6. **Аналитика без LLM-инференса**: метрики считаются на SQL/Python —
   детерминированы; ONNX только в слое "lpr" тестов (не в E2E по умолчанию).
7. **Сеть для ресёрча**: DDG rate-limit, Bing-гео, части RU-вендорских
   сайтов недоступны — аналогичные системы «Регул/ТРАФИС» не
   верифицированы (research §4); на решения по дизайну не влияет.

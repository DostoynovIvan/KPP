# Отчёт по итерации — КПП (Тихорецкая 12), 04.12–06.12.2026

Итерация закрыта: ФАЗЫ 2–5 приняты (статусы в plan.md). Рабочка:
`/home/ivan/.openclaw/workspace/kpp`. Коммиты — локальные (push не
делался, как раньше).

## Что сделано

### ФАЗА 2 — тест-харнес + OSD-маска + KZ/BY + git-страховка (done 05.12)
- `tests/fakes.py`: FakeModbus / DISimulator / LPRInjector; e2e-харнес
  (dev-сервис на 127.0.0.1, InMemoryRepo, mock-камеры — живое не
  подключается).
- OSD-маска: фидер anpr-feed пишет в anpr.db только по маске; после
  02:24 новых строк нет (проверено И.).
- `kpp/plate.py`: форматы RU/BY/KZ (KZ/BY — распознавание и нормализация).
- git-страховка: diff в deploy/ при развёртывании.
- 4 коммита; фидер активен.

### ФАЗА 3 — меню настроек (done 06.12, коммит 955f219)
- `kpp/config_schema.py`: валидатор config v2 (cameras-объекты с
  osd_mask, checkpoints с auto_open/DI-маппингом 0–3), hands-off
  (DI4–5, R4–5 запрещены), секреты не попадают в ошибки.
- `kpp/config_reload.py` + `scripts/migrate_config.py`: миграция v1→v2
  (сначала на копии, проверка отката, потом живой; бэкап
  `config.json.bak-phase3` 0600).
- UI-вкладка «Настройки» + `POST /api/config`: hot-reload того, что можно
  без рестарта, с классификацией «требует рестарта»
  (`/api/config/restart`); config.example.json актуален.
- 4 сервиса active; anpr-web/anpr-feed не тронуты.

### ФАЗА 4 — логика проезда по фото-датчикам DI0–3 (done 06.12, коммит f6e296f)
- `kpp/events.py`: CPCfg + 6 флагов (auto_open per-cp, open_on
  plate|manual, stray_after alarm|log|ignore, second_before,
  exit_without_entry, entry_no_plate).
- `DIPoller` (kpp/main.py, scripts/shadow_run.py): чтение DI0–3 (0–3),
  события KPP_EVENTS/KPP_DI_EVENTS, визиты.
- **LIVE-перевод не выполнен** (граница фазы): dry-режим — строки и
  события считаются и аúдятся, шлагбаумы НЕ реагируют; FC5 из DI-пути
  только через relay-манифест. crossings_source: shadow|di|both
  (при "di" shadow-мониторинг гейтится — без дублей в KPP_CROSSINGS).
- Живой статус-кво после фазы: crossings_source=shadow, di_poll
  выключен, auto_open=false.

### ФАЗА 5 — аналитика (done 06.12)
- `kpp/analytics.py`: метрики 1–8 — чистые детерминированные функции
  (repo→dict, now передаётся): потоки (часы/дни/недели), известные/
  неизвестные, топ номеров, качество (conf-бины, форматы, недочиты),
  пребывания (медиана/среднее/макс, occupancy), пропуска (выдано/
  использовано/просроченные), инциденты (по видам/дням), DI-диагностика
  (замыкания по DI0–3/дням, ложные сработки, светофор 24ч).
- **Источники (жёстко)**: KPP_CROSSINGS, KPP_VISITS, KPP_CARS,
  KPP_EVENTS, KPP_DI_EVENTS. anpr.db / ANPR_DATABASE_URL — НЕ
  используются (grep-проверка: чисто, см. отчёт фазы).
- `kpp/report_builder.py`: новые разделы — xlsx-листы Часы/Качество/
  Пребывание/Пропуски/Инциденты/Инциденты последние/DI; те же секции в
  docx/pdf; CSV — полный экспорт проездов (+conf_bin/format). Попутно
  исправлен предсуществующий баг ts (мс передавались в функцию, ждущую
  секунды — CSV и колонка «Последний» были с кривыми датами).
- UI: 6-я вкладка «Аналитика» — фильтры период (1/7/30) / камера /
  база; SVG-графики без внешних JS (часы, дни); карточки метрик;
  таблицы топ-номеров/неизвестных/инцидентов/DI; Экспорт
  (xlsx/csv/pdf/docx).
- API: `GET /api/analytics?days&cp&in_db&top_n` и
  `GET /api/analytics/export?fmt&days&cp&in_db` (FileResponse).
- `kpp/db.py`: `di_events_between()` (InMemory + Firebird).
- **Тесты**: tests/test_analytics.py (9 тестов — точные числа метрик
  1–8 на фиксированном seed), tests/test_report_builder5.py (3 —
  листы/секции, кросс-чек 3+ чисел, CSV/DOCX/PDF открываются),
  tests/e2e/test_analytics.py (3 — вкладка рендерится, API, экспорт-
  файлы). Итог: **unit 174 passed, e2e 18 passed**.
- **Реальный 7-дневный отчёт** (29.11.2026–06.12.2026, Firebird
  read-only): `kpp/reports/kpp_all_2026-12-06_2359.xlsx` + `.csv`
  (каталог в .gitignore). Числа: 7 проездов (1 въезд / 6 выездов),
  0 в базе (все 7 проездов — genuinely незарегистрированные машины — см. ниже), 311 инцидентов, 757 замыканий DI0–3.
- Экспорт 1/7/30 дней: строится, открывается, листы совпадают со
  вкладкой (1d/30d — проверено в tmp; 7d — в kpp/reports/).
- Screenshot вкладки (dev-сервис, seed-данные): `.docs/shots/analytics_tab.png`.

## Удержано у заказчика (не в scope итерации)
- Форматы `.env` anpr-сервисов (anpr-web/anpr-feed не трогались, их
  .env и формат — за заказчиком).
- ONVIF (не используется; камеры — RTSP/mediamtx).
- **LIVE-DI**: разводка DI0–3 не финализирована; чек-лист PLAN.md §4 —
  решение за заказчиком. До этого — dry-режим.
- На потом (раздел «После» plan.md): чёрный список, расписание/ночной
  режим, LED-дисплей, роли UI.

## Известные ограничения / нюансы
- **known=0 в реальном отчёте** — это корректно: KPP_CARS заполнена
  (557 машин, проверено), но все 7 проездов 29.11–06.12 — genuinely
  незарегистрированные машины (живая верификация 05.12): fuzzy-сверка
  по confusable-парам О↔0/А↔4/Е↔3/К↔Х/Т↔7/С↔5 совпадений с KPP_CARS
  не дала. Метрика 2 оживёт с первыми «своими» автомобилями.
- 311 инцидентов за 7 дней — dry-режим и тестовый трафик; виды
  (watchdog_open_timeout, relay_fail, capture_timeout, …) — для
  разбора с заказчиком (чувствительность watchdog/relay).
- 757 замыканий DI0–3 за неделю — датчики ещё не финализированы
  (см. LIVE-DI); «ложные сработки» считаются только по di-полям
  проездов (в shadow-режиме di-полю нет — метрика будет неполной,
  пока не включён crossings_source=di).
- Аналитика считает по localtime сервера; период в UI — «N дней назад
  от now».
- CSV/docx/pdf/xlsx пишутся в /tmp или kpp/reports; экспорт UI —
  скачивание файла (FileResponse), без сохранения на диск сервиса.
- Коммиты локальные; push — по решению Ивана.

## Файлы (фаза 5)
kpp/analytics.py, kpp/db.py, kpp/report_builder.py, kpp/webui.py,
tests/test_analytics.py, tests/test_report_builder5.py,
tests/e2e/test_analytics.py, tests/e2e/test_settings.py (табов стало 6),
.docs/plan.md, .docs/iteration-report.md, .docs/shots/analytics_tab.png,
kpp/reports/kpp_all_2026-12-06_2359.{xlsx,csv} (gitignore).

---

## Фаза 6 — реворк «Настроек» + ONVIF + работа всех контролов (06.12.2026)

Коммиты (локальные, без push): `1e3f04e` (креды), `0c2fd04` (ONVIF),
`8292094` (UX-реворк + e2e), `fd9a1e1` (tools). Детали: `.docs/design-settings-ux.md`.

### По 8 пунктам фидбека
1. **Вертикальная раскладка** — одна колонка, порядок: Камеры (креды+ONVIF) →
   Логика проезда → ANPR → Тень → Modbus → Безопасность/сервисы. (e2e
   проверяет порядок h3.)
2. **Подписи** — человеческая подсказка под каждым полем/чекбоксом (что
   управляет, hot/рестарт, единицы); жаргон (CPCfg/open_on/…) — только в
   tooltip. (e2e: в видимом тексте секции «Логика проезда» жаргона нет.)
3. **Все контролы работают** — e2e-матрица: 54 поля tab4: смена в UI →
   Сохранить → проверка (диск+API, hot-применение или рестарт-метка по
   classify_restart) → откат. Кросс-ограничения (DI/реле — swap с чужим
   чекпоинтом; диапазоны — ±1) обработаны. node --check по Python-evaluated
   HTML. Click-through 6 вкладок (pageerrors=0).
4. **Human-ошибки** — «Источник выбран «HTTP», а URL начинается с rtsp://.
   Для HTTP введите адрес вида http://host/path (MJPEG) или верните источник
   RTSP»; пароль в URL — ошибка БЕЗ секрета; занятое реле — «реле уже занято
   другим чекпоинтом (уникальность)», диск не тронут. Подсказка у URL меняется
   при смене source (rtsp/http/onvif).
5. **Креды камер в UI** — логин/пароль per-камера (пароль write-only: пусто =
   не менять). `kpp/creds.py`: rtsp-creds.txt (0600, вне git) в per-камерном
   формате `entry user:pass` / `exit user:pass`; одна строка без префикса =
   дефолт для обеих (back-compat с текущим файлом). main.py и shadow_run.py
   читают новый формат (инъекция in-process, как раньше). Тесты: значения
   НИКОГДА в config.json/URL/API-ответах/ошибках.
6. **ONVIF** — заказчик требовал явно. Библиотеки отклонены (onvif 0.2.0 тянет
   suds-passworddigest — не собирается на py3.14; pyonvif — GPL) → свой
   stdlib-only SOAP/WS-Discovery клиент `kpp/onvif.py`. Discovery (multicast +
   unicast-пробы к явным IP), «Возможности + профили», «Добавить камеру из
   ONVIF» (RTSP-URL из профиля, креды из URI — в rtsp-creds.txt, в config/URL
   не остаются, source=onvif + бейдж «URL из ONVIF»), PTZ (пресеты set/goto,
   только явным нажатием), snapshot (read-only, проксирование). E2E — на
   MockOnvifServer. **Live: ONVIF на .60/.64 не включён** (3702 закрыт, SOAP
   на 80/8000/443 отсутствует) — для включения — сетевые настройки камер
   (§9 design-settings-ux.md). PTZ/изображение на живых камерах НЕ делалось.
7. **Логика проезда** — по чекпоинтам «Въезд (.60)»/«Выезд (.64)»: SVG-схема
   (камера → датчик перед → шлагбаум → датчик после), «Датчик перед/после
   шлагбаума» (DI0–3), «Когда машина пересекла линию» (только записать /
   записать и открыть), «Разрешить авто-открытие», «Машина не доехала»
   (уведомить/журнал/игнор), «Интервал повторных срабатываний, с». Enum-ы из
   events.py не менялись — только human-подписи.
8. **БОНУС ANPR** — форматы (ru/kz/by/…) были мёртвым контролом (UI писал в
   config.json, anpr-web читает .env). Теперь: форматы → строка
   ANPR_PLATE_FORMATS в .env + маркировка рестарта anpr-web; детектор-порог →
   ANPR_DETECTOR_CONF_THRESHOLD; decimate — hot (feed перечитывает). Кнопка
   «Перезапустить anpr-web» — с confirm + аудит; anpr-feed исключён
   (ALLOWED_RESTART_UNITS), hands-off сохранён.

### Приёмка
- `scripts/test_product.py --full` — **GREEN**: A+B 182, C e2e 35 (включая
  новые: settings-ux матрица/relay/onvif-mock/anpr-env), D lpr 8, E feed 1
  (отчёт tests/report-2026-12-06_102234.txt).
- node --check по <script> из kpp.webui.HTML (Python-evaluated) — OK.
- 6 вкладок живые (click-through e2e).
- Screenshot'ы: `.docs/shots/settings_ux_{full,cams,logic,anpr}.png`.
- Live: ONVIF — см. п.6 (не включён на камерах); cred-механизм покрыт e2e
  (смена через UI → rtsp-creds.txt 0600 → API без секретов); live-смена
  пароля + рестарт сервисов НЕ выполнялась (чтобы не прерывать работу
  КПП), при желании заказчика — через UI (кнопка рестарта есть).

### Нюансы, зафиксированные в процессе
- JS в HTML-шаблоне проходит Python-eval: все `\'`/`\n` в динамическом JS
  удвоены; node --check — только по evaluated-HTML (иначе ложные падения).
- Select'ы без `value` у option (R-открыть/R-закрыть) — починено: браузер
  слал текст «R1» → валидатор 400.
- `from __future__ import annotations` + вложенные Pydantic-модели в make_app —
  FastAPI их не резолвит (422): Onvif*Req/CredsReq/RestartReq вынесены на
  уровень модуля.
- /api/onvif/* регистрировался ПОСЛЕ /api/{cp}/{kind} → перехват; блок
  перенесён раньше.
- Chromium: `select.value = undefined/null/""` сбрасывает выбор (idx=-1) —
  fill-циклы renderCfg пишут только при v != null.
- WS-Discovery: камера отвечает на адрес отправителя → один сокет на
  send+recv в discover(); на jarvis multicast loopback не работает →
  unicast-пробы (targets) как основной локальный путь.


## ФАЗА 7 — коммерциализация: v3-фундамент + UI v3-нативный (06.12.2026)

Продукт — «полноценный комплекс» для любых КПП (не только наш): доменная
модель **site → checkpoints(N) → cameras(N) + devices(N) (reserved-каналы)**,
чекпоинт — первичная единица с `kind` (entry/exit/parking/gate/custom)
как СВОЙСТВОМ, нейтральные id (cp1/cam1/dev1), редактируемые label.
Дизайн: `.docs/design-commercial.md`.

### 7.1a — фундамент v3 (коммиты f008593, 3998f12)
- `kpp/config_v3.py`: схема v3, идемпотентная миграция v2→v3 (счётчик
  бэкапов, `--dry-run`/`--restore` в CLI), v3-валидатор (hands-off →
  reserved channels per-site, кросс-уникальность каналов по device,
  правила камер/логики v2 сохранены), lossless view v3↔v2 (переходный
  режим движка).
- `main.build()`: v3-конфиг → v2-view для движка; `config_reload`:
  schema-aware валидация. Unit: tests/test_config_v3.py.
- БЕЗ live-переключения: live config.json остался v2.

### 7.1b — UI v3-нативный + авто-миграция (этот коммит)
- **UI «Настройки» v3-нативный** (view-адаптер из UI ушёл; disk == view ==
  api при schema 3):
  - Чекпоинты (N): карточки, добавить/удалить (confirm с перечислением
    зависимостей), kind-свойство, label, основная камера, датчики/актуаторы
    строками «устройство + канал + роль» (add/remove), логика проезда
    (human-подписи, без жаргона).
  - Камеры (N): чекпоинт-ссылка, roles, источник/URL (+human-ошибки),
    ОСД-маска с превью, креды write-only на карточке, ONVIF-блок
    (поиск/профили/RTSP-URL/PTZ) — как в фазе 6.
  - Устройства (N): kind (ipcon-modbus/modbus-tcp/modbus-rtu/onvif/dry/
    webhook), host/port/unit, параметры, reserved-каналы DI/DO (per-site;
    попытка занять — human-ошибка с указанием `devices.<id>.reserved`).
  - ANPR/Тень/Безопасность — passthrough на v3-пути.
- **API**: GET/POST /api/config — v3-native при disk v3 (v3-валидатор;
  v2-ветка живёт для disk v2). ONVIF/creds-эндпоинты принимают и v3-id
  (cam1…), и v2-имена (entry/exit; новая первая камера из v2-имени —
  camN с привязкой к cp нужного kind).
- **Авто-миграция при старте** (решение заказчика): `ensure_v3_file` в
  `main.build()` (auto_migrate=True по умолчанию): disk v2 → идемпотентный
  v3 + бэкап `config.json.bak-v2` (точка отката — ПЕРВЫЙ v2-файл, повторные
  миграции не затирают) + rename ключей rtsp-creds.txt (entry/exit →
  cam1/cam2) + лог-строка. UI на v2-диске (сервер без миграции) — v2-форма
  + banner «конфиг старой версии». Live-миграция = деплой + рестарт в
  нерабочее время (отдельный шаг с заказчиком).
- **E2E** (dev-сервер на v3): матрица всех полей v3-формы (disk==api,
  hot/restart-маркировки, откат); add/remove checkpoint (parking) и camera;
  reserved-DI/DO + кросс-уникальность — human-ошибки, диск не тронут;
  devices-секция (add/remove); banner на v2-диске; ONVIF-поток (cam-
  резолвинг v2-имён); creds write-only (per-камера cam1/cam2).
- Скриншоты: `.docs/shots/settings_v3_{cameras,checkpoints,devices}.png`
  (scripts/shot_settings_v3.py).

### Приёмка 7.1b
- `scripts/test_product.py --full` — **GREEN**: A+B 205, C e2e 40, D lpr 8,
  E feed 1 (отчёт tests/report-2026-12-06_162042.txt).
- node --check по evaluated-HTML — OK. Unit tests/test_config_v3.py — 24
  (авто-миграция: бэкап/идемпотентность/лог/creds-rename/v3-noop/build).
- Live-сервисы не тронуты (live — v2 до шага миграции с заказчиком);
  anpr-pipeline/Firebird/anpr-feed — не тронуты.

### Приёмка 7.1c
- `scripts/test_product.py --full` — **GREEN**: A+B 235, C e2e 48, D lpr 8,
  E feed 1 (отчёт tests/report-2026-12-06_170244.txt). Включает 30 unit-
  тестов driver-слоя + 8 e2e (dry-актуатор сквозной, webhook-mock,
  plugins check CLI, UI kind из реестра).
- node --check по evaluated-HTML — OK. test_relay_modbus.py — без изменений
  (legacy device= — 1-в-1).
- Скрин: .docs/shots/settings_v3_devices_drivers{,_webhook}.png
  (scripts/shot_devices_drivers.py).
- Live-сервисы не тронуты (live v2 → ipcon-modbus-драйвер по текущему
  маппингу; pyserial установлен только в dev-окружении для тестов).

### Осталось в 7.1 (по plan §8)
- 7.1c: Driver-абстракция — **сделано (раздел 7.1c ниже)**; API-токены —
  **сделаны в ФАЗЕ 7.3 (этот отчёт, раздел ниже)**.
- 7.1d: live-перевод v3 с заказчиком (окно простоя): деплой + рестарт
  (авто-миграция подхватит), верификация камер/DI/шлагбаумов, откат =
  `python3 -m kpp.config_v3 --restore` + рестарт.

### 7.1c — Driver-абстракция (этот коммит)
Слой актуаторов (design §2): один интерфейс open/close/state/health +
read_di/onvif; встроенные + плагины; ошибки изолированы (сломанный
плагин/драйвер не роняет сервис).

- **kpp/drivers.py** (новый): Driver + DriverError + @driver-реестр
  (manifest: kind/name/params-схема для UI) + build_driver (неизвестный
  kind → human-ошибка со списком доступных).
- **Встроенные**: `ipcon-modbus` (текущая IP CON-логика 1-в-1: FC5
  COIL, импульс ON→OFF pulse_ms, FC2 DI — те же регистры/тайминги),
  `dry` (state в памяти — тесты/новые инсталляции), `webhook`
  (POST {actuator,action,channel,ts} + X-KPP-Key, таймаут, human-ошибка
  недоставки), `onvif` (PTZ goto-preset/home + snapshot через kpp/onvif),
  `modbus-rtu` (RTU-кадры unit+PDU+CRC16 по RS-485; pyserial LAZY:
  ошибка «нет pyserial» — при выборе драйвера, не при старте).
- **kpp/relay.py**: RelayManager — через driver (legacy `device=` оборачивается
  во внутренний pulse-драйвер — старые unit-тесты без изменений);
  command() получает action=open|close; whitelist/аудит — как раньше.
- **kpp/main.py**: discovery плагинов ДО миграции/валидации; выбор
  устройства из v3 devices (первое «актуаторное») с fallback на v2
  modbus-секцию (live v2 → ipcon-modbus, 1-в-1); DriverError при init —
  лог + актуаторы off, сервис стартует; DIPoller — через драйвер
  (read_bits); /api/actuator (kind/health/state по каналам).
- **plugins/**: discovery (manifest.json: kind/version/module/deps),
  изолированный import (сломанный плагин → status-card в лог, не crash),
  deps-проверка с деградацией, CLI `python3 -m kpp.drivers check|list`;
  пример `plugins/example-rs485/` (RS-485 реле, lazy pyserial) —
  проходит unit+e2e с mock-serial.
- **UI**: /api/drivers (реестр+plugins-статусы); devices-секция: kind-
  селект из реестра (встроенные+плагины), параметры рендерятся по
  manifest-схеме (data-path), смена kind — перерисовка карточки
  (devKindChange), неизвестный kind — маркер + human-ошибка валидатора
  (не crash).
- **Тесты**: unit tests/test_drivers.py — 30 (registry/изоляция
  (broken-import/missing-deps/bad-manifest/init-error), 1-в-1 пульс
  ipcon, dry, webhook-mock (200/500/недоступность), RTU-mock-serial
  (кадры/CRC check-value 0x4B37/read_bits), lazy-ошибка pyserial,
  example-plugin discovery+build, сквозной engine: di_before→
  plate_result(auto_open)→driver state=open→di_after→state=closed,
  watchdog); e2e tests/e2e/test_drivers.py — 8 (/api/drivers, /api/
  actuator, dry-актуатор сквозной на dev-сервисе POST /api/entry/open →
  state=open→close, webhook-mock (тело+ключ), plugins check CLI
  OK/FAIL+exit, unknown-kind human-ошибка валидатора, UI kind из
  реестра+params по manifest+переключение webhook).

### Риск-заметки для live-шага (7.1d)
- Live config v2 → v3: 12 ключей (сухие run-ы проверены: миграция
  детерминированная; бэкап .bak-v2 + --restore).
- rtsp-creds.txt: ключи entry/exit → cam1/cam2 (migrate_creds_file, 0600).
- Engine на переходном v2-view: cp-состояние (сеансы) при рестарте
  сбрасывается — как при любом рестарте.
- ANPR .env (ANPR_PLATE_FORMATS/THRESHOLD) — пишется при save (без смены
  значения — не трогается).

## ФАЗА 7.3 — API-токены + публичный REST /v1 (06.12.2026)

План §8 7.3 + design §3 «API-токены» (нумерация design: §3, в плане — «§5»
по старой редакции; curl-примеры §3.5 доки — проходят как есть).

### Что сделано

- **kpp/tokens.py** (новый): opaque-токен `kpp_<64 hex>` (secrets.token_hex,
  НЕ JWT). Хранение — SQLite `tokens.db` рядом с config.json (0600): только
  SHA-256 хэш + метаданные (name, scopes, created, expires, revoked,
  last_used, last_ip). One-time show: значение — один раз при create/rotate;
  дальше только prefix `kpp_<8 hex>`. Audit per-token: последние 200 вызовов
  (ring-buffer: ts, method, path, ip, scope, status). Rate-limit: per-IP
  token-bucket `api.rate_limit_per_min` (дефолт 60) → 429 + Retry-After.
  Revoke — мгновенно (проверка на каждый запрос).
- **Scopes (7)**: read:crossings / read:analytics / read:vehicles / read:db /
  write:config / control:actuator / admin. Дефолт создания — read-only
  (read:crossings); write:config и control:actuator — с confirm() в UI
  («ОСТОРОЖНО»-подпись в скопах).
- **kpp/api_v1.py** (новый): публичный /v1, авторизация ТОЛЬКО токеном
  (Basic на /v1 — 401; исключение /v1/admin/* — Basic ИЛИ Bearer-admin, как
  в curl-примерах доки; /v1/health — без токена, liveness). Эндпоинты:
  GET /v1/crossings (from/to/checkpoint/limit/offset; cp1|cp2|entry|exit),
  GET /v1/analytics/{summary,dwell,incidents} (те же агрегаты, что вкладка
  Аналитика: m1–m8), GET /v1/vehicles + /v1/vehicles/{plate}, GET
  /v1/db/{kpp_crossings|kpp_events|kpp_di_events|kpp_passes|kpp_cars}
  (read-only через наш слой repo, НЕ прямой Firebird; кreds-клиенту не
  отдаются), PUT/POST /v1/config (та же валидация v3, 422 с деталями),
  POST /v1/actuate {checkpoint, action} (только через движок → Driver-слой,
  whitelist/аудит RelayManager), /v1/admin/tokens (list/create/revoke/
  rotate/audit). Ошибки: 401 без деталей, 403 «нужен scope …» +
  X-Required-Scope, 429 + Retry-After, 404/422 человекочитаемые.
- **Флаг**: api.enabled (hot, дефолт true) + api.rate_limit_per_min —
  config v3 (и v2-view) + секция «Безопасность/сервисы» UI (чекбокс hot +
  rate-limit). Откат — один флажок: /v1/* → 404 (health — liveness).
- **UI**: секция «API-токены»: create (name, scopes-чекбоксы с
  human-описаниями, ttl 1d/30d/1y/never), one-time show (зелёный блок
  «показывается ОДИН раз» + предупреждение хранить в секретах), таблица
  (name/prefix/scopes/created/до/last-used/статус), audit (последние 200),
  rotate (confirm; старое умирает мгновенно), revoke (confirm).
  /api/tokens* (UI Basic) — те же операции, что /v1/admin/tokens.
- **Миграция v2→v3**: api {enabled:true, rate_limit_per_min:60} добавляется
  детерминированно; classify_restart: api.* — hot (без рестарта).

### Приёмка 7.3
- `scripts/test_product.py --full` — **GREEN**: A+B 244, C e2e 58, D lpr 8,
  E feed 1 (отчёт tests/report-2026-12-06_174453.txt).
  Unit: tests/test_tokens.py — 9 (хэш-only в db, 0600, one-time,
  revoke/rotate/expiry, audit ring ≤200, rate-limit, scopes-валидация).
  E2E: tests/e2e/test_v1.py — 10 (жизненный цикл через UI: create →
  one-time show → Bearer-использование → rotate → revoke → 401;
  значение НЕ в списке/аудите; scope-нарушение 403; Basic на /v1 — 401;
  429 при rate_limit_per_min=1; read:db на seed (kpp_cars/kpp_passes);
  /v1/config write (валидные/невалидные v3-тела); actuate (dry-run dev);
  api.enabled=false → 404; curl-примеры design §3.5 как есть, включая
  аудит-эндпоинт).
- node --check по evaluated-HTML — OK.
- Скрин: .docs/shots/settings_v3_api_tokens.png (секция «Безопасность/
  сервисы»: /v1-флаг, rate-limit, create, scopes, one-time show, таблица,
  audit).
- Live-сервисы не тронуты; anpr-pipeline/Firebird-схема/anpr-feed — не
  тронуты (read:db — только через наш слой repo).

### Риск-заметки
- tokens.db — новый файл рядом с config.json (0600): при live-деплое
  (7.1d) создастся автоматически; бэкап-схему на tokens.db — при 7.1d
  (сейчас — только config-бэкапы).
- Rate-limit per-IP (не per-token) — по design §3.3 (честнее против
  brute-force); per-token лимиты — later (задел в TokenStore.rate_check).
- /v1/admin/* принимает UI Basic — по curl-примерам доки; при live
  пробросе порта наружу заказчику НЕ пробрасывать /v1/admin (LAN-only)
  или выдать отдельный admin-токен.
- Master-key/Fernet из design §4.1 — НЕ введён (решение задачи: SHA-256
  без vault, vault — отдельная подзадача 7.x).

## ФАЗА 7.4 — время пребывания (dwell) + overstay (06.12.2026)

План §8 7.4 + design §6. Что было: pairing entry/exit по номеру уже
работал (KPP_VISITS open/closed, stray_after/orphan_exit для exit без
entry), m5_stays (медиана/среднее/макс/occupancy) в аналитике и «Последние
пребывания» в UI, /v1/analytics/dwell (7.3) отдавал m5. Добавлено:

### Что добавлено
- **Pairing-политики**: повторный entry без exit — `dwell.policy`
  (config v3, hot): `last` — старое visit → status='orphan' (репо
  abandon_open_visit, InMemory+Firebird; схема НЕ менялась — только
  STATUS), новый visit; `ignore` — новый visit не создаётся,
  проезд записан, событие repeat_entry_ignored. Exit без entry —
  статус-кво (stray_after/orphan_exit, visit не создаётся). Ревизиты —
  новые строки (без изменений).
- **Overstay**: `dwell.overstay_minutes` (hot, дефолт 480, 0=выкл) —
  в engine.tick(): in-progress visit дольше порога → событие kind=
  overstay в KPP_EVENTS (plate, cp, минуты; вошло в INCIDENT_KINDS →
  вкладка «Инциденты»/m7/отчёты). Одно событие на visit — идемпотентно
  через KPP_EVENTS (detail содержит visit#id, переживает рестарт).
  Хук on_overstay(visit, minutes) — задел на webhook-out 7.6 (ошибка
  хука не роняет движок).
- **Агрегаты**: analytics.dwell() → m5_dwell в /api/analytics: on_site
  (who/since/dur), closed/mean/max, per-vehicle (визиты/сумма/среднее/
  максимум/водитель), per-day (среднее+кол-во), top-10 по времени,
  список визитов (вкл. in-progress и orphan). /v1/analytics/dwell —
  m5_dwell + m5_stays (read:analytics).
- **UI**: Аналитика → карточка «Пребывание (KPP_VISITS)»: сейчас на
  территории (машины+время), среднее за день (последний день с
  визитами), визитов закрыто (среднее/макс/брак) + Топ-10 + таблица
  визитов с фильтром по машине. Настройки → секция «Пребывание»
  (overstay_minutes + policy, human-подписи, hot).
- **Отчёты** (экспорт Аналитики): xlsx — листы «Визиты» (визиты вкл.
  in-progress) и «По машинам (время)»; csv — разделы «# Пребывание:
  визиты/по машинам»; docx/pdf — те же таблицы. (reports.py legacy —
  не в UI-контуре, не тронут.)
- Config v2/v3: dwell-секция (валидация: int 0..100000, policy
  last|ignore), миграция v2→v3 детерминированно, classify_restart —
  hot (engine.set_dwell в on_config_reload).

### Приёмка 7.4
- `scripts/test_product.py --full` — **GREEN**: A+B 257 (unit:
  tests/test_dwell.py — 13: pairing-политики last/ignore, exit без
  entry, ревизиты, overstay (один раз/порог 0/hot/хук/идемпотентность
  через «рестарт»), агрегаты точные, фильтр, orphan, config), C e2e
  60 (tests/e2e/test_dwell.py — 2: pairing через живой движок +
  m5_dwell точные + UI-секция + фильтр + экспорт xlsx/csv; overstay на
  живом тике ровно одно событие + «Инциденты» UI + /v1/analytics/
  dwell токен + 403 scope), D lpr 8, E feed 1
  (tests/report-2026-12-06_183928.txt).
- node --check — OK. Скрин: .docs/shots/analytics_dwell.png.
- Live не тронут; Firebird-схема не тронута (STATUS уже был в
  KPP_VISITS; NOTE-колонки нет — заметка в KPP_EVENTS detail);
  anpr не тронут.

### Риски/ограничения
- Orphan-визиты не закрываются временем: машина «ушла» без датчика
  «после» — visit остаётся open до нового entry того же номера или
  ручного закрытия (кнопки нет — позже вместе с webhook-уведомлениями
  7.6 можно добавить «закрыть вручную» в секцию пребывания).
- Overstay проверяется тиком (2 с) — событие с задержкой ≤2 с (норма
  для порогов в часах).
- Per-token лимиты и webhook-out — 7.6; vault — отдельная подзадача.

## ФАЗА VAULT — зашифрованное хранилище секретов (06.12.2026)

Design §4 «Креды/секреты» (из плана 7.1d; задача — «vault»).

### Что сделано
- **kpp/vault.py** (новый): Vault (SQLite secrets.db 0600 рядом с
  config.json + Fernet). Ключ per-install: .vault.key (44 байта, 0600,
  автогенерация, вне git/.gitignore + secrets.db* в .gitignore).
  API: put (пустая строка = не менять)/get (in-process)/delete/
  list_names. На диске — только шифртекст (grep-тест). Graceful:
  битый ключ/несовпадение → legacy-режим + warning, сервис не падает.
  legacy-импорт: import_legacy_creds (rtsp-creds.txt → cam:<id>:user/
  pass + creds:__default__:*; one-time метка creds:imported; файл НЕ
  удаляется). creds_from_vault — единая точка чтения (per-cam →
  default-фолбэк).
- **Креды камер в vault**: apply_creds (POST /api/creds) — vault-режим
  пишет в secrets.db (store=vault), legacy (KPP_VAULT=off) —
  rtsp-creds.txt 1-в-1. creds_view: user видимый, pass — маска +
  has_password (значение НИКОГДА наружу). Инъекция в RTSPSource —
  vault → legacy (main._cred_for, тот же формат user:pass в URL).
- **Флаг KPP_VAULT** (env, дефолт on): off — старый путь 1-в-1
  (rollback). Импорт при старте: vault пуст + rtsp-creds.txt есть →
  one-time импорт (строка в логе).
- **Reveal**: GET /api/creds/reveal?cam=..&field=..&confirm=1 — только
  с confirm + аудит (secret_reveal: cam/field — без значения).
- **Manual**: .docs/manual/manual-operator.md — секция vault (ключ/
  файлы/бэкап/восстановление/перенос/KPP_VAULT=off/таблица «что где»).
- UI: hint cred-полей обновлён (vault); e2e-конфиг (session-сервер) —
  KPP_VAULT=off, legacy-тесты фазы 6 проходят без изменений.

### Приёмка
- test_product --full GREEN: A+B 272 (tests/test_vault.py — 15:
  perm 0600, roundtrip, шифртекст на диске (grep), Fernet-префикс,
  wrong-key/broken-key graceful, импорт (idempotent, файл остаётся,
  default-fallback), env-флаг, инъекция vault-приоритет/legacy-off,
  webui view/apply/reveal legacy+vault), C e2e 62 (tests/e2e/
  test_vault.py — 2: UI save → vault (шифртекст), legacy-файл НЕ
  пишется, config.json без секрета, маска в UI/API, повторный save
  пустым — не меняется, reveal 400 без confirm / значение+аудит с
  confirm (без значения), grep-тесты API-ответов; импорт + KPP_VAULT=
  off build → legacy apply 1-в-1), D lpr 8, E feed 1
  (tests/report-2026-12-06_190814.txt).
- node --check OK. Скрин: .docs/shots/settings_v3_cams_vault.png
  (write-only пароль «••••», логин видимый, URL rtsp://@host).

### Риски/ограничения
- Key-rotation (design §4.4): rekey-метод НЕ сделан (задача не
  требовала; при потере ключа — legacy-фолбэк + задавать заново).
- Импорт берёт rtsp-creds.txt из корня кпп (как live-раскладка);
  e2e — изолированные tmp-каталоги.
- Live-перевод на vault — в live-шаге 7.1d (вместе с v3): скопировать
  config.json + secrets.db + .vault.key, бэкап — пара файлов.
- Live-сервисы не тронуты; anpr не тронут; секреты live-камер в
  тесты/коммиты не копировались (e2e — фиктивные).

## ФАЗА 7.5 — LPR-таб с обучением (06.12.2026)

Design §7 + .docs/research-lpr-models.md.

### Что сделано
- **kpp/lpr/** (новый пакет, miniforge-сторона):
  - readers.py — каталог readers (fast-plate-ocr: MIT, 1.1.0, ONNX
    cct-s-v2-global, RU/KZ/BY/EU, дефолт; paddle: PaddleOCR PP-OCRv6,
    Apache-2.0, RU, «задел»); статус — subprocess anpr-venv
    (scripts/lpr_readers.py --check, кэш 300 c); read_crop —
    subprocess scripts/lpr_crop.py (graceful: файл/venv/пакет
    отсутствуют → статус, crash нет). active_reader(cfg) (lpr.active),
    env_model() (env KPP_LPR_MODEL → карточка).
  - ab.py — A/B: lpr.ab_test (off|0..100), pick_second —
    sha256(нормализованный номер) % 100 < доля (стабильно: один номер
    всегда в A или B; cyr/lat — одна группа).
  - stats.py — LPRStats (thread-safe агрегаты: n, avg latency/conf,
    last; on_main/on_ab).
  - datasets.py — датасет из подтверждённых проездов (in_db=1 + кроп
    из shadow/crops): kpp/datasets/<name>/{crops,dataset.csv} в
    каноническом формате fast-plate-ocr fine-tune
    (image_path,plate_text,plate_region; BY→Belarus, RU/KZ/EU→OTHER);
    экспорт zip (csv + кропы + README с CLI fine-tune); delete/list.
    Секреты/URL-камер в экспорт не попадают.
- **scripts/lpr_snap.py**: --reader (env KPP_LPR_READER / config
  lpr.active): fastplate — p1-путь как был; paddle — _PaddleReader
  (адаптер PlateReader, только публичный API; не установлен →
  fallback fast-plate-ocr + reader_note). **scripts/lpr_crop.py**,
  **scripts/lpr_readers.py** (новые, anpr-venv).
- **KPP_CROSSINGS.SECOND_RESULT** (additive varchar(512), миграция
  try/except как PLATEIMG; InMemory+Firebird add/query) — A/B-результат
  JSON {reader,text,conf,latency_ms,available,match}.
- **shadow**: ShadowMonitor(ab_share, active_reader, lpr_stats) —
  --reader в lpr_snap, latency→LPRStats.on_main, _ab_second на новой
  строке проезда (hash-номера; ошибка A/B не трогает основную строку);
  reload_cfg(sh, lpr=...) — hot; shadow_run.py — wiring +
  ConfigWatcher(lpr).
- **config**: lpr.active ∈ {fastplate,paddle}, lpr.ab_test — валидация
  v2+v3; classify_restart: lpr.* — hot (kpp-shadow перечитывает).
- **UI (LPR-таб, отдельный, 7-я вкладка)**: карточки readers (версия/
  форматы/лицензия/двигатель/статус «установлен|не установлен»,
  «активная», «сделать активной» — без правки ядра, hot,
  restart_required пуст), env KPP_LPR_MODEL в заголовке, A/B (селект
  off/50/100 + «Применить» + отчёт-сравнение: accuracy на
  подтверждённых, conf, latency), live-статистика (shadow), датасеты
  (создание: имя/период/чекпоинт; список; экспорт zip; удаление).
  API: GET /api/lpr, POST /api/lpr/dataset, GET /api/lpr/dataset/
  export?name= (zip), DELETE /api/lpr/dataset?name= (registered ДО
  catch-all /api/{cp}/{kind}).
- **Дока**: .docs/lpr-training.md (датасет, fine-tune CLI fpo,
  установка PaddleOCR, что даёт A/B, границы).
- Тесты: tests/test_lpr_tab.py (18), tests/e2e/test_lpr.py (5);
  обновлены test_settings.py / test_settings_ux.py (7 вкладок).

### Приёмка
- test_product --full GREEN: A+B 290 (unit LPR +18), C e2e 67 (+5),
  D lpr 8, E feed 1 (tests/report-2026-12-06_201718.txt).
- node --check OK. Скрин: .docs/shots/lpr_tab.png (карточки, A/B-отчёт
  100%/50% на подтверждённых, live-статистика, датасет 2026-12-example).
- e2e grep: в export-zip нет rtsp://, паролей, URL-камер, токенов.
- PaddleOCR отсутствует — graceful: UI «не установлен (pip install
  paddleocr…)», A/B read_crop available=false, lpr_snap fallback
  fast-plate-ocr.

### Риски/ограничения
- E feed — нестабилен под нагрузкой полного прогона (3 RED подряд
  «кадры не пришли в WS: 0» → GREEN на повторе; изолированно всегда
  GREEN; эффект был и до 7.5 — report-2026-12-06_191148). Доследовать
  отдельно (тайминги anpr_feed под CPU-нагрузкой), не блокер фазы.
- A/B: latency основного reader'а в отчёте — из live-статистики
  (в строку проезда не пишется) — в отчёте «—», второй — точный.
- main_acc в A/B-отчёте = 100% по построению (номер в строке = чтение
  основного reader'а) — честно показано в UI-подписи.
- Кастомные (дообученные) модели: env KPP_LPR_MODEL + A/B; карточка
  «custom (дата/N/acc)» — не в фазе (задел: CATALOG расширяется).
- anpr-pipeline site-packages не модифицирован; live-сервисы/anpr-feed
  не тронуты; A/B — на dev/e2e (shadow live — включится через
  lpr.ab_test в config + рестарт kpp-shadow при желании).
- kpp/datasets/ — .gitignore (локальный артефакт).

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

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

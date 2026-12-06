# Фазовый план реализации обновления KPP

Дата: 2026-12-06. Основание: `design.md` (решения), `test-strategy.md`
(тесты), `research-analogues.md` (аналоги). Порядок фаз уточнён: тест-
харнес — первым делом (требование: верификация детерминированно, без LLM).
Корневой `PLAN.md` (дорожная карта проекта) НЕ меняется этим планом;
фазы 2–5 ниже — внутри фазы 3/4/5 «План развития» корневой карты
(обновление продукта) и сдвигают её нумерацию локально — согласовать
обозначения с Иваном при запуске фазы 2.

Общее правило приёма каждой фазы: `scripts/test_product.py --quick`
(и слой фазы, если он в `--full`) **GREEN** + критерии фазы + отчёт в
`memory/LOG.md` (у smith-senior). Секреты — только имена; DI4–5/R4–5/
Safe Value — hands-off (гарантировано валидатором).

## ФАЗА 2 — тест-харнес + OSD-маска + KZ/BY + git-страховка (быстрые, низкий риск)

**Статус: done 2026-12-05** (коммиты итерации: 4, фидер активен, маска работает — подтверждено И. 05.12)

### Шаги
1. **Тест-харнес** (первым, до фич):
   - `tests/fakes.py`: FakeModbus, DISimulator, LPRInjector,
     FakeCameraSource (test-strategy.md слой B);
   - `scripts/test_product.py` (`--quick/--full/--lpr/--feed`, табличный
     отчёт, exit code) + обёртка `.sh`;
   - перенос существующих тестов на mark-слои (unit/mock/e2e) без
     изменения логики — базовый GREEN-снимок «до».
2. **OSD-маска в anpr-фидере** (design.md §1):
   - `kpp/osd_mask.py` (чистая функция + параметры);
   - `scripts/anpr_feed.py`: декод→маска→ре-энкод в `mjpeg_frames`
     (только anpr-линия);
   - `lpr_snap.py`: переиспользует `kpp/osd_mask.py` (убрать дубли).
3. **KZ/BY форматы** (design.md §6):
   - `deploy/anpr-format-patch/formats_kz_by.diff` (unified-diff: +KZ
     LLDDDL, +BY DDDDLL в `anpr/postprocess/formats.py`; фиксирует
     текущее состояние venv с RU);
   - `deploy/anpr-format-patch/apply_format_patch.py` (идемпотентный
     apply + self-test импорта); `deploy/anpr-format-patch/README.md`;
   - применить к живому venv `envs/anpr`;
   - `.env`: `ANPR_PLATE_FORMATS=ru,kz,by` (решение по eu-форматам —
     на согласовании Ивана, помечено в design.md §6); рестарт
     anpr-web.service;
   - `kpp/plate.py`: KZ/BY уже есть — только тесты на отсутствие
     конфликтов.
4. **Тесты фазы**: unit (osd_mask, plate KZ/BY), E2E-слой E (feed:
   mock-WS + настоящий feed), слой D (ONNX: синтетика RU/KZ/BY + OSD-кадр).

### Критерии приёмки
- [ ] `scripts/test_product.py --full` — GREEN (слои A–E, кроме live).
- [ ] Live-проверка: после рестарта anpr-feed.service в anpr_view-ленте
      (:8320) нет «подтверждений» из OSD-зон (XO-79-KB / таймкоды)
      в течение ≥ 30 мин наблюдения (кадры с OSD проверяются выборочно
      через mock-E2E + визуальная проверка кропов).
- [ ] `envs/anpr/bin/python -c "...FORMATS..."`: ru, kz, by на месте;
      `apply_format_patch.py` на уже-запатченном venv — «already applied»
      (идемпотентность).
- [ ] Синтетика: A123BC196/AA123A/1234AA → lpr_snap.py → верный
      normalized + conf ≥ 0.8 (снимок вывода в отчёте фазы).
- [ ] CPU фидера: нет отставания (лог feed: кадры идут, очередь не
      переполняется ≥ 1 ч).
- [ ] В site-packages anpr-pipeline изменён ТОЛЬКО formats.py
      (git-страховка: diff в deploy/).

## ФАЗА 3 — меню настроек (полное)

**Статус: done 2026-12-06** (коммит 955f219; config v2 с cameras/checkpoints, hot-reload, бэкап+откат — подтверждено И. 06.12)

### Шаги
1. `kpp/config_schema.py`: валидатор config v2 (design.md §2), включая
   hands-off (DI4–5, R4–5 запрещены), секреты не в ошибках.
2. `scripts/migrate_config.py`: v1→v2 (идемпотентный, бэкап).
3. `kpp/config_reload.py`: watch (mtime, 10 c) → validate → hot-apply
   (engine.reload_cfgs, shadow, feed) / маркировка «нужен рестарт»;
   cfg_reload_error при невалидном.
4. API: `GET/POST /api/config` (маски секретов, write-only),
   `POST /api/config/restart`, `GET /api/config/status`; аудит
   `cfg_change` в KPP_EVENTS.
5. UI: вкладка «Настройки» (6 секций; таблица DI-маппинга; OSD-превью;
   чекбоксы anpr-форматов; кнопки Сохранить/Применить/Перезапустить).
6. Тесты: unit (schema, reload, migrate), e2e (e2e_settings — полная
   матрица: hot-применение, 400 на di_before=4 / relay=4 / пароль в URL,
   маски секретов, рестарт-маркировка).

### Критерии приёмки
- [ ] Каждое hot-значимое изменение (motion_thresh, dedupe_s, max_open_s,
      auto_open, osd_mask, decimate, car_session_gap_s) применяется БЕЗ
      рестарта — проверяется e2e (GET /api/config + поведение сервиса).
- [ ] Рестарт-значимые (modbus host, cameras url, anpr formats, ui port)
      помечены в UI; рестарт — по кнопке с confirm + аудит.
- [ ] Невалидный config (любой из класса ошибок) → 400 + config.json на
      диске НЕ изменился + при внешнем повреждении — алерт
      cfg_reload_error и работа со старым.
- [ ] Секреты: GET /api/config — только маски; логи reload не содержат
      значений (проверка grep'ом по логам).
- [ ] `test_product.py --quick` GREEN; миграция v1→v2 на копии текущего
      config.json (реальный, 0600) — idempotent, значения сохранены.
- [ ] Ручной smoke: смена порога motion через UI → видно в behavior
      shadow (частота снапов меняется) без рестарта.

## ФАЗА 4 — логика проезда по фото-датчикам (DI0–3)

**Статус: done 2026-12-06** (коммит f6e296f; dry-режим, live-статус-кво crossings_source=shadow — подтверждено И. 06.12)

### Шаги
1. `kpp/events.py`: CPCfg + новые флаги (auto_open per-cp, open_on,
   stray_after, second_before, exit_without_entry, entry_no_plate,
   cooldown_s); `engine.reload_cfgs()` (атомарная замена, состояние
   сохраняется).
2. `kpp/main.py` DIPoller: маппинг di→(cp, role) из config, hot-reload,
   count ≤ 4 (DI4–5 не читаются); запись crossing при `di_after`
   (source="di:<cp>", di-снапшот, frame/plateimg из capture).
3. `shadow.crossings_source`: `shadow|di|both` (дефолт `shadow` —
   статус-кво, без дублей).
4. UI: вкладка DI — назначение из config; «Настройки» → «Логика
   проезда» (таблица DI0–3 × чекпоинт × роль × пороги × поведения).
5. Тесты: unit (все флаги), mock-сценарии 1–11 (test-strategy.md слой B),
   e2e (e2e_di_tab, e2e_settings-логика).
6. **Переход в LIVE** (только после чек-листа PLAN.md §4, решение Ивана):
   разводка DI подтверждена на живых датчиках → `crossings_source=di`,
   `dry_run=false`, `auto_open=true` (по cp) — каждый шаг — отдельное
   решение + откат (config-бэкап, один POST назад).

### Критерии приёмки
- [ ] Mock-сценарии GREEN: заезд/выезд/разворот/двойное срабатывание/
      заблокированный датчик (watchdog ≤ max_open_s)/stray/anti-passback/
      cooldown/relay dry vs live (fake).
- [ ] Hands-off: любые попытки в UI/конфиге поставить di=4|5 или
      relay=4|5 → 400 (тесты).
- [ ] `crossings_source=shadow` (дефолт): KPP_CROSSINGS без дублей
      (сравнение source'ов за период до/после включения DI-контуром).
- [ ] Dry-run-режим по умолчанию: при di_poll=true и живых датчиках
      (если уже смонтированы) — шлагбаумы НЕ реагируют (FC5-журнал пуст),
      audit заполняется.
- [ ] (LIVE-часть, отдельно): чек-лист PLAN.md §4 полностью выполнен,
      реальные заезд/выезд на живых датчиках → правильные строки
      KPP_CROSSINGS (source="di:*") и визиты; watchdog-проба на живом.

## ФАЗА 5 — аналитика

**Статус: done 2026-12-06** (analytics.py метрики 1–8, report_builder xlsx/csv/docx/pdf, вкладка «Аналитика» + GET /api/analytics; unit 174 passed, e2e 18 passed; реальный 7-дневный отчёт kpp/reports/)

### Шаги
1. `kpp/analytics.py`: метрики 1–8 (design.md §4) — чистые функции
   (repo→dict), детерминированы.
2. `kpp/report_builder.py`: новые разделы (xlsx-листы Часы/Инциденты/DI/
   Пропуски; docx/pdf-секции; CSV-расширение).
3. UI: вкладка «Аналитика» (фильтры период/cp/in_db; SVG-графики без
   внешних JS; карточки метрик; таблицы топ-номера/неизвестные/
   инциденты/DI; кнопка «Экспорт» xlsx/csv/pdf).
4. API: `GET /api/analytics?...` (агрегаты).
5. Тесты: unit (analytics на синтетике — каждая метрика; report_builder —
   контент файлов), e2e (e2e_analytics + скачивание xlsx + проверка zip/
   листов).

### Критерии приёмки
- [ ] Каждая метрика 1–8 верна на синтетических данных (pytest: точные
      числа на фиксированном seed-наборе).
- [ ] anpr.db в коде аналитики не используется (grep: нет ссылок на
      anpr.db / ANPR_DATABASE_URL в kpp/analytics.py, report_builder.py,
      webui.py-аналитика).
- [ ] Экспорт: xlsx/csv/pdf/docx за 1/7/30 дней строятся, открываются,
      разделы совпадают с вкладкой (сверка 3 случайных чисел UI↔файл).
- [ ] `test_product.py --quick` GREEN; вкладка «Аналитика» рендерится на
      живом dev-сервисе (screenshot в отчёте фазы).
- [ ] Ручной: отчёт за 7 дней реальных данных (KPP_CROSSINGS) — на руках
      у Ивана, цифры сходятся со вкладкой Проезды.

## После (не в scope этой итерации — на согласование)
- «Чёрный список» (Ivideon-аналог), расписание/ночной режим (Autlo-
  «правила движения»), LED-дисплей (Shunjie-аналог), роли UI
  (оператор/админ), 1С/Bitrix24-экспорт (PLAN.md §3), NTP/gbak-бэкапы
  (PLAN.md §3).

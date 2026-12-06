# Тест-стратегия KPP (без LLM)

Дата: 2026-12-06. Назначение: детерминированная верификация продукта
(обновление: OSD-маска, меню настроек, DI-логика, аналитика, форматы KZ/BY)
**без вызовов LLM-модели** (ни в юнит-тестах, ни в E2E). Реальный LPR-
инференс (ONNX, anpr-pipeline) — разрешён как отдельный опциональный слой
(он не LLM), но НЕ требуется для «зелёного» продукта.

Принципы:
1. **Детерминизм**: часы injectable (уже есть `Clock` в `tests/conftest.py`),
   рандом без seed не используем, все «внешнее» (Modbus, DI, LPR, камеры) —
   моки с известным поведением.
2. **Слоистость**: чем ближе к чистому коду — тем быстрее и стабильнее;
   E2E — поверх, но тонким слоем (дымные сценарии UI, не перекрытие unit).
3. **Живые системы не трогаем**: Firebird .55, Modbus .58, камеры,
   anpr-web — вне тестов по умолчанию (mark "live"/"fb" — выключены).
4. **Единая точка запуска**: `scripts/test_product.py` с отчётом
   «что зелёное/красное» (exit code = есть ли красное).

## 1. Слои и содержимое

### Слой A — юнит-тесты чистой логики (pytest, без I/O)
Базовые: `tests/` (уже есть: test_plate, test_events, test_relay_modbus,
test_db, test_passes, test_reports, test_webui, test_shadow,
test_integration_mock). Новые/расширенные:

| Модуль | Файл | Что покрываем |
|---|---|---|
| Нормализация/классификация | `kpp/plate.py` (test_plate.py — расширяем) | RU 8/9/10 символов, **KZ LLDDDL**, **BY DDDDLL**, EU-префиксы, OTHER/UNKNOWN, кириллица→латиница; **нет конфликтов KZ/BY с RU** (6 vs 8..10 символов) |
| OSD-маска (новое) | `kpp/osd_mask.py` (test_osd_mask.py) | `mask_osd` на синтетическом кадре: зоны TL/BR → 0, остальное нетронуто; пропорции масштабируются (640×360 vs 1280×720); вход не мутируется; `enabled=false` → идентичность |
| Движок (расширение) | `kpp/events.py` (test_events.py — расширяем) | ВСЕ переходы + новые флаги CPCfg: `auto_open` per-cp, `open_on=manual` (auto не открывает даже для whitelist), `stray_after=alarm|log`, `second_before=alarm`, `exit_without_entry=alarm`, `entry_no_plate=alarm`, `cooldown_s` (edge в cooldown-окне игнорируется), watchdog/capture_ttl — как сейчас; запись crossing при `di_after` (source="di:<cp>") |
| Config-валидатор (новое) | `kpp/config_schema.py` (test_config_schema.py) | валидный config v2 → ok; каждый класс ошибок: типы, диапазоны, **DI4/5 запрещены**, **R4/5 запрещены**, не-уникальные di/relays, пароль в RTSP-URL → error, неизвестный anpr-format → error, ui.pass < 8 → error; секреты НЕ попадают в текст ошибок (только имена ключей) |
| Аналитика (новое) | `kpp/analytics.py` (test_analytics.py) | все метрики (§4 design) на **синтетических данных** в InMemoryRepo: потоки по часам/дням, known/unknown, топ-N, conf-бины, длительность (медиана/buckets), пропуски (выдано/активны/использованы), инциденты по видам, DI-замыкания; пустые периоды → нули без делений на 0 |
| Отчёты (расширение) | `kpp/report_builder.py` (test_reports.py — расширяем) | новые разделы xlsx (Часы/Инциденты/DI/Пропуски), CSV-поля, docx/pdf строятся, данные совпадают с analytics |
| Reload (новое) | `kpp/config_reload.py` (test_config_reload.py) | mtime-изменение → валидный reload; невалидный → старые значения + cfg_reload_error; atomic write (нет «половинчатых» конфигов) |
| Relay/modbus (как есть) | test_relay_modbus.py | FC5-кадры, dry-run, whitelist {0..3}, pulse OFF-fail, defensive-декод (живой формат .58) |
| Fakes (новые) | `tests/fakes.py` | FakeModbus, DISimulator, DI-инжектор — см. слой B (само покрытие: контракт) |

### Слой B — интеграция с моками (in-process, без сети)
Файл `tests/fakes.py` (новые заглушки поверх существующих из conftest):
- **FakeModbus** — та же интерфейс, что `ModbusDevice`
  (`read_bits(fc, addr, count)`, `write_coil(addr, on)`): in-memory
  биты DI0..7 + журнал coil-команд. DI-биты меняет DISimulator.
- **DISimulator** — сценарные сгенераторы edge'ов на FakeClock:
  `enter_before(t)`, `enter_after(t)`, `exit_before(t)`, `exit_after(t)`,
  `double(t, gap)`, `stuck_before(t)` (не отпускает/не приходит after),
  `stray_after(t)`. Записывает события → `repo.add_di_event`.
- **LPRInjector** — оборачивает существующий `MockRecognizer`
  (`kpp/plate.py`): очередь `PlateResult` (в т.ч. `usable=False` —
  «недочит»), привязка к capture-окну движка.
- **FakeCameraSource** — `FrameSource.latest()` → детерминированные JPEG
  (PIL: «камера» с номером; кадр «с OSD» — таймкод TL + «Camera 01» BR).

Сценарии (каждый = отдельный test, FakeClock + InMemoryRepo + engine):
1. `scenario_full_entry_di` — before → capture(LPRInjector) → auto_open
   (whitelist) → after → close; проверки: visit открыт/закрыт,
   crossing записан (source="di:entry", di=[0,1]), relay-команды
   (FakeModbus: R1 pulse), audit-события.
2. `scenario_full_exit_di` — перед/после выезда, close_visit,
   crossing "di:exit", orphan-ветка (без въезда) → alarm по флагу.
3. `scenario_dedupe` — двойной edge за < dedupe_s → один проезд.
4. `scenario_watchdog` — after не пришёл → auto-close ≤ max_open_s +
   alarm + crossing не записан (проход не подтверждён).
5. `scenario_second_before` — edge «перед» при открытом → поведение по
   флагу (ignore/alarm), повторного open нет.
6. `scenario_stray_after` — after при закрытом → по флагу.
7. `scenario_no_plate` — датчик сработал, LPRInjector → None →
   `entry_no_plate` (log/alarm), шлагбаум НЕ открылся (fail-closed).
8. `scenario_cooldown` — команды в cooldown-окне игнорируются.
9. `scenario_relay_live_vs_dry` — dry_run: coil-журнал FakeModbus пуст
   (только audit); LIVE (dry_run=false): pulse ON→OFF на нужных колах.
10. `scenario_config_hot_reload` — изменение max_open_s/dedupe_s в
    «конфиге» (dict) → engine.reload_cfgs → новое поведение без сброса
    состояний; невалидный → отклонён.
11. `scenario_crossings_source` — `shadow|di|both`: кто пишет строки
    KPP_CROSSINGS (в in-memory repo — проверка source'ов и отсутствия
    дублей).

### Слой C — E2E UI (headless, Playwright — уже на машине)
`tests/e2e/` (pytest-playwright или raw playwright в pytest):
- Запуск: настоящий сервис через `kpp.main.build()` (ASGI в
  TestClient-режиме НЕ подходит для MJPEG/потоков — поднимаем
  uvicorn на локальном порту 127.0.0.1) с dev-конфигурацией:
  InMemoryRepo (или dev_cars), MockSource камеры, `dry_run: true`,
  `dev_cams: true`, FakeModbus (DI read-only) — **ни одна живая система
  не включена**.
- Сценарии (каждый: open page → assert → act → assert):
  1. `e2e_auth` — без basic → 401; с кредо из dev-конфига → 200.
  2. `e2e_tabs` — все 6 вкладок рендерятся (Камеры/База/Проезды/DI/
     Настройки/Аналитика), нет JS-ошибок (page.on('pageerror')).
  3. `e2e_manual_open_close` — кнопка «Открыть въезд» → состояние
     `open` (poll /api/state), «Закрыть» → idle; dry-run-бейдж виден.
  4. `e2e_pass_form` — форма пропуска: валидный → pass_no `KPP-YYYY-NNNN`,
     карточка PNG (content-type image/png, > 1 KB); пустой номер → ошибка.
  5. `e2e_cars_crud` — добавить/изменить/удалить машину в «База».
  6. `e2e_di_tab` — DI-таблица: лампочки, состояния (FakeModbus),
     назначение из config, история.
  7. `e2e_settings` — GET /api/config: секреты маски; смена порога
     (motion_thresh) → 200, значение применяется (hot, GET возвращает
     новое); невалидное (di_before=4) → **400**, config не изменился;
     смена ui.pass → GET маскирует; рестарт-секция помечена.
  8. `e2e_analytics` — вкладка «Аналитика»: карточки/графики рендерятся
     на синтетических данных (seed'ятся в InMemoryRepo до запуска);
     «Экспорт xlsx» → скачан файл, unzip-проверка (это zip), листы
     ожидаются.
  9. `e2e_crossings_tab` — «Проезды»: строки с кропами (plateimg →
     /media), метка «недочит» на conf<0.6/неру-формате.
- Данные: фикстура seed (детерминированные проезды/события/visits с
  фиксированными ts относительно старта — стабильные assert'ы).

### Слой D — LPR (ONNX, mark "lpr", опционально, НЕ LLM)
`tests/test_lpr.py` (mark lpr; `envs/anpr/bin/python`):
1. **Синтетические таблички** (PIL-рендер: белый/синий фон, рамка,
   шрифт DejaVu, текст): `A123BC196` (RU), `AA123A` (KZ), `1234AA` (BY)
   → `scripts/lpr_snap.py` (настоящий ONNX-инференс) → ожидаемый
   normalized plate (через `kpp.plate.normalize_plate`) + conf ≥ 0.8 +
   country-класс (RU/KZ/BY) — проверяет весь путь: детект → OCR →
   **postprocess-форматы KZ/BY** (патч §6 design).
2. **OSD-кадр**: кадр 1280×720 с таймкодом TL и «Camera 01» BR (+
   «реальная» табличка в центре) → `mask_osd` → lpr_snap → кандидатов из
   OSD-зон нет (нет 8-символьных pt-подобных прочтений из TL/BR).
3. **Стабильность**: повторный прогон того же кадра → тот же результат
   (ONNX детерминирован).
Требования: venv `envs/anpr` установлен + патч форматов применён
(иначе 404-подобный fail с понятной причиной — apply script).
Время: ~10–30 c (CPU) — не входит в «quick».

### Слой E — feed E2E (mark "feed", опционально)
`tests/test_feed.py`:
- Mock-MJPEG-сервер (FastAPI/uvicorn на 127.0.0.1: случайный порт) →
  кадры с OSD; Mock-WS-сервер (websockets на 127.0.0.1) → пишет
  полученные кадры в tmp-файлы + шлёт событие-«детект» (JSON).
- Запуск: настоящий `scripts/anpr_feed.py` (config: ws/view/kpp_cam_urls
  → моки; key из tmp-файла).
- Assert: N отправленных кадров → все замазаны в OSD-зонах (cv2: среднее
  пикселей в зонах < 5); событие-«детект» доставлено на mock /ingest
  (пост) с `cam`/`ts`.
- Время: ~10 c. Не в «quick».

## 2. Единая точка запуска

`scripts/test_product.py` (фаза 2 создаёт; сейчас — дизайн):
```
usage: scripts/test_product.py [--quick] [--full] [--lpr] [--feed]
                               [--keep-artifacts] [--report DIR]
```
- `--quick` (дефолт): слои A + B + C (pytest mark'и: unit, mock, e2e) —
  без ONNX, без живых систем. Цель: < 3–5 мин.
- `--full` = quick + `--lpr` + `--feed`.
- Запуск: pytest (корневой venv `miniforge python3.14`, как сейчас
  `python3.14 -m pytest tests/ -q`) с mark-фильтрами; слой C/D/E —
  отдельными вызовами pytest с нужными mark'ами (D — под `envs/anpr/bin/python`,
  если ONNX-окружение отличается; фолбэк — под miniforge с cv2/onnxruntime,
  если пакет там).
- **Отчёт** (stdout + `tests/report-<ts>.txt`):
  ```
  Слой                    Результат   Пройдено/Провалено/Скид  Время
  A unit                  GREEN       148/0/0                  12s
  B mock-интеграция       GREEN       34/0/0                   4s
  C e2e UI (playwright)   RED         8/1/0                    95s   <- e2e_settings
  D lpr (ONNX)            SKIPPED     — (нет --lpr)
  E feed                  SKIPPED     — (нет --feed)
  ИТОГ: RED (1) — e2e_settings: ...
  ```
- Exit code: 0 = только GREEN/SKIPPED; 1 = есть RED (признак для CI/руки).
- Ошибки: для каждого RED — tail трейса (последние ~15 строк) в отчёт.
- Artifacts: screenshots E2E-провалов, xlsx экспорта, кадры D — в
  `tests/artifacts/<ts>/` (`--keep-artifacts` оставляет всегда).

Обёртка `scripts/test_product.sh` (опц.) — `exec $MINIFORGE python3.14
scripts/test_product.py "$@"` для удобства из крона/руки.

## 3. Что НЕ покрывается (ограничения)
- Живые Modbus .58 / Firebird .55 / камеры — вне автотестов (mark "live"
  существует, но по умолчанию выключен: не трогаем production; живые
  прогоны — чек-лист PLAN.md §4, вручную, после фазы 4).
- ONNX-инференс в quick-прогоне — нет (CPU-время; он в `--lpr`).
- LLM — **нигде** (требование заказчика): mock LPR в A–C, ONNX (не LLM) —
  только D.
- UI-рендер «красоты» — не оцениваем; проверяем структуру/данные/ошибки.

## 4. Соответствие фазам (см. plan.md)
- Фаза 2: слой A (plate KZ/BY, osd_mask, config-валидатор — базовый),
  B (fakes + сценарии 1–9), C (существующие e2e-сценарии 1–3,6 + новые
  после вкладки), D (после патча форматов), E (после маски в фиде);
  **`scripts/test_product.py` создаётся в фазе 2 первым** (тест-харнес
  до фич).
- Фаза 3: A (config_schema, config_reload), C (e2e_settings, e2e_auth —
  полная матрица настроек).
- Фаза 4: A (events — новые флаги), B (сценарии 10–11 + cooldown),
  C (e2e_di_tab — маппинг).
- Фаза 5: A (analytics, report_builder), C (e2e_analytics, экспорт).
Критерий «фаза сделана» = её тестовый пакет GREEN в `scripts/test_product.py`.

# kpp — автоматизированный КПП (шлагбаумы)

Управление шлагбаумами на одном контроллере ICP DAS ET-7060 (.58): фото-датчики
DI0–3 (въезд/выезд × перед/после), реле R0–3 (открыть/закрыть), камеры Hikvision
.60/.64, база номеров в Firebird (.55), AI-распознавание номеров (RU + СНГ + иностр.),
управленческие отчёты (docx/pdf).

**Полный план развития, фазы, идеи и безопасность: [PLAN.md](PLAN.md).**

## Структура

```
kpp/            — пакет сервиса
  config.py     — настройки (чекпоинты, реле, DI, таймауты)
  plate.py      — нормализация/классификация номеров, PlateResult, распознаватели
  db.py         — репозиторий: Car/Visit/Event; InMemoryRepo (тесты) + FirebirdRepo (.55)
  events.py     — движок событий (чистая логика, injectable-часы; юнит-тесты)
  modbus.py     — Modbus TCP для .58 (read bits, FC5 write coil; defensive-декод)
  relay.py      — DryRunWriter (default) / ModbusCoilWriter (LIVE)
  cameras.py    — RTSP-grabber (latest JPEG) / MockFrameSource
  reports.py    — управленческий отчёт: build_report → docx / pdf
  webui.py      — FastAPI: UI (камеры+рамка номера, ручные кнопки, статус, проезды)
  main.py       — сборка и запуск сервиса
scripts/
  import_db.py  — импорт номеров из LegacyDB.CARS в KPP_CARS (idempotent)
  report.py     — генерация отчёта за N дней (docx+pdf)
tests/          — pytest: plate, db, events, relay, reports, webui
deploy/kpp.service — systemd user-юнит (jarvis)
config.example.json
```

## Быстрый старт

Установка на чистую машину (Ubuntu 22.04+/24.04): `./install.sh` → web-wizard
на 127.0.0.1:8780 → работает (dry). Полная дока: [**.docs/install.md**](.docs/install.md)
(системd, бэкап/перенос, оффлайн, CLI `kpp init/backup/restore`).

```bash
/home/ivan/.miniforge/bin/python3.14 -m pytest tests/ -q        # юнит-тесты
cp config.example.json config.json                              # отредактировать
/home/ivan/.miniforge/bin/python3.14 -m kpp.main                # dev-запуск (UI :8780, dry-run)
/home/ivan/.miniforge/bin/python3.14 scripts/import_db.py       # импорт базы номеров в .55
/home/ivan/.miniforge/bin/python3.14 scripts/report.py 7        # отчёт за 7 дней → reports/
```

Запуск как сервис: `sudo ./install.sh --systemd --user kpp`
(шаблоны `deploy/systemd/*.service`; dev-сервер jarvis — как shlagbaum-monitor).

## Режимы

- `dry_run: true` (по умолчанию) — команды реле только в аудит-лог, в Modbus не пишутся.
- `auto_open: false` (по умолчанию) — шлагбаум открывается только ручной командой
  (фаза 1). Авто-открытие по номеру — фаза 4 (LIVE).
- `recognizer: "mock"` — детерминированный распознаватель (очередь) для dev/тестов.

## Безопасность

См. PLAN.md §4. Ключевое: dry-run по умолчанию, fail-closed (нет решения — нет
открытия), watchdog, аудит всех команд в KPP_EVENTS, UI-аутентификация,
Креды — только в config (0600), в git не попадают.

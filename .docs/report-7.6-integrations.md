# ФАЗА 7.6 — интеграции: отчёт (2026-12-06)

**Статус: СДЕЛАНО.** `test_product --full` GREEN x2 (221828, 221954: 303 unit/mock +
71 e2e + 8 lpr + 1 feed). Коммиты: f1cc3dd (feed-fix), 35d08bf (webhook-out),
840b69d (tg+ui), 4f854ea (e2e+fixes).

## 1. E-feed flaky — ДИАГНОЗ И ФИКС (f1cc3dd)

Два независимых дефекта (оба подтверждались: report-201518):
1. **`scripts/anpr_feed.py` `feed_cam` не ретраил.** После первой смерти
   MJPEG-читателя цикл выходил `break` → feed умирал окончательно
   (в live: рестарт камеры/mediamtx = смерть сервиса). Фикс: цикл
   reconnect (backoff), `CancelledError` — propagation.
2. **Race в тесте**: под нагрузкой полного прогона feed коннектится до
   bind mock-MJPEG → `ConnectionRefusedError(111)` → 0 кадров → RED.
   Фикс: `tests/test_feed.py _wait_port` — детерминированный старт моков.
После фикса: full GREEN x2 без повторов; слой E детерминирован.

## 2. Что сделано

| # | Кусок | Где |
|---|---|---|
| 1 | Шина событий: `repo.event_listener` → `WebhookDispatcher` (очередь+worker; HMAC-SHA256 `X-KPP-Signature` per-webhook; retry 3x backoff 0.5/1/2; дедж 30 c; burst 10/s; timeout 5 c; статусы ok_n/fail_n/last_error; test_event) | `kpp/webhooks.py` (новый), `kpp/db.py` (hook + изоляция) |
| 2 | Config `integrations` (webhooks[]/telegram/bitrix24/onec), hot без рестарта; **секреты в конфиге — ошибка валидатора «только в vault»** | `kpp/config_schema.py`, `kpp/config_v3.py`, `classify_restart` |
| 3 | UI «Интеграции» (Настройки, секция 7): список/add/edit/delete, чекбоксы категорий, secret write-only (prompt→vault), «тестовое событие», статус-карточки, Telegram-блок, заглушки Bitrix24/1C | `kpp/webui.py` (API: /api/integrations*, /api/visits/close) |
| 4 | Плагин `tg-notifier` (manifest kind=notifier; прямой Telegram Bot API stdlib urllib; токен vault `tg:bot_token`; 401→human-статус; TELEGRAM_API mock-точка) | `plugins/tg-notifier/`, `kpp/drivers.py` (discover: kind=notifier) |
| 5 | Orphan/in-progress close: UI-кнопка «Закрыть» (confirm) + POST /api/visits/close + `force_close_visit` (open И orphan) + аудит `visit_closed_manual` | `kpp/db.py`, `kpp/webui.py`, Аналитика→Визиты |
| 6 | Задел Bitrix24/1C: config-заглушки + дока c готовым примером приёмника (HMAC-верификация) | `.docs/integrations.md` |
| 7 | Тесты: unit 13 (`tests/test_webhooks.py`: HMAC-векторы, retry 3x, dedup, burst, categories, notifiers-изоляция, tg-mock) + e2e 4 (`tests/e2e/test_integrations.py`: vault-сервер, HMAC-верификация на приёмнике, retry, dedup, hot-смена url, UI-секция, tg-mock 401, orphan-close API+UI) | tests/ |

Секреты: только vault 0600; в UI/API/логах/конфиге — маски/has_secret.

## 3. Найденные попутно (починено)
- `webhooks.notify`: `events: []` (=все категории) не матчил ничего — фикс.
- Worker-поток умирал при исключении в cfg/vault-getter — изоляция.
- E2E `test_creds_ui_writeonly`: module-сервер test_settings_ux поднимался
  без `KPP_VAULT=off` (только session-сервер конftest ставил) → standalone-прогон
  файла: vault ON, креды в vault, legacy-файл не пишется → RED. Фикс:
  module-фикстуры — тоже legacy-режим (как session-сервер, по комментарию
  ФАЗЫ VAULT).
- Локатор `#tab4 button:has-text("Сохранить")` (strict mode) — 4 файла:
  `button.open` (новые кнопки «+ Сохранить»/«сохранить» в Интеграциях).
- clickthrough: 1..6 → 1..7.

## 4. Статус плана (design §8)
- 7.1–7.5: ✅. **7.6: ✅ (этот отчёт)**.
- Осталось: **7.7 packaging** (деплой-бандл/системные юниты/апдейты),
  **live-шаг 7.1d** (live-включение webhooks, живая проверка hikvision-камер
  .60/.64 — read-only), ФАЗА 7.8 (плагинная архитектура камер — queued).
- Бэклог (из 7.6): durable-очередь webhooks (сейчас память, при рестарте
  недоставленное теряется — лог+статус), полные адаптеры Bitrix24/1C.

## 5. Риски
- Webhooks в памяти: потеря при рестарте между событием и доставкой
  (небольшое окно; статус-карточка показывает fail_n).
- tg-notifier: один отчётный статус на все события (последний); история
  доставок TG не ведётся (только ок_n/fail_n).
- Live: webhook-приёмники (Bitrix24/1C) ещё не настроены — live-включение
  только после проверки приёмника (замок 7.1d).

# Интеграции (ФАЗА 7.6): webhooks out, Telegram, внешние системы

Шина событий продукта (проезд, инцидент, overstay, откр./закрыт.,
смена конфигурации) → outbound-доставка. Секреты — только vault.

## 1. Шина событий

`kpp/db.py`: `add_event(kind, cp, actor, plate, detail)` вызывает
`repo.event_listener(kind, cp, plate, detail, actor)`, если он выставлен
(main.build → `app.state.app.webhooks.notify`). Ошибка listener'а НЕ
роняет запись события (изоляция).

Категории (`kpp/webhooks.py`, `EVENT_CATEGORIES`):

| категория  | kinds |
|---|---|
| crossing   | passed_entry, passed_exit |
| incident   | alarm, stray_after, orphan_exit, exit_without_entry, rejected, repeat_entry_replaced, no_plate |
| overstay   | overstay |
| gate       | manual_open, manual_close, auto_open |
| config     | cfg_change, cfg_reload, cfg_restart |

## 2. Webhooks out

Config (v2/v3, hot — без рестарта):

```json
"integrations": {
  "webhooks": [
    {"name": "bitrix24",
     "url": "https://rest.bitrix24.com/.../hook",
     "events": ["crossing", "overstay"]}
  ],
  "telegram": {"enabled": false, "chat_id": "123456789"},
  "bitrix24": {"enabled": false},
  "onec": {"enabled": false}
}
```

- `events: []` (пусто) = все категории.
- **Секрет — не в конфиге**: поле `secret` валидатором отклоняется
  («только в vault»). Из UI — write-only: значение пишется в vault
  `webhook:<name>:secret`, дальше нигде не показывается
  (GET /api/integrations — `has_secret: true|false`).

### Payload

```json
{
  "ts": 1796592000.123,
  "event": "passed_entry",
  "site": "<site.id>",
  "payload": {"cp": "entry", "plate": "A123BB196",
              "detail": "", "actor": "auto"}
}
```

### Подпись (HMAC-SHA256)

Заголовок `X-KPP-Signature` = hex(hmac_sha256(secret, body_utf8)).
Без секрета (vault off / secret не задан) — заголовок не ставится.
Верификация на приёмнике (Python):

```python
import hmac, hashlib
sig = req.headers.get("X-KPP-Signature")
assert hmac.compare_digest(sig,
    hmac.new(SECRET.encode(), req.body, hashlib.sha256).hexdigest())
```

### Delivery

- очередь в памяти + worker-поток (notify() — O(1), не блокирует UI);
- retry 3x (backoff 0.5/1/2 c) на 5xx/429/сеть; 4xx — без retry;
- дедж-окно 30 c: то же событие (webhook+kind+cp+plate+detail) —
  одна доставка;
- rate-защита: burst 10/сек (общий для dispatcher), лишнее —
  `rate_limited_n` в статусе;
- HTTP timeout 5 c.

### Статусы (UI-карточка)

GET /api/integrations → per-webhook: `ok_n, fail_n, rate_limited_n,
last_ts, last_ok, last_status, last_error` (human-строка ошибки).

### API

| метод | путь | body |
|---|---|---|
| GET | /api/integrations | — |
| POST | /api/integrations/webhook | `{name, url, events[], secret?}` (secret → vault; пусто = не менять) |
| DELETE | /api/integrations/webhook?name= | — (секрет удаляется из vault) |
| POST | /api/integrations/test | `{name}` — sample-событие (event=test) |
| POST | /api/integrations/tg-token | `{token}` → vault `tg:bot_token` (write-only) |

## 3. Telegram (плагин tg-notifier)

`plugins/tg-notifier/` — плагин-уведомитель (manifest `kind: notifier`,
`notifier: tg-notifier`). Прямой Telegram Bot API (stdlib urllib,
без зависимостей):

- токен: vault `tg:bot_token` (UI: поле write-only, формат 123456:ABC);
- `integrations.telegram: {enabled, chat_id}` — в конфиге;
- каждое событие → `sendMessage` (текст: `KPP: <event> · <cp> · <plate> — detail`);
- ошибки — human-статус в UI-карточке (401 → «токен недействителен»,
  нет чата → «чат не найден», сеть → «Telegram недоступен»).

## 4. Внешние системы (задел, без кода адаптеров)

- **Bitrix24**: создайте webhook «bitrix24» с URL REST-эндпоинта.
  Готовый пример приёмника:

```python
# приёмник (например, small-фастапп): валидирует подпись, кладёт в БД
from fastapi import FastAPI, Request
import hmac, hashlib, json
app = FastAPI()
SECRET = b"из vault (webhook:bitrix24:secret)"

@app.post("/hook")
async def hook(req: Request):
    body = await req.body()
    sig = req.headers.get("X-KPP-Signature", "")
    if not hmac.compare_digest(sig,
                               hmac.new(SECRET, body, hashlib.sha256).hexdigest()):
        return {"ok": False, "err": "bad signature"}
    ev = json.loads(body)
    if ev["event"] in ("passed_entry", "passed_exit"):
        # → rest.bitrix24.com/.../crm.lead.add  (номер, cp, ts)
        pass
    return {"ok": True}
```

- **1C**: POST в HTTP-сервис 1C (REST-сервис «Интеграция с KPP»);
  payload тот же; обработка — по событию `event` + `payload.plate`.

Полные адаптеры (CRM-синхронизация, 1C-обмен) — в бэклог.

## 5. Ручное закрытие визита (orphan/in-progress)

Аналитика → Визиты: для строк «на территории» / «брак» — кнопка
«Закрыть» (confirm) → POST /api/visits/close `{plate, confirm: true}`
→ `force_close_visit` (status→closed, exit_ts=сейчас, exit_cp=manual)
+ аудит `visit_closed_manual`.

## 6. Границы

- live-включение webhooks — на 7.1d (dev-e2e — mock-приёмник);
- vault off (KPP_VAULT=off) — webhooks работают без подписи,
  секреты/tg-token не принимаются (human-ошибка);
- retry/очередь в памяти: при рестарте недоставленное теряется
  (лог + статус-карточка фиксирует); durable-очередь — в бэклог.

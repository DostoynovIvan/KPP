# design-settings-ux.md — ФАЗА 6: реворк вкладки «Настройки» + ONVIF + живые контролы

Заказчик «пощупал» вкладку и вернул 8 точек фидбека (все обязательны).
Проект: КПП (Тихорецкая 12), рабочка `/home/ivan/.openclaw/workspace/kpp`.

## 0. Принципы
- Один столбец, секции в порядке использования: **1) Камеры (креды + ONVIF),
  2) Логика проезда, 3) ANPR, 4) Тень/распознавание (kpp-shadow),
  5) Modbus, 6) Безопасность/сервисы.**
- Под каждым полем — человеческая подпись: *что управляет → эффект →
  hot/рестарт → единицы*. Жаргон (CPCfg, open_on, stray_after) — только в
  tooltip.
- **Ноль мёртвых контролов**: каждое поле имеет реальный эффект
  (запись на диск / hot-apply / маркировка рестарта) либо убрано с пометкой.
- Hands-off сохранён: DI4–5/R4–5 валидатором, anpr-feed из рестарта,
  чужие таблицы, anpr-venv.

## 1. Камеры (секция 1)
По каждой камере (entry/exit):
- **Источник**: rtsp | http | **onvif** (новый). onvif = RTSP-URI, полученный
  из ONVIF-профиля камеры, далее обычный pull RTSP. В UI помечается
  «URL из ONVIF».
- **URL**: при смене источника — подсказка у поля («Для HTTP введите
  http://host/path (MJPEG); для RTSP — rtsp://…; для ONVIF — добавьте
  камеру из поиска ниже»).
- **Креды RTSP per-камера**: поля «логин» / «пароль». Пароль write-only
  (маска, пусто = не менять). Хранение — `rtsp-creds.txt` (0600, gitignore)
  нового формата, назад-совместимого:
  ```
  entry user1:pass1     # строка с префиксом «имя_камеры»
  exit user2:pass2
  ```
  Одна строка без префикса (`user:pass`) = дефолт для обеих (текущий файл).
  Инъекция in-process при старте (main.py, shadow_run.py) — как раньше,
  но per-камера. Значения НИКОГДА: config.json / URL / команды / ошибки /
  логи (тесты: grep по ответам API + журналу).
- **ONVIF**: кнопка «Найти камеры ONVIF» (WS-Discovery, список IP/vendor/model),
  «Добавить камеру из ONVIF» (GetCapabilities → GetProfiles → GetStreamUri →
  заполнить url+source=onvif, сохранить config), панель возможностей
  (PTZ/пресеты/snapshot/image) — кнопки только для реальных возможностей,
  все write-операции только явным нажатием.
- Валидация человекочитаемая: `«Источник выбран «HTTP», а URL начинается с
  rtsp://. Для HTTP введите адрес вида http://host/path (MJPEG) или верните
  источник RTSP»`.

## 2. Логика проезда (секция 2)
Пересборка: по каждому чекпоинту карточка «Въезд»/«Выезд»:
- SVG-схема: камера → датчик перед → шлагбаум → датчик после.
- «Датчик перед шлагбаумом» (DI0–3), «Датчик после шлагбаума» (DI0–3),
- «Когда машина пересекла линию: только записать / записать и открыть
  шлагбаум» (open_on=plate / manual + auto_open),
- «Машина не доехала (датчик после не сработал): уведомить / только в
  журнал / игнорировать» (stray_after=alarm/log/ignore),
- «Интервал повторных срабатываний, с» (cooldown_s).
Enum-значения events.py БЕЗ изменений — только человеческие подписи в UI.
Остальные поля чекпоинта (реле, max_open_s, dedupe_s, capture_ttl_s,
second_before, exit_without_entry, entry_no_plate) — ниже в той же карточке,
тоже с подписями.

## 3. ANPR (секция 3) — все контролы живые
- **Форматы (ru/kz/by/…)**: изменение → запись строки `ANPR_PLATE_FORMATS`
  в `.env` (cwd anpr-web = корень репо) + маркировка «нужен рестарт
  anpr-web». Кнопка «Перезапустить anpr-web» (confirm + аудит
  cfg_restart; **anpr-feed не трогается** — подхватит сам).
- **Порог детектора** (0..1): запись `ANPR_DETECTOR_CONF_THRESHOLD` в `.env`.
  LPR-снапшоты (kpp-shadow → scripts/lpr_snap.py) подхватят со следующего
  кадра (Settings читает .env на каждом запуске); pipeline anpr-web — после
  его рестарта. Маркировка: «применится со следующего снапшота; anpr-web —
  после рестарта».
- **decimate (1 из N)**: feed перечитывает config.json — hot (оставлено).
- **ws_url / view_url**: мёртвые (никто не читает) — **убраны** из UI,
  ключи в config сохранены (forward-compat), пометка в подписи секции.

## 4. Тень / Modbus / Безопасность (секции 4–6)
Без изменения эффектов (shadow — hot-перечитка; modbus — рестарт
kpp-shadow; ui/repo/dry_run/dev_cams — рестарт kpp). Добавлены человеческие
подписи под каждым полем.

## 5. ONVIF-клиент
Решение (зафиксировано): `onvif==0.2.0` (MIT) тянет недекларированные
suds/suds-passworddigest — последний не собирается на py3.14; `pyonvif` —
GPL (нарушает требование MIT/Apache). Поэтому — **свой stdlib-only
SOAP/WS-Discovery клиент `kpp/onvif.py`**; в requirements.txt ничего не
добавлено. Read-only на живых .60/.64: discovery + profiles + GetStreamUri
+ GetCapabilities + GetPresets. PTZ/snapshot — только mock-ONVIF в e2e;
на живых камерах write не выполнялось (отметка в отчёте). Секреты: пароль
не попадает в сообщения исключений (только IP/тип).

## 6. API (новые)
- `GET  /api/config` — + `creds: {cam: {user, pass: MASK}}` (из файла, не
  config.json).
- `POST /api/creds {cam, user, pass}` — pass пусто = не менять; запись
  rtsp-creds.txt (0600, бэкап .bak-ts), аудит cfg_change (только имя ключа),
  ответ restart_required: kpp.service + kpp-shadow.service.
- `POST /api/onvif/discover {timeout_s?}` — список {ip, vendor, model}.
- `POST /api/onvif/capabilities {ip, port=80}` — GetCapabilities/GetServices.
- `POST /api/onvif/profiles {ip, port=80}` — профили {token, name, has_ptz}.
- `POST /api/onvif/add {ip, port, profile_token, cam}` — GetStreamUri →
  cameras.cam.{url (без кредов), source=onvif, onvif_profile, onvif_ip,
  onvif_port} → save (тот же путь, что POST /api/config) + ответ
  restart_required; креды из URI — в rtsp-creds.txt (не в config/URL).
- `POST /api/onvif/ptz {cam, action: goto_preset|home, preset_token}` —
  только явное нажатие; e2e на mock; аудит onvif_ptz (без значений).
- `GET  /api/onvif/snapshot?cam=...` — GetSnapshotUri → проксирование JPEG
  (read-only).
- `POST /api/config/restart` — ALLOWED_RESTART_UNITS += anpr-web.service
  (feed исключён, как раньше).

## 7. Тесты (новые слои test_product: settings-ux, creds, onvif-mock)
- `tests/test_creds.py`: parse/write rtsp-creds.txt (back-compat, 0600,
  per-cam fallback, без значений в строках ошибок).
- `tests/fakes.py`: `MockOnvifServer` (UDP WS-Discovery probe-match +
  HTTP SOAP: GetCapabilities, GetServices, GetProfiles, GetStreamUri,
  GetPTZConfigurations, GetPresets, GotoPreset, GetSnapshotUri) — записи
  входящих писем для e2e.
- `tests/e2e/test_settings_ux.py`: **матрица** — каждое поле tab4:
  значение → Сохранить → проверка (диск/hot/restart-маркировка) → откат;
  click-through всех 6 вкладок (pageerrors=0); human-ошибки валидации
  (source/http/rtsp, пароль в URL без секрета в сообщении); подсказка
  #urlhint-<cam> при смене source; креды write-only (поле пустое после
  сохранения, секрет нигде в API).
- `node --check` — строго по **Python-evaluated** HTML (из `kpp.webui.HTML`),
  а не по сырому .py: Python-eval съедает уровень backslash'ов в JS-строках
  (все `\'` и `\n` в динамически собираемом JS удвоены).
- `tests/e2e/test_onvif.py`: mock-сервер: discover → IP в списке; add →
  config.json (source=onvif, url из mock, onvif_profile); PTZ → mock получил
  GotoPreset; capabilities → только реальные кнопки.
- `tests/e2e/test_anpr_env.py`: formats → .env строка + restart-марка
  anpr-web; anpr-web в allowed-restart, feed — нет; det-threshold → .env.

## 8. Приёмка
e2e-матрица GREEN; node --check; 6 вкладок живые; test_product.py --full
GREEN; screenshot'ы всех секций + логика проезда в .docs/shots/; live:
ONVIF-discovery находит .60/.64, RTSP-URL из ONVIF совпадает с рабочим,
cred-смена (на то же значение) через UI → rtsp-creds.txt обновлён,
feed/shadow работают (журнал). PTZ/image на живых камерах НЕ делалось.

## 9. Live-результаты (06.12.2026)
- **ONVIF на .60/.64: камеры НЕ отдают ONVIF.** Проверено read-only:
  UDP 3702 (WS-Discovery) закрыт на обеих; SOAP-эндпоинты /onvif/device_service,
  /onvif/device на :80 — таймаут/нет, :8000 — connection reset, :443 — таймаут.
  Камеры работают по RTSP (:554) и MJPEG (:80). Для использования ONVIF-блока
  заказчику нужно включить ONVIF в сетевых настройках камер (или убедиться,
  что прошивка его поддерживает). Unicast-пробы (targets) добавлены в клиент —
  как запасной путь discovery на хостах без multicast (на jarvis multicast
  loopback тоже не работает — проверено).
- PTZ/snapshot на живых камерах НЕ выполнялись (только mock в e2e) — как
  согласовано.
- RTSP-URL из ONVIF сравнить с рабочим невозможно (ONVIF на камерах нет);
  рабочие потоки: entry http://192.0.2.60 (MJPEG), exit
  rtsp://@192.0.2.64:554/Streaming/Channels/101 — не менялись, feed/shadow
  работают.

## 10. Матрица: обработка кросс-ограничений
- DI/реле (di_before/di_after/open_relay/close_relay): кросс-уникальность —
  смена одним полем невозможна (все 4 индекса заняты) → согласованный swap
  с чужим чекпоинтом в одном save.
- Числовые поля: +1; если валидатор отклонил (диапазон/hands-off) → −1;
  если оба направления заняты → поле пропускается (подсчёт в выводе).
- Отдельный тест: занятое реле → человекочитаемая ошибка, диск не изменён.
- Нестабильность url-source теста (ранее): это были кодовые баги, чиненные по
  ходу (select fill `value=undefined` сбрасывал выбор в Chromium; _urlHint
  читал устаревший _cfg), а не тайминг. Дописаны null-safe wait'ы.

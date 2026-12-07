# Установка KPP (ФАЗА 7.7)

Внешний пользователь ставит комплекс на чистую машину (Ubuntu 22.04+/24.04,
python 3.11+) за ~10 минут: `install.sh` → web-wizard → работает (dry-режим
без камер/Modbus). Live-объекты (камеры, Modbus) — позже в UI.

## Требования

| Что | Минимум |
|---|---|
| ОС | Ubuntu 22.04 / 24.04 (Debian 12+ и RHEL-совместимые — на свой риск) |
| Python | 3.11+ (Ubuntu 24.04 — из коробки; 22.04 — `python3.11`/deadsnakes) |
| Сеть | pip-доступ (или оффлайн-wheels, ниже) |
| Диск | ~4 ГБ (prod-venv + anpr-venv с onnxruntime) |

## Быстрая установка

```bash
git clone <repo> /opt/kpp && cd /opt/kpp
./install.sh                 # prod: .venv + envs/anpr
sudo ./install.sh --systemd --user kpp      # systemd-юниты (опционально)
# либо dev (без systemd):
./.venv/bin/python -m kpp.main
```

Флаги `install.sh`:

| Флаг | Что делает |
|---|---|
| `--dev` | + pytest, playwright, chromium (e2e-разработка) |
| `--modbus` | + pyserial (modbus-rtu драйвер) |
| `--systemd` | ставит `kpp.service` (нужен root; `daemon-reload`+`enable`) |
| `--shadow` | + `kpp-shadow.service` (shadow-телеметрия, read-only) |
| `--user U` | `User=` в юнитах (по умолчанию текущий) |
| `--dir D` | каталог проекта (по умолчанию каталог скрипта) |
| `--skip-anpr` | пропустить ANPR-окружение (~2 ГБ) |

Идемпотентен: повторный запуск — только `pip install` (обновление), venv не
пересоздаётся, конфиг/данные не трогаются. Ошибки — человекочитаемые
(нет `python3-venv` → подсказка apt; нет сети → оффлайн-режим).

### Оффлайн-установка

На машине **с сетью**:

```bash
pip download -r requirements.txt -d wheels/
pip download -r requirements-anpr.txt -d wheels/
# скопировать каталог проекта + wheels/ на целевую
```

На **целевой** (без сети):

```bash
PIP_FIND_LINKS=$PWD/wheels PIP_NO_INDEX=1 ./install.sh
```

## Первый запуск — web-wizard

Без `config.json` сервис стартует в bootstrap-режиме:

- UI только на **127.0.0.1:8780** (admin-пароль ещё не существует —
  auth включится после wizard);
- `http://127.0.0.1:8780` → мастер из 4 шагов:
  1. **Имя объекта**;
  2. **admin-логин/пароль** (Basic + min 8 символов);
  3. **Чекпоинты** (мин. 1; дефолт: cp1 «Въезд» entry, cp2 «Выезд» exit;
     каналы датчиков/реле назначаются автоматически: по 2 на cp);
  4. **Режим**: `dry-run` (без Modbus/камер, всё в памяти — сразу рабочий
     UI) или `live` (ipcon-modbus: host/порт/unit/DI-каналы).

После «Создать и запустить»: `config.json` v3 на диске (0600), vault
(`secrets.db` + `.vault.key` 0600) инициализирован, движок hot-принял
чекпоинты (без рестарта), страница перезагружается — браузер попросит
admin-логин. Камеры добавляются потом в UI (мастер камер, ФАЗА 7.8).

### CLI-аналог (авто-поставки, без браузера)

```bash
.venv/bin/python -m kpp.main init --wizardless --dry-run \
  --site "Мой объект" --user admin --pass '<мин-8>' 
# live: --live --modbus-host 192.0.2.10 --modbus-port 502 --modbus-unit 1
```

## systemd

`deploy/systemd/kpp.service` (+ `kpp-shadow.service`) — шаблоны;
`install.sh --systemd` подставляет `{{WORKDIR}}/{{VENV_PY}}/{{USER}}` в
`/etc/systemd/system/`. `WorkingDirectory` = каталог с `config.json` и
`plugins/` (явно — discovery плагинов работает из-под systemd).

```bash
systemctl start kpp          # или enable --now
journalctl -u kpp -f         # логи
systemctl restart kpp        # после kpp restore / смены config-файлов
```

Shadow — opt-out (флаг `--shadow`): read-only телеметрия DI×камеры×LPR.

## Бэкап / перенос на новую машину

```bash
.venv/bin/python -m kpp.main backup            # → kpp-backup-<ts>.zip (0600)
.venv/bin/python -m kpp.main backup /mnt/usb/kpp.zip
.venv/bin/python -m kpp.main restore /mnt/usb/kpp.zip --dir /opt/kpp
systemctl restart kpp
```

В бэкапе: `config.json` + `secrets.db` + `.vault.key` + `tokens.db`
(если есть) + манифест с SHA-256 на каждый файл. `restore` верифицирует
суммы, делает откат-копию `config.json.pre-restore-<ts>` и атомарно
заменяет файлы. **Перенос**: бэкап → новая машина (`install.sh`) →
`restore` → `restart`.

Что **не** в бэкапе: in-memory repo (dry/dev — проезды не персистентны),
Firebird (отдельная БД — `gbak`/экспорт), медиа (снапы/кропы — каталоги
`media_*`), `rtsp-creds.txt` (legacy; vault уже инициализирован).

## Что НЕ входит в install.sh

- `playwright`/браузеры — только `--dev`;
- ANPR-модели — в `envs/anpr` (fast-plate-ocr + onnxruntime); ядро
  `anpr-pipeline` — чужой пакет, не модифицируется;
- live-камеры/Modbus — не настраиваются установщиком (wizard: dry-run;
  live — в UI/конфиге);
- ffmpeg/RTSP-клиенты — фид камеры поднимается сам (anpr-окружение);
  если MJPEG/RTSP на объекте — проверьте доступность портов.

## Обновление

```bash
git pull
.venv/bin/python -m pip install -r requirements.txt   # или ./install.sh
systemctl restart kpp
```

Конфиг/данные/vault не затрагиваются (update поверх).

# anpr-format-patch: форматы KZ/BY для anpr-pipeline (envs/anpr)

Патч добавляет в `anpr/postprocess/formats.py` локального venv `envs/anpr`
два формата номерных знаков:

| Код  | Страна     | Формат                 | Пример   | Форма (OCR) |
|------|------------|------------------------|----------|-------------|
| `kz` | Казахстан  | A123A (с 2007)         | Б777Б    | LDDDL       |
| `by` | Беларусь   | 1234AA / 1234AAA (с 2014) | 1234АА | DDDDLL / DDDDLLL |

Кириллица транслитеруется в латиницу на уровне OCR (как и существующие
форматы — RU парсер тоже работает на латинице).

## Файлы

- `formats_kz_by.diff` — эталонный diff (заголовки `a/anpr/postprocess/…`,
  `patch -p1` из `site-packages`). Включает только 2 функции + 2 строки в
  `FORMATS`; остальные форматы не тронуты.
- `apply_format_patch.py` — идемпотентный applier + self-test.
- `README.md` — этот файл.

## Применение (идемпотентно)

```sh
cd /home/ivan/.openclaw/workspace/kpp
envs/anpr/bin/python deploy/anpr-format-patch/apply_format_patch.py
# повторный запуск: «уже применено, файл не трогаю» + self-test OK
```

Первое применение делает бэкап `formats.py.bak-kzby-<ts>` рядом с файлом.
Проверка: diff из чистого оригинала применяет `patch -p1` без конфликтов и
даёт байт-в-байт тот же файл, что в venv (проверено 2026-12-06).

## Активация — решение заказчика (не делать без него)

После патча форматы **доступны в `FORMATS`, но неактивны**: anpr-web читает
список из `.env` (`ANPR_PLATE_FORMATS=ru,de,fr,it,es,be,pt`). Чтобы включить:

1. добавить `kz,by` в `.env` (порядок важен, см. ниже);
2. `systemctl --user restart anpr-web.service`.

До этого момента поведение anpr идентично допатчеванному.

## Нюансы

- **KZ/BY ↔ ES (3 буквы).** Чтение `1234XXX` (DDDDLLL) подходит и Беларуси,
  и Испании (если буквы — согласные без Ñ/Q). Форматы пробуются в порядке
  `ANPR_PLATE_FORMATS`: при включении обоих ставьте `by` ПЕРЕД `es`.
- **KZ-2023 (AA123A, LLDDDL)** не добавлен (малая доля парка, риск ложных
  срабатываний с FR); при необходимости — отдельный патч.
- Патч живёт в venv (не в git): после любого `pip install/upgrade`
  anpr-pipeline проверять, не перетёрся ли (self-test:
  `envs/anpr/bin/python deploy/anpr-format-patch/apply_format_patch.py`).

## Откат

```sh
cp envs/anpr/lib/python3.14/site-packages/anpr/postprocess/formats.py.bak-kzby-* \
   envs/anpr/lib/python3.14/site-packages/anpr/postprocess/formats.py
```
(в .env форматы всё равно не были активированы — поведение не меняется).

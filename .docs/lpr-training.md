# LPR: датасет, дообучение, A/B (Faza 7.5)

Состав: плагинные readers в LPR-табе (fast-plate-ocr — активный дефолт,
PaddleOCR — задел A/B), A/B-тест на живых проездах, датасет-коллектор из
подтверждённых проездов + экспорт zip для fine-tune.

Источники: `.docs/research-lpr-models.md` (выбор моделей, лицензии,
fine-tune CLI), дизайн — design-commercial.md §7.

## 1. Читатели (readers) и смена модели

- **fast-plate-ocr** (MIT, v1.1.0, ONNX Runtime, hub-модель
  `cct-s-v2-global-model`) — активный дефолт (p1-путь
  `scripts/lpr_snap.py`: детектор fast-alpr + OCR fast-plate-ocr).
  Миллисекунды на кроп; region-head 60 стран («Belarus» в метках; RU/KZ —
  формат решает текст).
- **PaddleOCR PP-OCRv6** (Apache-2.0) — задел: карточка в LPR-табе со
  статусом «установлен/не установлен». При отсутствии пакета `paddleocr`
  в anpr-venv — human-статус «не установлен» в UI, crash нет.

Смена активной модели — **без правки ядра**: `config lpr.active`
(`fastplate` | `paddle`), hot (kpp-shadow перечитывает config на каждом
цикле → новые чтения). Ядро `anpr-pipeline` (site-packages) не
модифицируется: readers работают через публичный API библиотек
(`scripts/lpr_snap.py --reader`, `scripts/lpr_crop.py`).

Текущая live-модель fast-plate-ocr — **env `KPP_LPR_MODEL`**
(hub-модель; по умолчанию `cct-s-v2-global-model`) — показывается в
заголовке LPR-таба.

## 2. A/B-тест

- Настройка: `config lpr.ab_test` — `off` (дефолт) | доля % (`50`,
  `100`, число 0..100). UI: LPR-таб → «A/B-тест». Hot, без рестарта.
- Механика: для **новой** строки проезда с номером и кропом:
  `sha256(нормализованный номер) % 100 < доля` → кроп прогоняет **второй
  reader** (`paddle`, `scripts/lpr_crop.py` в anpr-venv). Результат —
  рядом со строкой проезда: `KPP_CROSSINGS.SECOND_RESULT` (additive
  колонка, JSON `{reader, text, conf, latency_ms, available, match}`).
  Hash-номера → **стабильно**: один номер всегда в A или в B.
- А/B-сравнение (LPR-таб, отчёт): на **подтверждённых** проездах
  (номер в KPP_CARS, in_db) — accuracy второго reader'а против
  основного (номер в строке = чтение основного, поэтому main = 100% по
  построению), средний conf и latency.
- Oшибка A/B не влияет на основную строку проезда (degrade).

## 3. Датасет-коллектор

- **Подтверждённый проезд** = строка KPP_CROSSINGS с `in_db=1` (машина в
  базе KPP_CARS — человек подтвердил) + сохранённый **кроп** (кропы
  пишутся shadow'ом при LPR: `shadow/crops`).
- Каталог: `kpp/datasets/<name>/` — `crops/*.jpg` (копии) +
  `dataset.csv` в каноническом формате fine-tune **fast-plate-ocr**:
  `image_path,plate_text,plate_region` (BY → `Belarus`, RU/KZ/EU →
  `OTHER` — в region-метках вендора RU/KZ нет, формат решает текст).
- UI: LPR-таб → «Датасет для fine-tune»: имя + период (1/7/30/90 дней) +
  чекпоинт (оба/въезд/выезд) → «Создать». Список датасетов: кропов/
  номеров, «экспорт zip», «удалить».
- **Экспорт** — zip: `dataset.csv` + `crops/` + `README.md` (инструкция
  по fine-tune). Секреты/URL-камер в экспорт **не попадают**
  (только кропы + CSV + README; e2e grep-тест).

## 4. Дообучение fast-plate-ocr (CLI)

1. Экспорт датасета (LPR-таб → «экспорт zip»), распаковать.
2. Разбить CSV на train/val (80/20 по строкам) — команды в README внутри
   zip.
3. Fine-tune от pretrain-веса hub-модели (Keras 3: TF/JAX/PyTorch):
   ```
   fast-plate-ocr train \
     --annotations train.csv \
     --val-annotations val.csv \
     --weights-path <cct-s-v2-global-model weights> \
     --model-config-file <cct_s_v2_global_model_config.yaml> \
     --plate-config-file <cct_s_v2_global_plate_config.yaml>
   ```
   (конфиги и веса — из release-ассетов hub-модели; полные флаги — в
   доках fast-plate-ocr, раздел Training; `--validate-dataset` —
   предпроверка).
4. Валидация → экспорт ONNX → кастомная модель: `env KPP_LPR_MODEL`
   (live-сервис) и проверка **A/B-тестом** (lpr.ab_test) на своих
   проездах. Fine-tune XS/S-модели на CPU реалистичен (часы–сутки);
   на GPU — минуты–часы (research: 1–2 инж-дня до первого контура).

## 5. Установка PaddleOCR (второй reader)

```
envs/anpr/bin/pip install paddleocr      # apache-2.0, v3.8.0 (2026-12-03)
```
- После установки карточка в LPR-табе станет «установлен» (статус
  перечитывается каждые 5 минут / после рестарта kpp).
- Для A/B достаточно установленной библиотеки: детектор общий
  (fast-alpr), Paddle делает только OCR кропа (`scripts/lpr_crop.py`).
- Дообучение Paddle под свою камеру/сценарий — отдельный контур
  (character_dict RU-номеров, свой тренинг-пайплайн; 3–7 дней по
  research) — вне текущей фазы.

## 6. Что даёт A/B

- Честное сравнение accuracy/latency моделей **на своих проездах**
  (подтверждённые номера), без ручных прогонов по выборкам.
- Цикл: собрать датасет (3) → дообучить (4) → включить A/B (2) →
  отчёт в LPR-табе → принять решение (сделать активной — lpr.active).

## Границы

- anpr-pipeline site-packages — не модифицируется (только публичный
  API; формат-патчи — как были, не тронуты).
- Live-сервисы/anpr-feed не трогались (A/B и LPR-таб — dev/e2e-сервер).
- Live-статистика LPR в LPR-табе заполняется процессом kpp-shadow
  (отдельный сервис); dev-сервер e2e без shadow — статистика пуста
  (честно показывается).
- `kpp/datasets/` — вне git (.gitignore); датасеты — локальный артефакт.

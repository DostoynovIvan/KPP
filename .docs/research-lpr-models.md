# LPR-модели для КПП (RU + KZ + BY): исследование

**Дата:** 2026-12-06. **Метод:** только чтение — PyPI API, GitHub API/raw, доки вендоров (curl/архивы). Запусков моделей и GPU не было; цифры латентности помечены `оценка`, если не взяты из официальных источников.

## Контекст продукта (что есть)

- `anpr_pipeline 0.3.0` (venv `envs/anpr`, Python 3.14): пакет `anpr` c чистым абстракционным слоем OCR — `anpr/ocr/base.py`, протокол `PlateReader` (`read(plate_crop) -> OcrResult(text, confidence, char_confidences)`, `read_batch`).
- Текущий распознаватель: `anpr/ocr/fast_plate.py` → `fast-plate-ocr 1.1.0` (hub-модель `cct-s-v2-global-model`, ONNX Runtime, device auto) + `fast-alpr 0.4.0` (детекция через `open-image-models` + тот же автор).
- Сервис уже HTTP: `scripts/anpr_serve.py` → `anpr.cli.serve`, FastAPI на `0.0.0.0:8310`, роуты `health / infer / stream / detections / watchlist` + `/metrics` (Prometheus).
- `kpp/plate.py`: нормализация (кириллица→латиница) и классификация: RU `^[A-Z][0-9]{3}[A-Z]{2}[0-9]{2,3}$`, KZ `^[A-Z]{2}[0-9]{3}[A-Z]$`, BY `^[0-9]{4}[A-Z]{2}$`, EU-приставки, OTHER. Плейсхолдеры `MockRecognizer` / `HikAnprRecognizer` (фаза 3) — т.е. «плагиновый LPR-таб» = новый `PlateReader`.

Вывод: встраивание любой альтернативной модели — это либо ещё одна реализация `PlateReader` (локальная), либо HTTP-`PlateReader` (внешний model server). Архитектурно всё готово.

## Сводная таблица

| Кандидат | Лицензия | RU/KZ/BY | Формат моделей | HTTP-сервер | Fine-tune | Поддержка (last release / push) | Вердикт |
|---|---|---|---|---|---|---|---|
| **fast-plate-ocr** (ankandrew) — текущий | MIT ✅ | RU/BY: да (лат. эквиваленты + region-head, «Belarus» в списке регионов); KZ: OCR ок (лат. формат), region-метки нет | ONNX (инференс), Keras 3 (TF/JAX/Torch) для обучения | ❌ нет (библиотека + CLI; оборачивается) | ✅ встроенный CLI (`train`, `--weights-path`), CSV-датасет | релиз v1.1.0 (2026-03-14), push 2026-11-17 | **оставить как дефолт** |
| **PaddleOCR** (PP-OCRv5/v6) | Apache-2.0 ✅ | Кириллица/русский — заявлено (109 языков, PP-OCRv6); модуля «пласт» нет — дообучение под свой алфавит | Paddle → ONNX (+OpenVINO-экспорт), deploy-ки | ⚠️ нет штатного LPR-API (PaddleServing / свой FastAPI) | ✅ полный тренинг-пайплайн, кастомный charset | v3.8.0 (2026-12-03), v3.7.0 = PP-OCRv6 (2026-06-11), очень активный | **второй локальный бэкенд** |
| **HyperLPR3** (szad670401/HyperLPR) | Apache-2.0 ✅ | ❌ Китай-центричен (типы табличек: синие/жёлтые/新能源/警用…; «其他国家车牌» — в TODO) | ONNX (Python) / MNN (C++) | ✅ **штатный** `lpr3 rest --port 8715` + Swagger | ❌ для v3 кода нет («будем упорядочивать») | PyPI 0.1.3 (2023-02-28), push 2025-02-28, теги 3.0/3.0.1 | **не подходит** под RU/KZ/BY |
| **deep-license-plate** (parkpow) → **Plate Recognizer** | repo MIT ✅ / **модель — коммерческая, закрытая** | «100+ стран» (заявка вендора; коды регионов не верифицировано) | закрытые веса (SDK) | ✅ cloud API + **self-hosted on-premise SDK** (localhost:8080) | ❌ только vendor-side | repo push 2026-11-26 (актуален) | **внешний model server** (коммерция) |
| **Yandex Vision** (API) | коммерция (запрос-биллинг) | RU госномера — заявлены в OCR (`state_number`); KZ/BY не проверять невозможно | API (нет весов) | ✅ REST | ❌ | **доки не верифицировались сегодня** (JS-only + гео-404; браузер на хосте не запускается) | опционально, проверить до интеграции |
| NtechLab | коммерция | есть ANPR-модуль | VMS-суит (Eagle/LPR), не «модель с API» | ⚠️ через VMS-интеграции | ❌ | — | не «плагиновая модель», а отдельный продукт |
| Прочие (EasyOCR, Tesseract, AGPL-детекторы) | Apache-2.0 / Apache-2.0 / **AGPL ⚠️** | общецыриллические OCR, не LPR-специализированы | ONNX/т.д. | ❌ | ✅ | — | не рассматривать как LPR-ядро |

Источники: [fast-plate-ocr](https://github.com/ankandrew/fast-plate-ocr), [PyPI fast-plate-ocr](https://pypi.org/pypi/fast-plate-ocr/json), [HyperLPR3](https://github.com/szad670401/HyperLPR), [PyPI hyperlpr3](https://pypi.org/pypi/hyperlpr3/json), [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR), [PyPI paddleocr](https://pypi.org/pypi/paddleocr/json), [parkpow/deep-license-plate-recognition](https://github.com/parkpow/deep-license-plate-recognition), [platerecognizer.com](https://platerecognizer.com/), [Plate Recognizer Snapshot API](https://guides.platerecognizer.com/docs/snapshot/api-reference), [Yandex Vision](https://yandex.com/dev/vision/).

## Детали по кандидатам

### 1. fast-plate-ocr (+ fast-alpr) — текущий дефолт

- **Лицензия:** MIT (проверено по LICENSE в репозитории) — коммерческое использование ок, copyleft нет.
- **RU/KZ/BY:** глобальная модель — латинский алфавит `0-9A-Z_`, `max_plate_slots: 10`, кроп 64×128 RGB (проверено `cct_s_v2_global_plate_config.yaml` из release-ассетов). RU-номера (А123ВС196) читаются как латинские эквиваленты (в `plate.py` и так делается cyr→lat; алфавит RU-номеров покрывается полностью, потерь нет). Region-head: список регионов 60 стран **включая «Belarus»** (BY-номера обучены с выходом в латиницу); «Russia»/«Kazakhstan» в region-метках нет (RU распознаётся текстом, country в нашем продукте даёт regex-классификатор — это работает и для KZ `AA123A`, и для BY `1234AA`).
- **Формат:** инференс — ONNX Runtime; обучение — Keras 3 (бэкенды TF/JAX/PyTorch); экспорт ONNX/CoreML/TFLite.
- **Серверный режим:** собственного HTTP нет (библиотека + CLI) — для «внешнего model server» нужен тонкий FastAPI-обёрточный слой (см. §3).
- **Training/fine-tuning:** CLI `fast-plate-ocr train`: `--model-config-file`, `--plate-config-file`, `--annotations` (CSV `image_path, plate_text, plate_region`), `--val-annotations`, `--weights-path` (fine-tune от pretrain-веса), `--validate-dataset`, аугментации (albumentations), EMA, early stopping. Датасет = папка кропов + CSV — формат максимально простой. Оценка усилий: 1–2 дня до «обучили на своих кропах» (модель XS/S малая, fine-tune на CPU за часы-дни, на GPU быстрее).
- **Латентность:** таблица из README: `cct-s-v2-global` 0.68 мс (b=1), `cct-xs-v2` 0.47 мс (~1480–2140 plates/s) — цифры вендора, OCR одного кропа. `оценка`: на CPU x86 кроп-OCR 1–5 мс; тяжёлая часть ANPR-кадра — детектор (YOLO из fast-alpr): ~30–100 мс/кадр 720p CPU (оценка), GPU кратно быстрее.
- **Maintenance:** релизы v1.0.0 (2025-06-30) → v1.1.0 (2026-03-14), push 2026-11-17, 822★, CI (Actions), живые доки (ankandrew.github.io/fast-plate-ocr, HTTP 200). 1 open issue. Автор активно развивает (fast-alpr — тот же автор, уже в нашем venv).
- **Интеграция:** уже интегрирована (анпадер `FastPlateOcr`). Альтернативные hub-модели переключаются параметром `model_name` без кода.

### 2. PaddleOCR (PP-OCRv5/v6) — рекомендуемая альтернатива

- **Лицензия:** Apache-2.0 ✅.
- **RU/KZ/BY:** официального «plate-модуля» в репозитории **нет** (проверено по дереву: только общие OCR-решения). PP-OCRv6 (релиз 2026-06-11 в v3.7.0) поддерживает 109 языков **включая кириллицу/русский** (README); small-модель ~2M параметров. Для номеров — стандартный путь: детектор (PaddleDetection/наш YOLO) + распознаватель с **кастомным charset** (RU-алфавит: A B E K M H O P C T Y + 0–9) — дообучение на своих кропах. Community-практика существует: [algofly-oss/ppocrv6-ocr-training](https://github.com/algofly-oss/ppocrv6-ocr-training) (Apache-2.0, 2026-11-18, «PP-OCRv6 benchmarks for license plates and price tags»), [Deveshsamant/Indian-License-Plate-PPOCR](https://github.com/Deveshsamant/Indian-License-Plate-PPOCR) (PP-OCRv5 vs v4 под номера).
- **Формат:** Paddle → ONNX (deploy/), дальше ONNX Runtime/OpenVINO на CPU.
- **Сервер:** штатного LPR-HTTP нет; есть PaddleServing, `mcp_server`, api_sdk — либо свой FastAPI-обёрток (как для fpo), либо PaddleServing.
- **Training:** полный пайплайн (ppocr tools: dataset = images + label txt/csv с кастомным `character_dict.yaml`), усилия 3–7 дней включая датасет (больше, чем у fpo — нужен свой пайплайн, а не готовый CLI).
- **Латентность:** `оценка` — mobile-тир: ~10–40 мс/кадр 720p CPU (детекция+распознавание по кадру); server-тир: ~50–150 мс CPU; GPU быстрее. Медленнее fpo на кропах (fpo — только OCR кропа), зато Paddle видит весь кадр и умеет «с нуля» дообучить распознавание под свою камеру/сценарий.
- **Maintenance:** самый активный из списка: v3.8.0 (2026-12-03, три дня до даты отчёта), v3.7.0=PP-OCRv6 (2026-06-11, заявлено: +4.6% det / +5.1% rec против PP-OCRv5_server, «surpassing mainstream VLMs»), 93.8k★, PyPI 3.8.0.

### 3. HyperLPR3 — отклоняем

- **Лицензия:** Apache-2.0 ✅, но —
- **RU/KZ/BY:** ❌. Section «可识别和待支持的车牌的类型» (README_CH): поддерживаются только китайские типы (однострочные синие/жёлтые, 新能源, 教练; частично 警用/дипломатические/двухъярусные); «更多国家车牌» (номера других стран) — в TODO. Модель end-to-end (детекция+распознавание), форматные таблицы в исходниках Python-пакета отсутствуют (веса MNN/ONNX) — т.е. за пределы Китая/KR/JP гарантий нет, а RU-формата в списке точно нет.
- **Сервер:** да, штатный `lpr3 rest --port 8715` + SwaggerUI — красивый, но без смысла без RU-поддержки.
- **Training:** официально «не предоставляется» для v3 (в Q&A README: старые v1-коды есть, по v3 «выложим позже»).
- **Актуальность:** PyPI 0.1.3 (2023-02-28) — последний; push репо 2025-02-28; теги 3.0/3.0.1 (2023). Китайский проект с 6.3k★, но для нас мёртвый путь.

### 4. deep-license-plate → Plate Recognizer (коммерция)

- **Что это:** репо [parkpow/deep-license-plate-recognition](https://github.com/parkpow/deep-license-plate-recognition) (MIT, 672★, push 2026-11-26) — **не модель**, а примеры/утилиты для коммерческого продукта **Plate Recognizer** (ParkPow): Snapshot (cloud API + self-hosted SDK), Stream, Blur, ParkPow (управление КПП/паркингом). Модели закрытые.
- **RU/KZ/BY:** on-premise SDK «trained on data from over 100 countries and regions» (docker/README) — с высокой вероятностью RU/KZ/BY есть; точные region-коды проверить не удалось (доки — JS-приложение Docusaurus, контент не отдаётся по curl).
- **API:** Snapshot: POST с `regions` (список кодов) + `config` (напр. `{"region":"strict"}`); ответ: `results[{box, plate, score, dscore}]` + `region{code, score}`. Self-hosted SDK отвечает на `http://localhost:8080` — т.е. **готовый внешний model server на своей машине, без интернета**.
- **Лицензия:** ПО клиента MIT; движок — коммерческая лицензия (cloud — pay-per-use, on-premise — лицензия). Цены/условия не верифицированы сегодня — запросить у вендора.
- **Training:** только vendor-side (своих датасетов нет).
- **Интеграция:** идеальная форма «внешнего model server»: наш `HttpPlateReader` (§3) → `localhost:8080`. Бонус: у них есть готовые интеграции `hikvision_lpr`, `axis-lpr`, `gate-controller` (Tauri) — тот же домен, что КПП.

### 5. Yandex Vision (коммерция, REST)

- Публичный OCR-продукт с платой за запрос; распознавание госномеров (RU) заявлено в результатах OCR отдельным полем `state_number`. **Не удалось верифицировать сегодня**: новые доки JS-only (по curl — шелл ~200 байт), старый путь `tech.yandex.ru/vision/...` отдаёт 404, Wayback-снапшотов нет, а браузерные тулы на этом хосте не запускаются (Chromium падает: «No usable sandbox» — недоступны user namespaces; armor-browser тоже). KZ/BY — вероятно нет (продукт ориентирован на RU). Перед интеграцией: открыть доки с RU-сети, проверить покрытие форматов и цены.

### 6. Остальные

- **EasyOCR** (Apache-2.0): универсальный OCR с кириллицей, ONNX; номеров как класса не решает (нет формата/region-head), медленнее специализированных — не кандидат.
- **Tesseract** (Apache-2.0): baseline-OCR; на номерных знаках нестабилен — не кандидат.
- **AGPL-детекторы** (напр. morsetechlab/Yolov11-License-Plate-Detection, AGPL-3.0): copyleft-⚠️ — для коммерческого продукта не брать (или выносить в отдельный сервис по модели network-copyleft, но это риск и лишняя инфраструктура).

## Рекомендации

### (1) Что ставить плагиновой альтернативой в LPR-табе

**Два локальных бэкенда:**
1. **fast-plate-ocr (дефолт, как есть)** — MIT, самый быстрый (миллисекунды на кроп), активный автор (v1.1.0, 2026-11 push), готовый CLI fine-tune, region-head. Переключение моделей в табе = выбор hub-модели (`cct-s-v2-global` / `cct-xs-v2-global` / будущие кастомные) без изменения кода.
2. **PaddleOCR PP-OCRv6 (альтернатива)** — Apache-2.0, самый активный проект (v3.8.0 от 2026-12-03), 109 языков с кириллицей, полный дообучающий пайплайн, ONNX/OpenVINO-совместимый. Реализовать как `anpr/ocr/paddle.py` (та же `PlateReader`): детектор — наш текущий (fast-alpr), распознаватель — PP-OCRv6-recognition с кастомным charset RU-номеров. Ценность: независимый от fpo путь развития + «тяжёлый» режим (весь кадр, кастомное дообучение) для проблемных камер.

**HyperLPR3 — не ставить** (Китай-центричен, v3 без train-кода, PyPI мёртв с 2023). **Plate Recognizer** — не «модель», а коммерческий внешний сервер (см. (3)): включить в таб как «внешний (лицензия платная)» после проверки цен и RU/KZ/BY-кодов. **Yandex Vision** — только после верификации доков (RU-сеть).

### (2) Архитектура «training system»

**Оба варианта, но с одним каноническим форматом датасета:**

- **Канонический датасет = что уже есть у fpo:** папка кропов (JPG/PNG) + CSV `image_path, plate_text, plate_region` (+ val-CSV). Источник кропов: `shadow/crops` (существует в продукте) + ручная разметка в UI (разметчик поверх существующих сцен/снапс).
- **(a) Локальный fine-tune (основной контур):** `fpo train --weights-path <hub-веса> --model-config-file … --plate-config-file … --annotations train.csv` → валидация → экспорт ONNX → кастомная модель появляется в LPR-табе как отдельный вариант. Fine-tune XS/S-модели на CPU реалистичен (часы–сутки); на GPU (домашняя коробка) — минуты-часы. Понесение: 1–2 инж-дня.
- **(b) Export датасета + внешний fine-tune (вторичный):** тот же CSV+кропы экспортируются архивом для внешнего дообучения — PaddleOCR (свой charset, GPU) или партнёрский контур (Plate Recognizer/вендор). Формат CSV-а именно тот, что принимает fpo, — экспорт не требует конвертации; для PaddleOCR нужен небольшой конвертер в label-txt (скрипт на 50 строк).
- Почему оба: (a) даёт быстрый цикл «свои камеры → свои номера → точность», (b) страхует от привязки к одному engine и позволяет вынести обучение на GPU/вендора без изменения контура. UI-маркер: «модель: default | custom (дата обучения, N образцов, acc на val)».

### (3) Интеграция model server (API-контракт)

Продукт уже сервис (FastAPI :8310). Добавляем в пайплайн `anpr/ocr/http_reader.py` — `PlateReader`, который ходит во внешний model server; LPR-таб выбирает бэкенд: `fast-plate-ocr (local) | paddle (local) | http://host:port (external)`.

Контракт (простой, LAN-friendly, работает и для Plate Recognizer, и для Yandex-прокси, и для собственного fpo/paddle-обёртка):

```
GET  /health            -> {"status":"ok","model":"<id>","version":"x.y","engine":"plate-recognizer|fpo|paddle|yandex-vision"}
GET  /v1/models         -> [{"id":"cct-s-v2-global","type":"ocr","regions":["RU","KZ","BY","EU"]} ...]   # для LPR-таба
POST /v1/ocr/plates     # multipart: image=<кроп или кадр jpeg>, или JSON {"image_b64": "...", "mode":"crop|frame"}
     headers: X-API-Key: <secret>
     -> 200 {"plates":[{"text":"A123BC196","confidence":0.93,
                        "char_confidences":[0.98,...],
                        "bbox":[x0,y0,x1,y1]|null,
                        "region":"RU","region_score":0.9,
                        "latency_ms":2.1}],
             "model":"cct-s-v2-global"}
     -> 4xx/5xx + timeout (по умолчанию 500 мс) -> пайплайн fall-back на local-бэкенд (degrade, не стоп)
```

Правила: (1) `mode=crop` — основной (наш детектор уже вырезал номера, external server делает только OCR — самый быстрый и дешёвый режим); (2) `mode=frame` — для серверов, которые умеют полный ANPR (Plate Recognizer, Yandex); (3) маппинг ответов Plate Recognizer: `results[].plate/score/box` + `region.code/score` → наш контракт 1:1; (4) auth — статический X-API-Key из config.json (секрет не в UI), TLS опционально (LAN); (5) observability: `latency_ms`, `model` попадают в существующие `/metrics` и events (source-поле `PlateResult` уже есть).

## Источники

- https://github.com/ankandrew/fast-plate-ocr (README, LICENSE=MIT, releases v0.3.0→v1.1.0)
- https://pypi.org/pypi/fast-plate-ocr/json (1.1.0, 2026-03-14, py>=3.10)
- https://github.com/ankandrew/fast-plate-ocr/releases/download/arg-plates/cct_s_v2_global_plate_config.yaml (алфавит/слоты/регионы)
- https://ankandrew.github.io/fast-plate-ocr/ (доки, HTTP 200)
- https://github.com/szad670401/HyperLPR (README/README_CH: WebAPI `lpr3 rest`, типы табличек, Q&A о train-коде), https://pypi.org/pypi/hyperlpr3/json (0.1.3, 2023-02-28)
- https://github.com/PaddlePaddle/PaddleOCR (LICENSE=Apache-2.0, релизы), release v3.7.0 (PP-OCRv6), v3.8.0 (2026-12-03), https://pypi.org/pypi/paddleocr/json
- https://github.com/algofly-oss/ppocrv6-ocr-training (PP-OCRv6 plate benchmarks, 2026-11-18)
- https://github.com/parkpow/deep-license-plate-recognition (README: cloud API + self-hosted SDK, gate-controller/hikvision_lpr), docker/README.md («100+ countries»), plate_recognition.py (regions-параметр, формат ответа)
- https://guides.platerecognizer.com/docs/snapshot/api-reference (Snapshot Cloud / On-Premise API)
- https://platerecognizer.com/
- https://yandex.com/dev/vision/ (не верифицировался: JS-only + 404 с данного хоста; Wayback — снапшотов нет)
- Локально (venv продукта): `envs/anpr/lib/python3.14/site-packages/` — anpr_pipeline-0.3.0 (ocr/base.py, ocr/fast_plate.py, api/app.py), fast_plate_ocr-1.1.0 (cli/train.py, inference/hub.py, train/data/annotations.py), fast_alpr-0.4.0

# -*- coding: utf-8 -*-
"""ФАЗА 7.5: LPR — плагинные readers, A/B-тест, датасет-коллектор.

Состав:
  readers  — каталог readers (fast-plate-ocr / PaddleOCR-задел), статус
             (subprocess anpr-venv), чтение кропа (subprocess).
  ab       — A/B: доля проездов (hash-номера, стабильно) вторым reader'ом.
  stats    — live-статистика LPR (latency/conf) для LPR-таба.
  datasets — датасет из подтверждённых проездов (crops + CSV в формате
             fast-plate-ocr fine-tune) + экспорт zip.

Ядро anpr-pipeline (site-packages) не модифицируется: readers запускаются
subprocess'ом под envs/anpr/bin/python (те же библиотеки, что p1-путь
scripts/lpr_snap.py).
"""
from .readers import CATALOG, reader_status, read_crop, LPR_PY, active_reader, env_model
from .ab import SECOND_READER, ab_share, pick_second
from .stats import LPRStats
from .datasets import (create_dataset, list_datasets, export_zip,
                       delete_dataset, dataset_root)

__all__ = ["CATALOG", "reader_status", "read_crop", "LPR_PY", "active_reader",
           "env_model", "SECOND_READER", "ab_share", "pick_second", "LPRStats",
           "create_dataset", "list_datasets", "export_zip", "delete_dataset",
           "dataset_root"]

# -*- coding: utf-8 -*-
"""RTSP-креды per-камера (rtsp-creds.txt, 0600, gitignore).

Формат файла (запятая между именем и кредой; назад-совместимо):
  entry user1:pass1     — строка с префиксом «имя камеры»
  exit user2:pass2
  user:pass             — одна строка без префикса = дефолт для всех камер

Правила: значения хранятся ТОЛЬКО в этом файле (0600); никогда в
config.json / URL / командах / ошибках / логах. Модуль — чистые
функции + один writer (атомарная запись, режим 0600, бэкап).
"""
from __future__ import annotations

import os
import re
import shutil
import time

CAM_LINE = re.compile(r"^([A-Za-z0-9_-]+)\s+(\S+):\s*(.+?)\s*$")
PLAIN_LINE = re.compile(r"^(\S+):\s*(.+?)\s*$")


def parse(text: str) -> dict:
    """Текст файла -> {"__default__": "u:p", cam: "u:p", ...}.

    Пустые/комментарные строки игнорируются. Дубликаты: последняя строка
    выигрывает.
    """
    out: dict[str, str] = {}
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = CAM_LINE.match(line)
        if m:
            cam, user, pw = m.group(1).lower(), m.group(2), m.group(3)
            out[cam] = f"{user}:{pw}"
            continue
        m = PLAIN_LINE.match(line)
        if m:
            out["__default__"] = f"{m.group(1)}:{m.group(2)}"
    return out


def creds_for(cam: str, parsed: dict) -> str:
    """Креды для камеры: пер-камерная строка, иначе дефолт, иначе ''."""
    return parsed.get(cam, parsed.get("__default__", ""))


def render(parsed: dict) -> str:
    """dict -> текст файла (дефолт первой строкой, камеры по алфавиту)."""
    lines = []
    if "__default__" in parsed:
        lines.append(parsed["__default__"])
    for cam in sorted(k for k in parsed if k != "__default__"):
        lines.append(f"{cam} {parsed[cam]}")
    return ("\n".join(lines) + "\n") if lines else ""


def read_file(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return parse(f.read())
    except OSError:
        return {}


def write_file(path: str, parsed: dict, backup: bool = True) -> str:
    """Атомарная запись 0600; backup=True -> <path>.bak-<ts>.

    Возвращает путь бэкапа ("" если файла не было).
    """
    ts = int(time.time())
    bak = ""
    if os.path.exists(path):
        bak = f"{path}.bak-{ts}"
        shutil.copy2(path, bak)
        mode = os.stat(path).st_mode & 0o777
    else:
        mode = 0o600
    tmp = f"{path}.tmp-{ts}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(render(parsed))
    os.chmod(tmp, mode)
    os.replace(tmp, path)
    return bak

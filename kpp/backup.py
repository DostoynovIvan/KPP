# -*- coding: utf-8 -*-
"""ФАЗА 7.7: бэкап/восстановление (перенос на новую машину).

kpp backup  [path]  — zip 0600: config.json (+ secrets.db, .vault.key,
    tokens.db если есть) + манифест kpp-backup.json (sha256 на каждый
    файл, версия, время). В логи/ошибки — только имена файлов, НИКОГДА
    значения секретов.
kpp restore <zip>   — верификация сумм → config.json.pre-restore-<ts>
    (откат) → атомарная замена файлов (0600).

Перенос: бэкап → новая машина (install.sh) → kpp restore → restart.
In-memory repo (dry/dev) в бэкап не входит; Firebird — отдельная БД
(дока install.md).
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import zipfile

from .bootstrap import KPP_VERSION, pre_restore_copy

# файлы бэкапа: (имя, обязателен?)
BACKUP_FILES = (
    ("config.json", True),
    ("secrets.db", False),
    (".vault.key", False),
    ("tokens.db", False),
)
MANIFEST = "kpp-backup.json"


class BackupError(Exception):
    """Human-ошибка (без значений секретов)."""


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_backup(cfg_dir: str, dst: str | None = None) -> str:
    """Бэкап каталога с config.json → zip 0600. Возврат: путь к zip."""
    cfg_path = os.path.join(cfg_dir, "config.json")
    if not os.path.isfile(cfg_path):
        raise BackupError(f"нет {cfg_path} — бэкапировать нечего")
    dst = dst or os.path.join(
        cfg_dir, f"kpp-backup-{time.strftime('%Y%m%d-%H%M%S')}.zip")
    entries: list[str] = []
    manifest = {
        "kpp": KPP_VERSION, "ts": int(time.time()),
        "files": {}, "notes": ("in-memory repo не входит; Firebird — "
                               "отдельная БД"),
    }
    tmp = dst + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for name, required in BACKUP_FILES:
            p = os.path.join(cfg_dir, name)
            if not os.path.isfile(p):
                if required:
                    raise BackupError(f"обязательный файл не найден: {name}")
                continue
            z.write(p, arcname=name)
            manifest["files"][name] = {"sha256": _sha256(p),
                                       "size": os.path.getsize(p)}
            entries.append(name)
        z.writestr(MANIFEST, json.dumps(manifest, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)
    return dst   # лог: путь (без содержимого)


def _verify(z: zipfile.ZipFile) -> dict:
    try:
        manifest = json.loads(z.read(MANIFEST).decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise BackupError("манифест повреждён "
                          f"({type(e).__name__})") from e
    files = manifest.get("files") or {}
    if "config.json" not in files:
        raise BackupError("бэкап без config.json — не наш формат")
    for name, meta in files.items():
        try:
            data = z.read(name)
        except KeyError:
            raise BackupError(f"файл из манифеста отсутствует: {name}")
        if hashlib.sha256(data).hexdigest() != meta.get("sha256"):
            raise BackupError(f"контрольная сумма не совпадает: {name}")
    return manifest


def restore(zip_path: str, cfg_dir: str) -> list[str]:
    """Верификация + восстановление в cfg_dir. Возврат: список файлов."""
    if not os.path.isfile(zip_path):
        raise BackupError(f"нет файла: {zip_path}")
    os.makedirs(cfg_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path) as z:
        bad = z.testzip()
        if bad:
            raise BackupError(f"zip повреждён: {bad}")
        manifest = _verify(z)
    # откат-копия текущего config
    pre_restore_copy(os.path.join(cfg_dir, "config.json"))
    restored: list[str] = []
    with zipfile.ZipFile(zip_path) as z:
        for name in manifest["files"]:
            p = os.path.join(cfg_dir, name)
            tmp = p + ".tmp-restore"
            with open(tmp, "wb") as f:
                f.write(z.read(name))
            os.chmod(tmp, 0o600)
            os.replace(tmp, p)
            restored.append(name)
    return restored   # лог: имена (без содержимого)

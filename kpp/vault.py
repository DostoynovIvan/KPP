# -*- coding: utf-8 -*-
"""Vault: зашифрованное хранилище секретов (design §4 «Креды/секреты»).

secrets.db (SQLite, 0600, рядом с config.json) + Fernet. Ключ —
per-install: kpp/.vault.key (0600, вне git, автогенерация при первом
запуске). Ключ и значения НИКОГДА не в логах/HTTP-ответах/URL.

API (in-process):
  Vault.put(name, value)   — upsert (value пустая строка = не менять)
  Vault.get(name)          -> str|None  (ТОЛЬКО in-process; наружу — маска)
  Vault.delete(name)
  Vault.list_names()       -> sorted [names]  (без значений)

На диске — только шифртекст. Ключ утерян → vault нерасшифровывается:
graceful-деградация (legacy-путь rtsp-creds.txt), НЕ падение сервиса.

Legacy-импорт (idempotent): rtsp-creds.txt → vault (cam:<id>:user /
cam:<id>:pass + creds:__default__:user/pass), метка creds:imported.
Файл НЕ удаляется — остаётся как fallback/откат.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import stat
import threading

log = logging.getLogger("kpp.vault")

KEY_NAME = ".vault.key"


class VaultError(Exception):
    """Vault-ошибка (без значений секретов в сообщении)."""


def key_path_for(secrets_db_path: str) -> str:
    return os.path.join(os.path.dirname(os.path.abspath(secrets_db_path)),
                        KEY_NAME)


def ensure_key(path: str) -> bytes:
    """Fernet-ключ (0600). Автогенерация при первом запуске. Идемпотентно."""
    from cryptography.fernet import Fernet
    if os.path.exists(path):
        raw = open(path, "rb").read().strip()
        if len(raw) != 44:
            raise VaultError("vault: ключ повреждён (ожидается 44 байта Fernet)")
        return raw
    os.chmod(os.path.dirname(path), 0o700) if os.path.isdir(
        os.path.dirname(path)) else None
    key = Fernet.generate_key()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


def vault_enabled() -> bool:
    """Флаг KPP_VAULT (env, дефолт on): 'off' — откат на legacy-путь."""
    v = os.environ.get("KPP_VAULT", "on").strip().lower()
    return v not in ("off", "0", "false", "no")


class Vault:
    def __init__(self, secrets_db_path: str,
                 key: bytes | None = None, key_path: str | None = None):
        self.path = secrets_db_path
        self.key_path = key_path or key_path_for(secrets_db_path)
        self._lock = threading.RLock()
        self._fernet = None
        self._broken = False
        if key is not None:
            self._fernet = self._make_fernet(key)
        else:
            try:
                raw = ensure_key(self.key_path)
                self._fernet = self._make_fernet(raw)
            except (VaultError, OSError, Exception) as e:  # noqa: BLE001
                # ключ не читается/не генерируется — graceful: legacy-путь
                log.warning("vault: недоступен (%s: %s) — legacy-режим",
                            type(e).__name__, str(e)[:80])
                self._broken = True
        if not self._broken:
            self._init_db()

    # ------------------------------------------------------------- internals
    @staticmethod
    def _make_fernet(key: bytes):
        from cryptography.fernet import Fernet
        return Fernet(key)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.execute("pragma journal_mode=wal")
        return conn

    def _init_db(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with self._lock, self._conn() as conn:
            conn.execute(
                "create table if not exists secrets ("
                " name text primary key,"
                " value blob not null,"
                " updated_ts integer not null)")
            conn.commit()
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _enc(self, value: str) -> bytes:
        return self._fernet.encrypt(value.encode("utf-8"))

    def _dec(self, blob: bytes) -> str:
        from cryptography.fernet import InvalidToken
        try:
            return self._fernet.decrypt(blob).decode("utf-8")
        except InvalidToken:
            # ключ не соответствует данным (ротация без rekey/потеря) —
            # возвращаем пустое (legacy-фолбэк решит вызывающий)
            log.warning("vault: строка не расшифровывается (ключ не тот?)")
            return ""

    # ------------------------------------------------------------------ API
    def put(self, name: str, value: str) -> bool:
        """Upsert. value=='' — не менять (write-only-семантика UI)."""
        if not name or not isinstance(name, str):
            raise VaultError("vault: name — непустая строка")
        if value == "":
            return False
        if self._broken or self._fernet is None:
            raise VaultError("vault: недоступен (ключ не читается)")
        import time as _t
        with self._lock, self._conn() as conn:
            conn.execute(
                "insert into secrets (name, value, updated_ts) values (?,?,?)"
                " on conflict(name) do update set value=excluded.value,"
                " updated_ts=excluded.updated_ts",
                (name, self._enc(value), int(_t.time())))
            conn.commit()
        return True

    def get(self, name: str) -> str | None:
        if self._broken or self._fernet is None:
            return None
        with self._lock, self._conn() as conn:
            row = conn.execute("select value from secrets where name=?",
                               (name,)).fetchone()
        if row is None:
            return None
        v = self._dec(row[0])
        return v if v != "" else None

    def delete(self, name: str) -> bool:
        if self._broken or self._fernet is None:
            return False
        with self._lock, self._conn() as conn:
            cur = conn.execute("delete from secrets where name=?", (name,))
            conn.commit()
            return cur.rowcount > 0

    def list_names(self) -> list[str]:
        if self._broken or self._fernet is None:
            return []
        with self._lock, self._conn() as conn:
            rows = conn.execute(
                "select name from secrets order by name").fetchall()
        return [r[0] for r in rows]

    @property
    def available(self) -> bool:
        return not self._broken


# ------------------------------------------------------------------ legacy
def import_legacy_creds(vault: Vault, creds_file: str,
                        log_line=None) -> int:
    """One-time/idempotent импорт rtsp-creds.txt → vault.

    Возвращает число импортированных пар (0 — нечего импортировать:
    файла нет, он пуст или vault уже импортирован (метка)). Файл НЕ
    удаляется — fallback/откат.
    """
    if not vault.available:
        return 0
    if not os.path.exists(creds_file):
        return 0
    from .creds import parse as _parse
    try:
        parsed = _parse(open(creds_file, encoding="utf-8").read())
    except OSError:
        return 0
    if not parsed:
        return 0
    if vault.get("creds:imported") == "1":
        return 0  # уже импортировано (идемпотентность)
    n = 0
    for cam, up in sorted(parsed.items()):
        user, _, pw = up.partition(":")
        if cam == "__default__":
            if user:
                vault.put("creds:__default__:user", user)
                n += 1
            if pw:
                vault.put("creds:__default__:pass", pw)
                n += 1
        else:
            if user:
                vault.put(f"cam:{cam}:user", user)
                n += 1
            if pw:
                vault.put(f"cam:{cam}:pass", pw)
                n += 1
    vault.put("creds:imported", "1")
    msg = (f"vault: импортировано из {os.path.basename(creds_file)}: "
           f"{n} значени(й); файл оставлен как fallback")
    if log_line:
        try:
            log_line(msg)
        except Exception:  # noqa: BLE001
            pass
    log.info(msg)
    return n


def creds_from_vault(vault: Vault | None, cam: str) -> str | None:
    """cam:<id>:user:pass (или None). Единая точка чтения cred из vault."""
    if vault is None or not vault.available:
        return None
    u = vault.get(f"cam:{cam}:user") or ""
    p = vault.get(f"cam:{cam}:pass") or ""
    if not u and not p:
        du = vault.get("creds:__default__:user") or ""
        dp = vault.get("creds:__default__:pass") or ""
        u, p = u or du, p or dp
    if not u and not p:
        return None
    return f"{u}:{p}"

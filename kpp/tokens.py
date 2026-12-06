# -*- coding: utf-8 -*-
"""API-токены КПП (ФАЗА 7.3, design §3 «API-токены»).

Opaque-токен `kpp_<64 hex>` (secrets.token_hex(32)), НЕ JWT: revoke —
мгновенно, payload в логах/URL не несёт данных.

Хранение: SQLite-файл tokens.db (рядом с config.json, 0600) — только
SHA-256 хэш токена + метаданные (name, scopes, created, expires,
revoked, last_used, last_ip). One-time show: значение возвращается один
раз при create/rotate; дальше — только prefix (kpp_<первые 8 hex>…).

Audit per-token: последние 200 вызовов (ts, method, path, ip, status) —
ring-buffer в том же файле. Rate-limit: per-IP token-bucket
(api.rate_limit_per_min, дефолт 60) с заголовком X-RateLimit-Remaining
и 429 + Retry-After.

Секреты: значение токена — НИГДЕ, кроме one-time show (ни в db, ни в
аудите, ни в ответах, ни в логах).
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import deque
from typing import Optional

SCOPES = ("read:crossings", "read:analytics", "read:vehicles", "read:db",
          "write:config", "control:actuator", "admin")
# дефолт создания — read-only (без явного выбора scope)
DEFAULT_SCOPES = ("read:crossings",)
PREFIX = "kpp_"
AUDIT_RING = 200
DEFAULT_RATE_PER_MIN = 60


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _new_token() -> str:
    return PREFIX + secrets.token_hex(32)


def _iso(ts: Optional[float]) -> Optional[str]:
    if not ts:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class TokenError(Exception):
    """Человекочитаемая ошибка токенов (UI/API 400)."""


class TokenStore:
    """SQLite-хранилище токенов + audit ring + rate-limit (per-IP)."""

    def __init__(self, path: str):
        self.path = path
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self._lock = threading.Lock()
        self._con = sqlite3.connect(path, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        with self._lock:
            self._con.executescript("""
                CREATE TABLE IF NOT EXISTS tokens (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL,
                    name TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL,
                    revoked_at REAL,
                    last_used_at REAL,
                    last_ip TEXT
                );
                CREATE TABLE IF NOT EXISTS token_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_id TEXT NOT NULL,
                    ts REAL NOT NULL,
                    method TEXT,
                    path TEXT,
                    ip TEXT,
                    scope TEXT,
                    status INTEGER
                );
            """)
            self._con.commit()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        self._rl: dict[str, deque] = {}   # ip -> ts-очередь (token-bucket)

    # ------------------------------------------------------------ create
    def create(self, name: str, scopes: Optional[list] = None,
               ttl: Optional[str] = None) -> dict:
        """Create → one-time show. ttl: '1d'|'30d'|'1y'|'never'|None(=30d)."""
        name = (name or "").strip()
        if not name or len(name) > 64:
            raise TokenError("name: 1–64 символа")
        scopes = list(scopes or DEFAULT_SCOPES)
        bad = [s for s in scopes if s not in SCOPES]
        if bad:
            raise TokenError(
                "scopes: неизвестные «" + ", ".join(bad) +
                "» (доступны: " + ", ".join(SCOPES) + ")")
        if not scopes:
            scopes = list(DEFAULT_SCOPES)
        ttl = (ttl or "30d")
        days = {"1d": 1, "30d": 30, "1y": 365, "never": None}.get(ttl)
        if days is None and ttl not in ("never",):
            raise TokenError(f"ttl: 1d|30d|1y|never (получено «{ttl}»)")
        now = time.time()
        token = _new_token()
        row_id = PREFIX + token[len(PREFIX):len(PREFIX) + 8]
        expires = now + days * 86400 if days else None
        with self._lock:
            try:
                self._con.execute(
                    "insert into tokens (id, token_hash, name, scopes,"
                    " created_at, expires_at) values (?,?,?,?,?,?)",
                    (row_id, _hash(token), name, json.dumps(scopes), now,
                     expires))
                self._con.commit()
            except sqlite3.IntegrityError:
                raise TokenError("id: коллизия (повторите)")
        return {"id": row_id, "token": token,
                "prefix": row_id, "name": name, "scopes": scopes,
                "created_at": _iso(now),
                "expires_at": _iso(expires),
                "note": "значение показано один раз — сохраните его сейчас"}

    # ------------------------------------------------------------ verify
    def verify(self, token: str) -> Optional[dict]:
        """Валидный (не revoked, не просрочен) → метаданные; иначе None.
        Значение токена наружу не выходит."""
        if not token or not token.startswith(PREFIX):
            return None
        with self._lock:
            r = self._con.execute(
                "select * from tokens where token_hash=?",
                (_hash(token),)).fetchone()
            if r is None:
                return None
            if r["revoked_at"]:
                return None
            exp = r["expires_at"]
            if exp and time.time() > exp:
                return None
            self._con.execute(
                "update tokens set last_used_at=?, last_ip=? where id=?",
                (time.time(), None, r["id"]))  # ip ставит caller
            self._con.commit()
        return self._row(r)

    def touch(self, token_id: str, ip: str):
        with self._lock:
            self._con.execute(
                "update tokens set last_ip=? where id=?", (ip, token_id))
            self._con.commit()

    def _row(self, r: sqlite3.Row) -> dict:
        return {"id": r["id"], "name": r["name"],
                "scopes": json.loads(r["scopes"]),
                "created_at": _iso(r["created_at"]),
                "expires_at": _iso(r["expires_at"]),
                "revoked": bool(r["revoked_at"]),
                "last_used_at": _iso(r["last_used_at"]),
                "last_ip": r["last_ip"]}

    def get(self, token_id: str) -> Optional[dict]:
        with self._lock:
            r = self._con.execute(
                "select * from tokens where id=?",
                (token_id,)).fetchone()
        return self._row(r) if r else None

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._con.execute(
                "select * from tokens order by created_at desc").fetchall()
        return [self._row(r) for r in rows]

    # ------------------------------------------------------------ lifecycle
    def revoke(self, token_id: str) -> bool:
        with self._lock:
            cur = self._con.execute(
                "update tokens set revoked_at=? where id=? and revoked_at is"
                " null", (time.time(), token_id))
            self._con.commit()
            return cur.rowcount > 0

    def rotate(self, token_id: str) -> dict:
        """Rotate = create (те же name/scopes/ttl) + revoke старого —
        атомарно (один lock). Старое значение умирает, новое — one-time."""
        old = self.get(token_id)
        if old is None:
            raise TokenError("токен не найден")
        if old["revoked"]:
            raise TokenError("токен уже отозван")
        now = time.time()
        token = _new_token()
        new_id = PREFIX + token[len(PREFIX):len(PREFIX) + 8]
        with self._lock:
            try:
                self._con.execute(
                    "insert into tokens (id, token_hash, name, scopes,"
                    " created_at, expires_at) values (?,?,?,?,?,?)",
                    (new_id, _hash(token), old["name"],
                     json.dumps(old["scopes"]), now,
                     None if old["expires_at"] is None else
                     now + 30 * 86400))
                self._con.execute(
                    "update tokens set revoked_at=? where id=?",
                    (now, token_id))
                self._con.commit()
            except sqlite3.IntegrityError:
                raise TokenError("id: коллизия (повторите)")
        return {"id": new_id, "token": token, "prefix": new_id,
                "name": old["name"], "scopes": old["scopes"],
                "created_at": _iso(now),
                "expires_at": _iso(None if old["expires_at"] is None else
                                   now + 30 * 86400),
                "revoked_previous": token_id,
                "note": "значение показано один раз — сохраните его сейчас"}

    def renew(self, token_id: str, ttl: str = "30d") -> bool:
        days = {"1d": 1, "30d": 30, "1y": 365, "never": None}.get(ttl)
        if days is None and ttl != "never":
            raise TokenError(f"ttl: 1d|30d|1y|never (получено «{ttl}»)")
        now = time.time()
        with self._lock:
            cur = self._con.execute(
                "update tokens set expires_at=? where id=?",
                (None if days is None else now + days * 86400, token_id))
            self._con.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------ audit
    def add_call(self, token_id: str, method: str, path: str, ip: str,
                 scope: str, status: int):
        """Последние AUDIT_RING вызовов на токен (ring-buffer)."""
        with self._lock:
            self._con.execute(
                "insert into token_calls (token_id, ts, method, path, ip,"
                " scope, status) values (?,?,?,?,?,?,?)",
                (token_id, time.time(), method, path, ip, scope, status))
            self._con.execute(
                "delete from token_calls where token_id=? and id not in"
                " (select id from token_calls where token_id=?"
                " order by ts desc limit ?)",
                (token_id, token_id, AUDIT_RING))
            self._con.commit()

    def audit(self, token_id: str, limit: int = AUDIT_RING) -> list[dict]:
        with self._lock:
            rows = self._con.execute(
                "select ts, method, path, ip, scope, status from"
                " token_calls where token_id=? order by ts desc limit ?",
                (token_id, min(int(limit), AUDIT_RING))).fetchall()
        return [{"ts": _iso(r["ts"]), "method": r["method"],
                 "path": r["path"], "ip": r["ip"], "scope": r["scope"],
                 "status": r["status"]} for r in rows]

    # ------------------------------------------------------------ rate-limit
    def rate_check(self, ip: str, per_min: int) -> tuple[bool, int, int]:
        """Token-bucket per-IP: (allowed, remaining, retry_after_s)."""
        now = time.time()
        q = self._rl.setdefault(ip, deque())
        while q and now - q[0] > 60.0:
            q.popleft()
        limit = max(1, int(per_min))
        if len(q) >= limit:
            return False, 0, int(60.0 - (now - q[0]) + 1)
        q.append(now)
        return True, limit - len(q), 0

    def close(self):
        with self._lock:
            self._con.close()

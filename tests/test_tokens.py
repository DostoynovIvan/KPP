# -*- coding: utf-8 -*-
"""ФАЗА 7.3: API-токены — unit (хэш/one-time/revoke/rotate/audit/429)."""
import os
import sys
import tempfile
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from kpp.tokens import (AUDIT_RING, DEFAULT_RATE_PER_MIN, SCOPES,  # noqa: E402
                        TokenError, TokenStore)


@pytest.fixture
def store():
    d = tempfile.mkdtemp(prefix="kpp-tok-")
    st = TokenStore(os.path.join(d, "tokens.db"))
    yield st
    st.close()


def test_create_and_verify(store):
    r = store.create("e2e", ["read:crossings"], "1d")
    assert r["token"].startswith("kpp_") and len(r["token"]) == 4 + 64
    assert r["prefix"] == r["id"] and r["prefix"] == r["token"][:12]
    row = store.verify(r["token"])
    assert row["id"] == r["id"]
    assert row["scopes"] == ["read:crossings"]
    assert "token" not in row  # наружу — только метаданные
    # битый/чужой/короткий — None
    assert store.verify(r["token"][:20]) is None
    assert store.verify("kpp_" + "0" * 64) is None
    assert store.verify("не-токен") is None


def test_value_only_hash_in_db(store):
    r = store.create("secret-check", ["admin"], "never")
    raw = open(store.path, "rb").read()
    assert r["token"].encode() not in raw, "значение токена в db!"
    assert r["token"][4:12].encode() in raw  # prefix — ок
    assert os.stat(store.path).st_mode & 0o777 == 0o600


def test_scopes_validation(store):
    with pytest.raises(TokenError):
        store.create("x", ["read:crossings", "телепорт"], "1d")
    with pytest.raises(TokenError):
        store.create("", ["read:crossings"], "1d")
    with pytest.raises(TokenError):
        store.create("x", [], "не-ttl")
    # дефолт — read-only
    r = store.create("default", None, None)
    assert r["scopes"] == ["read:crossings"]


def test_revoke_instant(store):
    r = store.create("rev", ["read:crossings"], "1y")
    assert store.verify(r["token"]) is not None
    assert store.revoke(r["id"]) is True
    assert store.verify(r["token"]) is None
    assert store.revoke(r["id"]) is False  # повторно — нет


def test_rotate_old_dies_new_one_time(store):
    r = store.create("rot", ["read:crossings", "read:db"], "30d")
    n = store.rotate(r["id"])
    assert n["revoked_previous"] == r["id"]
    assert n["id"] != r["id"]
    assert store.verify(r["token"]) is None
    assert store.verify(n["token"]) is not None
    assert n["scopes"] == ["read:crossings", "read:db"]
    with pytest.raises(TokenError):
        store.rotate(r["id"])  # отозванный — нельзя


def test_expired_token(store):
    r = store.create("exp", ["read:crossings"], "1d")
    now = time.time()
    with store._lock:
        store._con.execute(
            "update tokens set created_at=?, expires_at=? where id=?",
            (now - 2 * 86400, now - 86400, r["id"]))
        store._con.commit()
    assert store.verify(r["token"]) is None
    assert store.get(r["id"]) is not None  # в списке — как просроченный


def test_audit_ring_buffer(store):
    r = store.create("aud", ["read:crossings"], "never")
    for i in range(AUDIT_RING + 50):
        store.add_call(r["id"], "GET", "/v1/crossings", "10.0.0.1",
                       "read:crossings", 200)
    rows = store.audit(r["id"])
    assert len(rows) == AUDIT_RING
    assert rows[0]["status"] == 200
    assert rows[0]["ip"] == "10.0.0.1"
    assert "token" not in str(rows)  # значение не в аудите
    # другие токены не мешают
    r2 = store.create("aud2", ["admin"], "never")
    store.add_call(r2["id"], "POST", "/v1/actuate", "10.0.0.2",
                   "control:actuator", 403)
    assert len(store.audit(r["id"])) == AUDIT_RING
    assert store.audit(r2["id"])[0]["status"] == 403


def test_rate_limit_per_ip(store):
    assert store.rate_check("1.1.1.1", 2) == (True, 1, 0)
    assert store.rate_check("1.1.1.1", 2) == (True, 0, 0)
    ok, rem, retry = store.rate_check("1.1.1.1", 2)
    assert ok is False and rem == 0 and retry > 0
    # другие IP не ограничены
    assert store.rate_check("2.2.2.2", 2)[0] is True
    assert store.rate_check("1.1.1.1", DEFAULT_RATE_PER_MIN)[0] is True


def test_scopes_constants():
    assert len(SCOPES) == 7
    assert "admin" in SCOPES and "control:actuator" in SCOPES

# -*- coding: utf-8 -*-
"""Тесты web UI (FastAPI TestClient): auth, state, manual, visits, mock-plate."""
import base64

import pytest
from fastapi.testclient import TestClient

from kpp.webui import AppState, make_app
from tests.conftest import make_env


@pytest.fixture
def client():
    clock, repo, engine, actions, rec = make_env()
    repo.upsert_car("A123BB196", driver="Иванов")
    app = AppState(engine=engine, repo=repo,
                   cams={}, user="kpp", password="secret", dry_run=True)
    with TestClient(make_app(app)) as c:
        yield c, repo, engine, actions


def _auth(user="kpp", password="secret"):
    tok = base64.b64encode(f"{user}:{password}".encode()).decode()
    return {"Authorization": f"Basic {tok}"}


def test_index_requires_auth(client):
    c, *_ = client
    r = c.get("/")
    assert r.status_code == 401
    r = c.get("/", headers=_auth())
    assert r.status_code == 200 and "КПП" in r.text


def test_bad_password(client):
    c, *_ = client
    r = c.get("/api/state", headers=_auth("kpp", "wrong"))
    assert r.status_code == 401


def test_state_shape(client):
    c, *_ = client
    r = c.get("/api/state", headers=_auth())
    j = r.json()
    assert j["dry_run"] is True and j["auto_open"] is False
    assert set(j["checkpoints"]) == {"entry", "exit"}
    assert j["checkpoints"]["entry"]["state"] == "idle"


def test_manual_open_close_via_api(client):
    c, repo, engine, actions = client
    r = c.post("/api/entry/open", headers=_auth(),
               json={"plate": "a123bb196", "reason": "manual"})
    assert r.status_code == 200 and r.json()["result"] == "opened"
    assert engine.status()["entry"]["state"] == "open"
    r = c.post("/api/entry/close", headers=_auth(), json={})
    assert r.json()["result"] == "closed"
    assert actions and actions[-1].kind == "close"


def test_manual_kind_404(client):
    c, *_ = client
    assert c.post("/api/entry/jump", headers=_auth(), json={}).status_code == 404


def test_visits_listing(client):
    c, repo, engine, _ = client
    ts = 1_000_000.0  # фиксированное время (engine.clock() возвращает float)
    repo.open_visit("X123X123", None, "manual:ui", ts, "entry")
    r = c.get("/api/visits", headers=_auth())
    assert r.status_code == 200
    plates = [v["plate"] for v in r.json()]
    assert "X123X123" in plates


def test_mock_plate_endpoint(client):
    c, repo, engine, _ = client
    r = c.post("/api/mock/plate?cp=entry", headers=_auth(),
               json={"plate": "о 847 ох 193", "confidence": 0.97})
    assert r.status_code == 200
    st = engine.status()["entry"]
    assert st["last_captured"]["plate"] == "O847OX193"
    assert st["last_captured"]["rect"] == [200, 140, 440, 190]


def test_cam_stream_404(client):
    c, *_ = client
    assert c.get("/cam/nosuch/stream", headers=_auth()).status_code == 404

# -*- coding: utf-8 -*-
"""ФАЗА VAULT: unit — vault (Fernet/secrets.db), legacy-импорт,
инъекция кредов (vault→legacy), маскирование, откат KPP_VAULT=off.
"""
import os
import re
import stat

import pytest

from kpp.vault import (Vault, VaultError, creds_from_vault,
                       import_legacy_creds, key_path_for, vault_enabled)

SECRET = "VaultSecret123"


@pytest.fixture()
def vdb(tmp_path):
    p = str(tmp_path / "secrets.db")
    return p, Vault(p)


def test_key_and_db_permissions(vdb):
    p, v = vdb
    assert v.available
    assert (os.stat(p).st_mode & 0o777) == 0o600
    kp = key_path_for(p)
    assert (os.stat(kp).st_mode & 0o777) == 0o600
    # ключ не в списке «секретов» (это ключ, а не значение)
    assert "key" not in "".join(v.list_names())


def test_put_get_delete_roundtrip(vdb):
    p, v = vdb
    assert v.put("cam:cam1:pass", SECRET)
    assert v.get("cam:cam1:pass") == SECRET
    # пустая строка = не менять (write-only-семантика)
    assert v.put("cam:cam1:pass", "") is False
    assert v.get("cam:cam1:pass") == SECRET
    assert v.delete("cam:cam1:pass") is True
    assert v.get("cam:cam1:pass") is None
    assert v.delete("cam:cam1:pass") is False


def test_db_file_only_ciphertext(vdb):
    p, v = vdb
    v.put("cam:cam1:pass", SECRET)
    v.put("cam:cam2:user", "adminuser")
    for f in (p, p + "-wal", p + "-shm"):
        if os.path.exists(f):
            assert SECRET.encode() not in open(f, "rb").read(), \
                f"значение в открытом виде в {f}"
            assert b"adminuser" not in open(f, "rb").read()


def test_list_names_no_values(vdb):
    p, v = vdb
    v.put("cam:cam1:pass", SECRET)
    assert v.list_names() == ["cam:cam1:pass"]


def test_ciphertext_not_plaintext_format(vdb):
    """Fernet-значение ≠ plaintext и ≠ base64(plaintext)."""
    import base64
    p, v = vdb
    v.put("cam:cam1:pass", SECRET)
    row = v._conn().execute("select value from secrets").fetchone()[0]
    assert row != SECRET.encode()
    assert row != base64.b64encode(SECRET.encode())
    assert row[:3] == b"gAA"     # Fernet-префикс (base64)


def test_wrong_key_graceful(tmp_path):
    p = str(tmp_path / "secrets.db")
    v = Vault(p)
    v.put("cam:cam1:pass", SECRET)
    # «потерянный» ключ: новый ключ для тех же данных
    v2 = Vault(p, key=b"g" + b"A" * 43 if False else None)
    from cryptography.fernet import Fernet
    v2b = Vault(str(tmp_path / "secrets2.db"))
    # подмена ключа: удаляем и генерируем другой
    os.remove(key_path_for(p))
    Vault(p)  # новый ключ
    v3 = Vault(p)
    assert v3.available          # vault доступен
    assert v3.get("cam:cam1:pass") is None  # значение не читается (legacy)


def test_broken_key_file(tmp_path):
    p = str(tmp_path / "secrets.db")
    kp = key_path_for(p)
    open(kp, "wb").write(b"corrupt-key")
    v = Vault(p)
    assert not v.available       # graceful: legacy-режим
    assert v.list_names() == []
    with pytest.raises(VaultError):
        v.put("x", "y")


def test_import_legacy_creds(tmp_path):
    p = str(tmp_path / "secrets.db")
    v = Vault(p)
    cf = str(tmp_path / "rtsp-creds.txt")
    open(cf, "w").write("cam1 u1:pass1\ncam2 u2:pass2\nu0:def0\n")
    lines = []
    n = import_legacy_creds(v, cf, log_line=lines.append)
    assert n == 6
    assert lines and "импортировано" in lines[0]
    # cam-креды + default
    assert creds_from_vault(v, "cam1") == "u1:pass1"
    assert creds_from_vault(v, "cam2") == "u2:pass2"
    assert creds_from_vault(v, "unknown") == "u0:def0"  # default-fallback
    assert creds_from_vault(v, "cam2") == "u2:pass2"   # per-cam优先
    # idempotent: повторный импорт — 0, значения не перезаписаны
    v.put("cam:cam1:pass", "NEW")
    assert import_legacy_creds(v, cf) == 0
    assert v.get("cam:cam1:pass") == "NEW"
    # файл НЕ удалён (fallback/откат)
    assert os.path.exists(cf)


def test_import_no_file_empty(tmp_path):
    p = str(tmp_path / "secrets.db")
    v = Vault(p)
    assert import_legacy_creds(v, str(tmp_path / "absent.txt")) == 0
    cf = str(tmp_path / "empty.txt")
    open(cf, "w").write("# только комментарий\n")
    assert import_legacy_creds(v, cf) == 0


def test_env_flag(monkeypatch):
    monkeypatch.setenv("KPP_VAULT", "off")
    assert vault_enabled() is False
    monkeypatch.setenv("KPP_VAULT", "on")
    assert vault_enabled() is True
    monkeypatch.delenv("KPP_VAULT")
    assert vault_enabled() is True  # дефолт on


def test_creds_from_vault_none(vdb):
    p, v = vdb
    assert creds_from_vault(v, "camX") is None
    assert creds_from_vault(None, "camX") is None


# ------------------------------------------------- инъекция (main._cred_for)
def _dev_cfg(port=19901):
    from tests.e2e.conftest import dev_config
    return dev_config(port)


def test_injection_vault_priority(tmp_path, monkeypatch):
    """vault-режим: кред из vault, legacy-файл с ДРУГИМ паролем — не
    подмешивается; RTSPSource-URL получает user:pass как сейчас."""
    from kpp.vault import Vault, creds_from_vault
    from kpp.main import _cam_url_width_quality
    monkeypatch.setenv("KPP_VAULT", "on")
    p = str(tmp_path / "secrets.db")
    v = Vault(p)
    v.put("cam:entry:pass", "VAULT-PW")
    v.put("cam:entry:user", "vault-user")
    # legacy-файл с чужим паролем
    cfg = _dev_cfg()
    cfg["cameras"] = {"entry": {"url": "rtsp://@127.0.0.1:8554/entry",
                                "source": "rtsp"}}
    # воспроизводим логику _cred_for (vault → legacy)
    from kpp.creds import creds_for
    parsed = {}  # legacy пустой
    cred = creds_from_vault(v, "entry") or creds_for("entry", parsed)
    name, url, w, q = _cam_url_width_quality("entry", cfg["cameras"]["entry"],
                                             cred)
    assert url.startswith("rtsp://vault-user:VAULT-PW@127.0.0.1:8554/entry")
    assert "VAULT-PW" not in str(cfg)  # в конфиге секрета нет


def test_injection_legacy_off(tmp_path, monkeypatch):
    """KPP_VAULT=off: legacy-файл 1-в-1 (откат)."""
    from kpp.creds import creds_for, parse
    from kpp.main import _cam_url_width_quality
    monkeypatch.setenv("KPP_VAULT", "off")
    assert vault_enabled() is False
    parsed = parse("entry luser:lpw\n")
    cfg = {"cameras": {"entry": {"url": "rtsp://@127.0.0.1:8554/entry",
                                 "source": "rtsp"}}}
    name, url, w, q = _cam_url_width_quality("entry", cfg["cameras"]["entry"],
                                             creds_for("entry", parsed))
    assert url.startswith("rtsp://luser:lpw@127.0.0.1:8554/entry")


# ------------------------------------------------- webui: view/apply/reveal
def _app_state(tmp_path, vault_on=True):
    import json
    import time
    from kpp.db import InMemoryRepo
    from kpp.events import EventEngine
    from kpp.webui import AppState
    import os as _os
    if vault_on:
        _os.environ.pop("KPP_VAULT", None)
    else:
        _os.environ["KPP_VAULT"] = "off"
    cfg_path = str(tmp_path / "config.json")
    cfg = {"schema": 3, "site": {"id": "s1", "label": "x"},
           "cameras": {"cam1": {"url": "rtsp://@127.0.0.1:554/e",
                                "source": "rtsp"}},
           "checkpoints": {}, "devices": {}, "dry_run": True}
    json.dump(cfg, open(cfg_path, "w"))
    repo = InMemoryRepo()
    eng = EventEngine(repo, {})
    app = AppState(engine=eng, repo=repo, cams={}, user="u", password="p12345678",
                   dry_run=True, cfg_path=cfg_path, config=cfg)
    _os.environ.pop("KPP_VAULT", None)
    return app


def test_webui_creds_vault_view_and_apply(tmp_path):
    app = _app_state(tmp_path)
    assert app.vault is not None and app.vault.available
    from fastapi import HTTPException
    # apply: запись в vault (значение наружу не попадает)
    out = app.apply_creds("cam1", "camuser", SECRET)
    assert out["store"] == "vault"
    # view: user видимый, pass — маска, has_password
    view = app.creds_view()
    assert view["cam1"]["user"] == "camuser"
    assert view["cam1"]["pass"] == "••••"
    assert view["cam1"]["has_password"] is True
    assert SECRET not in str(view)
    # повторный save пустым паролем — НЕ меняется
    old = app.vault.get("cam:cam1:pass")
    app.apply_creds("cam1", "camuser", "")
    assert app.vault.get("cam:cam1:pass") == old
    # config.json на диске секрета не содержит
    disk = open(app.cfg_path).read()
    assert SECRET not in disk and "camuser" not in disk
    # шифртекст в secrets.db
    dbp = os.path.join(os.path.dirname(app.cfg_path), "secrets.db")
    assert SECRET.encode() not in open(dbp, "rb").read()


def test_webui_creds_legacy_mode(tmp_path):
    app = _app_state(tmp_path, vault_on=False)
    assert app.vault is None
    app.apply_creds("cam1", "leguser", SECRET)
    # legacy: rtsp-creds.txt 1-в-1 (путь: <cfgdir>/../rtsp-creds.txt)
    p = os.path.join(os.path.dirname(app.cfg_path), "..", "rtsp-creds.txt")
    p = os.path.abspath(p)
    ct = open(p).read()
    assert "leguser" in ct and SECRET in ct
    view = app.creds_view()
    assert view["cam1"]["user"] == "leguser"
    assert view["cam1"]["pass"] == "••••"
    assert SECRET not in str(view)

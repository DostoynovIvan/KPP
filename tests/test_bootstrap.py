# -*- coding: utf-8 -*-
"""ФАЗА 7.7: unit — bootstrap (wizard-конфиг/CLI init) + backup/restore."""
import io
import json
import logging
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from kpp.backup import BackupError, make_backup, restore  # noqa: E402
from kpp.bootstrap import (BootstrapError, build_config,  # noqa: E402
                           wizardless_init)

CPS = [{"id": "cp1", "label": "Въезд", "kind": "entry"},
       {"id": "cp2", "label": "Выезд", "kind": "exit"}]


# ------------------------------------------------------------------ config
def test_build_config_dry():
    cfg = build_config("Объект", "admin", "secret123", CPS, mode="dry")
    assert cfg["schema"] == 3
    assert cfg["dry_run"] is True
    assert cfg["devices"] == {"dry1": {"kind": "dry", "enabled": True}}
    assert cfg["site"]["label"] == "Объект"
    cp1 = cfg["checkpoints"]["cp1"]
    assert cp1["kind"] == "entry" and cp1["label"] == "Въезд"
    # каналы: before/after + open/close, уникальные per cp
    assert cp1["sensors"]["s1"]["channel"] == 0
    assert cp1["actuators"]["a2"]["channel"] == 1
    assert cfg["checkpoints"]["cp2"]["sensors"]["s1"]["channel"] == 2
    assert cfg["ui"]["user"] == "admin"


def test_build_config_live_modbus():
    cfg = build_config("O", "u", "secret123", CPS, mode="live",
                       modbus={"host": "192.0.2.10", "port": 1502,
                               "unit": 3})
    assert cfg["dry_run"] is False
    mb = cfg["devices"]["modbus1"]
    assert mb["kind"] == "ipcon-modbus" and mb["host"] == "192.0.2.10"
    assert mb["port"] == 1502 and mb["unit"] == 3
    assert cfg["checkpoints"]["cp1"]["sensors"]["s1"]["device"] == "modbus1"


def test_build_config_errors():
    with pytest.raises(BootstrapError):
        build_config("O", "u", "short", CPS)          # пароль < 8
    with pytest.raises(BootstrapError):
        build_config("O", "u", "secret123", [])       # нет чекпоинтов
    with pytest.raises(BootstrapError):
        build_config("O", "u", "secret123",
                     [{"kind": "entry"}, {"kind": "entry"}])  # дубль kind
    with pytest.raises(BootstrapError):
        build_config("O", "u", "secret123", CPS, mode="live",
                     modbus={})                       # live без host
    with pytest.raises(BootstrapError):
        build_config("O", "u", "secret123",
                     [{"id": "x", "kind": "entry"}, {"id": "x", "kind": "exit"}])


def test_wizardless_writes_0600_and_vault(tmp_path):
    cfg_path = str(tmp_path / "config.json")
    cfg = wizardless_init(cfg_path, "T", "admin", "secret123", mode="dry")
    assert cfg["checkpoints"]
    assert oct(os.stat(cfg_path).st_mode & 0o777) == "0o600"
    assert os.path.isfile(str(tmp_path / "secrets.db"))
    assert os.path.isfile(str(tmp_path / ".vault.key"))
    with pytest.raises(BootstrapError):  # не затирает существующий
        wizardless_init(cfg_path, "T", "admin", "secret123")


# ------------------------------------------------------------------ backup
def _mk_env(tmp_path, **over):
    wizardless_init(str(tmp_path / "config.json"), "T", "admin", "secret123",
                    **over)
    return tmp_path


def test_backup_restore_roundtrip(tmp_path):
    d = _mk_env(tmp_path)
    z = make_backup(str(d))
    assert oct(os.stat(z).st_mode & 0o777) == "0o600"
    names = set(zipfile.ZipFile(z).namelist())
    assert "config.json" in names and ".vault.key" in names
    assert "kpp-backup.json" in names
    # изменение → restore → 1-в-1
    cfg_p = str(d / "config.json")
    cfg = json.load(open(cfg_p))
    cfg["site"]["label"] = "ИЗМЕНЕНО"
    json.dump(cfg, open(cfg_p, "w"))
    restored = restore(z, str(d))
    assert "config.json" in restored
    back = json.load(open(cfg_p))
    assert back["site"]["label"] == "T"
    # откат-копия текущего (изменённого) конфига
    assert [f for f in os.listdir(d) if "pre-restore-" in f]


def test_backup_requires_config(tmp_path):
    with pytest.raises(BackupError):
        make_backup(str(tmp_path))


def test_restore_bad_checksum(tmp_path):
    d = _mk_env(tmp_path)
    z = make_backup(str(d))
    # подмена файла в zip (сумма не совпадёт)
    tmp = str(tmp_path / "tampered.zip")
    with zipfile.ZipFile(z) as zin, \
            zipfile.ZipFile(tmp, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "config.json":
                data = data.replace(b'"T"', b'"X"")')
            zout.writestr(item, data)
    with pytest.raises(BackupError, match="сумма"):
        restore(tmp, str(tmp_path / "out"))


def test_restore_missing_file(tmp_path):
    d = _mk_env(tmp_path)
    z = make_backup(str(d))
    tmp = str(tmp_path / "nokey.zip")
    with zipfile.ZipFile(z) as zin, \
            zipfile.ZipFile(tmp, "w") as zout:
        for item in zin.infolist():
            if item.filename == ".vault.key":
                continue
            zout.writestr(item, zin.read(item.filename))
        # манифест всё ещё ждёт .vault.key
    with pytest.raises(BackupError, match="отсутствует"):
        restore(tmp, str(tmp_path / "out"))


def test_backup_no_secrets_in_log(tmp_path, caplog):
    d = _mk_env(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="kpp"):
        make_backup(str(d))
        restore(make_backup(str(d)), str(d))
    out = caplog.text
    assert "secret123" not in out
    assert "cliadmin" not in out

# -*- coding: utf-8 -*-
"""ФАЗА 6: rtsp-creds.txt — parse/write, back-compat, 0600, без значений в API-строках."""
import os

from kpp.creds import creds_for, parse, render, read_file, write_file


def test_parse_plain_line_backcompat():
    p = parse("admin:hik123\n")
    assert p == {"__default__": "admin:hik123"}
    assert creds_for("entry", p) == "admin:hik123"
    assert creds_for("exit", p) == "admin:hik123"


def test_parse_per_camera():
    p = parse("entry a:1\nexit b:2\n")
    assert creds_for("entry", p) == "a:1"
    assert creds_for("exit", p) == "b:2"
    assert creds_for("other", p) == ""


def test_parse_per_camera_fallback_default():
    p = parse("user:pass\nentry a:1\n")
    assert creds_for("entry", p) == "a:1"
    assert creds_for("exit", p) == "user:pass"   # дефолт
    assert creds_for("x", p) == "user:pass"


def test_parse_comments_empty_duplicates():
    p = parse("# коммент\n\nentry a:1\nentry b:2\n")
    assert creds_for("entry", p) == "b:2"        # последняя выигрывает


def test_render_roundtrip():
    p = {"__default__": "u:p", "entry": "a:1", "exit": "b:2"}
    t = render(p)
    assert parse(t) == p


def test_write_file_0600_backup_atomic(tmp_path):
    f = str(tmp_path / "rtsp-creds.txt")
    bak = write_file(f, {"__default__": "u:p"}, backup=True)
    assert bak == ""                              # файла не было
    assert oct(os.stat(f).st_mode & 0o777) == "0o600"
    with open(f) as fh:
        assert fh.read() == "u:p\n"
    bak = write_file(f, {"entry": "a:1"}, backup=True)
    assert os.path.exists(bak)                    # бэкап создан
    assert read_file(f) == {"entry": "a:1"}
    # значения не утекают в имя бэкапа/путь
    assert "a:1" not in bak and "u:p" not in bak


def test_read_missing_file(tmp_path):
    assert read_file(str(tmp_path / "нет.txt")) == {}


def test_no_value_in_error_strings(tmp_path):
    # writer не бросает исключение со значениеми в message
    f = str(tmp_path / "c.txt")
    write_file(f, {"entry": "секрет:слово"})
    try:
        write_file("/нет/каталога/c.txt", {"entry": "секрет:слово"})
    except OSError as e:
        assert "секрет" not in str(e)
        assert "слово" not in str(e)

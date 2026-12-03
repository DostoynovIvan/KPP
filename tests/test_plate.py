# -*- coding: utf-8 -*-
"""Тесты нормализации/классификации номеров."""
from kpp.plate import (MockRecognizer, classify, cyr_to_lat, make_result,
                       normalize_plate)


def test_normalize_cyrillic():
    assert normalize_plate("а 123 вв 196") == "A123BB196"


def test_normalize_dash_spaces():
    assert normalize_plate("А123-ВС196") == "A123BC196"


def test_normalize_garbage():
    assert normalize_plate("!@#") == ""
    assert normalize_plate("") == ""
    assert normalize_plate(None) == ""


def test_classify_ru():
    assert classify("A123BC196") == "RU"
    assert classify("O847OX193") == "RU"


def test_classify_ru_3digit_region():
    assert classify("A123BC199") == "RU"


def test_classify_kz():
    assert classify("AA123A") == "KZ"


def test_classify_by():
    assert classify("1234AA") == "BY"


def test_classify_eu():
    assert classify("DE1234567") == "EU"
    assert classify("FRAB12345") == "EU"


def test_classify_other():
    assert classify("ABC123") == "OTHER"


def test_classify_unknown():
    assert classify("") == "UNKNOWN"
    assert classify("AB") == "UNKNOWN"


def test_make_result_fields():
    r = make_result("а 123 вв 196", confidence=0.9, rect=(1, 2, 3, 4))
    assert r.plate == "A123BB196"
    assert r.country == "RU"
    assert r.usable
    assert r.rect == (1, 2, 3, 4)


def test_mock_recognizer_queue():
    m = MockRecognizer()
    assert m.recognize(1.0) is None
    m.push("AA123A")
    r = m.recognize(1.5)
    assert r is not None and r.plate == "AA123A" and r.ts == 1.5
    assert m.recognize(2.0) is None


def test_hik_placeholder_raises():
    import pytest
    from kpp.plate import HikAnprRecognizer
    with pytest.raises(NotImplementedError):
        HikAnprRecognizer()

# -*- coding: utf-8 -*-
"""ФАЗА 5: отчёт — xlsx/csv/docx/pdf строятся, разделы на месте,
числа совпадают с аналитикой (кросс-чек с тем же seed)."""
import csv
import os
import zipfile

from kpp.report_builder import ReportFilter, build

from .test_analytics import T0, T1, Ticker, _seed


def _build(td):
    repo = _seed(Ticker(T0))
    f = ReportFilter(t0=T0, t1=T1, title="Аналитика КПП (тест)")
    return repo, build(repo, f, td, fmts=["xlsx", "csv", "docx", "pdf"])


def _xlsx_cell(ws, first_col: str):
    for row in ws.iter_rows(min_row=2, values_only=True):
        if row[0] == first_col:
            return row[1]
    return None


def test_xlsx_sheets_and_numbers(tmp_path):
    repo, out = _build(str(tmp_path))
    from openpyxl import load_workbook
    wb = load_workbook(out["xlsx"])
    sheets = set(wb.sheetnames)
    assert {"Часы", "Качество", "Пребывание", "Пропуски",
            "Инциденты", "Инциденты последние", "DI"} <= sheets
    # кросс-чек: 3+ числа совпадают с analytics
    sw = wb["Сводка"]
    assert _xlsx_cell(sw, "Событий") == 9
    assert _xlsx_cell(sw, "В базе") == 5
    cars = list(wb["Машины"].iter_rows(min_row=2, values_only=True))
    assert cars[0][0] == "A123BB196" and cars[0][4] == "07.12 12:10"  # ts-баг (мс) не вернулся
    ch = list(wb["Часы"].iter_rows(min_row=2, values_only=True))
    assert (10, 1, 1) in ch                     # 10ч: 1 въезд, 1 выезд
    pr = wb["Пропуски"]
    assert _xlsx_cell(pr, "Выдано за период") == 2
    assert _xlsx_cell(pr, "Просроченные без проезда") == 1
    inc = wb["Инциденты"]
    assert _xlsx_cell(inc, "Всего") == 5
    di = wb["DI"]
    assert _xlsx_cell(di, "Замыканий DI0–3 за период") == 7
    assert _xlsx_cell(di, "Сработок без проезда (ложные?)") == 1


def test_csv_rows_and_columns(tmp_path):
    repo, out = _build(str(tmp_path))
    with open(out["csv"], newline="", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["time", "camera (cp)", "plate", "in_db",
                       "confidence", "conf_bin", "format", "driver", "source"]
    data = rows[1:]
    # фАЗА 7.4: после проездов — разделы «# Пребывание: …»
    crossing_rows = data[:9]
    assert len(crossing_rows) == 9
    assert any(r and r[0].startswith("# Пребывание: визиты") for r in data[9:])
    assert any(r and r[0].startswith("# Пребывание: по машинам") for r in data[9:])
    first = crossing_rows[0]
    assert first[0] == "01.12 10:00"              # ts в секундах, не в мс
    assert first[2] == "A123BB196" and first[4] == "0.950"
    assert first[5] == "≥0.9" and first[6] == "RU"
    # неизвестный BY-номер
    by_row = [r for r in crossing_rows if r[2] == "1234AA"][0]
    assert by_row[6] == "BY" and by_row[3] == "0"


def test_docx_pdf_open(tmp_path):
    repo, out = _build(str(tmp_path))
    # docx: zip с document.xml, внутри секции аналитики
    assert zipfile.is_zipfile(out["docx"])
    with zipfile.ZipFile(out["docx"]) as z:
        xml = z.read("word/document.xml").decode("utf-8")
    for sec in ("Инциденты", "DI", "Пропуски"):
        assert sec in xml
    # pdf: магическое число + не пустой
    with open(out["pdf"], "rb") as fh:
        head = fh.read(5)
    assert head == b"%PDF-"
    assert os.path.getsize(out["pdf"]) > 1000

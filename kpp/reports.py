# -*- coding: utf-8 -*-
"""Управленческие отчёты КПП: docx (python-docx) и pdf (reportlab, Cyrillic).

Содержимое: период, сводка (заезды/выезды/пребывания/сейчас на территории),
таблица по машинам (кто, когда заехал/выехал, сколько был), инциденты.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Optional

from .db import INCIDENT_KINDS, Event, Visit


def _fmt_ts(ts: float) -> str:
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts)) if ts else "—"


def _fmt_dur(s: float) -> str:
    if s <= 0:
        return "—"
    h, rem = divmod(int(s), 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h} ч {m} мин"
    if m:
        return f"{m} мин"
    return f"{sec} с"


@dataclass
class ReportData:
    t0: float
    t1: float
    visits: list = field(default_factory=list)
    incidents: list = field(default_factory=list)
    on_site_now: list = field(default_factory=list)
    title: str = "Отчёт КПП"

    @property
    def closed_visits(self) -> list:
        return [v for v in self.visits if v.exit_ts is not None]

    @property
    def entry_count(self) -> int:
        return len(self.visits)

    def stats_by_plate(self) -> dict:
        out: dict[str, dict] = {}
        for v in self.closed_visits:
            s = out.setdefault(v.plate, {"plate": v.plate, "entries": 0,
                                         "total_s": 0.0, "driver": "",
                                         "last_in": 0.0})
            s["entries"] += 1
            s["total_s"] += v.duration_s
            s["last_in"] = max(s["last_in"], v.entry_ts)
        return out


def build_report(repo, t0: float, t1: float, title: str = "Отчёт КПП") -> ReportData:
    visits = repo.visits_between(t0, t1)
    incidents = repo.events_between(t0, t1, kinds=INCIDENT_KINDS)
    on_site = repo.open_visits()
    return ReportData(t0=t0, t1=t1, visits=visits, incidents=incidents,
                      on_site_now=on_site, title=title)


# --------------------------------------------------------------------------- DOCX
def _docx_table(doc, rows):
    t = doc.add_table(rows=1, cols=len(rows[0]))
    t.style = "Light Grid Accent 1"
    for i, x in enumerate(rows[0]):
        t.rows[0].cells[i].text = x
    for r in rows[1:]:
        cells = t.add_row().cells
        for i, x in enumerate(r):
            cells[i].text = str(x)
    return t


def to_docx(rd: ReportData, path: str):
    from docx import Document

    doc = Document()
    doc.add_heading(rd.title, level=0)
    doc.add_paragraph(
        f"Период: {_fmt_ts(rd.t0)} — {_fmt_ts(rd.t1)}\n"
        f"Сформирован: {_fmt_ts(time.time())}")

    doc.add_heading("Сводка", level=1)
    closed = rd.closed_visits
    p = doc.add_paragraph()
    p.add_run(f"Проездов (въездов): {rd.entry_count}\n").bold = True
    p.add_run(f"Закрытых пребываний: {len(closed)}\n")
    avg = sum(v.duration_s for v in closed) / len(closed) if closed else 0.0
    p.add_run(f"Среднее пребывание: {_fmt_dur(avg)}\n")
    p.add_run(f"Сейчас на территории: {len(rd.on_site_now)}")

    if rd.on_site_now:
        doc.add_heading("Сейчас на территории", level=1)
        _docx_table(doc,
                    [["Номер", "Въезд (чекпоинт)", "Источник"]]
                    + [[v.plate, f"{_fmt_ts(v.entry_ts)} ({v.entry_cp})", v.source]
                       for v in rd.on_site_now])

    doc.add_heading("Пребывания", level=1)
    if closed:
        _docx_table(doc,
                    [["Номер", "Заезд", "Выезд", "Время на территории", "Источник"]]
                    + [[v.plate, _fmt_ts(v.entry_ts), _fmt_ts(v.exit_ts or 0),
                        _fmt_dur(v.duration_s), v.source]
                       for v in sorted(closed, key=lambda x: x.entry_ts)])

    doc.add_heading("Инциденты", level=1)
    if rd.incidents:
        _docx_table(doc,
                    [["Время", "Вид", "Чекпоинт", "Номер", "Детали"]]
                    + [[_fmt_ts(e.ts), e.kind, e.cp, e.plate, e.detail]
                       for e in sorted(rd.incidents, key=lambda x: x.ts)])
    else:
        doc.add_paragraph("Инцидентов не было.")

    doc.save(path)
    return path


# --------------------------------------------------------------------------- PDF
_RU_FONT_CACHE = None


def _ru_pdf_path(path: str, rd: ReportData):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer, Table,
                                    TableStyle)

    page = landscape(A4)
    pdfmetrics.registerFont(
        TTFont("DejaVu", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
    pdfmetrics.registerFont(
        TTFont("DejaVu-Bold", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"))
    styles = getSampleStyleSheet()
    body = ParagraphStyle("ru", parent=styles["BodyText"], fontName="DejaVu",
                          fontSize=9, leading=12)
    bold = ParagraphStyle("rub", parent=body, fontName="DejaVu-Bold")

    doc = SimpleDocTemplate(path, pagesize=page, leftMargin=12 * mm,
                            rightMargin=12 * mm, topMargin=12 * mm,
                            bottomMargin=12 * mm)
    els = []
    els.append(Paragraph(rd.title, ParagraphStyle("h", parent=styles["Title"],
                                                  fontName="DejaVu-Bold", fontSize=18)))
    els.append(Paragraph(
        f"Период: {_fmt_ts(rd.t0)} — {_fmt_ts(rd.t1)}<br/>"
        f"Сформирован: {_fmt_ts(time.time())}", body))
    els.append(Spacer(1, 4 * mm))

    closed = rd.closed_visits
    avg = sum(v.duration_s for v in closed) / len(closed) if closed else 0.0
    els.append(Paragraph("Сводка", bold))
    els.append(Paragraph(
        f"Проездов (въездов): {rd.entry_count}<br/>"
        f"Закрытых пребываний: {len(closed)}<br/>"
        f"Среднее пребывание: {_fmt_dur(avg)}<br/>"
        f"Сейчас на территории: {len(rd.on_site_now)}", body))
    els.append(Spacer(1, 3 * mm))

    def table(rows):
        data = [[Paragraph(c, body) for c in rows[0]]]
        data += [[Paragraph(c, body) for c in r] for r in rows[1:]]
        t = Table(data, repeatRows=1)
        t.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9e2f3")),
            ("FONTNAME", (0, 0), (-1, 0), "DejaVu-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return t

    if rd.on_site_now:
        els.append(Paragraph("Сейчас на территории", bold))
        els.append(table([
            ["Номер", "Въезд (чекпоинт)", "Источник"]]
            + [[v.plate, f"{_fmt_ts(v.entry_ts)} ({v.entry_cp})", v.source]
               for v in rd.on_site_now]))
        els.append(Spacer(1, 3 * mm))

    els.append(Paragraph("Пребывания", bold))
    if closed:
        els.append(table(
            [["Номер", "Заезд", "Выезд", "Время на территории", "Источник"]]
            + [[v.plate, _fmt_ts(v.entry_ts), _fmt_ts(v.exit_ts or 0),
                _fmt_dur(v.duration_s), v.source]
               for v in sorted(closed, key=lambda x: x.entry_ts)]))
    else:
        els.append(Paragraph("Пребываний за период нет.", body))
    els.append(Spacer(1, 3 * mm))

    els.append(Paragraph("Инциденты", bold))
    if rd.incidents:
        els.append(table(
            [["Время", "Вид", "Чекпоинт", "Номер", "Детали"]]
            + [[_fmt_ts(e.ts), e.kind, e.cp, e.plate, e.detail]
               for e in sorted(rd.incidents, key=lambda x: x.ts)]))
    else:
        els.append(Paragraph("Инцидентов не было.", body))

    doc.build(els)
    return path


def write_report(repo, t0: float, t1: float, out_dir: str,
                 title: str = "Отчёт КПП") -> dict:
    """Собирает и пишет docx+pdf. Возвращает {'docx': path, 'pdf': path}."""
    import os
    os.makedirs(out_dir, exist_ok=True)
    rd = build_report(repo, t0, t1, title)
    stamp = time.strftime("%Y-%m-%d_%H%M", time.localtime(t1))
    base = f"kpp_report_{stamp}"
    docx = to_docx(rd, os.path.join(out_dir, base + ".docx"))
    pdf = _ru_pdf_path(os.path.join(out_dir, base + ".pdf"), rd)
    return {"docx": docx, "pdf": pdf}

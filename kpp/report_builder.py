# -*- coding: utf-8 -*-
"""Конструктор отчётов КПП на живом LPR (LegacyDB.LPREVENTS) + наших KPP_*.

Данные:
  LPREVENTS — события LPR системы «Автосшал» (живая, 381k+ строк):
    TIMESTAMP_ (epoch ms), VIDEOCHANNEL (0=.60, 1=.64), NUMBER,
    REFCARID (>0 = номер в базе CARS), DIRECTION (ориентация съёма:
    2/1/8/4 — «сверху вниз»/«снизу вверх», НЕ въезд/выезд — финальная
    логика будет выведена shadow-мониторингом), CONFIDENCE.
  CARS — база машин (OWNER/ORG, ACCESS).
  KPP_VISITS / KPP_EVENTS — наши ручные события и аудит.

Форматы: docx, pdf, xlsx, csv. Фильтры: период, камера, номер(а),
в-базе/не-в-базе.
"""
from __future__ import annotations

import csv
import os
import time
from dataclasses import dataclass, field
from typing import Optional

VC_NAMES = {0: "Въезд (.60)", 1: "Выезд (.64)"}


def _fmt_ts(ts_ms: Optional[float]) -> str:
    if not ts_ms:
        return "—"
    return time.strftime("%d.%m %H:%M", time.localtime(ts_ms / 1000.0))


@dataclass
class ReportFilter:
    t0: float
    t1: float
    vc: Optional[int] = None        # None = обе камеры
    plates: list = field(default_factory=list)  # нормализованные
    in_db: Optional[str] = None     # None|'known'|'unknown'
    limit: int = 5000
    title: str = "Отчёт КПП"


def _conn(repo_cfg: dict):
    import firebirdsql
    params = {k: repo_cfg[k] for k in ("host", "port", "database",
                                       "user", "password", "page_size")}
    return firebirdsql.connect(**params, timeout=30)


def query_events(repo_cfg: dict, f: ReportFilter) -> list[dict]:
    conn = _conn(repo_cfg)
    try:
        cur = conn.cursor()
        limit = int(f.limit)
        sql = (f"select first {limit} e.ID, e.TIMESTAMP_, e.VIDEOCHANNEL, "
               "e.NUMBER, e.REFCARID, e.DIRECTION, e.CONFIDENCE, "
               "c.OWNER, c.ACCESS from LPREVENTS e "
               "left join CARS c on c.ID = e.REFCARID "
               "where e.TIMESTAMP_ >= ? and e.TIMESTAMP_ < ?")
        params: list = [int(f.t0 * 1000), int(f.t1 * 1000)]
        if f.vc is not None:
            sql += " and e.VIDEOCHANNEL = ?"
            params.append(int(f.vc))
        if f.plates:
            marks = ",".join("?" * len(f.plates))
            sql += f" and e.NUMBER in ({marks})"
            params += f.plates
        if f.in_db == "known":
            sql += " and e.REFCARID > 0"
        elif f.in_db == "unknown":
            sql += " and (e.REFCARID is null or e.REFCARID = 0)"
        cur.execute(sql, params)
        out = []
        for (eid, ts, vc, num, ref, direction, conf, owner, access) \
                in cur.fetchall():
            out.append({
                "id": eid, "ts_ms": ts, "vc": vc,
                "plate": (num or "").strip().upper(),
                "in_db": bool(ref), "driver": owner or "",
                "direction": direction, "confidence": conf or 0.0,
                "ts": (ts or 0) / 1000.0,
            })
        return out
    finally:
        try:
            conn.close()
        except Exception:
            pass


def summarize(events: list[dict]) -> dict:
    total = len(events)
    known = sum(1 for e in events if e["in_db"])
    by_vc = {}
    for e in events:
        by_vc.setdefault(e["vc"], {"total": 0, "known": 0})
        by_vc[e["vc"]]["total"] += 1
        if e["in_db"]:
            by_vc[e["vc"]]["known"] += 1
    cars: dict[str, dict] = {}
    for e in events:
        s = cars.setdefault(e["plate"], {"plate": e["plate"], "n": 0,
                                         "known": e["in_db"],
                                         "driver": e["driver"],
                                         "last": e["ts"]})
        s["n"] += 1
        s["known"] = s["known"] or e["in_db"]
        s["driver"] = s["driver"] or e["driver"]
        s["last"] = max(s["last"], e["ts"])
    by_day = {}
    for e in events:
        d = time.strftime("%d.%m.%Y", time.localtime(e["ts"]))
        by_day.setdefault(d, {"total": 0, "known": 0})
        by_day[d]["total"] += 1
        if e["in_db"]:
            by_day[d]["known"] += 1
    return {
        "total": total, "known": known,
        "unknown": total - known,
        "known_pct": (100.0 * known / total) if total else 0.0,
        "by_vc": by_vc, "cars": cars, "by_day": by_day,
    }


# --------------------------------------------------------------------------- writers
def write_docx(rd_sum: dict, f: ReportFilter, out: str,
               top_n: int = 30):
    from docx import Document
    doc = Document()
    doc.add_heading(rd_sum_title(rd_sum, f), level=0)
    _docx_summary(doc, rd_sum, f)
    _docx_table(doc, "По дням",
                [["Дата", "Событий", "В базе", "Не в базе"]]
                + [[d, s["total"], s["known"], s["total"] - s["known"]]
                   for d, s in sorted(rd_sum["by_day"].items())])
    _docx_table(doc, "Топ машин",
                [["Номер", "Поездок", "Статус", "Водитель/орг", "Последний"]]
                + [[c["plate"], c["n"],
                    "в базе" if c["known"] else "НЕ в базе",
                    c["driver"], _fmt_ts(c["last"] * 1000)]
                   for c in sorted(rd_sum["cars"].values(),
                                   key=lambda x: -x["n"])[:top_n]])
    doc.save(out)
    return out


def rd_sum_title(rd_sum: dict, f: ReportFilter) -> str:
    vc = "обе камеры" if f.vc is None else VC_NAMES.get(f.vc, str(f.vc))
    return (f"{f.title}\n{time.strftime('%d.%m.%Y %H:%M', time.localtime(f.t0))} — "
            f"{time.strftime('%d.%m.%Y %H:%M', time.localtime(f.t1))} · {vc}")


def _docx_summary(doc, rd_sum: dict, f: ReportFilter):
    doc.add_heading("Сводка", level=1)
    p = doc.add_paragraph()
    p.add_run(f"Событий LPR: {rd_sum['total']}\n").bold = True
    for vc, s in sorted(rd_sum["by_vc"].items()):
        p.add_run(f"  {VC_NAMES.get(vc, vc)}: {s['total']} "
                  f"(в базе {s['known']})\n")
    p.add_run(f"Номер в базе: {rd_sum['known']} ({rd_sum['known_pct']:.1f}%)")
    p.add_run(f" · не в базе: {rd_sum['unknown']}")
    p.add_run(f" · машин всего: {len(rd_sum['cars'])}")


def _docx_table(doc, title, rows):
    if not rows:
        return
    doc.add_heading(title, level=1)
    t = doc.add_table(rows=1, cols=len(rows[0]))
    t.style = "Light Grid Accent 1"
    for i, x in enumerate(rows[0]):
        t.rows[0].cells[i].text = str(x)
    for r in rows[1:]:
        cells = t.add_row().cells
        for i, x in enumerate(r):
            cells[i].text = str(x)


def write_pdf(rd_sum: dict, f: ReportFilter, out: str, top_n: int = 30):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    pdfmetrics.registerFont(TTFont("DejaVu",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"))
    pdfmetrics.registerFont(TTFont("DejaVu-Bold",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"))
    styles = getSampleStyleSheet()
    body = ParagraphStyle("ru", parent=styles["BodyText"], fontName="DejaVu",
                          fontSize=8, leading=10)
    bold = ParagraphStyle("rub", parent=body, fontName="DejaVu-Bold",
                          fontSize=10)
    doc = SimpleDocTemplate(out, pagesize=landscape(A4),
                            leftMargin=10 * mm, rightMargin=10 * mm,
                            topMargin=10 * mm, bottomMargin=10 * mm)
    els = [Paragraph(rd_sum_title(rd_sum, f), ParagraphStyle(
        "h", parent=styles["Title"], fontName="DejaVu-Bold", fontSize=14)),
           Spacer(1, 3 * mm)]

    def tbl(rows):
        data = [[Paragraph(str(c), body) for c in r] for r in rows]
        t = Table(data, repeatRows=1)
        t.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#d9e2f3")),
            ("FONTNAME", (0, 0), (-1, 0), "DejaVu-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7),
            ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        return t

    els.append(Paragraph("Сводка", bold))
    els.append(Paragraph(
        f"Событий LPR: {rd_sum['total']} · в базе: {rd_sum['known']} "
        f"({rd_sum['known_pct']:.1f}%) · не в базе: {rd_sum['unknown']} · "
        f"машин: {len(rd_sum['cars'])}<br/>"
        + "<br/>".join(f"{VC_NAMES.get(v, v)}: {s['total']} (в базе {s['known']})"
                       for v, s in sorted(rd_sum["by_vc"].items())), body))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("По дням", bold))
    els.append(tbl([["Дата", "Событий", "В базе", "Не в базе"]]
                   + [[d, s["total"], s["known"], s["total"] - s["known"]]
                      for d, s in sorted(rd_sum["by_day"].items())]))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("Топ машин", bold))
    els.append(tbl([["Номер", "Поездок", "Статус", "Водитель/орг", "Последний"]]
                   + [[c["plate"], c["n"], "в базе" if c["known"] else "НЕ в базе",
                       c["driver"], _fmt_ts(c["last"] * 1000)]
                      for c in sorted(rd_sum["cars"].values(),
                                      key=lambda x: -x["n"])[:top_n]]))
    doc.build(els)
    return out


def write_xlsx(rd_sum: dict, f: ReportFilter, out: str):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Сводка"
    ws.append(["Показатель", "Значение"])
    ws.append(["Событий", rd_sum["total"]])
    ws.append(["В базе", rd_sum["known"]])
    ws.append(["Не в базе", rd_sum["unknown"]])
    ws.append(["Машин", len(rd_sum["cars"])])
    for c in ws[1]:
        c.font = Font(bold=True)
    ws2 = wb.create_sheet("Машины")
    ws2.append(["Номер", "Поездок", "Статус", "Водитель/орг", "Последний"])
    for c in ws2[1]:
        c.font = Font(bold=True)
    for c in sorted(rd_sum["cars"].values(), key=lambda x: -x["n"]):
        ws2.append([c["plate"], c["n"], "в базе" if c["known"] else "НЕ в базе",
                    c["driver"], _fmt_ts(c["last"] * 1000)])
    ws3 = wb.create_sheet("Дни")
    ws3.append(["Дата", "Событий", "В базе", "Не в базе"])
    for c in ws3[1]:
        c.font = Font(bold=True)
    for d, s in sorted(rd_sum["by_day"].items()):
        ws3.append([d, s["total"], s["known"], s["total"] - s["known"]])
    wb.save(out)
    return out


def write_csv(events: list[dict], f: ReportFilter, out: str):
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "time", "camera", "plate", "in_db", "direction",
                    "confidence", "driver"])
        for e in sorted(events, key=lambda x: x["ts_ms"]):
            w.writerow([e["id"], _fmt_ts(e["ts_ms"]),
                        VC_NAMES.get(e["vc"], e["vc"]), e["plate"],
                        1 if e["in_db"] else 0, e["direction"],
                        f"{e['confidence']:.3f}", e["driver"]])
    return out


def build(repo_cfg: dict, f: ReportFilter, out_dir: str,
          fmts: Optional[list] = None) -> dict:
    """Собирает и пишет отчёт. fmts: подмножество docx|pdf|xlsx|csv."""
    fmts = fmts or ["docx", "pdf", "xlsx"]
    os.makedirs(out_dir, exist_ok=True)
    events = query_events(repo_cfg, f)
    s = summarize(events)
    stamp = time.strftime("%Y-%m-%d_%H%M", time.localtime(f.t1))
    vc = "all" if f.vc is None else f"vc{f.vc}"
    base = f"kpp_{vc}_{stamp}"
    out = {}
    if "docx" in fmts:
        out["docx"] = write_docx(s, f, os.path.join(out_dir, base + ".docx"))
    if "pdf" in fmts:
        out["pdf"] = write_pdf(s, f, os.path.join(out_dir, base + ".pdf"))
    if "xlsx" in fmts:
        out["xlsx"] = write_xlsx(s, f, os.path.join(out_dir, base + ".xlsx"))
    if "csv" in fmts:
        out["csv"] = write_csv(events, f, os.path.join(out_dir, base + ".csv"))
    out["summary"] = s
    return out

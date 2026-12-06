# -*- coding: utf-8 -*-
"""Конструктор отчётов КПП на СОБСТВЕННЫХ данных (KPP_CROSSINGS + KPP_CARS).

Решение Ивана 2026-12-04: статистика проездов и аналитика — своя, без
использования LPR «Автосшал» (LegacyDB.LPREVENTS). Источники:
  KPP_CROSSINGS — собственные события проезда (shadow-монитор: свои камеры,
    свой LPR, DI-снапшоты)
  KPP_CARS      — наша база машин (импорт с CARS .55 + пропуски)

Форматы: docx, pdf, xlsx, csv. Фильтры: период, камера (CP), номер(а),
в-базе/не-в-базе.
"""
from __future__ import annotations

import csv
import os
import time
from dataclasses import dataclass, field
from typing import Optional

from .analytics import CONF_BINS, classify

CP_NAMES = {"entry": "Въезд (.60)", "exit": "Выезд (.64)", "": ""}


def conf_bin(conf: float) -> str:
    """Бин confidence (совпадает с analytics.m4_quality)."""
    for label, lo, hi in CONF_BINS:
        if lo <= conf < hi:
            return label
    return "≥0.9"


def _fmt_ts(ts: Optional[float]) -> str:
    if not ts:
        return "—"
    return time.strftime("%d.%m %H:%M", time.localtime(ts))


@dataclass
class ReportFilter:
    t0: float
    t1: float
    cp: Optional[str] = None        # None|entry|exit
    plates: list = field(default_factory=list)  # нормализованные
    in_db: Optional[str] = None     # None|'known'|'unknown'
    limit: int = 5000
    title: str = "Отчёт КПП"


def query_events(repo, f: ReportFilter) -> list[dict]:
    rows = repo.query_crossings(f.t0, f.t1, cp=f.cp, plates=f.plates or None,
                                in_db=f.in_db, limit=f.limit)
    return [{"ts": c.ts, "ts_ms": int(c.ts * 1000), "cp": c.cp,
             "plate": c.plate, "in_db": c.in_db, "driver": c.driver,
             "confidence": c.conf, "source": c.source, "di": c.di,
             "conf_bin": conf_bin(c.conf), "format": classify(c.plate)}
            for c in rows]


def summarize(events: list[dict]) -> dict:
    total = len(events)
    known = sum(1 for e in events if e["in_db"])
    by_cp = {}
    for e in events:
        by_cp.setdefault(e["cp"], {"total": 0, "known": 0})
        by_cp[e["cp"]]["total"] += 1
        if e["in_db"]:
            by_cp[e["cp"]]["known"] += 1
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
        "by_cp": by_cp, "cars": cars, "by_day": by_day,
    }


# --------------------------------------------------------------------------- writers
def write_docx(rd_sum: dict, f: ReportFilter, out: str,
               top_n: int = 30, a: Optional[dict] = None):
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
                    c["driver"], _fmt_ts(c["last"])]
                   for c in sorted(rd_sum["cars"].values(),
                                   key=lambda x: -x["n"])[:top_n]])
    _docx_analytics(doc, a)
    doc.save(out)
    return out


def _docx_analytics(doc, a: Optional[dict]):
    """Фаза 5: новые разделы (метрики 1–8) — при a (analytics-словарь)."""
    if not a:
        return
    m1, m4, m5 = a["m1_flows"], a["m4_quality"], a["m5_stays"]
    m6, m7, m8 = a["m6_passes"], a["m7_incidents"], a["m8_di"]
    _docx_table(doc, "Часы (въезд/выезд)",
                [["Час", "Въезд", "Выезд"]]
                + [[h, s["entry"], s["exit"]]
                   for h, s in sorted(m1["by_hour"].items())])
    _docx_table(doc, "Качество распознавания",
                [["Показатель", "Значение"]]
                + [["Недочиты (пустой номер)",
                    f"{m4['no_plate']} ({m4['no_plate_pct']}%)"],
                   ["conf " + " / ".join(b[0] for b in CONF_BINS),
                    " / ".join(str(m4["conf_bins"][b[0]]) for b in CONF_BINS)],
                   ["Форматы",
                    ", ".join(f"{k}: {v}" for k, v in sorted(m4["formats"].items()))]])
    _docx_table(doc, "Пребывание",
                [["Показатель", "Значение"]]
                + [["Закрытых визитов", m5["closed"]],
                   ["Медиана, мин", f"{m5['median_s'] / 60.0:.0f}"],
                   ["Средняя, мин", f"{m5['mean_s'] / 60.0:.0f}"],
                   ["Максимум, ч", f"{m5['max_s'] / 3600.0:.1f}"],
                   ["Сейчас на площадке (occupancy)", m5["occupancy"]]])
    _docx_table(doc, "Пропуски (гостевые)",
                [["Показатель", "Значение"]]
                + [["Выдано за период", m6["issued"]],
                   ["Использованы", m6["used"]],
                   ["Активных сейчас", m6["active"]],
                   ["Просроченные без проезда", m6["expired_unused"]]])
    _docx_table(doc, "Инциденты",
                [["Вид", "Кол-во"]]
                + [[k, v] for k, v in sorted(m7["by_kind"].items())]
                + [["Всего", m7["total"]]])
    _docx_table(doc, "Инциденты (последние)",
                [["Время", "Вид", "CP", "Номер", "Детали"]]
                + [[_fmt_ts(x["ts"]), x["kind"], x["cp"], x["plate"], x["detail"]]
                   for x in m7["last"]])
    # фАЗА 7.4: визиты + агрегаты по машинам (m5_dwell)
    dw = a.get("m5_dwell") or {}
    if dw.get("visits"):
        _docx_table(doc, "Визиты (пребывание)",
                    [["Машина", "Въезд", "Выезд", "Время, мин", "Статус",
                      "Источник"]]
                    + [[v["plate"], _fmt_ts(v["entry_ts"]),
                        _fmt_ts(v["exit_ts"]) if v["exit_ts"] else "",
                        round(v["dur_s"] / 60.0, 1), v["status"], v["source"]]
                       for v in dw["visits"]])
    if dw.get("top"):
        _docx_table(doc, "Пребывание: по машинам",
                    [["Машина", "Визитов", "Суммарно, мин", "Среднее, мин",
                      "Максимум, мин"]]
                    + [[s["plate"], s["visits"], round(s["total_s"] / 60.0, 1),
                        round(s.get("mean_s", 0.0) / 60.0, 1),
                        round(s["max_s"] / 60.0, 1)]
                       for s in dw["top"]])
    _docx_table(doc, "DI-диагностика",
                [["Показатель", "Значение"]]
                + [["Замыканий DI0–3 за период", m8["closes_total"]],
                   ["По входам",
                    ", ".join(f"DI{k}: {v}" for k, v in sorted(m8["closes_by_di"].items()))],
                   ["Сработок без проезда (ложные?)", m8.get("false_triggers_n", 0)],
                   ["Светофор 24ч",
                    ", ".join(f"DI{k}:{'●' if v else '○'}" for k, v in sorted(m8["traffic_light"].items()))]])


def rd_sum_title(rd_sum: dict, f: ReportFilter) -> str:
    vc = "обе камеры" if f.cp is None else CP_NAMES.get(f.cp, str(f.cp))
    return (f"{f.title}\n{time.strftime('%d.%m.%Y %H:%M', time.localtime(f.t0))} — "
            f"{time.strftime('%d.%m.%Y %H:%M', time.localtime(f.t1))} · {vc}")


def _docx_summary(doc, rd_sum: dict, f: ReportFilter):
    doc.add_heading("Сводка", level=1)
    p = doc.add_paragraph()
    p.add_run(f"Событий LPR: {rd_sum['total']}\n").bold = True
    for vc, s in sorted(rd_sum["by_cp"].items()):
        p.add_run(f"  {CP_NAMES.get(vc, vc)}: {s['total']} "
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


def write_pdf(rd_sum: dict, f: ReportFilter, out: str, top_n: int = 30,
              a: Optional[dict] = None):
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
        + "<br/>".join(f"{CP_NAMES.get(v, v)}: {s['total']} (в базе {s['known']})"
                       for v, s in sorted(rd_sum["by_cp"].items())), body))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("По дням", bold))
    els.append(tbl([["Дата", "Событий", "В базе", "Не в базе"]]
                   + [[d, s["total"], s["known"], s["total"] - s["known"]]
                      for d, s in sorted(rd_sum["by_day"].items())]))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("Топ машин", bold))
    els.append(tbl([["Номер", "Поездок", "Статус", "Водитель/орг", "Последний"]]
                   + [[c["plate"], c["n"], "в базе" if c["known"] else "НЕ в базе",
                       c["driver"], _fmt_ts(c["last"])]
                      for c in sorted(rd_sum["cars"].values(),
                                      key=lambda x: -x["n"])[:top_n]]))
    _pdf_analytics(els, a, tbl, body, bold)
    doc.build(els)
    return out


def _pdf_analytics(els, a: Optional[dict], tbl, body, bold):
    """Фаза 5: секции метрик 1–8 (xlsx/docx — те же данные)."""
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, Spacer
    if not a:
        return
    m1, m4, m5 = a["m1_flows"], a["m4_quality"], a["m5_stays"]
    m6, m7, m8 = a["m6_passes"], a["m7_incidents"], a["m8_di"]
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("Часы (въезд/выезд)", bold))
    els.append(tbl([["Час", "Въезд", "Выезд"]]
                   + [[h, s["entry"], s["exit"]]
                      for h, s in sorted(m1["by_hour"].items())]))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("Качество / пребывание / пропуски", bold))
    els.append(tbl([
        ["Недочиты", f"{m4['no_plate']} ({m4['no_plate_pct']}%)"],
        ["conf-бины",
         ", ".join(f"{b[0]}: {m4['conf_bins'][b[0]]}" for b in CONF_BINS)],
        ["Форматы",
         ", ".join(f"{k}: {v}" for k, v in sorted(m4["formats"].items()))],
        ["Визиты: закрыто/медиана(мин)/макс(ч)",
         f"{m5['closed']} / {m5['median_s'] / 60.0:.0f} / {m5['max_s'] / 3600.0:.1f}"],
        ["Сейчас на площадке", m5["occupancy"]],
        ["Пропуски: выдано/использованы/активные/просроченные",
         f"{m6['issued']} / {m6['used']} / {m6['active']} / {m6['expired_unused']}"],
    ]))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("Инциденты", bold))
    els.append(tbl([["Вид", "Кол-во"]]
                   + [[k, v] for k, v in sorted(m7["by_kind"].items())]
                   + [["Всего", m7["total"]]]))
    els.append(Spacer(1, 2 * mm))
    els.append(Paragraph("DI-диагностика", bold))
    els.append(tbl([
        ["Замыканий DI0–3", m8["closes_total"]],
        ["По входам",
         ", ".join(f"DI{k}: {v}" for k, v in sorted(m8["closes_by_di"].items()))],
        ["Сработок без проезда (ложные?)", m8.get("false_triggers_n", 0)],
        ["Светофор 24ч",
         ", ".join(f"DI{k}:{'●' if v else '○'}" for k, v in sorted(m8["traffic_light"].items()))],
    ]))
    # фАЗА 7.4: визиты + агрегаты по машинам (m5_dwell)
    dw = a.get("m5_dwell") or {}
    if dw.get("visits"):
        els.append(Spacer(1, 2 * mm))
        els.append(Paragraph("Визиты (пребывание)", bold))
        els.append(tbl(["Машина", "Въезд", "Выезд", "Мин", "Статус"]
                       + [[v["plate"], _fmt_ts(v["entry_ts"]),
                           _fmt_ts(v["exit_ts"]) if v["exit_ts"] else "",
                           round(v["dur_s"] / 60.0, 1), v["status"]]
                          for v in dw["visits"][:100]]))
    if dw.get("top"):
        els.append(Spacer(1, 2 * mm))
        els.append(Paragraph("Пребывание: по машинам", bold))
        els.append(tbl(["Машина", "Визитов", "Сумм. мин", "Средн. мин",
                        "Макс. мин"]
                       + [[s["plate"], s["visits"],
                           round(s["total_s"] / 60.0, 1),
                           round(s.get("mean_s", 0.0) / 60.0, 1),
                           round(s["max_s"] / 60.0, 1)]
                          for s in dw["top"]]))


def write_xlsx(rd_sum: dict, f: ReportFilter, out: str,
               a: Optional[dict] = None):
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
                    c["driver"], _fmt_ts(c["last"])])
    ws3 = wb.create_sheet("Дни")
    ws3.append(["Дата", "Событий", "В базе", "Не в базе"])
    for c in ws3[1]:
        c.font = Font(bold=True)
    for d, s in sorted(rd_sum["by_day"].items()):
        ws3.append([d, s["total"], s["known"], s["total"] - s["known"]])
    _xlsx_analytics(wb, a)
    wb.save(out)
    return out


def _xlsx_sheet(wb, title, header, rows):
    from openpyxl.styles import Font
    ws = wb.create_sheet(title)
    ws.append(header)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(r)
    return ws


def _xlsx_analytics(wb, a: Optional[dict]):
    """Фаза 5: листы Часы / Инциденты / DI / Пропуски (+ качество, пребывание)."""
    if not a:
        return
    m1, m4, m5 = a["m1_flows"], a["m4_quality"], a["m5_stays"]
    m6, m7, m8 = a["m6_passes"], a["m7_incidents"], a["m8_di"]
    _xlsx_sheet(wb, "Часы", ["Час", "Въезд", "Выезд"],
                [[h, s["entry"], s["exit"]]
                 for h, s in sorted(m1["by_hour"].items())])
    _xlsx_sheet(wb, "Качество", ["Показатель", "Значение"],
                [["Недочиты", f"{m4['no_plate']} ({m4['no_plate_pct']}%)"],
                 ["conf-бины",
                  ", ".join(f"{b[0]}: {m4['conf_bins'][b[0]]}" for b in CONF_BINS)],
                 ["Форматы",
                  ", ".join(f"{k}: {v}" for k, v in sorted(m4["formats"].items()))]])
    _xlsx_sheet(wb, "Пребывание", ["Показатель", "Значение"],
                [["Закрытых визитов", m5["closed"]],
                 ["Медиана, мин", f"{m5['median_s'] / 60.0:.0f}"],
                 ["Средняя, мин", f"{m5['mean_s'] / 60.0:.0f}"],
                 ["Максимум, ч", f"{m5['max_s'] / 3600.0:.1f}"],
                 ["Сейчас на площадке (occupancy)", m5["occupancy"]],
                 ["Кто на площадке",
                  ", ".join(v["plate"] for v in m5["on_site"]) or "—"]])
    # фАЗА 7.4: визиты + агрегаты по машинам (m5_dwell)
    dw = a.get("m5_dwell") or {}
    _xlsx_sheet(wb, "Визиты",
                ["Машина", "Въезд", "Выезд", "Время, мин", "Статус",
                 "Источник"],
                [[v["plate"], _fmt_ts(v["entry_ts"]),
                  _fmt_ts(v["exit_ts"]) if v["exit_ts"] else "",
                  round(v["dur_s"] / 60.0, 1),
                  {"open": "на территории", "orphan": "брак (повторный въезд)"}
                  .get(v["status"], v["status"]), v["source"]]
                 for v in dw.get("visits", [])])
    _xlsx_sheet(wb, "По машинам (время)",
                ["Машина", "Визитов", "Суммарно, мин", "Среднее, мин",
                 "Максимум, мин"],
                [[s["plate"], s["visits"], round(s["total_s"] / 60.0, 1),
                  round(s.get("mean_s", 0.0) / 60.0, 1),
                  round(s["max_s"] / 60.0, 1)]
                 for s in dw.get("top", [])])
    _xlsx_sheet(wb, "Пропуски", ["Показатель", "Значение"],
                [["Выдано за период", m6["issued"]],
                 ["Использованы", m6["used"]],
                 ["Активных сейчас", m6["active"]],
                 ["Просроченные без проезда", m6["expired_unused"]]])
    _xlsx_sheet(wb, "Инциденты", ["Вид", "Кол-во"],
                [[k, v] for k, v in sorted(m7["by_kind"].items())]
                + [["Всего", m7["total"]]])
    _xlsx_sheet(wb, "Инциденты последние",
                ["Время", "Вид", "CP", "Номер", "Детали"],
                [[_fmt_ts(x["ts"]), x["kind"], x["cp"], x["plate"], x["detail"]]
                 for x in m7["last"]])
    _xlsx_sheet(wb, "DI", ["Показатель", "Значение"],
                [["Замыканий DI0–3 за период", m8["closes_total"]],
                 ["По входам",
                  ", ".join(f"DI{k}: {v}" for k, v in sorted(m8["closes_by_di"].items()))],
                 ["По дням",
                  ", ".join(f"{d}: {v}" for d, v in sorted(m8["closes_by_day"].items())) or "—"],
                 ["Сработок без проезда (ложные?)", m8.get("false_triggers_n", 0)],
                 ["Светофор 24ч",
                  ", ".join(f"DI{k}:{'●' if v else '○'}" for k, v in sorted(m8["traffic_light"].items()))]])


def write_csv(events: list[dict], f: ReportFilter, out: str,
              a: Optional[dict] = None):
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["time", "camera (cp)", "plate", "in_db",
                    "confidence", "conf_bin", "format", "driver", "source"])
        for e in sorted(events, key=lambda x: x["ts_ms"]):
            w.writerow([_fmt_ts(e["ts_ms"] / 1000.0),
                        CP_NAMES.get(e["cp"], e["cp"]), e["plate"],
                        1 if e["in_db"] else 0,
                        f"{e['confidence']:.3f}", e["conf_bin"], e["format"],
                        e["driver"], e["source"]])
        # фАЗА 7.4: раздел «Пребывание» (визиты + агрегаты по машинам)
        dw = (a or {}).get("m5_dwell") or {}
        if dw.get("visits"):
            w.writerow([])
            w.writerow(["# Пребывание: визиты"])
            w.writerow(["plate", "entry", "exit", "duration_min",
                        "status", "source"])
            for v in dw["visits"]:
                w.writerow([v["plate"], _fmt_ts(v["entry_ts"]),
                            _fmt_ts(v["exit_ts"]) if v["exit_ts"] else "",
                            round(v["dur_s"] / 60.0, 1), v["status"],
                            v["source"]])
        if dw.get("top"):
            w.writerow([])
            w.writerow(["# Пребывание: по машинам"])
            w.writerow(["plate", "visits", "total_min", "mean_min",
                        "max_min"])
            for s in dw["top"]:
                w.writerow([s["plate"], s["visits"],
                            round(s["total_s"] / 60.0, 1),
                            round(s.get("mean_s", 0.0) / 60.0, 1),
                            round(s["max_s"] / 60.0, 1)])
    return out


def build(repo, f: ReportFilter, out_dir: str,
          fmts: Optional[list] = None) -> dict:
    """Собирает и пишет отчёт. fmts: подмножество docx|pdf|xlsx|csv.

    Фаза 5: новые разделы (метрики 1–8) считаются из analytics() и
    попадают в xlsx/docx/pdf; CSV — полный экспорт проездов (+conf_bin/format).
    """
    fmts = fmts or ["docx", "pdf", "xlsx"]
    os.makedirs(out_dir, exist_ok=True)
    events = query_events(repo, f)
    s = summarize(events)
    from .analytics import analytics
    a = analytics(repo, f.t0, f.t1, cp=f.cp, in_db=f.in_db)
    stamp = time.strftime("%Y-%m-%d_%H%M", time.localtime(f.t1))
    vc = "all" if f.cp is None else f"cp{f.cp}"
    base = f"kpp_{vc}_{stamp}"
    out = {}
    if "docx" in fmts:
        out["docx"] = write_docx(s, f, os.path.join(out_dir, base + ".docx"), a=a)
    if "pdf" in fmts:
        out["pdf"] = write_pdf(s, f, os.path.join(out_dir, base + ".pdf"), a=a)
    if "xlsx" in fmts:
        out["xlsx"] = write_xlsx(s, f, os.path.join(out_dir, base + ".xlsx"), a=a)
    if "csv" in fmts:
        out["csv"] = write_csv(events, f, os.path.join(out_dir, base + ".csv"),
                               a=a)
    out["summary"] = s
    out["analytics"] = a
    return out

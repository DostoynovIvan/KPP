# -*- coding: utf-8 -*-
"""Пропуска (гости/такси): генерация карточки PNG + запись в KPP_CARS.

Формат (решение Ивана: «удобно и быстро печатать и заполнять»):
  * карточка A6 (90x50 мм) на странице A4 по 2 шт., 150 DPI, ч/б + QR;
  * поля: номер пропуска (KPP-YYYY-NNNN), номер ТС, организация,
    ФИО, телефон, срок действия, штамп/дата выдачи, QR с текстом
    «KPP <номер> <проверка 192.168.90.17:8780>»;
  * печать: один файл на группу гостей (до N карточек), PDF не нужен —
    PNG можно распечатать напрямую / в Word вставить.
"""
from __future__ import annotations

import io
import time
from dataclasses import dataclass

CARD_W_MM, CARD_H_MM = 90, 50
DPI = 150


def card_px() -> tuple[int, int]:
    w = int(CARD_W_MM / 25.4 * DPI)
    h = int(CARD_H_MM / 25.4 * DPI)
    return w, h


def next_pass_no(repo, when: float) -> str:
    """KPP-YYYY-NNNN (последовательный по году, от количества записей)."""
    year = time.strftime("%Y", time.localtime(when))
    prefix = f"KPP-{year}-"
    n = 0
    for car in repo.all_cars():
        if (car.passport_no or "").startswith(prefix):
            tail = car.passport_no[len(prefix):]
            if tail.isdigit():
                n = max(n, int(tail))
    return f"{prefix}{n + 1:04d}"


@dataclass
class PassInput:
    org: str = "Гость"
    driver: str = ""
    plate: str = ""
    phone: str = ""
    valid_until: float = 0.0     # epoch; 0 = 1 день от now
    taxi: bool = False


def render_card(pass_no: str, inp: PassInput, now: float) -> bytes:
    """PNG одной карточки (ч/б, текст + QR)."""
    from PIL import Image, ImageDraw, ImageFont
    import qrcode

    w, h = card_px()
    img = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(img)

    def font(size: int, bold: bool = False) -> "ImageFont.FreeTypeFont":
        path = ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
                if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
        return ImageFont.truetype(path, int(size / DPI * 72))

    pad = int(4 / 25.4 * DPI)
    d.rectangle([0, 0, w - 1, h - 1], outline=0, width=3)
    d.rectangle([2, 2, w - 3, h - 3], outline=0, width=1)
    y = pad
    d.text((pad, y), "ПРОПУСК НА ТЕРРИТОРИЮ КПП", font=font(9, True))
    y += int(11 / 25.4 * DPI)
    d.line([pad, y, w - pad, y], fill=0, width=1)
    y += int(3 / 25.4 * DPI)

    kind = "ТАКСИ" if inp.taxi else "ГОСТЬ"
    rows = [
        ("Номер", pass_no),
        ("Номер ТС", (inp.plate or "____________").upper()),
        ("Организация", inp.org or "____________"),
        ("ФИО водителя", inp.driver or "____________________"),
        ("Телефон", inp.phone or "____________"),
        ("Действует до",
         time.strftime("%d.%m.%Y %H:%M", time.localtime(inp.valid_until))
         if inp.valid_until else "____________"),
        ("Выдан", f"{time.strftime('%d.%m.%Y %H:%M', time.localtime(now))} | {kind}"),
    ]
    for label, value in rows:
        d.text((pad, y), f"{label}: ", font=font(7, True), fill=0)
        lw = d.textlength(f"{label}: ", font=font(7, True))
        d.text((pad + lw, y), value, font=font(7), fill=0)
        d.line([pad, y + int(8.4 / 25.4 * DPI), w - pad, y + int(8.4 / 25.4 * DPI)],
               fill=180, width=1)
        y += int(9 / 25.4 * DPI)

    # QR справа
    qr = qrcode.QRCode(border=1, box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(f"KPP {pass_no} check 192.168.90.17:8780")
    qr.make()
    qrimg = qr.make_image().convert("L")
    qw = int(24 / 25.4 * DPI)
    qrimg = qrimg.resize((qw, qw))
    img.paste(qrimg, (w - qw - pad, h - qw - pad))
    d.text((w - qw - pad, h - qw - pad - int(6 / 25.4 * DPI)),
           "код", font=font(5))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_sheet(cards: list[bytes]) -> bytes:
    """A4 (210x297мм) PNG, карточки в сетке 2 колонки. Возвращает PNG."""
    from PIL import Image
    cw, ch = card_px()
    page_w = int(210 / 25.4 * DPI)
    page_h = int(297 / 25.4 * DPI)
    page = Image.new("L", (page_w, page_h), 255)
    margin = int(10 / 25.4 * DPI)
    gap = int(8 / 25.4 * DPI)
    x0, y0 = margin, margin
    for i, data in enumerate(cards):
        im = Image.open(io.BytesIO(data)).convert("L")
        col = i % 2
        row = i // 2
        page.paste(im, (x0 + col * (cw + gap), y0 + row * (ch + gap)))
    buf = io.BytesIO()
    page.save(buf, format="PNG")
    return buf.getvalue()


def make_pass(repo, inp: PassInput, now: float, actor: str = "ui") -> dict:
    """Создаёт пропуск: запись в KPP_CARS + PNG карточки.

    Возвращает {'pass_no','plate','valid_until','png','car'}.
    Машина-гость помечается: notes='Гость/Такси', allowed=True,
    passport_no=номер пропуска, valid_until — срок.
    """
    from kpp.plate import normalize_plate
    plate = normalize_plate(inp.plate)
    if not plate:
        raise ValueError("номер ТС обязателен")
    if not inp.valid_until:
        inp.valid_until = now + 86400
    pass_no = next_pass_no(repo, now)
    kind = "Такси" if inp.taxi else "Гость"
    notes = f"{kind}; тел. {inp.phone}".strip("; ")
    car = repo.upsert_car(
        plate, driver=inp.driver or inp.org, car_model=inp.org if inp.org != "Гость" else "",
        passport_no=pass_no, region="RU", allowed=True, notes=notes,
        valid_until=inp.valid_until)
    png = render_card(pass_no, inp, now)
    repo.add_event("pass_created", actor=actor, plate=plate,
                   detail=f"{pass_no} {kind} до {int(inp.valid_until)}")
    return {"pass_no": pass_no, "plate": plate, "valid_until": inp.valid_until,
            "png": png, "car": car}

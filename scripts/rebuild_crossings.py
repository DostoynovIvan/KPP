#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Пересборка KPP_CROSSINGS из events.jsonl (после инцидента backfill).

Логика:
  1. motion_lpr-события с номером (старый LPR без маски) сгруппированы в
     сессии одной машины: та же камера, интервал <= 60с -> один проезд.
  2. Каждый кадр сессии ре-OCR новым lpr_snap.py (с OSD-маской), кропы в
     shadow/crops.
  3. В строку проезда пишется лучшее чтение (max conf с непустым plate;
     если всё сгорело в OSD -> plate пуст, plateimg — кроп лучшего детекта).
Таблица сначала очищается (она была пуста после backfill-инцидента).
"""
import json, os, sys, time, subprocess, datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from kpp.db import FirebirdRepo, ensure_kpp_crossings
from kpp.plate import classify

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LPR = [os.path.join(ROOT, "envs", "anpr", "bin", "python"),
       os.path.join(ROOT, "scripts", "lpr_snap.py")]
GAP = 60.0

cfg = json.load(open(os.path.join(ROOT, "config.json")))
r = cfg["repo"]
repo = FirebirdRepo(r["host"], r["port"], r["database"], r["user"], r["password"],
                    r.get("page_size", 8192))
ensure_kpp_crossings(repo)
# очистка (скрипт идемпотентен)
with repo._conn() as conn:
    cur = conn.cursor()
    cur.execute("delete from KPP_CROSSINGS")
    conn.commit()

evs = [json.loads(l) for l in open(os.path.join(ROOT, "shadow", "events.jsonl"))]
ml = [e for e in evs if e.get("kind") == "motion_lpr"
      and e.get("plate") and e.get("frame")]
ml.sort(key=lambda e: e["ts"])
print(f"motion_lpr с номером: {len(ml)}")

# сессии: cp + gap
sessions = []
for e in ml:
    if sessions and sessions[-1]["cp"] == e["cp"] and \
       e["ts"] - sessions[-1]["last_ts"] <= GAP:
        s = sessions[-1]
        s["evs"].append(e)
        s["last_ts"] = e["ts"]
    else:
        sessions.append({"cp": e["cp"], "first_ts": e["ts"],
                         "last_ts": e["ts"], "evs": [e]})
print(f"сессий (проездов): {len(sessions)}")

def ocr(frame):
    try:
        p = subprocess.run(LPR + [frame, "--out-dir",
                                  os.path.join(ROOT, "shadow", "crops")],
                           capture_output=True, text=True, timeout=180)
        j = json.loads(p.stdout.strip().splitlines()[-1])
        img = j.get("plateimg")
        if img and not os.path.isabs(img):
            img = os.path.join(ROOT, img)
        return j, img
    except Exception as ex:
        print("  ocr fail", os.path.basename(frame), repr(ex))
        return {"plate": None, "conf": 0.0, "candidates": []}, None

n = 0
for s in sessions:
    best_plate, best_conf, best_img, best_det = "", 0.0, None, 0.0
    best_frame = None
    for e in s["evs"]:
        j, img = ocr(e["frame"])
        n += 1
        cands = j.get("candidates") or []
        if cands:
            c = cands[0]
            detc = c.get("conf") or 0.0
            if img and detc > best_det:
                best_det = detc
                best_img = img
                best_frame = e["frame"]
        if j.get("plate") and j["conf"] > best_conf:
            best_plate, best_conf = j["plate"], j["conf"]
            best_img = img or best_img
            best_frame = e["frame"]
    # кадр для ссылки: лучший по детекту
    frame_ref = best_frame or s["evs"][0]["frame"]
    car = repo.find_car(best_plate) if best_plate else None
    rec = {"ts": s["first_ts"], "cp": s["cp"], "plate": best_plate,
           "conf": best_conf, "in_db": car is not None,
           "driver": (car.driver if car else ""),
           "di": s["evs"][0].get("di") or [], "source": "camera-motion",
           "frame": frame_ref, "plateimg": best_img or ""}
    repo.add_crossing(rec)
    kind = classify(best_plate)
    t = datetime.datetime.fromtimestamp(s["first_ts"]).strftime("%d %H:%M:%S")
    print(f"{t} {s['cp']:6} {best_plate or '—':12} {best_conf:.2f} "
          f"kind={kind:8} кадров={len(s['evs'])} "
          f"{'img' if best_img else 'noimg'}")
    if (n + 1) % 25 == 0:
        print(f"  ... {n} кадров OCR")

with repo._conn() as conn:
    cur = conn.cursor()
    cur.execute("select count(*) from KPP_CROSSINGS")
    print("итого в KPP_CROSSINGS:", cur.fetchone()[0])

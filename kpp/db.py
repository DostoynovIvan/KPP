# -*- coding: utf-8 -*-
"""Репозиторий KPP: машины (KPP_CARS), пребывания (KPP_VISITS), аудит (KPP_EVENTS).

InMemoryRepo — для dev/тестов; FirebirdRepo — канон (таблицы KPP_* в
LegacyDB.fdb на .55, аддитивные, схема — scripts/import_db.py:ensure_schema).
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Optional

from .plate import normalize_plate


@dataclass
class Car:
    plate: str
    id: int = 0
    driver: str = ""
    car_model: str = ""
    passport_no: str = ""
    region: str = "RU"
    allowed: bool = True
    notes: str = ""
    valid_until: float = 0.0
    created_ts: float = 0.0
    updated_ts: float = 0.0


@dataclass
class Crossing:
    """Своё событие проезда (KPP_CROSSINGS)."""
    ts: float
    cp: str            # entry|exit
    plate: str = ""
    conf: float = 0.0
    in_db: bool = False
    driver: str = ""
    di: list = field(default_factory=list)
    source: str = ""
    frame: str = ""
    plateimg: str = ""     # кроп номера (путь)
    second_result: str = ""  # FАЗА 7.5: A/B — JSON {reader,text,conf,latency_ms}


def ensure_kpp_crossings(repo) -> None:
    """Additive: создать таблицу KPP_CROSSINGS если нет (Firebird)."""
    if not hasattr(repo, "_conn"):
        return  # InMemory — не нужно
    ddl = ("create table KPP_CROSSINGS ("
           " TS bigint, CP varchar(10), PLATE varchar(16), "
           " CONF float, IN_DB smallint, DRIVER varchar(255), "
           " DI varchar(8), SOURCE varchar(32), FRAME varchar(255), "
           " PLATEIMG varchar(255))")
    with repo._conn() as conn:
        cur = conn.cursor()
        cur.execute("select count(*) from rdb$relations "
                    "where rdb$relation_name='KPP_CROSSINGS'")
        if cur.fetchone()[0] == 0:
            cur.execute(ddl)
        else:
            # миграция: добавить PLATEIMG если отсутствует
            try:
                cur.execute("alter table KPP_CROSSINGS "
                            "add PLATEIMG varchar(255)")
            except Exception:
                pass  # колонка уже есть
            # FАЗА 7.5: A/B-результат (JSON), additive
            try:
                cur.execute("alter table KPP_CROSSINGS "
                            "add SECOND_RESULT varchar(512)")
            except Exception:
                pass  # колонка уже есть
        conn.commit()


@dataclass
class Visit:
    plate: str
    id: int = 0
    car_id: Optional[int] = None
    source: str = "unknown"       # auto | manual:<actor> | unknown
    entry_ts: float = 0.0
    exit_ts: Optional[float] = None
    entry_cp: str = ""
    exit_cp: str = ""
    confidence: float = 0.0
    rect: str = ""                # "x0,y0,x1,y1"
    status: str = "open"          # open | closed | orphan
    note: str = ""

    @property
    def duration_s(self) -> float:
        if self.exit_ts is None:
            return 0.0
        return max(0.0, self.exit_ts - self.entry_ts)


@dataclass
class Event:
    ts: float
    kind: str
    id: int = 0
    cp: str = ""
    actor: str = ""
    plate: str = ""
    detail: str = ""


@dataclass
class DiEvent:
    """Изменение состояния DI (KPP_DI_EVENTS): каждое замыкание/размыкание.
    ФАЗА 7.8: source — источник ("" — modbus DI-контроллер, "camera:<id>:<port>")
    для DI-событий с камер."""
    ts: float
    di: int
    state: int            # 1 = замкнуто, 0 = разомкнуто
    id: int = 0
    source: str = ""


INCIDENT_KINDS = {
    "watchdog_open_timeout", "exit_without_entry", "orphan_exit",
    "capture_timeout", "relay_fail", "stray_after", "overstay",
}


def ensure_kpp_di_events(repo) -> None:
    """Additive: создать KPP_DI_EVENTS + генератор, если нет (Firebird).
    ФАЗА 7.8: колонка SOURCE (varchar(128)) — additive ALTER, идемпотентно."""
    if not hasattr(repo, "_conn"):
        return  # InMemory — не нужно
    ddl = ("create table KPP_DI_EVENTS ("
           " ID bigint, TS bigint, DI smallint, STATE smallint,")
    with repo._conn() as conn:
        cur = conn.cursor()
        cur.execute("select count(*) from rdb$relations "
                    "where rdb$relation_name='KPP_DI_EVENTS'")
        if cur.fetchone()[0] == 0:
            cur.execute(ddl + " SOURCE varchar(128))")
            cur.execute("create generator GEN_KPP_DI_EVENTS_ID")
            cur.execute("create index IDX_KPP_DI_EVENTS_TS on KPP_DI_EVENTS (TS)")
            conn.commit()
            return
        # Legacy-Firebird совместимо: проверка по rdb$columns не во всех
        # версиях сервера доступна (Table unknown) — делаем try/alter,
        # дубликат-колонка = безвредная ошибка (паттерн PLATEIMG выше).
        # Без ключевого слова COLUMN — старые серверы его не принимают.
        try:
            cur.execute("alter table KPP_DI_EVENTS "
                        "add SOURCE varchar(128)")
            conn.commit()
        except Exception:
            pass  # колонка уже есть


class Repo:
    """Интерфейс хранилища (Protocol по duck-typing): InMemoryRepo и FirebirdRepo.

    Методы: find_car, upsert_car, all_cars, open_visit, find_open_visit,
    close_visit, open_visits, visits_between, recent_visits, add_event,
    recent_events, events_between.
    """

def _fire_listener(repo, e: "Event") -> None:
    """Faza 7.6: шина событий → webhooks out (event_listener ставит
    main.build). Ошибка listener'а не роняет запись события."""
    fn = getattr(repo, "event_listener", None)
    if fn is None:
        return
    try:
        fn(e.kind, cp=e.cp, plate=e.plate, detail=e.detail, actor=e.actor)
    except Exception:  # noqa: BLE001
        pass


class InMemoryRepo:
    def __init__(self, clock: Callable[[], float] = time.time):
        self._clock = clock
        self._cars: dict[str, Car] = {}
        self._visits: list[Visit] = []
        self._events: list[Event] = []
        self._crossings: list[Crossing] = []
        self._di_events: list[DiEvent] = []
        self._n = 0

    def _next_id(self) -> int:
        self._n += 1
        return self._n

    # ---- cars
    def find_car(self, plate: str) -> Optional[Car]:
        return self._cars.get(normalize_plate(plate))

    def upsert_car(self, plate: str, driver: str = "", car_model: str = "",
                   passport_no: str = "", region: str = "RU", allowed: bool = True,
                   notes: str = "", valid_until: float = 0.0) -> Car:
        plate = normalize_plate(plate)
        now = self._clock()
        car = self._cars.get(plate)
        if car is None:
            car = Car(plate=plate, id=self._next_id(), created_ts=now)
            self._cars[plate] = car
        car.driver = driver or car.driver
        car.car_model = car_model or car.car_model
        car.passport_no = passport_no or car.passport_no
        car.region = region or car.region
        car.allowed = allowed
        car.notes = notes or car.notes
        car.valid_until = valid_until or car.valid_until
        car.updated_ts = now
        return car

    def all_cars(self) -> list[Car]:
        return list(self._cars.values())

    def delete_car(self, plate: str) -> bool:
        plate = normalize_plate(plate)
        return self._cars.pop(plate, None) is not None

    # ---- visits
    def open_visit(self, plate: str, car_id: Optional[int], source: str,
                   entry_ts: float, entry_cp: str, confidence: float = 0.0,
                   rect: str = "") -> Visit:
        v = Visit(plate=(plate or "").strip().upper(), id=self._next_id(),
                  car_id=car_id, source=source, entry_ts=entry_ts,
                  entry_cp=entry_cp, confidence=confidence, rect=rect)
        self._visits.append(v)
        return v

    def find_open_visit(self, plate: str) -> Optional[Visit]:
        plate = (plate or "").strip().upper()
        out = None
        for v in self._visits:
            if v.status == "open" and v.plate == plate:
                out = v
        return out

    def close_visit(self, plate: str, exit_ts: float, exit_cp: str) -> Optional[Visit]:
        v = self.find_open_visit(plate)
        if v is None:
            return None
        v.exit_ts = exit_ts
        v.exit_cp = exit_cp
        v.status = "closed"
        return v

    def abandon_open_visit(self, plate: str, note: str = "") -> Optional[Visit]:
        """ФАЗА 7.4: повторный entry без exit — закрыть старое пребывание
        как orphan (status='orphan', exit_ts остаётся NULL — не попадает в
        статистику закрытых). Политика dwell_policy=last (events.py)."""
        v = self.find_open_visit(plate)
        if v is None:
            return None
        v.status = "orphan"
        if note:
            v.note = note
        return v

    def force_close_visit(self, plate: str, exit_ts: float,
                          exit_cp: str = "manual") -> Optional[Visit]:
        """Faza 7.6: ручное закрытие in-progress (open) ИЛИ orphan-визита
        (UI «Закрыть», confirm + аудит). orphan: exit_ts ставится человеком."""
        plate = (plate or "").strip().upper()
        v = None
        for x in reversed(self._visits):
            if x.plate == plate and x.status in ("open", "orphan"):
                v = x
                break
        if v is None:
            return None
        v.exit_ts = exit_ts
        v.exit_cp = exit_cp
        v.status = "closed"
        return v

    def open_visits(self) -> list[Visit]:
        return [v for v in self._visits if v.status == "open"]

    def visits_between(self, t0: float, t1: float) -> list[Visit]:
        return [v for v in self._visits if t0 <= v.entry_ts < t1]

    def recent_visits(self, n: int = 50) -> list[Visit]:
        return list(reversed(self._visits[-n:]))

    # ---- events
    def add_event(self, kind: str, cp: str = "", actor: str = "",
                  plate: str = "", detail: str = "") -> Event:
        e = Event(ts=self._clock(), kind=kind, id=self._next_id(), cp=cp,
                  actor=actor, plate=(plate or "").strip().upper(), detail=detail)
        self._events.append(e)
        _fire_listener(self, e)
        return e

    def recent_events(self, n: int = 50) -> list[Event]:
        return list(reversed(self._events[-n:]))

    # ---- crossings (свои проезды)
    def add_crossing(self, rec: dict) -> Crossing:
        c = Crossing(ts=rec["ts"], cp=rec["cp"], plate=rec.get("plate", "") or "",
                     conf=rec.get("conf", 0.0), in_db=bool(rec.get("in_db")),
                     driver=rec.get("driver", ""), di=rec.get("di", []) or [],
                     source=rec.get("source", ""), frame=rec.get("frame", ""),
                     plateimg=rec.get("plateimg", "") or "",
                     second_result=rec.get("second_result", "") or "")
        self._crossings.append(c)
        return c

    # Faza 7.6: шина событий → webhooks out (ставит main.build)
    event_listener: Optional[Callable] = None

    def update_crossing(self, cross_ts: float, plate: str, conf: float,
                        plateimg: str, in_db: Optional[bool] = None) -> None:
        for c in self._crossings:
            if abs(c.ts - cross_ts) < 0.002:
                c.plate, c.conf, c.plateimg = plate, conf, plateimg
                if in_db is not None:
                    c.in_db = in_db
                return

    def query_crossings(self, t0: float, t1: float,
                        cp: Optional[str] = None,
                        plates: Optional[list] = None,
                        in_db: Optional[str] = None,
                        limit: int = 5000) -> list[Crossing]:
        out = [c for c in self._crossings if t0 <= c.ts < t1
               and (cp is None or c.cp == cp)
               and (not plates or c.plate in plates)
               and (in_db is None
                    or (in_db == "known") == c.in_db)]
        return out[-int(limit):]

    def events_between(self, t0: float, t1: float,
                       kinds: Optional[set] = None) -> list[Event]:
        return [e for e in self._events if t0 <= e.ts < t1
                and (kinds is None or e.kind in kinds)]

    # ---- DI-история (замыкания/размыкания DI0–3)
    def add_di_event(self, ts: float, di: int, state: int,
                     source: str = "") -> DiEvent:
        e = DiEvent(ts=ts, di=di, state=1 if state else 0, id=self._next_id(),
                    source=source or "")
        self._di_events.append(e)
        return e

    def recent_di_events(self, n: int = 200) -> list[DiEvent]:
        return list(reversed(self._di_events[-int(n):]))

    def di_events_between(self, t0: float, t1: float,
                          limit: int = 20000) -> list[DiEvent]:
        """DI-события за период (фаза 5, аналитика; read-only)."""
        out = [e for e in self._di_events if t0 <= e.ts < t1]
        return out[-int(limit):]


class FirebirdRepo:
    """Одно соединение на операцию (паттерн shlagbaum lamps_poll — проверен)."""

    def __init__(self, host: str, port: int, database: str, user: str,
                 password: str, page_size: int = 8192, timeout: int = 15):
        import firebirdsql
        self._fb = firebirdsql
        self._params = dict(host=host, port=port, database=database,
                            user=user, password=password,
                            page_size=page_size, timeout=timeout)

    @contextmanager
    def _conn(self):
        """Одно соединение на операцию (паттерн shlagbaum: закрывать всегда)."""
        conn = self._fb.connect(**self._params)
        try:
            yield conn
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # ---- cars
    def find_car(self, plate: str) -> Optional[Car]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("select PLATE, DRIVER, CAR_MODEL, PASSPORT_NO, REGION, "
                    "ALLOWED, NOTES, VALID_UNTIL, CREATED_TS, UPDATED_TS from KPP_CARS where PLATE=?",
                    [normalize_plate(plate)])
            row = cur.fetchone()
        if not row:
            return None
        (pl, drv, cm, pp, reg, alw, notes, vu, cts, uts) = row
        return Car(plate=pl, id=0, driver=drv or "", car_model=cm or "",
                   passport_no=pp or "", region=reg or "RU",
                   allowed=bool(alw), notes=notes or "",
                   valid_until=(vu or 0) / 1000.0,
                   created_ts=(cts or 0) / 1000.0, updated_ts=(uts or 0) / 1000.0)

    def upsert_car(self, plate: str, driver: str = "", car_model: str = "",
                   passport_no: str = "", region: str = "RU", allowed: bool = True,
                   notes: str = "", valid_until: float = 0.0) -> Car:
        plate = normalize_plate(plate)
        now_ms = int(time.time() * 1000)
        vu_ms = int(valid_until * 1000) if valid_until else None
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("select PLATE from KPP_CARS where PLATE=?", [plate])
            row = cur.fetchone()
            if row:
                cur.execute(
                    "update KPP_CARS set DRIVER=?, CAR_MODEL=?, PASSPORT_NO=?, "
                    "REGION=?, ALLOWED=?, NOTES=?, VALID_UNTIL=?, UPDATED_TS=? where PLATE=?",
                    [driver, car_model, passport_no, region, 1 if allowed else 0,
                     notes, vu_ms, now_ms, plate])
                conn.commit()
                return self.find_car(plate)
            cur.execute(
                "insert into KPP_CARS (PLATE, DRIVER, CAR_MODEL, PASSPORT_NO, "
                "REGION, ALLOWED, NOTES, VALID_UNTIL, CREATED_TS, UPDATED_TS) "
                "values (?,?,?,?,?,?,?,?,?,?)",
                [plate, driver, car_model, passport_no, region,
                 1 if allowed else 0, notes, vu_ms, now_ms, now_ms])
            conn.commit()
        return self.find_car(plate)

    def all_cars(self) -> list[Car]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select PLATE, DRIVER, CAR_MODEL, PASSPORT_NO, REGION, "
                "ALLOWED, NOTES, VALID_UNTIL, CREATED_TS, UPDATED_TS from KPP_CARS order by PLATE")
            out = []
            for (pl, drv, cm, pp, reg, alw, notes, vu, cts, uts) in cur.fetchall():
                out.append(Car(plate=pl, id=0, driver=drv or "", car_model=cm or "",
                               passport_no=pp or "", region=reg or "RU",
                               allowed=bool(alw), notes=notes or "",
                               valid_until=(vu or 0) / 1000.0,
                               created_ts=(cts or 0) / 1000.0,
                               updated_ts=(uts or 0) / 1000.0))
        return out

    def delete_car(self, plate: str) -> bool:
        plate = normalize_plate(plate)
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("delete from KPP_CARS where PLATE=?", [plate])
            conn.commit()
            return cur.rowcount > 0

    # ---- visits
    def open_visit(self, plate: str, car_id: Optional[int], source: str,
                   entry_ts: float, entry_cp: str, confidence: float = 0.0,
                   rect: str = "") -> Visit:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("select gen_id(GEN_KPP_VISITS_ID, 1) from rdb$database")
            vid = cur.fetchone()[0]
            cur.execute(
                "insert into KPP_VISITS (ID, PLATE, CAR_ID, SOURCE, ENTRY_TS, "
                "ENTRY_CP, CONFIDENCE, RECT, STATUS) values (?,?,?,?,?,?,?,?,'open')",
                [vid, (plate or "").strip().upper(), car_id, source,
                 int(entry_ts * 1000), entry_cp, float(confidence), rect])
            conn.commit()
        return Visit(plate=(plate or "").strip().upper(), id=vid, car_id=car_id,
                     source=source, entry_ts=entry_ts, entry_cp=entry_cp,
                     confidence=confidence, rect=rect)

    def find_open_visit(self, plate: str) -> Optional[Visit]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select first 1 ID, PLATE, CAR_ID, SOURCE, ENTRY_TS, ENTRY_CP, "
                "CONFIDENCE, RECT from KPP_VISITS where STATUS='open' and PLATE=? "
                "order by ID desc", [(plate or "").strip().upper()])
            row = cur.fetchone()
        if not row:
            return None
        (vid, pl, cid, src, ets, ecp, conf, rect) = row
        return Visit(plate=pl, id=vid, car_id=cid, source=src,
                     entry_ts=(ets or 0) / 1000.0, entry_cp=ecp or "",
                     confidence=conf or 0.0, rect=rect or "")

    def close_visit(self, plate: str, exit_ts: float, exit_cp: str) -> Optional[Visit]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID from KPP_VISITS where STATUS='open' and PLATE=? "
                "order by ID desc", [(plate or "").strip().upper()])
            rows = cur.fetchall()
            if not rows:
                return None
            vid = rows[0][0]
            cur.execute(
                "update KPP_VISITS set EXIT_TS=?, EXIT_CP=?, STATUS='closed' where ID=?",
                [int(exit_ts * 1000), exit_cp, vid])
            conn.commit()
            cur.execute(
                "select PLATE, CAR_ID, SOURCE, ENTRY_TS, EXIT_TS, ENTRY_CP, EXIT_CP, "
                "CONFIDENCE, RECT, STATUS from KPP_VISITS where ID=?", [vid])
            row = cur.fetchone()
        (pl, cid, src, ets, xts, ecp, xcp, conf, rect, status) = row
        return Visit(plate=pl, id=vid, car_id=cid, source=src,
                     entry_ts=(ets or 0) / 1000.0, exit_ts=(xts or 0) / 1000.0,
                     entry_cp=ecp or "", exit_cp=xcp or "",
                     confidence=conf or 0.0, rect=rect or "", status=status)

    def abandon_open_visit(self, plate: str, note: str = "") -> Optional[Visit]:
        """ФАЗА 7.4: dwell_policy=last — старое open-пребывание в orphan.
        СХЕМА НЕ МЕНЯЕТСЯ: только STATUS (колонка уже есть; NOTE в схеме
        KPP_VISITS нет — заметка уходит в KPP_EVENTS detail)."""
        plate = (plate or "").strip().upper()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID from KPP_VISITS where STATUS='open' and PLATE=? "
                "order by ID desc", [plate])
            rows = cur.fetchall()
            if not rows:
                return None
            vid = rows[0][0]
            cur.execute("update KPP_VISITS set STATUS='orphan' where ID=?", [vid])
            conn.commit()
            cur.execute(
                "select PLATE, CAR_ID, SOURCE, ENTRY_TS, EXIT_TS, ENTRY_CP, "
                "CONFIDENCE, RECT from KPP_VISITS where ID=?", [vid])
            row = cur.fetchone()
        (pl, cid, src, ets, xts, ecp, conf, rect) = row
        return Visit(plate=pl, id=vid, car_id=cid, source=src,
                     entry_ts=(ets or 0) / 1000.0,
                     exit_ts=(xts or 0) / 1000.0 if xts else None,
                     entry_cp=ecp or "", confidence=conf or 0.0, rect=rect or "",
                     status="orphan", note=note)

    def force_close_visit(self, plate: str, exit_ts: float,
                          exit_cp: str = "manual") -> Optional[Visit]:
        """Faza 7.6: ручное закрытие open/orphan-визита (UI «Закрыть»)."""
        plate = (plate or "").strip().upper()
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID from KPP_VISITS where STATUS in ('open','orphan') "
                "and PLATE=? order by ID desc", [plate])
            rows = cur.fetchall()
            if not rows:
                return None
            vid = rows[0][0]
            cur.execute(
                "update KPP_VISITS set EXIT_TS=?, EXIT_CP=?, STATUS='closed' "
                "where ID=?", [int(exit_ts * 1000), exit_cp, vid])
            conn.commit()
            cur.execute(
                "select PLATE, CAR_ID, SOURCE, ENTRY_TS, EXIT_TS, ENTRY_CP, "
                "CONFIDENCE, RECT from KPP_VISITS where ID=?", [vid])
            row = cur.fetchone()
        (pl, cid, src, ets, xts, ecp, conf, rect) = row
        return Visit(plate=pl, id=vid, car_id=cid, source=src,
                     entry_ts=(ets or 0) / 1000.0,
                     exit_ts=(xts or 0) / 1000.0 if xts else None,
                     entry_cp=ecp or "", confidence=conf or 0.0, rect=rect or "",
                     status="closed")

    def open_visits(self) -> list[Visit]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID, PLATE, CAR_ID, SOURCE, ENTRY_TS, ENTRY_CP, CONFIDENCE, "
                "RECT from KPP_VISITS where STATUS='open' order by ID")
            return [Visit(plate=pl, id=vid, car_id=cid, source=src,
                          entry_ts=(ets or 0) / 1000.0, entry_cp=ecp or "",
                          confidence=conf or 0.0, rect=rect or "")
                    for (vid, pl, cid, src, ets, ecp, conf, rect) in cur.fetchall()]

    def visits_between(self, t0: float, t1: float) -> list[Visit]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID, PLATE, CAR_ID, SOURCE, ENTRY_TS, EXIT_TS, ENTRY_CP, "
                "EXIT_CP, CONFIDENCE, RECT, STATUS from KPP_VISITS "
                "where ENTRY_TS >= ? and ENTRY_TS < ? order by ENTRY_TS",
                [int(t0 * 1000), int(t1 * 1000)])
            out = []
            for (vid, pl, cid, src, ets, xts, ecp, xcp, conf, rect, status) in cur.fetchall():
                out.append(Visit(plate=pl, id=vid, car_id=cid, source=src,
                                 entry_ts=(ets or 0) / 1000.0,
                                 exit_ts=(xts or 0) / 1000.0 if xts else None,
                                 entry_cp=ecp or "", exit_cp=xcp or "",
                                 confidence=conf or 0.0, rect=rect or "",
                                 status=status or "open"))
        return out

    def recent_visits(self, n: int = 50) -> list[Visit]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select first ? ID, PLATE, CAR_ID, SOURCE, ENTRY_TS, EXIT_TS, "
                "ENTRY_CP, EXIT_CP, CONFIDENCE, RECT, STATUS from KPP_VISITS "
                "order by ID desc", [n])
            out = []
            for (vid, pl, cid, src, ets, xts, ecp, xcp, conf, rect, status) in cur.fetchall():
                out.append(Visit(plate=pl, id=vid, car_id=cid, source=src,
                                 entry_ts=(ets or 0) / 1000.0,
                                 exit_ts=(xts or 0) / 1000.0 if xts else None,
                                 entry_cp=ecp or "", exit_cp=xcp or "",
                                 confidence=conf or 0.0, rect=rect or "",
                                 status=status or "open"))
        return list(reversed(out))

    # ---- events
    def add_event(self, kind: str, cp: str = "", actor: str = "",
                  plate: str = "", detail: str = "") -> Event:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("select gen_id(GEN_KPP_EVENTS_ID, 1) from rdb$database")
            eid = cur.fetchone()[0]
            cur.execute(
                "insert into KPP_EVENTS (ID, TS, KIND, CP, ACTOR, PLATE, DETAIL) "
                "values (?,?,?,?,?,?,?)",
                [eid, int(time.time() * 1000), kind, cp, actor,
                 (plate or "").strip().upper(), detail[:500]])
            conn.commit()
        ev = Event(ts=time.time(), kind=kind, id=eid, cp=cp, actor=actor,
                   plate=(plate or "").strip().upper(), detail=detail)
        _fire_listener(self, ev)
        return ev

    def recent_events(self, n: int = 50) -> list[Event]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID, TS, KIND, CP, ACTOR, PLATE, DETAIL from KPP_EVENTS "
                "order by ID desc", [n])
            return [Event(ts=(ts or 0) / 1000.0, kind=k, id=eid, cp=cp or "",
                          actor=a or "", plate=pl or "", detail=d or "")
                    for (eid, ts, k, cp, a, pl, d) in cur.fetchall()]

    def events_between(self, t0: float, t1: float,
                       kinds: Optional[set] = None) -> list[Event]:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select ID, TS, KIND, CP, ACTOR, PLATE, DETAIL from KPP_EVENTS "
                "where TS >= ? and TS < ? order by TS",
                [int(t0 * 1000), int(t1 * 1000)])
            return [Event(ts=(ts or 0) / 1000.0, kind=k, id=eid, cp=cp or "",
                          actor=a or "", plate=pl or "", detail=d or "")
                    for (eid, ts, k, cp, a, pl, d) in cur.fetchall()
                    if kinds is None or k in kinds]

    # ---- crossings (свои проезды)
    def add_crossing(self, rec: dict) -> Crossing:
        c = Crossing(ts=rec["ts"], cp=rec["cp"], plate=rec.get("plate", "") or "",
                     conf=rec.get("conf", 0.0), in_db=bool(rec.get("in_db")),
                     driver=rec.get("driver", "") or "",
                     di=rec.get("di", []) or [],
                     source=rec.get("source", "") or "",
                     frame=rec.get("frame", "") or "",
                     plateimg=rec.get("plateimg", "") or "",
                     second_result=rec.get("second_result", "") or "")
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "insert into KPP_CROSSINGS (TS, CP, PLATE, CONF, IN_DB, "
                "DRIVER, DI, SOURCE, FRAME, PLATEIMG, SECOND_RESULT) values "
                "(?,?,?,?,?,?,?,?,?,?,?)",
                [int(c.ts * 1000), c.cp, c.plate[:16], c.conf,
                 1 if c.in_db else 0, c.driver[:255],
                 ",".join(str(int(x)) for x in c.di)[:8],
                 c.source[:32], c.frame[:255], c.plateimg[:255],
                 c.second_result[:512]])
            conn.commit()
        return c

    def update_crossing(self, cross_ts: float, plate: str, conf: float,
                        plateimg: str, in_db: Optional[bool] = None) -> None:
        """Улучшить строку проезда (повторный кадр той же машины)."""
        with self._conn() as conn:
            cur = conn.cursor()
            if in_db is None:
                cur.execute(
                    "update KPP_CROSSINGS set PLATE=?, CONF=?, PLATEIMG=? "
                    "where TS=?",
                    [plate[:16], conf, plateimg[:255], int(cross_ts * 1000)])
            else:
                cur.execute(
                    "update KPP_CROSSINGS set PLATE=?, CONF=?, PLATEIMG=?, "
                    "IN_DB=? where TS=?",
                    [plate[:16], conf, plateimg[:255], 1 if in_db else 0,
                     int(cross_ts * 1000)])
            conn.commit()

    def query_crossings(self, t0: float, t1: float,
                        cp: Optional[str] = None,
                        plates: Optional[list] = None,
                        in_db: Optional[str] = None,
                        limit: int = 5000) -> list[Crossing]:
        with self._conn() as conn:
            cur = conn.cursor()
            sql = (f"select first {int(limit)} TS, CP, PLATE, CONF, IN_DB, DRIVER, "
                   "DI, SOURCE, FRAME, PLATEIMG, SECOND_RESULT "
                   "from KPP_CROSSINGS "
                   "where TS >= ? and TS < ?")
            params: list = [int(t0 * 1000), int(t1 * 1000)]
            if cp:
                sql += " and CP = ?"
                params.append(cp)
            if plates:
                marks = ",".join("?" * len(plates))
                sql += f" and PLATE in ({marks})"
                params += plates
            if in_db == "known":
                sql += " and IN_DB = 1"
            elif in_db == "unknown":
                sql += " and IN_DB = 0"
            sql += " order by TS"
            cur.execute(sql, params)
            out = []
            for (ts, cpc, pl, conf, indb, drv, di, src, frame, pimg,
                 sres) in cur.fetchall():
                out.append(Crossing(ts=(ts or 0) / 1000.0, cp=cpc or "",
                                    plate=pl or "", conf=conf or 0.0,
                                    in_db=bool(indb), driver=drv or "",
                                    di=[int(x) for x in (di or "").split(",") if x]
                                    , source=src or "", frame=frame or "",
                                    plateimg=pimg or "",
                                    second_result=sres or ""))
        return out

    # ---- DI-история (замыкания/размыкания DI0–3)
    def add_di_event(self, ts: float, di: int, state: int,
                     source: str = "") -> DiEvent:
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute("select gen_id(GEN_KPP_DI_EVENTS_ID, 1) from rdb$database")
            eid = cur.fetchone()[0]
            cur.execute(
                "insert into KPP_DI_EVENTS (ID, TS, DI, STATE, SOURCE) "
                "values (?,?,?,?,?)",
                [eid, int(ts * 1000), int(di), 1 if state else 0,
                 (source or "")[:120]])
            conn.commit()
        return DiEvent(ts=ts, di=int(di), state=1 if state else 0, id=eid,
                       source=source or "")

    def recent_di_events(self, n: int = 200) -> list[DiEvent]:
        n = int(n)
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select first %d ID, TS, DI, STATE, SOURCE from KPP_DI_EVENTS "
                "order by TS desc, ID desc" % n)
            out = []
            for (eid, ts, di, st, src) in cur.fetchall():
                out.append(DiEvent(ts=(ts or 0) / 1000.0, di=int(di),
                                   state=1 if st else 0, id=eid,
                                   source=src or ""))
        return out

    def di_events_between(self, t0: float, t1: float,
                          limit: int = 20000) -> list[DiEvent]:
        """DI-события за период (фаза 5, аналитика; read-only select)."""
        with self._conn() as conn:
            cur = conn.cursor()
            cur.execute(
                "select first %d ID, TS, DI, STATE, SOURCE from KPP_DI_EVENTS "
                "where TS >= ? and TS < ? order by TS" % int(limit),
                [int(t0 * 1000), int(t1 * 1000)])
            out = []
            for (eid, ts, di, st, src) in cur.fetchall():
                out.append(DiEvent(ts=(ts or 0) / 1000.0, di=int(di),
                                   state=1 if st else 0, id=eid or 0,
                                   source=src or ""))
        return out

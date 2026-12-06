# -*- coding: utf-8 -*-
"""Faza 7.6: шина событий + webhooks out.

События продукта (проезд/инцидент/overstay/открытие-закрытие/смена
конфига) → outbound webhooks (config v3 integrations.webhooks[]) +
плагин-уведомители (plugins, kind=notifier, например tg-notifier).

Доставка: POST JSON {"ts","event","site","payload"} + HMAC-SHA256
подпись X-KPP-Signature (hex, ключ per-webhook — ТОЛЬКО в vault,
`webhook:<name>:secret`; в UI/API наружу — маска has_secret).
Retry 3x (backoff 0.5/1/2 c), очередь в памяти, дедж-окно 30 c,
rate-защита burst 10/s. Ошибки — человекочитаемо в UI (статусы).

Секреты в конфиг/логи/ответы НЕ попадают. Vault отключён
(KPP_VAULT=off) — подпись не ставится (честный статус в UI).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Optional
from queue import Queue

# Категории событий (UI-чекбоксы) → kinds KPP_EVENTS
EVENT_CATEGORIES: dict[str, set[str]] = {
    "crossing": {"passed_entry", "passed_exit"},
    "incident": {"alarm", "stray_after", "orphan_exit", "exit_without_entry",
                 "rejected", "repeat_entry_replaced", "no_plate"},
    "overstay": {"overstay"},
    "gate": {"manual_open", "manual_close", "auto_open"},
    "config": {"cfg_change", "cfg_reload", "cfg_restart"},
}
_CATEGORY_NAMES = tuple(EVENT_CATEGORIES)
_KIND2CAT: dict[str, str] = {k: cat for cat, ks in EVENT_CATEGORIES.items()
                             for k in ks}

DEDUP_S = 30.0          # дедж-окно (сек): то же событие — 1 доставка
RATE_BURST = 10         # rate-защита: не более 10 доставок/сек (общий)
RETRIES = 3             # retry (3x): попытки 2..4, backoff 0.5/1/2 c
RETRY_BACKOFF = (0.5, 1.0, 2.0)
HTTP_TIMEOUT = 5.0      # c на доставку


def hmac_sha256(secret: str, body: bytes) -> str:
    """X-KPP-Signature: hex(HMAC-SHA256(secret, body))."""
    return hmac.new(secret.encode("utf-8"), body,
                    hashlib.sha256).hexdigest()


def categories_for(kind: str) -> list[str]:
    """Категории, в которые входит kind (пусто — не вебхук-событие)."""
    out = []
    for cat, kinds in EVENT_CATEGORIES.items():
        if kind in kinds:
            out.append(cat)
    return out


def _http_post(url: str, body: bytes, headers: dict,
               timeout: float = HTTP_TIMEOUT) -> tuple[int, str]:
    """POST → (status_code, human-detail). 0 — network/timeout."""
    req = urllib.request.Request(url, data=body, method="POST")
    for k, v in headers.items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, "OK"
    except urllib.error.HTTPError as e:
        return e.code, f"HTTP {e.code} {e.reason}".strip()
    except urllib.error.URLError as e:
        return 0, f"сеть: {getattr(e, 'reason', e)!s}"[:160]
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {str(e)[:120]}"


# ------------------------------------------------------------------ notifiers
# плагин-уведомители (plugins, kind=notifier): registry name -> fn.
# fn(event: dict, cfg: dict, vault) -> str (human-статус; '' — тихо).
_NOTIFIERS: dict[str, Callable] = {}


def register_notifier(name: str,
                      fn: Callable[[dict, dict, object], str]) -> None:
    _NOTIFIERS[name] = fn


def notifier_registry() -> dict[str, Callable]:
    return dict(_NOTIFIERS)


class WebhookDispatcher:
    """Потокобезопасный outbound: notify() — в очередь (быстро), worker —
    доставка (HTTP, retry). Конфиг hot: configure(webhooks, secrets)."""

    def __init__(self, site_id: str = "site1",
                 log: Optional[Callable[..., None]] = None) -> None:
        self.site_id = site_id
        self.log = log or (lambda *a, **k: None)
        self._q: Queue = Queue()
        self._webhooks: list[dict] = []       # [{name,url,events}]
        self._secrets: dict[str, str] = {}    # name -> secret (vault)
        self._lock = threading.Lock()
        self._dedup: dict[tuple, float] = {}
        self._rate_ts: list[float] = []
        self._statuses: dict[str, dict] = {}
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._worker, daemon=True,
                                        name="kpp-webhooks")
        self._thread.start()

    # ------------------------------------------------------------ hot config
    def configure(self, webhooks: list[dict],
                  secrets: Optional[dict[str, str]] = None) -> None:
        clean = []
        for w in webhooks or []:
            if not isinstance(w, dict):
                continue
            name = str(w.get("name") or "").strip()
            url = str(w.get("url") or "").strip()
            if not name or not url.lower().startswith(("http://", "https://")):
                continue
            evs = [str(e) for e in (w.get("events") or [])
                   if str(e) in _CATEGORY_NAMES]
            clean.append({"name": name, "url": url, "events": evs})
        with self._lock:
            self._webhooks = clean
            self._secrets = dict(secrets or {})

    def stop(self) -> None:
        self._stop.set()

    def _flush_dedup(self) -> None:
        """Сброс дедж-окна (тесты: события с повтором в 30 c)."""
        with self._lock:
            self._dedup.clear()
            self._rate_ts.clear()

    # ---------------------------------------------------------------- notify
    def notify(self, kind: str, cp: str = "", plate: str = "",
               detail: str = "", actor: str = "") -> None:
        """Шина: вызывается из repo.add_event (event_listener). Быстро —
        только в очередь; доставка — в worker-потоке."""
        cats = categories_for(kind)
        if not cats:
            return
        event = {
            "ts": round(time.time(), 3),
            "event": kind,
            "site": self.site_id,
            "payload": {"cp": cp, "plate": plate,
                        "detail": (detail or "")[:300], "actor": actor},
        }
        with self._lock:
            targets = [w for w in self._webhooks
                       if not w["events"]  # пусто = все категории
                       or any(c in w["events"] for c in cats)]
            secrets = dict(self._secrets)
        for w in targets:
            # дедж-окно: то же событие (kind+cp+plate+detail) 1 раз за 30 c
            key = (w["name"], kind, cp, plate, (detail or "")[:80])
            now = time.time()
            last = self._dedup.get(key)
            if last is not None and now - last < DEDUP_S:
                self._status(w["name"], rate_limited=True)
                continue
            # rate-защита: burst 10/s (общий для dispatcher)
            while self._rate_ts and now - self._rate_ts[0] > 1.0:
                self._rate_ts.pop(0)
            if len(self._rate_ts) >= RATE_BURST:
                self._status(w["name"], rate_limited=True)
                continue
            self._rate_ts.append(now)
            self._dedup[key] = now
            self._q.put((w, secrets.get(w["name"], ""), event))
        # плагин-уведомители (lazy, изоляция: ошибка плагина не роняет)
        for name in list(_NOTIFIERS):
            try:
                self._q.put(({"name": "__notifier__", "id": name}, "", event))
            except Exception as e:  # noqa: BLE001
                self.log(f"webhooks: notifier {name} queue fail: {e!r}")

    # ---------------------------------------------------------------- worker
    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.5)
            except Exception:  # noqa: BLE001 — queue.Empty
                continue
            try:
                self._deliver(job)
            except Exception as e:  # noqa: BLE001 — очередь не рвётся
                self.log(f"webhooks: deliver fail: {e!r}")

    def _deliver(self, job: tuple) -> None:
        w, secret, event = job
        if w.get("name") == "__notifier__":
            self._run_notifier(w.get("id", ""), event)
            return
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "User-Agent": "kpp-webhook/1.0"}
        if secret:
            headers["X-KPP-Signature"] = hmac_sha256(secret, body)
        status, detail = _http_post(w["url"], body, headers)
        attempt = 0
        while status in (0,) or status >= 500 or status == 429:
            if attempt >= RETRIES:
                break
            time.sleep(RETRY_BACKOFF[min(attempt, len(RETRY_BACKOFF) - 1)])
            attempt += 1
            status, detail = _http_post(w["url"], body, headers)
        ok = 200 <= status < 300
        self._status(w["name"], ok=ok, status=status, detail=detail,
                     ts=time.time())

    def _run_notifier(self, name: str, event: dict) -> None:
        fn = _NOTIFIERS.get(name)
        if fn is None:
            return
        try:
            msg = fn(event, self.cfg_ref() or {}, self.vault_ref())
            if msg:
                self.log(f"webhooks: notifier {name}: {msg}")
        except Exception as e:  # noqa: BLE001 — изоляция
            self.log(f"webhooks: notifier {name} fail: "
                     f"{type(e).__name__}: {str(e)[:120]}")

    def cfg_ref(self) -> dict:
        """Текущий config (v2-view) — ссылочный getter (ставит main.build)."""
        if self._get_cfg is None:
            return {}
        try:
            return self._get_cfg() or {}
        except Exception:  # noqa: BLE001 — изоляция: getter не роняет worker
            return {}

    def vault_ref(self):
        if self._get_vault is None:
            return None
        try:
            return self._get_vault()
        except Exception:  # noqa: BLE001 — изоляция: getter не роняет worker
            return None

    # gettery cfg/vault (ставит main.build; hot: vault может появиться/пасть)
    _get_cfg: Optional[Callable[[], dict]] = None
    _get_vault: Optional[Callable[[], object]] = None

    # ---------------------------------------------------------------- status
    def _status(self, name: str, ok: Optional[bool] = None,
                status: Optional[int] = None, detail: str = "",
                ts: Optional[float] = None, rate_limited: bool = False) -> None:
        with self._lock:
            st = self._statuses.setdefault(
                name, {"ok_n": 0, "fail_n": 0, "rate_limited_n": 0,
                       "last_ts": None, "last_ok": None, "last_status": None,
                       "last_error": ""})
            if rate_limited:
                st["rate_limited_n"] += 1
                return
            if ok is None:
                return
            st["last_ts"] = ts or time.time()
            st["last_ok"] = ok
            st["last_status"] = status
            st["last_error"] = "" if ok else detail
            if ok:
                st["ok_n"] += 1
            else:
                st["fail_n"] += 1
            # дедж-очистка (редко, дёшево)
            now = time.time()
            stale = [k for k, t in self._dedup.items()
                     if now - t > DEDUP_S * 2]
            for k in stale:
                self._dedup.pop(k, None)

    def statuses(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._statuses.items()}

    def test_event(self, name: str) -> dict:
        """Тестовое событие (sample) в конкретный webhook; ответ/ошибка —
        человекочитаемо. Без деджа/rate (явное нажатие)."""
        with self._lock:
            w = next((x for x in self._webhooks if x["name"] == name), None)
            secret = self._secrets.get(name, "") if w else ""
        if w is None:
            return {"ok": False, "detail": f"webhook «{name}» не найден"}
        event = {"ts": round(time.time(), 3), "event": "test",
                 "site": self.site_id,
                 "payload": {"cp": "test", "plate": "TEST",
                             "detail": "тестовое событие KPP",
                             "actor": "ui"}}
        body = json.dumps(event, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "User-Agent": "kpp-webhook/1.0"}
        if secret:
            headers["X-KPP-Signature"] = hmac_sha256(secret, body)
        status, detail = _http_post(w["url"], body, headers)
        ok = 200 <= status < 300
        if ok:
            detail = "доставлено"
        self._status(name, ok=ok, status=status, detail=detail,
                     ts=time.time())
        return {"ok": ok, "status": status, "detail": detail}

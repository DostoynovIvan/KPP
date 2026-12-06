# -*- coding: utf-8 -*-
"""ФАЗА 7.6: плагин-уведомитель tg-notifier (design §5: Telegram).

Прямой Telegram Bot API (stdlib urllib, без python-telegram-зависимостей).
Токен — vault `tg:bot_token` (write-only из UI, в лог/ответы не светим).
chat_id + enabled — config `integrations.telegram`.

События (шина KPP: проезд/инцидент/overstay/gate/config) →
sendMessage. auth-ошибка (401) — human-статус (UI-карточка «Интеграции»:
«токен недействителен»).

TELEGRAM_API — константа (mock в тестах): monkeypatch на
kpp_plugin_tg_notifier.TELEGRAM_API.
"""
import json
import urllib.request

from kpp.webhooks import register_notifier

# mock-точка: тесты подменяют на http://127.0.0.1:<port>/
TELEGRAM_API = "https://api.telegram.org"

_NOTIFIER = "tg-notifier"


def _cfg_tg(cfg: dict) -> dict:
    return (cfg or {}).get("integrations", {}).get("telegram", {}) or {}


def _text(event: dict) -> str:
    p = event.get("payload") or {}
    cp = p.get("cp") or "—"
    plate = p.get("plate") or ""
    detail = p.get("detail") or ""
    ev = event.get("event") or "?"
    name = ev.replace("_", " ")
    line = f"KPP: {name}"
    if cp and cp != "test":
        line += f" · {cp}"
    if plate and plate != "TEST":
        line += f" · {plate}"
    if detail:
        line += f" — {detail[:120]}"
    return line


def _send(token: str, chat_id: str, text: str) -> str:
    """sendMessage → '' (ok) или human-строка ошибки."""
    url = f"{TELEGRAM_API}/bot{token}/sendMessage"
    data = json.dumps({"chat_id": chat_id, "text": text,
                       "disable_web_page_preview": True}
                      ).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as e:
        try:
            j = json.loads(e.read().decode("utf-8", "replace") or "{}")
        except Exception:  # noqa: BLE001
            j = {}
        desc = str(j.get("description") or "")
        if e.code == 401:
            return ("токен недействителен "
                    "(401 Unauthorized — проверьте токен бота)")
        if e.code == 400 and ("chat not found" in desc
                              or "chat_id" in desc):
            return f"чат не найден (chat_id: {chat_id})"
        return f"Telegram API {e.code}: {desc[:120]}"
    except Exception as e:  # noqa: BLE001 — изоляция: сеть не роняет шину
        return f"Telegram недоступен: {type(e).__name__}: {str(e)[:80]}"
    if not body.get("ok", True):
        return f"Telegram: {str(body.get('description') or '?')[:120]}"
    return ""


def notify_tg(event: dict, cfg: dict, vault) -> str:
    """Сигнатура notifier (register_notifier): событие → human-статус."""
    tg = _cfg_tg(cfg)
    if not tg.get("enabled"):
        return ""  # выключено — молча (не ошибка)
    token = ""
    if vault is not None and getattr(vault, "available", False):
        try:
            token = vault.get("tg:bot_token") or ""
        except Exception:  # noqa: BLE001
            token = ""
    if not token:
        return "tg-notifier включён, но токен бота не задан (vault)"
    chat_id = str(tg.get("chat_id") or "").strip()
    if not chat_id:
        return "tg-notifier: chat_id не задан (Настройки → Интеграции)"
    return _send(token, chat_id, _text(event))


register_notifier(_NOTIFIER, notify_tg)

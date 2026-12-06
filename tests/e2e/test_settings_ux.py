# -*- coding: utf-8 -*-
"""E2E ФАЗА 6: реворк вкладки «Настройки» — полная матрица.

Критерий п.3: каждое поле в UI -> Сохранить -> проверка (диск / hot /
рестарт-маркировка) -> откат. Плюс click-through 6 вкладок, человеческие
ошибки валидации, подсказка у URL при смене source, креды write-only.

НИЧЕГО живого: dev-конфиг в tmp, камеры-заглушки, dry_run.
"""
import base64
import json
import os
import re
import socket
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests", "e2e"))

from conftest import USER, PASS, dev_config  # noqa: E402

pytestmark = pytest.mark.e2e

# текстовые/координированные поля — отдельными тестами
SKIP_TEXT = {"cameras.entry.url", "cameras.exit.url", "modbus.host",
             "cameras.entry.source", "cameras.exit.source"}


def _disk_view(raw: dict) -> dict:
    """фАЗА 7.1a: config на диске — v3; UI-контракт — v2-view.

    Значения проверяем через lossless v3→v2-view (то, что видит движок
    и UI); схема v3 на диске закреплена test_disk_schema_v3.
    """
    from kpp.config_v3 import v3_to_v2_view
    return v3_to_v2_view(raw)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    from kpp.config_reload import ConfigWatcher
    from kpp.main import build
    import uvicorn

    port = _free_port()
    cfg = dev_config(port)
    cfg["cameras"] = {
        "entry": {"url": "rtsp://@127.0.0.1:554/entry", "source": "rtsp",
                  "snap_width": 640, "quality": 80,
                  "osd_mask": {"enabled": True, "tl_w": 0.62,
                               "tl_h": 0.085, "br_x": 0.65, "br_y": 0.915}},
        "exit": {"url": "rtsp://@127.0.0.1:554/exit", "source": "rtsp",
                 "snap_width": 640, "quality": 80, "osd_mask": {"enabled": False}},
    }
    # фАЗА 7.1a: dev-сервер e2e — на config v3 (UI — через v2-view)
    from kpp.config_v3 import migrate_v2_to_v3
    cfg = migrate_v2_to_v3(cfg)
    cfg_dir = tmp_path_factory.mktemp("ux")
    cfg_path = str(cfg_dir / "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.chmod(cfg_path, 0o600)

    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path)
    state = app.state.app
    watch = ConfigWatcher(cfg_path, state.on_config_reload, repo=state.repo,
                          interval=0.3, log=lambda *a: None)
    state.watcher = watch
    watch.start()
    ucfg = uvicorn.Config(app, host="127.0.0.1", port=port,
                          log_level="warning")
    server = uvicorn.Server(ucfg)
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        watch.stop()
        raise RuntimeError("ux e2e server не поднялся")

    yield {"base_url": f"http://127.0.0.1:{port}",
           "auth": "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode(),
           "app": state, "cfg_path": cfg_path}
    watch.stop()
    server.should_exit = True
    th.join(timeout=10)


@pytest.fixture()
def page2(pw, srv):
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    ctx.route("**/*", lambda route: route.continue_(
        headers={**route.request.headers,
                 "Authorization": srv["auth"]}))
    page = ctx.new_page()
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page._test_errors = errs
    page.goto(srv["base_url"])
    yield page
    ctx.close()
    browser.close()


def _save_cfg(page):
    page.evaluate("document.getElementById('cfg-msg').textContent=''")
    page.locator('#tab4 button:has-text("Сохранить")').click()
    page.wait_for_function(
        "document.getElementById('cfg-msg').textContent !== ''",
        timeout=15000)
    return page.locator("#cfg-msg").text_content()


def test_clickthrough_all_6_tabs(page2, srv):
    tabs = page2.locator(".tabs .tab")
    assert tabs.count() == 6
    names = [tabs.nth(i).text_content().strip() for i in range(6)]
    assert "Настройки" in names
    for i in range(6):
        tabs.nth(i).click()
        page2.wait_for_timeout(300)
    # вертикальная раскладка: секции-карточки в tab4 (6 h3 в порядке)
    page2.locator(".tabs .tab").nth(names.index("Настройки")).click()
    page2.wait_for_function(
        "var el = document.querySelector('input[data-path=\"modbus.host\"]'); el && el.value !== ''",
        timeout=8000)
    h3s = page2.eval_on_selector_all("#tab4 h3", "els => els.map(e => e.textContent)")
    order = [re.match(r"^(\d)\.", h).group(1) for h in h3s
             if re.match(r"^\d\.", h)]
    assert order == ["1", "2", "3", "4", "5", "6"], h3s
    assert not page2._test_errors, f"pageerror: {page2._test_errors}"


def test_matrix_all_fields(page2, srv):
    """Каждое [data-path] поле tab4 (кроме текстовых/координированных):
    смена в UI -> Сохранить -> диск+API совпадают, рестарт-маркировка
    согласована с classify_restart -> откат."""
    from kpp.webui import classify_restart

    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    page2.locator(".tabs .tab:has-text('Настройки')").click()
    page2.wait_for_function(
        "var el = document.querySelector('input[data-path=\"modbus.host\"]'); el && el.value !== ''",
        timeout=8000)

    paths = page2.eval_on_selector_all(
        "#tab4 [data-path]",
        "els => els.map(e => ({path: e.dataset.path, type: e.type,"
        " tag: e.tagName, checked: e.checked, value: e.value,"
        " options: e.tagName==='SELECT' ? Array.from(e.options)"
        "  .map(o => o.value) : null}))")
    assert len(paths) >= 40, f"мало полей: {len(paths)}"
    failures = []
    checked_count = 0
    skipped_no_valid = 0
    for f in paths:
        path = f["path"]
        if path in SKIP_TEXT:
            continue
        before_cfg = _disk_view(json.load(open(srv["cfg_path"])))
        m = re.match(r"^checkpoints\.(entry|exit)\.(di_before|di_after|"
                     r"open_relay|close_relay)$", path)
        if m:
            # DI/реле — кросс-уникальность (каждый индекс у одного
            # чекпоинта): смена одним полем невозможна (все 4 заняты),
            # поэтому — согласованный swap с чужим чекпоинтом (один save)
            cp, role = m.group(1), m.group(2)
            other = "exit" if cp == "entry" else "entry"
            p2 = f"checkpoints.{other}.{role}"
            v1, v2 = f["value"], str(before_cfg["checkpoints"][other][role])
            loc1 = page2.locator(f'select[data-path="{path}"]')
            loc2 = page2.locator(f'select[data-path="{p2}"]')
            loc1.select_option(v2)
            loc2.select_option(v1)
            msg = _save_cfg(page2)
            disk = _disk_view(json.load(open(srv["cfg_path"])))
            if (str(disk["checkpoints"][cp][role]) != v2 or
                    str(disk["checkpoints"][other][role]) != v1):
                failures.append(f"{path}: swap не применён: {disk['checkpoints']}")
            expected = classify_restart(before_cfg, disk)
            if expected:
                assert "нужен рестарт" in msg, f"{path}: msg: {msg}"
            else:
                assert "без рестарта" in msg, f"{path}: msg: {msg}"
            checked_count += 1
            loc1.select_option(v1)
            loc2.select_option(v2)
            _save_cfg(page2)
            continue
        if f["tag"] == "SELECT":
            opts = [o for o in f["options"] if o != f["value"]]
            if not opts:
                continue
            new = opts[0]
            page2.locator(f'select[data-path="{path}"]').select_option(new)
        elif f["type"] == "checkbox":
            page2.locator(f'input[data-path="{path}"]').click()
            new = (not f["checked"])
        elif f["type"] in ("number", "text"):
            try:
                cur = float(f["value"])
            except (TypeError, ValueError):
                continue
            new = cur + 1 if cur.is_integer() else cur + 0.01
            page2.locator(f'input[data-path="{path}"]').fill(str(new))
        else:
            continue
        msg = _save_cfg(page2)
        if msg.startswith("Ошибка") and f["type"] in ("number", "text"):
            # диапазон/hands-off: пробуем обратное направление
            cur = float(f["value"])
            alt = cur - 1 if cur.is_integer() else cur - 0.01
            page2.locator(f'input[data-path="{path}"]').fill(str(alt))
            msg = _save_cfg(page2)
            if msg.startswith("Ошибка"):
                page2.locator(f'input[data-path="{path}"]').fill(f["value"])
                _save_cfg(page2)
                skipped_no_valid += 1
                continue
            new = alt
        disk = _disk_view(json.load(open(srv["cfg_path"])))
        api = page2.context.request.get(base + "/api/config",
                                        headers=H).json()["config"]
        # 1) значение на диске и в API
        for src, label in ((disk, "disk"), (api, "api")):
            node = src
            ok_node = True
            for part in path.split("."):
                if not isinstance(node, dict) or part not in node:
                    ok_node = False
                    break
                node = node[part]
            if not ok_node:
                failures.append(f"{path}: {label} — путь отсутствует")
            elif isinstance(new, bool):
                if node is not new:
                    failures.append(f"{path}: {label}={node!r} != {new!r}")
            elif isinstance(new, str):
                if str(node) != new:
                    failures.append(f"{path}: {label}={node!r} != {new!r}")
            elif not isinstance(node, (int, float)) or \
                    abs(float(node) - float(new)) > 1e-9:
                failures.append(f"{path}: {label}={node!r} != {new!r}")
        # 2) рестарт-маркировка совпадает с classify_restart
        expected = classify_restart(before_cfg, disk)
        if expected:
            assert "нужен рестарт" in msg, f"{path}: msg: {msg}"
        else:
            assert "без рестарта" in msg, f"{path}: msg: {msg}"
        checked_count += 1
        # 3) откат
        if f["tag"] == "SELECT":
            page2.locator(f'select[data-path="{path}"]').select_option(f["value"])
        elif f["type"] == "checkbox":
            page2.locator(f'input[data-path="{path}"]').click()
        else:
            page2.locator(f'input[data-path="{path}"]').fill(f["value"])
        _save_cfg(page2)
    assert checked_count >= 35, f"проверено только {checked_count} полей"
    assert not failures, "\n".join(failures[:10])
    print(f"\n[матрица] проверено полей: {checked_count}, "
          f"без допустимого значения: {skipped_no_valid}")


def test_url_source_human_error_and_hint(page2, srv):
    base, auth = srv["base_url"], srv["auth"]
    page2.locator(".tabs .tab:has-text('Настройки')").click()
    page2.wait_for_function(
        "var el = document.querySelector('input[data-path=\"cameras.entry.url\"]'); el && el.value !== ''",
        timeout=8000)
    # подсказка реагирует на смену source
    page2.locator('select[data-path="cameras.entry.source"]').select_option("http")
    hint = page2.locator("#urlhint-entry").text_content()
    assert "http://host/path" in hint
    page2.locator('select[data-path="cameras.entry.source"]').select_option("onvif")
    hint = page2.locator("#urlhint-entry").text_content()
    assert "ONVIF" in hint
    # human-ошибка: source=http, а url rtsp://
    page2.locator('select[data-path="cameras.entry.source"]').select_option("http")
    msg = _save_cfg(page2)
    assert "http" in msg and "rtsp" in msg, msg
    assert "MJPEG" in msg, "нет указания формата в ошибке"
    # диск не изменился
    disk = _disk_view(json.load(open(srv["cfg_path"])))
    assert disk["cameras"]["entry"]["source"] == "rtsp"
    # откат source
    page2.locator('select[data-path="cameras.entry.source"]').select_option("rtsp")
    _save_cfg(page2)
    # rtsp-URL с паролем — человеческая ошибка БЕЗ секрета в сообщении
    page2.locator('input[data-path="cameras.entry.url"]').fill(
        "rtsp://admin:SecretPass99@127.0.0.1:554/entry")
    msg = _save_cfg(page2)
    assert "SecretPass99" not in msg
    assert "парол" in msg.lower(), msg
    disk = _disk_view(json.load(open(srv["cfg_path"])))
    assert disk["cameras"]["entry"]["url"] == "rtsp://@127.0.0.1:554/entry"
    page2.locator('input[data-path="cameras.entry.url"]').fill(
        "rtsp://@127.0.0.1:554/entry")
    _save_cfg(page2)


def test_creds_ui_writeonly(page2, srv):
    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    page2.locator(".tabs .tab:has-text('Настройки')").click()
    page2.wait_for_function(
        "var el = document.querySelector('input[data-creduser=\"entry\"]'); el && el.value !== ''"
        " || document.querySelector('input[data-creduser=\"entry\"]')",
        timeout=8000)
    creds_path = os.path.join(os.path.dirname(srv["cfg_path"]), "..",
                              "rtsp-creds.txt")
    # фАЗА 7 quick-fix: логин/пароль — прямо на карточке камеры, отдельного
    # блока «креды по умолчанию» внизу страницы больше нет
    assert page2.evaluate(
        "document.querySelector('#cred-default-user') === null && "
        "document.querySelector('#cred-default-pass') === null && "
        "document.querySelector('input[data-creduser=entry]').closest('#cfg-cams') !== null && "
        "document.querySelector('input[data-credpass=exit]').closest('#cfg-cams') !== null")
    secret = "MatrixPass1"
    page2.locator('input[data-creduser="entry"]').fill("matrixuser")
    page2.locator('input[data-credpass="entry"]').fill(secret)
    msg = _save_cfg(page2)
    assert "entry" in msg and "Креды" in msg, msg
    # файл 0600, per-camera строка
    assert os.path.exists(creds_path)
    assert (os.stat(creds_path).st_mode & 0o777) == 0o600
    ct = open(creds_path).read()
    assert re.search(r"^entry\s+matrixuser:MatrixPass1\s*$", ct, re.M), ct
    # НИГДЕ в API-ответах секрета нет
    g = page2.context.request.get(base + "/api/config", headers=H)
    assert secret not in g.text()
    st = page2.context.request.get(base + "/api/state", headers=H)
    assert secret not in st.text()
    # поле пароля после сохранения пустое (write-only)
    assert page2.locator('input[data-credpass="entry"]').input_value() == ""
    # откат: на тот же юзер, пароль не меняем
    page2.locator('input[data-creduser="entry"]').fill("matrixuser2")
    msg = _save_cfg(page2)
    assert "entry" in msg
    ct = open(creds_path).read()
    assert re.search(r"^entry\s+matrixuser2:MatrixPass1\s*$", ct, re.M), ct
    assert "matrixuser2:MatrixPass1" in ct


def test_relay_conflict_human_error_disk_unchanged(page2, srv):
    """Кросс-контент: занятое реле -> человеческая ошибка, диск не тронут."""
    page2.locator(".tabs .tab:has-text('Настройки')").click()
    page2.wait_for_function(
        "document.querySelector('select[data-path=\\\"checkpoints.exit.open_relay\\\"]') !== null",
        timeout=8000)
    before_disk = json.load(open(srv["cfg_path"]))
    # выходной open_relay (2) -> пытаемся занять его въездом
    page2.locator('select[data-path="checkpoints.entry.open_relay"]').select_option("2")
    msg = _save_cfg(page2)
    assert msg.startswith("Ошибка"), msg
    assert "занято" in msg, "нет human-объяснения: " + msg
    # диск НЕ изменился (валидатор)
    assert json.load(open(srv["cfg_path"])) == before_disk


def test_logic_svg_and_human_labels(page2, srv):
    page2.locator(".tabs .tab:has-text('Настройки')").click()
    page2.wait_for_function(
        "document.querySelector('#cfg-logic select[data-path=' + "
        "'\\\"checkpoints.entry.di_before\\\"]') !== null",
        timeout=8000)
    # SVG-схема по каждому чекпоинту
    assert page2.locator("#cfg-logic svg").count() == 2
    # human-подписи (без жаргона в видимом тексте секции)
    logic = page2.locator("#cfg-logic").text_content()
    assert "Датчик" in logic
    for term in ("CPCfg", "open_on", "stray_after"):
        assert term not in logic, f"жаргон в UI: {term}"
    # tooltip-атрибуты могут содержать жаргон — ок; проверяем title'ы
    # DI-селекты: только 0–3
    opts = page2.eval_on_selector(
        'select[data-path="checkpoints.entry.di_before"]',
        "el => Array.from(el.options).map(o => o.value)")
    assert opts == ["0", "1", "2", "3"]


def test_disk_schema_v3(page2, srv):
    """фАЗА 7.1a: dev-сервер — disk v3, UI/API — v2-view (lossless)."""
    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    raw = json.load(open(srv["cfg_path"]))
    assert raw["schema"] == 3
    assert set(raw["checkpoints"]) == {"cp1", "cp2"}
    assert set(raw["cameras"]) == {"cam1", "cam2"}
    assert raw["devices"]["con"]["reserved"]["di"] == [4, 5]
    view = _disk_view(raw)
    assert view["schema"] == 2
    assert set(view["checkpoints"]) == {"entry", "exit"}
    # GET /api/config: config в v2-форме, disk_schema=3
    g = page2.context.request.get(base + "/api/config", headers=H).json()
    assert g["disk_schema"] == 3
    assert g["config"]["schema"] == 2
    assert set(g["config"]["checkpoints"]) == {"entry", "exit"}
    # POST (v2-view из UI) → на диске остаётся валидный v3
    body = dict(g["config"])
    body["shadow"] = dict(body["shadow"])
    body["shadow"]["motion_thresh"] = 0.013
    r = page2.context.request.post(base + "/api/config",
                                   headers={**H, "Content-Type": "application/json"},
                                   data=json.dumps(body))
    assert r.ok, r.text()
    raw2 = json.load(open(srv["cfg_path"]))
    assert raw2["schema"] == 3
    assert raw2["checkpoints"]["cp1"]["logic"]["max_open_s"] == 120
    # откат
    body["shadow"]["motion_thresh"] = 0.012
    r = page2.context.request.post(base + "/api/config",
                                   headers={**H, "Content-Type": "application/json"},
                                   data=json.dumps(body))
    assert r.ok, r.text()

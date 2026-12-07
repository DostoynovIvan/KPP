# -*- coding: utf-8 -*-
"""E2E ФАЗЫ 6+7.1b: вкладка «Настройки» — v3-нативная матрица.

Критерий п.3: каждое поле в UI -> Сохранить -> проверка (диск / hot /
рестарт-маркировка) -> откат. Плюс click-through 6 вкладок, человеческие
ошибки валидации, подсказка у URL при смене source, креды write-only.

ФАЗА 7.1b: UI v3-нативный (disk == view == api при schema 3):
чекпоинты N (add/remove), камеры N (add/remove), устройства N (reserved),
banner на v2-диске.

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

# текстовые/координированные поля — отдельными тестами (v3-пути)
SKIP_TEXT = {"cameras.cam1.url", "cameras.cam2.url", "devices.con.host",
             "cameras.cam1.source", "cameras.cam2.source"}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _start_server(cfg, port, tmp_dir, name, auto_migrate=True):
    from kpp.config_reload import ConfigWatcher
    from kpp.config_v3 import migrate_v2_to_v3
    from kpp.main import build
    import uvicorn

    # фАЗА VAULT: dev-сервер e2e (module-фикстуры) — legacy-режим, как
    # session-сервер conftest (KPP_VAULT=off): test_creds_ui_writeonly
    # проверяет rtsp-creds.txt 1-в-1; vault-путь — test_vault.py.
    # (Иначе при запуске файла standalone vault ON (дефолт) — креды в
    # vault, legacy-файл не пишется → RED.)
    import os as _os
    _os.environ["KPP_VAULT"] = "off"

    if auto_migrate and cfg.get("schema") != 3:
        cfg = migrate_v2_to_v3(cfg)
    cfg_dir = tmp_dir if isinstance(tmp_dir, str) else str(tmp_dir)
    os.makedirs(cfg_dir, exist_ok=True)
    cfg_path = os.path.join(cfg_dir, "config.json")
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.chmod(cfg_path, 0o600)

    app, _ui, _rec, _repo = build(cfg, cfg_path=cfg_path,
                                  auto_migrate=auto_migrate)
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
        raise RuntimeError(f"{name} e2e server не поднялся")
    return {"base_url": f"http://127.0.0.1:{port}",
            "auth": "Basic " + base64.b64encode(f"{USER}:{PASS}".encode()).decode(),
            "app": state, "cfg_path": cfg_path, "watch": watch,
            "server": server, "th": th}


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    """kpp-сервер (dev) + config v3 (7.1b: UI v3-нативный)."""
    cfg = dev_config(_free_port())
    cfg["repo"] = {"backend": "memory", "password": "e2e-secret-123"}
    cfg["cameras"] = {
        "entry": {"url": "rtsp://@127.0.0.1:554/entry", "source": "rtsp",
                  "snap_width": 640, "quality": 80,
                  "osd_mask": {"enabled": True, "tl_w": 0.62,
                               "tl_h": 0.085, "br_x": 0.65, "br_y": 0.915}},
        "exit": {"url": "rtsp://@127.0.0.1:554/exit", "source": "rtsp",
                 "snap_width": 640, "quality": 80,
                 "osd_mask": {"enabled": False}},
    }
    srv = _start_server(cfg, _free_port(),
                        str(tmp_path_factory.mktemp("ux")), "ux")
    yield srv
    srv["watch"].stop()
    srv["server"].should_exit = True
    srv["th"].join(timeout=10)


@pytest.fixture(scope="module")
def srv_v2(tmp_path_factory):
    """Сервер на v2-диске БЕЗ авто-миграции (сценарий «до миграции с
    заказчиком»): UI — v2-форма + banner «конфиг старой версии»."""
    cfg = dev_config(_free_port())
    cfg["repo"] = {"backend": "memory", "password": "e2e-secret-123"}
    cfg["cameras"] = {
        "entry": {"url": "rtsp://@127.0.0.1:554/entry", "source": "rtsp",
                  "snap_width": 640, "quality": 80,
                  "osd_mask": {"enabled": True, "tl_w": 0.62,
                               "tl_h": 0.085, "br_x": 0.65, "br_y": 0.915}},
        "exit": {"url": "rtsp://@127.0.0.1:554/exit", "source": "rtsp",
                 "snap_width": 640, "quality": 80,
                 "osd_mask": {"enabled": False}},
    }
    srv = _start_server(cfg, _free_port(),
                        str(tmp_path_factory.mktemp("uxv2")), "ux-v2",
                        auto_migrate=False)
    yield srv
    srv["watch"].stop()
    srv["server"].should_exit = True
    srv["th"].join(timeout=10)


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
    rev = page.evaluate("(window._cfgRev||0)")
    page.evaluate("document.getElementById('cfg-msg').textContent=''")
    page.locator('#tab4 button.open:has-text("Сохранить")').click()
    page.wait_for_function(
        "document.getElementById('cfg-msg').textContent !== ''",
        timeout=15000)
    msg = page.locator("#cfg-msg").text_content()
    # дождаться асинхронного loadCfg()/renderCfgV3 после УСПЕШНОГО save —
    # иначе re-render перезапишет заполненное значение СЛЕДУЮЩЕГО поля
    # (race). При ошибке saveCfg() не делает loadCfg() — рендера не будет.
    if not msg.startswith("Ошибка"):
        page.wait_for_function("(window._cfgRev||0) > " + str(rev), timeout=15000)
    return msg


def _go_settings(page):
    page.locator(".tabs .tab:has-text('Настройки')").click()
    page.wait_for_function(
        "var el = document.querySelector('input[data-path=\"devices.con.host\"]');"
        " el && el.value !== ''",
        timeout=8000)


def test_clickthrough_all_6_tabs(page2, srv):
    tabs = page2.locator(".tabs .tab")
    # Faza 7.5: + вкладка «LPR» (7); clickthrough — по всем, без pageerror
    assert tabs.count() == 7
    names = [tabs.nth(i).text_content().strip() for i in range(7)]
    assert "Настройки" in names and "LPR" in names
    for i in range(7):
        tabs.nth(i).click()
        page2.wait_for_timeout(300)
    # v3-вариант виден, v2-вариант скрыт
    page2.locator(".tabs .tab").nth(names.index("Настройки")).click()
    _go_settings(page2)
    assert page2.locator("#cfg-v3").is_visible()
    assert not page2.locator("#cfg-v2").is_visible()
    assert not page2.locator("#cfg-mig-banner").is_visible()
    # вертикальная раскладка: 6 секций в порядке (v3)
    h3s = page2.eval_on_selector_all("#cfg-v3 h3", "els => els.map(e => e.textContent)")
    order = [re.match(r"^(\d)\.", h).group(1) for h in h3s
             if re.match(r"^\d\.", h)]
    assert order == ["1", "2", "3", "4", "5", "6", "7"], h3s
    assert not page2._test_errors, f"pageerror: {page2._test_errors}"


def test_matrix_all_fields(page2, srv):
    """Каждое [data-path] поле v3-формы: смена -> Сохранить -> диск+API
    совпадают, рестарт-маркировка согласована с classify_restart -> откат."""
    from kpp.webui import classify_restart

    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    _go_settings(page2)

    paths = page2.eval_on_selector_all(
        "#cfg-v3 [data-path]",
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
        before_cfg = json.load(open(srv["cfg_path"]))
        if f["tag"] == "SELECT":
            opts = [o for o in f["options"] if o != f["value"]]
            if not opts:
                continue
            new = opts[0]
            if new == "":
                new = None   # «— нет —» -> null на диске
            page2.locator(f'select[data-path="{path}"]').select_option(new or "")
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
            # диапазон/reserved/уникальность: пробуем обратное направление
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
        disk = json.load(open(srv["cfg_path"]))
        api = page2.context.request.get(base + "/api/config",
                                        headers=H).json()["config"]
        # 1) значение на диске и в API (v3-native: disk == api)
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
            elif new is None:
                if node is not None:
                    failures.append(f"{path}: {label}={node!r} != None")
            elif isinstance(new, bool):
                if node is not new:
                    failures.append(f"{path}: {label}={node!r} != {new!r}")
            elif isinstance(new, str):
                if str(node) != new:
                    failures.append(f"{path}: {label}={node!r} != {new!r}")
            elif not isinstance(node, (int, float)) or \
                    abs(float(node) - float(new)) > 1e-9:
                failures.append(f"{path}: {label}={node!r} != {new!r}")
        # 2) рестарт-маркировка совпадает с classify_restart (v3-ветка)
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
    print(f"\n[матрица v3] проверено полей: {checked_count}, "
          f"без допустимого значения: {skipped_no_valid}")


def test_url_source_human_error_and_hint(page2, srv):
    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    _go_settings(page2)
    # подсказка реагирует на смену source (v3-id cam1)
    page2.locator('select[data-path="cameras.cam1.source"]').select_option("http")
    hint = page2.locator("#urlhint-cam1").text_content()
    assert "http://host/path" in hint
    page2.locator('select[data-path="cameras.cam1.source"]').select_option("onvif")
    hint = page2.locator("#urlhint-cam1").text_content()
    assert "ONVIF" in hint
    # human-ошибка: source=http, а url rtsp://
    page2.locator('select[data-path="cameras.cam1.source"]').select_option("http")
    msg = _save_cfg(page2)
    assert msg.startswith("Ошибка"), msg
    assert "http" in msg and "rtsp" in msg, msg
    assert "MJPEG" in msg, "нет указания формата в ошибке"
    # диск не изменился
    disk = json.load(open(srv["cfg_path"]))
    assert disk["cameras"]["cam1"]["source"] == "rtsp"
    # откат source
    page2.locator('select[data-path="cameras.cam1.source"]').select_option("rtsp")
    _save_cfg(page2)
    # rtsp-URL с паролем — человеческая ошибка БЕЗ секрета в сообщении
    page2.locator('input[data-path="cameras.cam1.url"]').fill(
        "rtsp://admin:SecretPass99@127.0.0.1:554/entry")
    msg = _save_cfg(page2)
    assert "SecretPass99" not in msg
    assert "парол" in msg.lower(), msg
    disk = json.load(open(srv["cfg_path"]))
    assert disk["cameras"]["cam1"]["url"] == "rtsp://@127.0.0.1:554/entry"
    page2.locator('input[data-path="cameras.cam1.url"]').fill(
        "rtsp://@127.0.0.1:554/entry")
    _save_cfg(page2)


def test_creds_ui_writeonly(page2, srv):
    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    _go_settings(page2)
    creds_path = os.path.join(os.path.dirname(srv["cfg_path"]), "..",
                              "rtsp-creds.txt")
    # логин/пароль — на карточке камеры (v3-id cam1/cam2, секция 1)
    assert page2.evaluate(
        "document.querySelector('input[data-creduser=cam1]').closest('#cfg-cams-v3') !== null && "
        "document.querySelector('input[data-credpass=cam2]').closest('#cfg-cams-v3') !== null")
    secret = "MatrixPass1"
    page2.locator('input[data-creduser="cam1"]').fill("matrixuser")
    page2.locator('input[data-credpass="cam1"]').fill(secret)
    msg = _save_cfg(page2)
    assert "cam1" in msg and "Креды" in msg, msg
    # файл 0600, per-camera строка (v3-ключи cam1/cam2)
    assert os.path.exists(creds_path)
    assert (os.stat(creds_path).st_mode & 0o777) == 0o600
    ct = open(creds_path).read()
    assert re.search(r"^cam1\s+matrixuser:MatrixPass1\s*$", ct, re.M), ct
    # НИГДЕ в API-ответах секрета нет
    g = page2.context.request.get(base + "/api/config", headers=H)
    assert secret not in g.text()
    st = page2.context.request.get(base + "/api/state", headers=H)
    assert secret not in st.text()
    # поле пароля после сохранения пустое (write-only)
    assert page2.locator('input[data-credpass="cam1"]').input_value() == ""
    # откат: на тот же юзер, пароль не меняем
    page2.locator('input[data-creduser="cam1"]').fill("matrixuser2")
    msg = _save_cfg(page2)
    assert "cam1" in msg
    ct = open(creds_path).read()
    assert re.search(r"^cam1\s+matrixuser2:MatrixPass1\s*$", ct, re.M), ct
    assert "matrixuser2:MatrixPass1" in ct


def test_reserved_channel_human_error_disk_unchanged(page2, srv):
    """7.1b: reserved-DI (из devices.con.reserved) -> human-ошибка, диск не тронут."""
    _go_settings(page2)
    before_disk = json.load(open(srv["cfg_path"]))
    di1 = page2.locator('#cp-cp1 [data-row="sensors"] [data-field="channel"]').first
    do1 = page2.locator('#cp-cp1 [data-row="actuators"] [data-field="channel"]').first
    # DI-канал 4 — reserved (автоматика заказчика)
    di1.fill("4")
    msg = _save_cfg(page2)
    assert msg.startswith("Ошибка"), msg
    assert "reserved" in msg or "автоматика заказчика" in msg, msg
    assert "devices.con.reserved" in msg, "нет указания на источник reserved: " + msg
    # диск НЕ изменился (валидатор)
    assert json.load(open(srv["cfg_path"])) == before_disk
    # и DO-каналами так же
    do1.fill("5")
    msg = _save_cfg(page2)
    assert msg.startswith("Ошибка"), msg
    assert "reserved" in msg or "автоматика заказчика" in msg, msg
    # и кросс-уникальность: канал 2 (cp2.s1)
    di1.fill("2")
    msg = _save_cfg(page2)
    assert msg.startswith("Ошибка"), msg
    assert "занят" in msg, msg
    assert json.load(open(srv["cfg_path"])) == before_disk


def test_logic_human_labels_v3(page2, srv):
    """7.1b: human-подписи в карточках чекпоинтов, без жаргона."""
    _go_settings(page2)
    logic = page2.locator("#cp-cp1").text_content()
    assert "Датчики" in logic
    assert "Актуаторы" in logic
    assert "авто-открытие" in logic
    for term in ("CPCfg", "open_on", "stray_after", "second_before",
                 "di_before", "open_relay"):
        assert term not in logic, f"жаргон в UI: {term}"
    # kind — свойство (select) с человеческими именами
    opts = page2.eval_on_selector(
        'select[data-path="checkpoints.cp1.kind"]',
        "el => Array.from(el.options).map(o => o.textContent)")
    assert any("въезд" in o for o in opts), opts
    assert any("парковка" in o for o in opts), opts


def test_v3_add_remove_checkpoint(page2, srv):
    """7.1b: добавить чекпоинт (parking) -> save -> на диске; удалить
    (confirm с зависимостями) -> save -> исчез с диска."""
    _go_settings(page2)
    page2.evaluate("confirm = () => true")   # авто-подтверждение confirm()
    # добавить
    page2.locator('#tab4 button:has-text("+ Добавить чекпоинт")').click()
    page2.wait_for_function(
        "document.getElementById('cp-cp3') !== null", timeout=5000)
    # label + kind по умолчанию
    page2.locator('input[data-path="checkpoints.cp3.label"]').fill("Парковка А")
    msg = _save_cfg(page2)
    disk = json.load(open(srv["cfg_path"]))
    assert "cp3" in disk["checkpoints"], disk["checkpoints"].keys()
    assert disk["checkpoints"]["cp3"]["kind"] == "parking"
    assert disk["checkpoints"]["cp3"]["label"] == "Парковка А"
    assert disk["checkpoints"]["cp3"]["sensors"] == {}
    # удалить (confirm перечисляет зависимости — их нет; авто-ok)
    page2.evaluate("cpDelCp('cp3')")
    page2.wait_for_function(
        "document.getElementById('cp-cp3') === null", timeout=5000)
    msg = _save_cfg(page2)
    disk = json.load(open(srv["cfg_path"]))
    assert "cp3" not in disk["checkpoints"]


def test_v3_add_remove_camera(page2, srv):
    """7.1b: добавить камеру -> save -> на диске (checkpoint-ссылка, roles);
    удалить -> камеры-зависимости чекпоинтов сбрасываются."""
    _go_settings(page2)
    page2.evaluate("confirm = () => true")
    page2.locator('#tab4 button:has-text("+ Добавить камеру (legacy)")').click()
    page2.wait_for_function(
        "document.querySelector('select[data-path=\"cameras.cam3.checkpoint\"]') !== null",
        timeout=5000)
    page2.locator('input[data-path="cameras.cam3.label"]').fill("Обзорная")
    page2.locator('select[data-path="cameras.cam3.checkpoint"]').select_option("cp2")
    page2.locator('input[data-path="cameras.cam3.url"]').fill(
        "rtsp://@127.0.0.1:554/overview")
    # roles: main выключить, overview включить
    page2.locator('input[data-roles="cam3"][value="main"]').uncheck()
    page2.locator('input[data-roles="cam3"][value="overview"]').check()
    msg = _save_cfg(page2)
    assert not msg.startswith("Ошибка"), msg
    disk = json.load(open(srv["cfg_path"]))
    cam3 = disk["cameras"]["cam3"]
    assert cam3["checkpoint"] == "cp2"
    assert cam3["roles"] == ["overview"], cam3
    # cp2.основная-камера = cam3? (не меняли) — не трогаем
    # удалить: cp3 нет, cam3 не основная нигде — просто удалить
    page2.evaluate("cpDelCam('cam3')")
    page2.wait_for_function(
        "document.querySelector('[data-path=\"cameras.cam3.label\"]') === null",
        timeout=5000)
    msg = _save_cfg(page2)
    disk = json.load(open(srv["cfg_path"]))
    assert "cam3" not in disk["cameras"]


def test_v3_devices_section_add(page2, srv):
    """7.1b: секция «Устройства»: добавить dev2 (dry) -> save -> на диске."""
    _go_settings(page2)
    page2.evaluate("confirm = () => true")
    page2.locator('#tab4 button:has-text("+ Добавить устройство")').click()
    page2.wait_for_function(
        "document.querySelector('select[data-path=\"devices.dev1.kind\"]') !== null",
        timeout=5000)
    page2.locator('select[data-path="devices.dev1.kind"]').select_option("dry")
    page2.locator('input[data-path="devices.dev1.reserved.note"]').fill(
        "тестовый резерв")
    msg = _save_cfg(page2)
    assert not msg.startswith("Ошибка"), msg
    disk = json.load(open(srv["cfg_path"]))
    assert disk["devices"]["dev1"]["kind"] == "dry"
    assert disk["devices"]["dev1"]["reserved"]["note"] == "тестовый резерв"
    # откат: удалить
    page2.evaluate("devDel('dev1')")
    page2.wait_for_function(
        "document.querySelector('[data-path=\"devices.dev1.kind\"]') === null",
        timeout=5000)
    _save_cfg(page2)
    assert "dev1" not in json.load(open(srv["cfg_path"]))["devices"]


def test_v2_banner_on_old_disk(pw, srv_v2):
    """7.1b: диск v2 (до миграции) -> v2-форма + banner «старой версии»;
    v3-секции скрыты; диск авто-миграцией НЕ тронут (сервер без migrate)."""
    browser = pw.chromium.launch(headless=True)
    ctx = browser.new_context()
    ctx.route("**/*", lambda route: route.continue_(
        headers={**route.request.headers,
                 "Authorization": srv_v2["auth"]}))
    page = ctx.new_page()
    page.goto(srv_v2["base_url"])
    page.locator(".tabs .tab:has-text('Настройки')").click()
    page.wait_for_function(
        "var el = document.querySelector('input[data-path=\"modbus.host\"]');"
        " el && el.value !== ''",
        timeout=8000)
    assert page.locator("#cfg-v2").is_visible()
    assert not page.locator("#cfg-v3").is_visible()
    assert page.locator("#cfg-mig-banner").is_visible()
    assert "старой версии" in page.locator("#cfg-mig-banner").text_content()
    # API: disk_schema=2 (сервер без авто-миграции)
    g = page.context.request.get(srv_v2["base_url"] + "/api/config",
                                 headers={"Authorization": srv_v2["auth"]}).json()
    assert g["disk_schema"] == 2
    # диск не смигрирован
    assert json.load(open(srv_v2["cfg_path"]))["schema"] == 2
    ctx.close()
    browser.close()


def test_disk_schema_v3(page2, srv):
    """7.1b: disk v3, API v3-нативный (disk == api); POST v3-тела —
    на диске остаётся валидный v3."""
    base, auth = srv["base_url"], srv["auth"]
    H = {"Authorization": auth}
    raw = json.load(open(srv["cfg_path"]))
    assert raw["schema"] == 3
    assert set(raw["checkpoints"]) == {"cp1", "cp2"}
    assert set(raw["cameras"]) == {"cam1", "cam2"}
    assert raw["devices"]["con"]["reserved"]["di"] == [4, 5]
    # GET /api/config: v3-native (disk == api)
    g = page2.context.request.get(base + "/api/config", headers=H).json()
    assert g["disk_schema"] == 3
    assert g["config"]["schema"] == 3
    assert set(g["config"]["checkpoints"]) == {"cp1", "cp2"}
    # POST (v3-тело из UI) → на диске остаётся валидный v3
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

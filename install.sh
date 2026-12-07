#!/usr/bin/env bash
# =====================================================================
# KPP — установщик (ФАЗА 7.7). Идемпотентен: повторный запуск —
# обновление зависимостей, ничего не ломает.
#
# Использование:
#   ./install.sh                 # prod: venv + anpr-venv
#   ./install.sh --dev           # + pytest/playwright (e2e-разработка)
#   ./install.sh --modbus        # + pyserial (modbus-rtu драйвер)
#   ./install.sh --systemd       # systemd-юниты (нужен root/sudo)
#   ./install.sh --systemd --shadow --user kpp   # + shadow-юнит
#   ./install.sh --skip-anpr     # пропустить ANPR-окружение (тяжёлое)
#
# Оффлайн: на машине с сетью —
#   pip download -r requirements.txt -d wheels/ &&
#   pip download -r requirements-anpr.txt -d wheels/
# затем на целевой: PIP_FIND_LINKS=$PWD/wheels PIP_NO_INDEX=1 ./install.sh
# =====================================================================
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$DIR/.venv"
ANPR_VENV="$DIR/envs/anpr"
DEV=0; MODBUS=0; SYSTEMD=0; SHADOW=0; SKIP_ANPR=0
SVC_USER="$(id -un)"

usage() { grep '^# ' "$0" | sed 's/^# \{0,1\}//'; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dev) DEV=1 ;;
    --modbus) MODBUS=1 ;;
    --systemd) SYSTEMD=1 ;;
    --shadow) SHADOW=1 ;;
    --skip-anpr) SKIP_ANPR=1 ;;
    --user) SVC_USER="$2"; shift ;;
    --dir) DIR="$(cd "$2" && pwd)"; VENV="$DIR/.venv"; ANPR_VENV="$DIR/envs/anpr" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Неизвестный флаг: $1 (см. --help)" >&2; exit 2 ;;
  esac
  shift
done
cd "$DIR"

die() { echo; echo "✖ ОШИБКА: $1" >&2; echo "  $2" >&2; exit 1; }
step() { echo; echo "==> $*"; }

# ---------------------------------------------------------------- ОС
step "Проверка ОС"
if [[ -f /etc/os-release ]]; then
  . /etc/os-release
  echo "  ОС: ${PRETTY_NAME:-?}"
  case "${ID:-}${ID_LIKE:-}" in
    *debian*|*ubuntu*|*rhel*) : ;;
    *) echo "  ⚠ не Debian/Ubuntu/RHEL — поддерживаются Ubuntu 22.04+/24.04;"
       echo "    другие дистрибутивы ставятся на свой риск." ;;
  esac
fi

PY="$(command -v python3 || true)"
[[ -n "$PY" ]] || die "python3 не найден" \
  "Ubuntu: sudo apt install python3 python3-venv python3-pip"
PYVER="$("$PY" -c 'import sys; print("%d.%d" % sys.version_info[:2])')"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)'; then
  die "нужен Python 3.11+ (у вас $PYVER)" \
    "Ubuntu 24.04: python3.12 (add-apt-repository ppa:deadsnakes/ppa); или поставьте 3.11+"
fi
echo "  python: $PY ($PYVER)"

# ---------------------------------------------------------------- venv prod
step "Prod-venv: $VENV"
if [[ ! -x "$VENV/bin/python" ]]; then
  "$PY" -m venv "$VENV" \
    || die "не создался venv" "Ubuntu: sudo apt install python3-venv (или python3.11-venv)"
fi
# venv без pip (половинчатый из прошлого запуска / нет ensurepip): пробуем добороть
if ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
  "$VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 \
    || die "venv без pip (битый остаток прошлого запуска?)" \
       "удалите и повторите: rm -rf $VENV && sudo apt install python3-venv && ./install.sh"
fi
"$VENV/bin/python" -m pip install --upgrade pip >/dev/null 2>&1 \
  || echo "  ⚠ pip upgrade без сети — продолжаю с текущим pip"
REQS="-r requirements.txt"
[[ $MODBUS -eq 1 ]] && REQS="$REQS pyserial"
[[ $DEV -eq 1 ]] && REQS="$REQS -r requirements-dev.txt"
eval "$VENV/bin/python" -m pip install $REQS \
  || die "pip install (prod) не удался" \
    "нет сети? см. оффлайн-режим в шапке install.sh (wheels + PIP_FIND_LINKS)"
echo "  prod-зависимости: OK"
if [[ $DEV -eq 1 ]]; then
  "$VENV/bin/python" -m playwright install chromium >/dev/null 2>&1 \
    || echo "  ⚠ playwright chromium не установился (нет сети?) — e2e UI не запустится"
fi

# ---------------------------------------------------------------- venv anpr
if [[ $SKIP_ANPR -eq 1 ]]; then
  step "ANPR-окружение: пропуск (--skip-anpr)"
else
  step "ANPR-venv: $ANPR_VENV (fast-plate-ocr, ~2 ГБ)"
  if [[ ! -x "$ANPR_VENV/bin/python" ]]; then
    "$PY" -m venv "$ANPR_VENV" \
      || die "не создался anpr-venv" "sudo apt install python3-venv"
    if ! "$ANPR_VENV/bin/python" -m pip --version >/dev/null 2>&1; then
      "$ANPR_VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 \
        || die "anpr-venv без pip (битый остаток прошлого запуска?)" \
           "удалите и повторите: rm -rf $ANPR_VENV && ./install.sh"
    fi
    "$ANPR_VENV/bin/python" -m pip install -r requirements-anpr.txt \
      || die "pip install (anpr) не удался" \
        "тяжёлые зависимости (onnxruntime); оффлайн — см. шапку install.sh"
  else
    if ! "$ANPR_VENV/bin/python" -m pip --version >/dev/null 2>&1; then
      "$ANPR_VENV/bin/python" -m ensurepip --upgrade >/dev/null 2>&1 \
        || echo "  ⚠ anpr-venv без pip — пропускаю обновление anpr-зависимостей"
    fi
    "$ANPR_VENV/bin/python" -m pip install -r requirements-anpr.txt \
      || echo "  ⚠ anpr-зависимости не обновлены (сеть?) — использую имеющиеся"
  fi
  echo "  anpr-окружение: OK"
fi

# ---------------------------------------------------------------- systemd
if [[ $SYSTEMD -eq 1 ]]; then
  step "systemd-юниты (user=$SVC_USER)"
  [[ $EUID -eq 0 ]] || die "systemd-юниты ставит root" \
    "sudo ./install.sh --systemd ${SHADOW:+--shadow}"
  VENV_PY="$VENV/bin/python"
  for u in kpp; do
    f="deploy/systemd/$u.service"
    sed -e "s|{{WORKDIR}}|$DIR|g" \
        -e "s|{{VENV_PY}}|$VENV_PY|g" \
        -e "s|{{USER}}|$SVC_USER|g" "$f" > "/etc/systemd/system/$u.service"
    echo "  /etc/systemd/system/$u.service"
  done
  if [[ $SHADOW -eq 1 ]]; then
    f="deploy/systemd/kpp-shadow.service"
    sed -e "s|{{WORKDIR}}|$DIR|g" \
        -e "s|{{VENV_PY}}|$VENV_PY|g" \
        -e "s|{{USER}}|$SVC_USER|g" "$f" > "/etc/systemd/system/kpp-shadow.service"
    echo "  /etc/systemd/system/kpp-shadow.service"
  fi
  systemctl daemon-reload
  systemctl enable kpp.service${SHADOW:+ kpp-shadow.service}
  echo "  enable: OK. Запуск: systemctl start kpp   (статус: systemctl status kpp)"
  echo "  ⚠ первый запуск без config.json — web-wizard на 127.0.0.1:8780"
  echo "    (или: $VENV/bin/python -m kpp.main init --wizardless --dry-run --user U --pass P)"
else
  step "systemd: пропуск (для dev — запустите вручную: .venv/bin/python -m kpp.main)"
fi

echo
echo "✔ Установка завершена: $DIR"
echo "  Запуск:  .venv/bin/python -m kpp.main   (или systemctl start kpp)"
echo "  UI:      http://<host>:8780  (Basic auth — из config.json ui.*)"
echo "  Бэкап:   .venv/bin/python -m kpp.main backup   (→ kpp-backup-<ts>.zip, 0600)"
echo "  Док:     .docs/install.md"

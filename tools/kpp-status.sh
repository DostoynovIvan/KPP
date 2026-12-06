#!/usr/bin/env bash
# kpp-status — статус локального КПП (jarvis, 127.0.0.1:8780)
# Вызов:  kpp-status.sh          -> status (сервисы, index http_code, /api/di, /api/state)
#         kpp-status.sh logs     -> journal kpp.service и kpp-shadow.service (по 15 строк)
# readonly: без restart, без мутаций; пароль не хардкодится, читается из config.json.
set -u

CFG="/home/ivan/.openclaw/workspace/kpp/config.json"

# host/port/auth из config.json (ui.host 0.0.0.0 -> 127.0.0.1)
read -r HOST PORT AUTH < <(python3 - "$CFG" <<'PY'
import json, sys
c = json.load(open(sys.argv[1]))
ui = c.get("ui", {})
host = ui.get("host", "0.0.0.0")
if host in ("0.0.0.0", "::"):
    host = "127.0.0.1"
print(host, ui.get("port", 8780), ui.get("user", "") + ":" + ui.get("pass", ""))
PY
)
U="http://${HOST}:${PORT}"

case "${1:-status}" in
logs)
  echo "== journal: kpp.service (последние 15) =="
  journalctl --user -u kpp.service -n 15 --no-pager
  echo
  echo "== journal: kpp-shadow.service (последние 15) =="
  journalctl --user -u kpp-shadow.service -n 15 --no-pager
  ;;
*)
  echo "== сервисы =="
  for s in kpp.service kpp-shadow.service; do
    printf '%s: %s\n' "$s" "$(systemctl --user is-active "$s" 2>/dev/null)"
  done
  echo
  echo "== UI index =="
  code=$(curl -s -m 5 -u "$AUTH" -o /dev/null -w '%{http_code}' "$U/" 2>/dev/null) || code="000"
  echo "index: $code"
  echo
  echo "== /api/di (сырой JSON) =="
  curl -s -m 12 -u "$AUTH" "$U/api/di" 2>/dev/null
  echo
  echo
  echo "== /api/state (первые 200 символов) =="
  body=$(curl -s -m 10 -u "$AUTH" "$U/api/state" 2>/dev/null)
  if [ -z "$body" ]; then
    echo "недоступен"
  else
    printf '%s' "$body" | head -c 200
    echo
  fi
  ;;
esac

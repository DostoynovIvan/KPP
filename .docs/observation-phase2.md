# Live-наблюдение фазы 2 (OSD-маска на anpr-линии) — ≥30 мин

Старт: 2026-12-06 02:24:54 UTC (restart anpr-feed.service, PID 600882).
Критерии (собрать после ~03:00 UTC и приложить к следующему отчёту):

```sh
# 1. кадры идут, без 401/reconnect-шторма
journalctl --user -u anpr-feed --since '40 min ago' --no-pager | grep -cE 'frames'
journalctl --user -u anpr-feed --since '40 min ago' --no-pager | grep -ciE '401|retry|died|permissionerror'
# 2. CPU/RSS нового фидера (маска = decode+re-encode, смотреть рост)
ps -o pid,etime,time,rss -p <PID>
# 3. распознавания anpr за период (живая лента :8320 / API)
curl -s http://127.0.0.1:8310/api/plates?limit=50 | head -50
```

Проверить глазами: в UI :8320 (live-лента) нет «детектов» вида таймкод
(114954) / «Camera 01» (XO-79-KB) — до маски они появлялись.
Примечание: синтетика слоя D показала, что чистый текст на тёмном фоне
детектор не берёт; ложные срабатывания были на реальных OSD-рендерах
Hikvision — поэтому и живое наблюдение.

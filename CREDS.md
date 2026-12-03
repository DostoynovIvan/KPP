# КПП — доступы (ЛОКАЛЬНО, не в git)
Создано: 2026-12-03. Права 0600.

## UI управления КПП (jarvis)
- Адрес: http://192.168.90.17:8780/
- Логин:  kpp
- Пароль: kpp-testpass123
(в браузере — при запросе Basic Auth. Если «bad credentials» — пароль старый,
пересмотреть этот файл.)

## Firebird (база пропусков LegacyDB, сервер 192.0.2.55)
- host/port: 192.0.2.55:3050
- db: C:/test/NumberOk/NumberOk.fdb
- user/pass: SYSDBA / changepass
- Наши таблицы: KPP_CARS, KPP_VISITS, KPP_EVENTS (аддитивные)

## Камеры Hikvision (RTSP)
- Въезд 192.0.2.60, Выезд 192.0.2.64
- user/pass: admin / kpPZt1515
- main: .../Streaming/Channels/101, sub: .../102

## Modbus контроллер 192.0.2.58 (ICP DAS ET-7060)
- port 502. Рабочий unit: 1 (FC2 DI0-7 отвечает; unit 3 молчит — проверено 2026-12-03)
- Реле ИМПУЛЬСНЫЕ (триггеры ipCON, 1000мс, сброс в 0):
  R0=закрыть въезд, R1=открыть въезд, R2=открыть выезд, R3=закрыть выезд
- DI0-3 = фото-датчики (разводка уточняется shadow-мониторингом)
- Сторонняя система «Автосшал» + ipCON (COMtrol, IcrCon) на 15.55
  (WIN-0N01TNH9KSPF) тоже управляет реле и ведёт LPR (NumberOk) — координировать!

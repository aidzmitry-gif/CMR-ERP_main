# Проверка закрытия квартала в ERP

Из корня ERP запустите Python из окружения с зависимостями проекта. Передайте каталог `bin` локального PostgreSQL.

```powershell
python -B scripts/run_accounting_quarter_close.py --postgres-bin $postgresBin
```

Команда проверяет даты в `tests/accounting/test_quarter_closing_commands.py` до выделения временного кластера. `PREFLIGHT REJECT` означает ошибку в датах. При `HOLD` смотрите диагностику в журнале. Если фикстура находится в другой рабочей копии ERP, передайте её корень через `--erp-root`.

Предварительная проверка читает `opening_date` для `on-start` и `inside-quarter` из параметров самого теста. После `PREFLIGHT PASS` команда запускает отдельный PostgreSQL на `127.0.0.1` и выполняет оба варианта `test_pg_bdr_quarter_matches_months_and_freezes_approved_version` со всеми его проверками. Ищите две строки `PYTEST PASS` с точными ID и итог `QUARTER_CLOSE PASS`. Код выхода 0 также подтверждает, что временные БД фикстуры удалены и кластер остановлен. Если запуск кластера или тест завершился ошибкой, каталог из строки `PG_INITDB` доступен для диагностики.


## CI

Задание `Accounting quarter close (PostgreSQL)` проверяет даты до запуска временного PostgreSQL. Backend ждёт успешного результата этого задания. Журналы сохраняются в артефакте `accounting-quarter-close-logs`.

Программа проверки `scripts/erp_quarter_close.py` поставляется в ERP. При необходимости проверить версию из соседней копии харнеса укажите `--harness-root`.

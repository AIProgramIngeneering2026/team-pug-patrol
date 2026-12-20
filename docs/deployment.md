# Запуск, проверки состояния и перенос данных

## Запуск из чистого клона

Из корня репозитория с работающим Docker Engine и Docker Compose:

```bash
docker compose up --build --wait
```

Compose запускает PostgreSQL 16 и приложение. Схема создаётся миграциями
из `service/postgres_migrations/` до начала приёма запросов. PostgreSQL доступен
приложению через сеть Compose. HTTP-порт опубликован на loopback.
Конфигурация по умолчанию подходит для локальной проверки без личных токенов.
`.env.example` перечисляет переменные и демонстрационные значения.

```bash
curl -i http://127.0.0.1:8080/health/live
curl -i http://127.0.0.1:8080/health/ready
python -m unittest discover -s tests -t .
docker compose down
```

`GET /health/live` возвращает `200 {"status":"alive"}`, пока приложение
обрабатывает HTTP. `GET /health/ready` открывает новое соединение с БД и
проверяет доступ к таблицам Job и файлов. Готовность даёт HTTP 200,
недоступность — HTTP 503 с кодом `DATABASE_UNAVAILABLE`.
`docker compose down` сохраняет данные в томе PostgreSQL.

## Остановка и восстановление PostgreSQL

```bash
curl -i http://127.0.0.1:8080/health/ready
docker compose stop db
curl -i http://127.0.0.1:8080/health/ready
curl -i http://127.0.0.1:8080/health/live
docker compose start db
curl -i http://127.0.0.1:8080/health/ready
```

После запуска БД дождитесь готовности PostgreSQL и повторите последний запрос.
Ожидаемая последовательность статусов: readiness 200, readiness 503,
liveness 200, readiness 200. Автоматический сценарий сверяет идентификатор
и время запуска контейнера приложения до и после остановки БД.

## Перенос Job из SQLite

Остановите запись в старую SQLite-базу на время переключения приложения.
Команда импорта принимает существующий SQLite-файл и переносит все Job
и файлы в пустую PostgreSQL-базу одной транзакцией. Сохраняются ID заданий,
история, результаты, исходные и выходные файлы и ключи идемпотентности.

```bash
docker compose cp ./jobs.sqlite3 app:/tmp/legacy.sqlite3
docker compose exec -T app python -m service.import_sqlite /tmp/legacy.sqlite3
curl -i http://127.0.0.1:8080/jobs/<job-id>
curl -i http://127.0.0.1:8080/files/<output-file-id>
```

Подставьте ID созданной в SQLite Job и ID выходного файла из её результата.
Для базы с активным WAL используйте согласованный SQLite backup перед копированием.

Сквозная проверка создаёт отдельный проект Compose с временным томом и свободным
HTTP-портом. Она останавливает и поднимает настоящую БД, создаёт демонстрационную
Job через API со старой SQLite, запускает импорт и сравнивает Job, исходный файл
и результат через API на PostgreSQL. После проверки удаляются контейнеры и том
только временного проекта. Ту же команду запускает GitHub Actions.

```bash
python -m scripts.verify_deployment
```

## Результат локальной проверки

На PostgreSQL 16.15 под Windows запустили приложение с адресом тестовой БД.
Остановили PostgreSQL через `pg_ctl -m fast stop` и запустили снова с тем же
каталогом данных и портом, оставив HTTP-сервер запущенным.

| Шаг | Фактический результат |
|---|---|
| БД доступна | `GET /health/ready` → 200 |
| БД остановлена | `GET /health/ready` → 503, `GET /health/live` → 200 |
| БД снова запущена | `GET /health/ready` → 200 в том же экземпляре приложения |
| Перенос тестовой SQLite-базы | `python -m service.import_sqlite <путь-к-файлу>` → `Imported 1 Job(s) and 2 file(s)` |
| Чтение после переноса | Job `de3c91d1-fe8e-40d0-b8c5-c9e2f31d8608` → 200 и `succeeded`. Исходный и выходной файлы → 200, байты совпали с исходными. |
| Повторный импорт | Команда завершилась с кодом 1, ранее перенесённый Job сохранился. |

Этот прогон выполнен с локальным PostgreSQL. Проверку самого запуска через
Compose выполняет отдельный сценарий CI.

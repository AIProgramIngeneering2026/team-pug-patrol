# team-pug-patrol
# Конвейер обработки документов

Сервис предназначен для автоматизированной обработки документов различных форматов. Пользователь загружает документ и выбирает необходимые операции: извлечение текста, анализ статистики или преобразование в другой формат.

Ядро содержит Job с проверкой переходов, Registry, Dispatcher и три Tool.
HTTP-сервис хранит задания, результаты и файлы в PostgreSQL или SQLite. Модульные тесты ядра используют реализации в памяти.
Для запуска достаточно Python 3.10+ со стандартной библиотекой.

## Запуск сервиса

Для запуска приложения с PostgreSQL из чистого клона:

```bash
docker compose up --build --wait
```

Проверки готовности, тесты, остановка и перенос из SQLite описаны в
[docs/deployment.md](docs/deployment.md). Локальный запуск с SQLite:

```bash
python -m service --db jobs.sqlite3 --port 8080
```

Сервис слушает `127.0.0.1` и при старте применяет SQL-миграции из `service/migrations/`.
Прототип рассчитан на одного локального клиента. Для сохранения данных при перезапуске укажите тот же файл базы.

1. `POST /files?name=sample.txt` с `Content-Type: application/octet-stream` и байтами документа возвращает `201` и `fileId`. Лимит файла — 1 МиБ.
2. `POST /jobs` с `Content-Type: application/json`, заголовком `Idempotency-Key: example-001` и телом `{"fileId":"<fileId>","operations":["extract_text"]}` синхронно выполняет одну операцию. Для `convert_format` укажите также `outputFormat`.
3. `GET /jobs/{jobId}` возвращает состояние и результат. Если в результате есть `output_file_id`, скачайте файл через `GET /files/{fileId}`. `GET /jobs?limit=20&offset=0` возвращает страницу заданий, а `GET /tools` перечисляет операции.

Успешное создание возвращает `201`. Повтор того же тела с тем же ключом возвращает тот же Job с `200`. Повтор ключа с другим допустимым телом возвращает `409 IDEMPOTENCY_KEY_REUSED`. База хранит ключ и Job вместе. Если выполнение завершилось ошибкой, её статус и тело сохраняются при повторе запроса с тем же ключом.

Каждая ошибка имеет поля `code`, `message` и `details`. Например, пустой список операций даёт `422` и `{"code":"INVALID_INPUT","message":"Invalid request parameters","details":{"field":"operations"}}`. Для отказавшего Job запрос по ID возвращает сохранённую ошибку с соответствующим HTTP-статусом. Его состояние также видно в списке заданий.

Изменения Job, история переходов и выходной файл фиксируются одной транзакцией. По завершении работы HTTP-обработчик отправляет ответ после фиксации транзакции.

Машиночитаемый [контракт OpenAPI](docs/api/openapi.yaml) генерируется из маршрутов и схем, используемых HTTP-сервисом. Команда обновления — `python -m service.contract`.

## Внешнее преобразование Markdown

Для внешнего преобразования Markdown в HTML запустите
`python -m service --markdown-url`. Этот режим отправляет содержимое Markdown
в GitHub Markdown API. Для подмены поставщика передайте полный URL после флага.
Загрузите файл с расширением `.md` и создайте Job с `operations: ["convert_format"]`
и `outputFormat: "html"`. Внешний режим принимает непустой Markdown до 400 000 байт.
Контракт поставщика и регрессионный сценарий описаны в [docs/markdown-integration.md](docs/markdown-integration.md).

## Совет оператору после конвертации

Из чистого клона для демонстрации с локальным mock достаточно Python 3.10+.
Запустите приложение с тестовой SQLite-базой:

```powershell
python -m service --db advice-demo.sqlite3
```

В другом терминале PowerShell создайте Job, запросите совет и запишите решение:

```powershell
$base = 'http://127.0.0.1:8080'
$source = Invoke-RestMethod "$base/files?name=demo.txt" -Method Post `
    -ContentType 'application/octet-stream' -Body ([Text.Encoding]::UTF8.GetBytes('Demo'))
$job = Invoke-RestMethod "$base/jobs" -Method Post -ContentType 'application/json' `
    -Headers @{ 'Idempotency-Key' = [guid]::NewGuid().ToString() } `
    -Body (@{fileId=$source.fileId; operations=@('convert_format'); outputFormat='html'} | ConvertTo-Json)
$path = "$base/jobs/$($job.id)/advice"
$advice = Invoke-RestMethod $path -Method Post
$decision = @{ choice='accept'; comment='Проверю выходной файл' } | ConvertTo-Json
Invoke-RestMethod "$path/$($advice.id)/decision" -Method Put `
    -ContentType 'application/json' -Body ([Text.Encoding]::UTF8.GetBytes($decision))
Invoke-RestMethod $path
```

Последний GET возвращает предложение и решение с серверным временем.
Остановите сервер клавишами Ctrl+C и запустите с тем же файлом БД, чтобы
проверить сохранённое решение. Для PostgreSQL можно использовать
`docker compose up --build --wait`.

Точечно: `python -m unittest tests.test_advice tests.test_advice_api`.
Полный прогон CI включает прежние и новые тесты, а проверка Compose проверяет
сохранение решения после перезапуска. [Контракт](docs/advice-contract.md) и
[пример журнала и проверки миграции](docs/advice-verification.md).

## Запуск тестов — одна команда

Формат событий Job, связь запросов по `X-Correlation-ID` и пример диагностики
сбоя поставщика описаны в [docs/diagnostics.md](docs/diagnostics.md).

Проверки внешней интеграции можно запустить отдельно командой `python -m unittest tests.test_markdown`.
Они используют локальный HTTP fake и входят в полный прогон GitHub Actions.


```bash
python -m unittest discover -s tests -t .
```

Покрытие строк и ветвей в `core` и `service` (минимум 80%):

```bash
python -m pip install coverage==7.10.7
python -m coverage run --branch --source=core,service -m unittest discover -s tests -t .
python -m coverage report -m --fail-under=80
```

GitHub Actions выполняет эти команды для каждого PR. Для `main` в правилах
репозитория требуется обязательная проверка `Tests and coverage` от GitHub Actions.

Команда запускает модульные тесты и проверки через HTTP с временной SQLite-базой, включая перезапуск, миграции, конкурентный повтор и откат транзакции.

## Состав

| Файл | Что делает |
|---|---|
| `core/job.py` | Job, `JobState`, таблица `ALLOWED_TRANSITIONS`; единственная точка смены состояния — `transition_to` (под замком) |
| `core/registry.py` | имя операции → Tool; неизвестная → `UNKNOWN_OPERATION` |
| `core/dispatcher.py` | `submit` (проверка параметров, идемпотентность), `run`, `execute`, `cancel`, `recover_interrupted` |
| `core/tool.py` | контракт: `Tool.execute(input, ToolContext) -> ToolResult` |
| `core/tools/` | `extract_text`, `calculate_statistics`, `convert_format` |
| `core/errors.py` | единый набор ошибок (коды из практики 2) |
| `core/storage.py` | интерфейсы `FileStorage`, `JobRepository` и реализации в памяти |
| `core/schema.py` | проверка структуры параметров по `input_schema` |
| `service/api.py` | маршрутизация HTTP, валидация, вызовы Dispatcher и формат ошибок |
| `service/storage.py`, `service/migrations/` | SQLite-адаптеры, транзакции и версии схемы |
| `service/contract.py`, `docs/api/openapi.yaml` | метаданные маршрутов и сгенерированный контракт |

## Как это работает

- **Переходы.** Разрешено только `created→running`, `created→rejected`, `running→succeeded`, `running→failed`.
  Всё остальное — `InvalidStateTransition` (`INVALID_STATE_TRANSITION`, соответствует HTTP 409); состояние не меняется.
  `job.state` только для чтения.
- **Неверные параметры.** Структура/типы/обязательные поля проверяются в `Dispatcher.submit` по `input_schema` →
  Job `rejected`, `job.error = {code: INVALID_INPUT, field: ...}`. Бизнес-проверки (файл есть, формат, размер,
  значение `language`) — внутри Tool → Job `failed`, тоже `INVALID_INPUT` с полем.
- **Неизвестная операция.** `UnknownOperation` из Registry; Job не создаётся.
- **Падение Tool.** Типизированная ошибка → `failed` с её кодом; любое другое исключение →
  `failed`, `TOOL_INTERNAL_ERROR`, детали только в лог.
- **Новый Tool.** `registry.register(MyTool())` — Dispatcher не меняется (есть тест).
- **Идемпотентность.** Один ключ → один Job; повтор с тем же запросом возвращает тот же Job без повторного
  выполнения, с другим запросом — `IDEMPOTENCY_KEY_REUSED`.
- **Перезапуск.** `Dispatcher.recover_interrupted()` переводит все `running` в `failed (SERVICE_RESTARTED)`.
  Вызывать один раз при старте сервиса, до приёма запросов.

## Ограничения этой версии

- `extract_text` читает `txt` и `md`; DOCX/PDF → `UNSUPPORTED_FORMAT` (нужны библиотеки).
- `convert_format` реализует `txt→txt`, `txt→html`, `md→txt`; остальные пары → `UNSUPPORTED_FORMAT`.
- Один Job = одна операция (один Tool).
- Дедлайн Tool соблюдают сами (`context.check_deadline()`); принудительно Dispatcher Tool не обрывает.


## Назначение проекта

Основная задача сервиса — упростить работу с документами и объединить несколько операций по их обработке в одной системе.

Вместо ручного выполнения каждой операции пользователь может отправить документ на обработку и получить результат после завершения задания. Это позволяет сократить время работы с документами и упростить выполнение повторяющихся задач.

## Целевая аудитория

Система ориентирована на:
- Студентов и преподавателей, которым необходимо обрабатывать учебные и текстовые материалы.
- Сотрудников организаций, работающих с большим количеством документов.

## Основные возможности

В рамках проекта предполагается реализация следующих функций:

- **Загрузка документов** — приём файлов для последующей обработки, максимальный размер — 50 МБ.
- **Извлечение текста** — получение текстового содержимого документа.
- **Подсчёт статистики** — определение характеристик документа, например количества слов, символов и страниц (если применимо).
- **Конвертация форматов** — преобразование документов из одного поддерживаемого формата в другой: pdf, txt, docx, json, xml, csv.
- **Управление заданиями (Job)** — создание заданий, отслеживание их выполнения и получение результатов.
- **Обработка ошибок** — фиксация ошибок при некорректных файлах или сбоях отдельных операций.
- **Взаимодействие с внешними сервисами** — возможность подключения инструментов распознавания текста (OCR) или перевода документов.(в следующем семестре)

## Жизненный цикл задания

Каждый документ, отправленный на обработку, проходит определённые этапы:

1. **Загружен** — документ принят системой.
2. **В обработке** — выполняются запрошенные операции.
3. **Обработан** — все операции успешно завершены.
4. **Отклонён** — обработка не может быть выполнена из-за ошибки или несоответствия требованиям.

## Ограничения проекта

В рамках текущей версии проекта не предусматриваются:
- Создание и редактирование содержимого документов вручную.
- Интеллектуальная суммаризация и классификация документов с использованием LLM.
- Регистрация и авторизация пользователей.

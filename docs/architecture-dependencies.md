# Architecture dependencies / Архитектурные зависимости

Architecture is a static system overview. It discovers DB, Kafka, RabbitMQ and HTTP evidence without requiring prior visits to methods. It does not connect to the analyzed systems or measure runtime traffic.

Архитектура показывает внешние зависимости без предварительного обхода методов. Сначала UI запрашивает `discovery=configuration`, затем `full`; первая карта остаётся доступной. Переход к пути отменяет принадлежащую окну догрузку. Новый ответ не сбрасывает камеру и выбор в том же контексте.

## Sources / Источники

- Общий infrastructure index: существующие language/library detectors, SQL-литералы, ORM и HTTP-вызовы. HTTP использует тот же AST, а не новый разбор на каждый запрос.
- JSONC appsettings: комментарии и trailing commas поддержаны одним общим парсером.
- Helm: Chart.yaml, values YAML, templates и tpl. YAML aliases разрешаются с ограничением объёма; циклы и неоднозначности показываются как проблемы файла. Массивы env/environment/environments и прямые `.Values`-ссылки сохраняют происхождение.
- Kubernetes: прямые env, configMapKeyRef, envFrom уникального ConfigMap в известной области и ссылки secretKeyRef. JSON-настройки внутри ConfigMap учитываются.
- Compose environment, env-файлы, application YAML и properties. Файлы обнаруживаются и без узлов кода.

Каждый YAML-документ в values-файле рассматривается отдельно в пределах ближайшего chart. Даже при совпадении адресов сохраняются разные идентификаторы и строки источников. Документы Secret и чувствительные пути ключей исключены из подстановки. [Пример проверки связи и итоги ревизии](architecture-dependency-review.md).

Активное окружение не выбирается автоматически. include/tpl/lookup, сложные выражения, условные ветки и неизвестные namespaces не интерпретируются. Статический Helm source не выдаётся за rendered manifest. Содержимое Secret не декодируется; возвращаются только ссылки. Credentials, URL paths/query и тела SQL не входят в публичные факты зависимостей.

Явный `Broker: Default` разрешается через единственный `BrokerConnectionSettings.Default.Servers` в ближайшей области того же документа. Файлы и профили не смешиваются; несколько адресных настроек или символическое значение оставляют ссылку неподтверждённой. `SecurityProtocol` и относительный HTTP `rewrite.uri` не создают отдельные подключения. Копии настроек внутри `TestResults` и `test-results` исключены из deployment discovery.

Заголовки логических блоков показывают тип ресурса и его исходный файл либо проект. Инспектор отдельно объясняет разрешение конфигурационных ссылок и отсутствие runtime-проверки. Имя файла в заголовке не означает выбранное окружение или доказанную связь с конкретным сервером.

Идентичность таблиц/топиков/очередей локальна владельцу. Совпадение DB/broker host не объединяет соединения разных репозиториев. HTTP-host может быть общей адресной точкой, что не доказывает один сервис. Ошибка одного конфигурационного файла не отменяет остальные результаты. Лимит ресурсов распределяется между типами, чтобы большой список Kafka не скрывал таблицы и очереди.

## API / MCP

`POST /api/projects/{id}/system-architecture`: snapshotId, relatedProjectIds, visitedNodeIds и discovery (`configuration` или `full`). Одни canonical IDs используются для обоих этапов. Ресурсы раскрываются существующими блоками DB/Kafka/Rabbit/HTTP. Результат содержит coverage, discovery.perRepository, exploration.limited и omittedFactCount. В UI частичность видна в строке карты, подробности — в основаниях и ограничениях.

`POST /api/projects/{id}/architecture-overview`: тот же анализ, страницы коллекций nodes/edges/issues, query, offset, limit до20 и expectedRevision. Продолжение закрепляется за revision; при изменении доказательств —409, нужно начать страницу заново. Ответ ограничен62000байт, оставляя место для checkout wrapper.

Агентам: `read_system_architecture` для выбранной постоянной карты; `read_checkout_architecture` для task-owned временной карты. Начните с configuration; full добавляет код. edges содержат относительные файлы, строки и хеши. issues показывает проблемы deployment discovery. Временный маршрут `/api/checkout-sessions/{sessionId}/architecture` не выбирает постоянные related карты.

После обновления установленного приложения свежий MCP-клиент должен заново прочитать каталог инструментов, включая все страницы tools/list.

## Cache and boundaries / Кэши и границы

Доверенный architecture reader получает компактную store-owned проекцию узлов/связей. Обычный federation reader сохраняет прежнюю изоляцию копий. Компактный кэш: до4контекстов/48MiB сериализованных данных. Кэш готовых моделей: до4/16MiB; deployment facts: до4/16MiB. Это бюджеты кэшей, не предел RSS процесса.

Ключи учитывают snapshot, topology/semantic revision, исходники, deployment inventory и версии адаптеров. Совпадающие конкурентные вычисления объединяются. Исходники сверяются перед публикацией холодного результата; тёплый путь проверяет stamps. Кэш не хранит raw deployment documents или AST. При смене deployment corpus он пересобирается в заданном бюджете; отдельного persistent dependency index и полноценного Helm interpreter в этой версии нет.

Пределы discovery:240файлов,20000записей обхода, глубина14,8MiB суммарного текста; до4000deployment facts. Обогащение репозитория:240ресурсов/1500фактов-связей. Достигнутый предел и недоступные каталоги означают частичное покрытие.

## Verification / Проверка

`tests/test_deployment_index.py`, `test_architecture_snapshot.py`, `test_architecture_overview.py` и существующие architecture/federation tests проверяют форматы, provenance, Secret references, ошибки, budgets, cache/snapshot races и MCP scope. `tests/test_system_architecture_view.mjs` проверяет две фазы, видимость зависимостей и отмену после перехода к пути.

Read-only pilot runner: `python tools/performance/architecture_overview.py --project <explicit-project.json> --output <report.json>`. Input declares root, captured graph, id and name. Это замер общего сборщика без MCP transport/model/UI; настоящий stdio MCP измеряется отдельно. p95 восьми запросов — максимум восьми наблюдений по nearest-rank, не доказательство production capacity.

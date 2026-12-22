# Changelog

For each stable version, record one to five short user-facing changes in Russian and English. Describe what users can do or what now works better. Keep installation steps and internal implementation details in their own documentation.

Для каждой стабильной версии добавляйте от одного до пяти коротких пунктов на русском и английском. Опишите, что пользователь сможет сделать или что стало работать лучше. Инструкции по установке и внутренние изменения ведите отдельно.

## [0.1.15]

### Русский

- Режим «Вся карта» группирует файлы по зависимостям с помощью раскладки Тьюринга. При приближении открываются карточки кода.
- Выбор узла сохраняет масштаб и положение карты. Исходящие зависимости остаются подсвеченными при возврате через «Вместить».
- Code Tree используется по умолчанию в настольных сборках macOS и Linux. Atlas надёжнее открывает сохранённые большие карты.

### English

- Full Map uses a Turing layout to group files by dependencies. Zoom in to inspect code cards.
- Selecting a node preserves the map position and zoom. Outgoing dependencies stay highlighted when you return to the overview with Fit.
- Code Tree is the default in macOS and Linux desktop builds. Atlas opens large saved maps more reliably.

## [0.1.14]

### Русский

- На карте архитектуры можно раскрыть функциональный блок, увидеть его публичные интерфейсы и проследить импорты до исходных файлов.
- Через MCP агенты могут проверить связи между блоками и предложить, какие файлы и функции стоит оставить вместе.
- Atlas Health показывает в запросе на слияние новые нарушения правил зависимостей с учётом разрешённых исключений.
- Появились модули для Erlang, Lua и HCL. Atlas также лучше распознаёт исходники Metal и Objective-C.
- Если открыть путь от точки входа во время обновления карты, завершение фоновой загрузки больше не возвращает к обзору.

### English

- Expand a functional block on the architecture map to inspect public interfaces and trace imports back to source files.
- Agents can use MCP to check dependencies between blocks and suggest which files and functions to keep together.
- Atlas Health flags new dependency rule violations in merge and pull requests while respecting allowed exceptions.
- New modules support Erlang, Lua and HCL. Atlas also recognizes more Metal and Objective-C code.
- When you open a path from an entry point during a map refresh, the path stays open as background loading finishes.

## [0.1.13]

### Русский

- На больших картах обзор открывается раньше. Индекс для раскрытия деталей достраивается в фоне.
- Агенты быстрее получают описание метода и его связей, в том числе при одновременных запросах.
- Открытие каталога точек входа и поиск по карте требуют меньше памяти при холодном запуске.
- При запуске на macOS первый запрос состояния окна может дождаться готовности WebKit, если автоматизация включена.

### English

- Large maps show the overview sooner while Atlas finishes indexing details in the background.
- Agents get method descriptions and related calls faster, including during simultaneous requests.
- Opening the entry point catalog and searching a map use less memory on a cold start.
- On macOS, the first window inspection can wait for WebKit to become ready when desktop automation is enabled.

## [0.1.12]

### Русский

- Агенты получают первые результаты поиска до окончания обхода карты и могут остановиться, когда информации достаточно.
- Перед правкой можно проверить, кто вызывает метод, какие файлы затронуты и где искать связанные тесты.
- Путь выполнения сначала показывает ближайшие вызовы. По запросу Atlas раскрывает следующие шаги и связи с инфраструктурой.
- Если показанный файл изменился между запросами, Atlas попросит обновить поиск.
- Во встроенной Wiki обновлены примеры потокового поиска и объяснение оценок здоровья кода.

### English

- Agents can read early search results and stop as soon as they have enough information.
- Before editing a method, check its callers, affected files and possible test locations.
- Execution paths show nearby calls first. Request more detail to explore deeper calls and infrastructure links.
- Atlas asks you to restart the search if a displayed file changes between requests.
- The built-in wiki now includes streaming search examples and updated code health guidance.

## [0.1.10]

### Русский

- Atlas помогает находить в крупных файлах группы связанных методов, чтобы агент мог предложить, какую логику вынести в отдельный модуль.
- Агенты могут запросить компактную сводку здоровья рабочего дерева с этими группами через MCP.

### English

- Atlas identifies groups of related methods in large files to help agents suggest which logic to move into a separate module.
- Agents can request a compact working-tree health summary with these groups through MCP.

## [0.1.9]

### Русский

- Агенты в связанных Git worktree могут читать один базовый снимок и видеть свои изменения в отдельном слое. Режим экспериментальный. Актуальные связи подтверждаются после пересборки рабочего checkout.

### English

- Agents in linked Git worktrees can share a base snapshot and see their own changes in separate overlays. This experimental mode requires a checkout rebuild to confirm current links.

## [0.1.8]

### Русский

- Карта сначала показывает обзор проектов и групп, а узлы загружает при раскрытии группы.
- Агент может искать объявления в конкретном файле, пока строится карта, и получает подсказку, когда проверить её готовность.
- Каталог точек входа загружается по запросу, различает подписки Kafka и места отправки и обновляется при смене снимка.
- Нативный Atlas проверяет обновления в фоне, а в меню «Справка» доступны проверка версии и страница релизов.

### English

- Maps open with a project and group overview, then load nodes when you open a group.
- Agents can find declarations in a specific file while the map builds and see when to check its status again.
- The entrypoint catalog loads on demand, distinguishes Kafka subscriptions from publish sites, and refreshes when you switch snapshots.
- Native Atlas checks for updates in the background and offers a version check and Releases link in Help.

## [0.1.7]

### Русский

- Карта сначала показывает обзор проектов и групп, а узлы загружает при раскрытии группы.
- Агент может искать объявления в конкретном файле, пока строится карта, и получает подсказку, когда проверить её готовность.
- Каталог точек входа загружается по запросу и различает подписки Kafka и места отправки.
- Нативный Atlas проверяет обновления в фоне, а в меню «Справка» доступны проверка версии и страница релизов.

### English

- Maps open with a project and group overview, then load nodes when you open a group.
- Agents can find declarations in a specific file while the map builds and see when to check its status again.
- The entrypoint catalog loads on demand and distinguishes Kafka subscriptions from publish sites.
- Native Atlas checks for updates in the background and offers a version check and Releases link in Help.

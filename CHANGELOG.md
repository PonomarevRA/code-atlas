# Changelog

For each stable version, record one to five short user-facing changes in Russian and English. Describe what users can do or what now works better. Keep installation steps and internal implementation details in their own documentation.

Для каждой стабильной версии добавляйте от одного до пяти коротких пунктов на русском и английском. Опишите, что пользователь сможет сделать или что стало работать лучше. Инструкции по установке и внутренние изменения ведите отдельно.

## [0.1.25]

### Русский

- Неполный запрос SQL или GraphQL внутри строки больше не прерывает построение карты проекта.
- Code Tree 0.1.7 разбирает больше файлов PostgreSQL. Улучшены диагностика ошибок, обработка SQL в разных кодировках, psql, Perl и XSLT.
- В режиме As Git повторный поиск по вызовам использует кэш. Параметр explain показывает стратегию и время поиска.
- Плагин DeepSeek Harness открывает локальный граф Atlas из режима Agent. Доступны вызовы, поиск путей и отслеживание значений C#.
- При анализе можно повторно использовать исходники, прочитанные для Code Tree.

### English

- Incomplete SQL or GraphQL literals no longer interrupt project indexing.
- Code Tree 0.1.7 recognizes more PostgreSQL files and improves diagnostics, SQL encoding support, psql, Perl and XSLT parsing.
- As Git caches repeated call searches. The optional explain parameter reports the search strategy and timings.
- The DeepSeek Harness plugin connects Agent mode to the local Atlas graph for calls, paths and C# value tracing.
- Analysis can reuse source bytes already read for Code Tree.

## [0.1.23]

### Русский

- Atlas обновляет карты по очереди после смены Code Tree. Предыдущий снимок доступен до публикации нового.
- В macOS и Linux можно проверить и установить отдельный комплект Code Tree. В сборку входит версия 0.1.5.
- Расширение VS Code 0.1.3 обновляет зависимости после сохранения файла и уточняет вызовы C#.
- Песочница принимает те же исходники, что и адаптер Code Tree, включая Lean, TeX, BibTeX, модули 1С, OneScript и запросы 1С.

### English

- Atlas rebuilds maps one at a time after a Code Tree change. The previous snapshot remains available until the replacement is published.
- On macOS and Linux, you can verify and install Code Tree separately. This release bundles 0.1.5.
- VS Code extension 0.1.3 refreshes dependencies on save and improves C# call resolution.
- Sandbox input selection now follows the Code Tree adapter, including Lean, TeX, BibTeX, 1C modules, OneScript and 1C queries.

## [0.1.22]

### Русский

- Расширение Code Atlas для VS Code показывает вызовы метода и зависимости переменной рядом с кодом. При редактировании граф обновляется автоматически.
- В режиме As Git можно раскрыть ветку вызовов, перейти к методу и вернуться к прежнему месту.
- В обзоре проекта появились ориентиры «С чего начать?». На кратчайшем пути Atlas показывает строку вызова, когда её удалось сверить с исходником.
- После отмены перехода запоздалый ответ больше не меняет карту. Кнопка «Назад» возвращает к предыдущему представлению за один шаг.
- На macOS сборка карты, запущенная пользователем, остаётся активной в фоне до сохранения снимка.

### English

- The Code Atlas extension for VS Code shows callers, callees and variable dependencies next to your code. The graph refreshes as you edit.
- In As Git, expand a call branch, open a method and return to your previous position.
- Project guides suggest entry points. Shortest paths show the call site when Atlas can verify it against the source.
- Late responses no longer change the view after you cancel navigation. Back returns to the previous view in one step.
- On macOS, map builds you start stay active in the background until the snapshot is saved.

## [0.1.21]

### Русский

- На крупных картах Atlas читает нужные сжатые блоки при переходе к соседним узлам. Старые снимки продолжают открываться без пересборки.
- При записи широких страниц Atlas кодирует строки по очереди. Каталог блоков может увеличить размер снимка.
- Анализ C# повторно использует объявления между проходами. Для Java Atlas собирает типы и члены за один обход дерева.
- Code Tree 0.1.4 передаёт объявления и места вызовов пакетами. Atlas сохраняет поштучное чтение для прежних совместимых библиотек.

### English

- On large maps, Atlas reads selected compressed blocks when navigating to neighboring nodes. Existing snapshots still open without a rebuild.
- Atlas encodes wide pages one row at a time. The block directory can increase snapshot size.
- C# analysis reuses declarations across passes. Java analysis gathers types and members in a single tree traversal.
- Code Tree 0.1.4 delivers declarations and call sites in batches. Atlas retains scalar reads for compatible earlier libraries.

## [0.1.20]

### Русский

- Вся карта открывается с ключевыми узлами. Плотные группы файлов разделены по папкам, а карточка появляется по нажатию.
- По фрагменту журнала Atlas находит возможные места записи в коде. Видны совпадения, ограничения поиска и расхождения с текущими исходниками.
- Из временной карты можно получить проверенный исходник метода или только выбранные разделы описания. Пакетное чтение доступно по запросу.
- Сводка покрытия показывает, какие файлы разобраны частично. Code Tree 0.1.3 учитывает условную компиляцию в Metal и Objective-C.

### English

- The full map opens with key nodes. Dense file groups split by folder and cards open on click.
- Search a checkout map with a log fragment to find possible emitters. Review the matches, search limits and source drift.
- Read a method with source verification or request only selected sections of its description. Batch reads remain opt-in.
- Coverage reports identify partially analyzed files. Code Tree 0.1.3 accounts for conditional compilation in Metal and Objective-C.

## [0.1.19]

### Русский

- Из отчётов JUnit и TRX можно перейти к строке сбоя на карте проекта или временной карте. Для TRX Atlas сначала проверяет стек вызовов.
- Страницы тестового покрытия привязаны к одному анализу. Если карта обновилась, Atlas предложит повторить запрос.
- Для Python карта сохраняет больше связей между импортами. Сводка показывает, какие файлы анализатор пропустил и почему.
- При сборке карты виднее прогресс. Длинные ответы MCP можно получать по частям.
- При чтении архива Code Tree 0.1.2 проверяет согласованность страниц и отклоняет повреждённые данные.

### English

- Follow JUnit and TRX failures to source lines on project and temporary checkout maps. Atlas checks the TRX stack trace first.
- Coverage pages stay tied to one analysis. If the map changes, Atlas asks you to restart the query.
- Python maps retain more import relationships. The input summary explains which files the analyzer skipped and why.
- Track map builds more closely and page through long MCP responses.
- Code Tree 0.1.2 checks archive page consistency and rejects corrupt data.

## [0.1.18]

### Русский

- Atlas для Intel Mac снова собирается с Xcode 16.4 и включает Code Tree 0.1.1. Снимки CTI021 сохраняют совместимость.
- При проверке настольного приложения на Linux ARM64 браузерный движок получает необходимые библиотеки для работы со звуком, изображениями и архивами.

### English

- Intel Mac builds support Xcode 16.4 with Code Tree 0.1.1. Existing CTI021 snapshots remain compatible.
- Linux ARM64 desktop checks install the audio, image and archive libraries required by the embedded browser.

## [0.1.17]

### Русский

- На карте можно просматривать предупреждения SARIF, PVS-Studio и Roslyn, переходить к исходному коду и сравнивать отчёты между снимками.
- История совместных изменений файлов в Git помогает найти зависимости, которые не видны в вызовах.
- Поиск учитывает проект и ревизию снимка. При переключении проектов результаты остаются привязаны к выбранной карте.
- Для Python и Java Atlas показывает найденные тесты отдельно от результатов их выполнения.

### English

- Inspect SARIF, PVS-Studio and Roslyn findings on the map, jump to source and compare reports across snapshots.
- Explore files that change together in Git to find dependencies that calls alone do not reveal.
- Searches stay scoped to the chosen project and snapshot when switching maps.
- Atlas distinguishes Python and Java test declarations from evidence of test execution.

## [0.1.16]

### Русский

- В режиме «Вся карта» масштаб меняется по одному шагу, а связи остаются видны на промежуточных уровнях. Можно найти кратчайший путь между узлами, ограничить глубину и сохранить маршрут.
- Агенты через MCP видят этап сборки, время с последнего изменения и примерный срок готовности. Поиск может дождаться публикации снимка и продолжить тот же запрос.
- Atlas строит карты через Code Tree CTI021. При обновлении старых карт предыдущий снимок доступен до публикации нового.
- На карте можно проследить передачу значений в C# и зависимости формул Excel от конкретных ячеек.
- Для проектов Lean улучшено связывание обращений к полям и методам. Мод «Lean · аналоги утверждений» ищет похожие утверждения. Проверку в Lean можно запустить отдельно.

### English

- Full Map zoom advances one step at a time and keeps links visible at intermediate levels. Find the shortest path between nodes, limit traversal depth and save a route.
- MCP clients can see the build stage, time since the last progress update and an estimated time range when available. Search can wait for a published snapshot and resume the same query.
- Atlas builds maps with Code Tree CTI021. When older maps are upgraded, the previous snapshot remains available until the new one is published.
- Trace values through C# code and follow Excel formulas to the cells they reference.
- Lean projects get better resolution of field and method references. The Lean Analogues mod groups similar statements. You can run a separate check with Lean.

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

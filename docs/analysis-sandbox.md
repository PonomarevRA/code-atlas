# Анализ в песочнице

Это отдельный запуск из доверенной установки Atlas. Обычные карты приложения, HTTP API
и стандартный MCP продолжают работать с правами пользователя. Для нового проекта запускайте
команды из каталога **самого Atlas**. Не используйте интерпретатор исследуемого проекта.

На Apple Silicon проверьте `.venv/bin/python -c 'import platform; print(platform.machine())'`.
Ожидается `arm64`. Для новой установки выберите нативный Python до создания окружения.

```sh
# Сводка JSON на macOS
.venv/bin/python -I scripts/atlas_sandbox.py /path/to/project

# Отдельный MCP через stdio без разрешения на ослабление защиты
.venv/bin/python -I scripts/atlas_sandbox.py /path/to/project --mcp --require-isolation
```

В MCP используйте `ensure_checkout_map(checkout="/source", ownerKey="sandbox")`.
Следуйте `nextCalls` и проверяйте `sandboxBackend`. Путь виртуальный. При смене проекта
или изменении файлов нужен новый процесс. Обычная карта не перезаписывается.

## Какие файлы попадут в карту

Песочница и обычная карта используют [общие правила Code Tree](../atlas/code_tree_formats.py).
Вручную перечислять расширения при запуске не нужно. Например, для научной статьи можно
положить рядом доказательства Lean (`.lean`), текст LaTeX (`.tex`, `.sty`) и библиографию
BibTeX (`.bib`). Для 1С используйте выгрузку в файлы с модулями `.bsl`. Анализируются также
OneScript (`.os`) и отдельные запросы (`.1cquery`, `.1cq`, `.sdbl`). Контейнеры `.cf`,
`.cfe` и `.epf` автоматически не распаковываются.

В JSON без `--mcp` проверьте `codeTreeProviders` (файлы и ошибки по анализаторам),
`processedFileCount`, `failedFileCount` и `analysisStatus`. При `partial` без ошибок
посмотрите `inferenceAbstained`. Например, универсальный анализатор может пропустить XML
конфигурации, хотя все модули 1С разобраны. Поле `languageAnalysis` относится к
дополнительному анализу Atlas и может быть пустым. В MCP запрашивайте раздел `incoming`
для входящих вызовов. Поле `sourceLine` указывает строку снимка. Для части языков Atlas
показывает связи без точного чтения тела метода.

Копируются также служебные манифесты проектов. Произвольные `.txt`, `.json` и `.hex` не
включаются. Есть специальные имена, например `templates/NOTES.txt`, `.jit.txt`, `.abi.json`
и `.evm.hex`. Для шаблонов `.in` нужен shebang sh, bash или ash, кроме `.sh.in` и `.bash.in`.
Для `.blend` проверяется заголовок несжатого файла. Проверки содержимого учитываются
в бюджете чтения. Эти фильтры не гарантируют отсутствия секретов в исходниках.

## Если защита недоступна

При ошибке предварительной проверки на Mac появится системное окно с путём проекта.
«Отмена» выбрана по умолчанию. Через 60 секунд без ответа запуск отменяется.
На других платформах подтверждение вводится с управляющего терминала.
При отсутствии интерфейса для подтверждения анализ отменяется.

«Разрешить один раз» действует на один запуск или на весь текущий сеанс MCP.
В этом режиме (`unconfined`) процесс получает доступ к файлам и сети с правами
пользователя. Разрешайте его только для доверенного кода. Выбор не сохраняется.
Ошибки разбора и превышение лимитов не запускают повторный анализ без защиты.
Для агентов и CI используйте `--require-isolation` — отказ без диалога.

## Границы защиты

- На macOS Atlas использует системную песочницу Seatbelt через `sandbox-exec`.
  Рабочему процессу доступны копия исходников, код Atlas, среда Python, системные
  библиотеки и метаданные путей. Запись разрешена во временную папку состояния
  и в `/dev/null`. Сеть запрещена. Перед разбором процесс проверяет политику сети,
  запрет записи в копию и чтения контрольного файла за её пределами.
  Доступность системного механизма зависит от версии macOS.
- На других платформах по умолчанию выбран Docker. Используется локальный образ
  с отключённой сетью, файловой системой только для чтения и временной папкой.
  Ограничения Docker составляют 2 CPU, 2 ГиБ памяти и 96 процессов.
  На macOS такой же лимит ресурсов у Seatbelt не установлен.
- Atlas копирует выбранные исходники и манифесты, пропускает скрытые файлы,
  ссылки и каталоги зависимостей. Лимиты составляют 20 000 файлов, 100 000 просмотренных
  записей, 4 МиБ на файл и 256 МиБ суммарно. Исходники могут содержать секреты.
  Ответ MCP передаётся клиенту. Учитывайте его собственную политику передачи данных.
- Анализ статический. Скрипты сборки проекта, восстановление пакетов и тесты
  здесь не запускаются. Имеющиеся внешние анализаторы могут быть недоступны.
  Статус `complete` относится только к подготовленной копии.

## Docker

Соберите образ из доверенных исходников Atlas. Для подготовки образа нужна сеть.
Во время анализа Atlas не скачивает образ и не подключает оригинал проекта.

```sh
docker build -f packaging/sandbox/Dockerfile -t code-atlas-sandbox:local .
.venv/bin/python -I scripts/atlas_sandbox.py /path/to/project --backend docker --require-isolation
```

## Пилот ag-container для раннего индекса Linux

Обычная карта Atlas строится без Docker. Анализаторы читают исходники, не запуская
сборочные сценарии исследуемого проекта. Отдельный импорт бинарных артефактов использует
Seatbelt на macOS и bubblewrap на Linux. Команда `atlas_sandbox.py` изолирует полный
сеанс отдельно от этих механизмов. При `--require-isolation` она запускает рабочий
процесс один раз. Он проверяет ограничения до чтения проекта и при отказе завершает
работу без диалога. В интерактивном режиме предварительная проверка сохранена.

`ATLAS_AG_PREVIEW_HOME` переключает **только раннее индексирование** Python, JavaScript,
TypeScript, Java и Go при построении обычной карты. Оно включает поиск объявлений,
статические замечания, тесты и фикстуры. Graphify, Roslyn, последующие запросы по файлу,
хранение карты и сервер MCP остаются в штатном режиме. Не используйте эту настройку как
замену изоляции всей карты для недоверенного проекта.

Проверено на Linux ARM64 с glibc, Python 3.13 и установленными зависимостями Atlas.
Нужны доверенная исходная установка Atlas, `/usr/bin/ldd`, бинарный файл ag-container
для архитектуры хоста, непривилегированная учётная запись без дополнительных групп
и доступные пользовательские и сетевые пространства имён. Подготовьте новый приватный
каталог вне репозиториев. Используйте интерпретатор сервиса. Команды выполняются из
корня доверенной установки Atlas.

```sh
.venv/bin/python -I scripts/prepare_ag_preview.py /opt/ag-container/ag-container "$HOME/atlas-preview-v1"
ATLAS_TEST_AG_HOME="$HOME/atlas-preview-v1" .venv/bin/python -m pytest -q tests/test_ag_preview.py
ATLAS_AG_PREVIEW_HOME="$HOME/atlas-preview-v1" .venv/bin/python -m atlas.cli --no-open
```

Подготовка копирует локальный интерпретатор, библиотеки и парсеры в отдельный корень.
В Linux для этого этапа не нужен Docker. На macOS оставьте Seatbelt. Для теста
Linux-режима на Mac потребуется отдельная Linux-среда.

При первом промахе кэша Atlas открывает один процесс на проход. Через stdin передаются
относительный путь и байты каждого файла. Каталог проекта не монтируется. Предел
адресного пространства процесса — 384 МиБ, общий бюджет прохода — 6 секунд.
Повторные чтения используют отдельные записи кэша по пути и хэшу содержимого.
В метаданных новой карты проверьте `languageAnalysis.previewBackend`,
`earlySearch`, `matchedFiles` и `limitations`. При ошибке запуска ранний индекс
отмечается как недоступный (`agContainerUnavailable`). Atlas не повторяет этот
проход на хосте. Независимый основной анализ продолжает работать.

После обновления Atlas, Python или грамматик подготовьте новый каталог и перезапустите
сервис с новым значением переменной. Для возврата к стандартному режиму уберите
переменную и перезапустите сервис. Сохранённые карты не меняются автоматически.

## English

Run the commands above from a trusted Atlas source installation. The regular app
and its default MCP run with your account permissions. On Apple Silicon verify that
the Atlas interpreter reports `arm64`. macOS defaults to Seatbelt. Other systems
require the local Docker image above for isolation. On Windows use
`.venv\Scripts\python.exe` and a Linux container runtime.

Use `--require-isolation` for agents and CI. Otherwise a failed preflight can ask
the user to approve one unconfined launch or MCP session. This grants access to
user files and the network. Only approve trusted projects. Cancellation and missing
prompt support stop the launch. Parser failures never trigger a downgrade.
Use `--mcp` for stdio, call `ensure_checkout_map(checkout="/source", ownerKey="sandbox")`
and check `sandboxBackend`. Coverage is limited to a filtered disposable copy.
The sandbox uses the same explicit Code Tree input rules as ordinary maps, including Lean,
TeX, BibTeX, exported 1C modules (`.bsl`), OneScript (`.os`) and 1C queries
(`.1cquery`, `.1cq`, `.sdbl`). In a non-MCP run, inspect `codeTreeProviders` and
`inferenceAbstained` for coverage. `languageAnalysis` covers optional Atlas enrichment only.
Source files and MCP replies may contain secrets. Restart to pick up changes.

### Optional Linux declaration preview

A source installation can run the early Python, JS/TS, Java and Go pass in a single
read-only ag-container worker. Use the preparation and test commands above with a
trusted Linux binary, glibc, the Atlas interpreter and a dedicated unprivileged account
with user and network namespaces available. Set `ATLAS_AG_PREVIEW_HOME` only for the
Atlas process. Check `languageAnalysis.previewBackend`, `earlySearch` and `limitations`
on a new build. If startup fails, this pass is unavailable without a host retry.
Graph extraction, MCP and other analyzers still use their normal permissions.
For whole-project isolation keep using the separate sandbox launcher. On macOS
keep the native Seatbelt backend. Unset the variable and restart to disable the pilot.

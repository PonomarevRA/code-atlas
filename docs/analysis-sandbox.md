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
Source files and MCP replies may contain secrets. Restart to pick up changes.

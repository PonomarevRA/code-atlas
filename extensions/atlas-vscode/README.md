# Code Atlas для Visual Studio Code

В боковой панели видны пути к выбранному методу, его вызовы и движение значения переменной. Щелчок по строке открывает код. Кнопка ветвления справа переносит начало графа на этот узел. Стрелка назад возвращает к предыдущей позиции.

## Первый запуск

Если у вас уже есть файл `code-atlas-dependencies-0.1.3.vsix`, для установки достаточно VS Code 1.91 или новее. Для сборки из исходников на macOS или Linux нужны Node.js 20+ и утилита `zip`. Выполните команды из корня репозитория Atlas.

```sh
cd extensions/atlas-vscode
npm run package
```

Файл появится в папке расширения. Устанавливать зависимости через `npm install` не требуется.

1. В палитре VS Code выполните **Extensions: Install from VSIX…** и выберите `code-atlas-dependencies-0.1.3.vsix`.
2. Откройте доверенную локальную папку проекта. Для данных Atlas запустите настольный Code Atlas и убедитесь, что в нём есть готовая карта этой папки или её подкаталога.
3. Поставьте курсор на имя в объявлении метода. В контекстном меню или палитре выберите **Code Atlas → Кто вызывает метод и что он вызывает**. Внутри метода Atlas ищет объявление, охватывающее текущую строку.
4. Для переменной поставьте курсор на идентификатор и выберите **Code Atlas → Зависимости переменной**. Для выделенного слова берётся его начало.
5. Для нового запроса из открытой панели установите курсор и нажмите «Метод» или «Переменная». Кнопка обновления повторяет запрос по сохранённой позиции. При обычных правках граф обновляется автоматически.

### Пример

```ts
function total(price: number, tax: number) {
    const amount = price + tax;
    const doubled = amount * 2;
    return doubled;
}
function checkout() { return total(5, 1); }
```

Иерархия вызовов TypeScript покажет `checkout → total`. Для `amount` наглядны две ветви к сумме, `price → amount` и `tax → amount`, и использование `amount → doubled`. Для такой же проверки в собственном проекте сохраните файл и дождитесь запуска языкового сервиса VS Code.

### Что означает граф

| Данные | Границы |
| --- | --- |
| Метод в Atlas | Сохранённый файл, точная строка, снимок проекта. Входящие ветви идут от вызывающих методов, исходящие ведут к целям. Статические кандидаты могут отличаться от фактического вызова. |
| Переменная C# в Atlas | `trace-value` из Code Tree. Возможны присваивания, аргументы, чтения и возвраты. Отмечаются частичный результат и исчерпание бюджета. |
| Иерархия вызовов VS Code | Если Atlas недоступен, нужен языковой сервис с поддержкой Call Hierarchy. Каждый из двух обходов ограничен 16 запросами и 28 соседями. В C# поля и свойства исключаются до подсчёта лимита. Для выбранного метода длиной до 96 000 символов расширение дополнительно проверяет до 24 мест вызова через переход к определению. В граф попадают только подтверждённые объявления в рабочей папке. |
| Выражения JS/TS | Используются позиции от провайдера ссылок и, при наличии, компилятор TypeScript из установки VS Code. Один шаг по простым присваиваниям в текущем файле до 512 000 символов и 15 000 строк. Участие в выражении не доказывает влияние при выполнении. |
| Ссылки VS Code | Запасной режим при наличии провайдера ссылок. Показаны места использования в рабочей папке. Чтение и запись помечаются по подсказкам редактора. Полного потока значений для этого режима нет. |

Глубина 1–3 регулирует граф вызовов и поток данных Atlas. При частичном снимке учитывайте предупреждения. Если карта устарела, пересоберите её в Atlas. Пустая выдача не доказывает отсутствие связей.

### Что происходит после правки

После правки выбранного файла или одного из файлов графа панель сразу убирает устаревшие связи. Поиск начинается через 140 мс после последней правки. Пока файл не сохранён или Code Tree обрабатывает сохранение, панель может показать сведения языкового сервиса VS Code. Когда Atlas подтвердит обновление, панель повторит запрос к карте по текущей позиции.

После активации расширения сохранения файлов C#, Python, JavaScript и TypeScript в доверенной рабочей папке запускают фоновое обновление редакторского снимка Code Tree. Учитываются и файлы вне открытого графа, где может появиться новый вызывающий метод. Для одной карты записи идут по очереди. Из ожидающих правок одного файла берётся последнее сохранение. Таймаут запроса обновления — 120 секунд. При конфликте версий расширение один раз перечитывает список проектов и повторяет запрос.

Нужна готовая карта с файлом в индексе. Основная карта сохраняется. Если Atlas сообщит о несовместимом индексе, один раз перестройте карту в приложении. С более ранними версиями Atlas по-прежнему доступны чтение снимка и переход к языковому сервису редактора.

При долгом поиске ссылок сначала появятся подтверждённые языковым сервисом чтения и записи из текущего файла. Затем их сменит результат поиска по проекту. Новая правка или выбор другого символа отменяет предыдущий запрос. Ответы старого запроса не меняют панель.

Вставка строк или символов перед выбранным именем сдвигает позицию графа и адреса в истории. Переключение вкладки сохраняет выбор. Отслеживается позиция в тексте, поэтому после удаления имени или замены большого фрагмента заново выберите нужный символ. Скрытая панель откладывает обновление до открытия. До первого выбора графа правки не запускают поиск.

Повторный переход к методу проверяет идентификатор снимка и содержимое связанных файлов. Для подтверждённых ответов расширение держит в памяти до 16 графов вызовов в течение минуты. Если набор проверенных файлов неполный или больше 8 МиБ, ответ запрашивается заново. «Обновить граф» сбрасывает этот кэш. Повторный выбор той же позиции не добавляет шагов назад.

### Локальность и настройки

Расширение запрашивает локальный перечень проектов. Все запросы к Atlas имеют заголовок `X-Atlas-Editor: vscode`. Запрос `POST /api/projects/{projectId}/editor-update` содержит только идентификатор снимка, относительный путь и SHA-256 сохранённых байтов. Для поиска по графу используются также строка и при необходимости координата UTF-16. Текст редактора в Atlas не передаётся.

- `codeAtlas.autoRefresh` — обновлять открытый граф после правок и редакторский снимок после сохранения (по умолчанию включено). Отключите для ручного чтения без фоновой записи. После правки панель скроет устаревшие связи до нажатия «Обновить граф».
- `codeAtlas.useLocalAtlas` — использовать локальное приложение (по умолчанию включено). Для работы только через редактор отключите эту настройку.
- `codeAtlas.port` — порт HTTP на `127.0.0.1`, по умолчанию 8765. При работе через SSH это адрес машины с процессом расширений.
- `codeAtlas.depth` — начальная глубина, по умолчанию 1.

Отключите запросы к Atlas, если не доверяете службе на локальном порту. Переходы по ссылкам ограничены текущей рабочей папкой. Работа с виртуальными и недоверенными рабочими областями отключена.

### Сборка из исходников

Нужны VS Code 1.91+, Node.js 20+ для тестов и системная утилита `zip` для локальной упаковки на macOS/Linux. В каталоге расширения выполните `npm test`, затем `npm run package`. Достаточно файлов из репозитория, загрузка библиотек не требуется.

Для проверки в отдельном профиле с включённой поддержкой TypeScript скопируйте только тестовый проект в пустой каталог и запустите VS Code. Флаг отключения запроса доверия относится только к этой локальной фикстуре в новом профиле.

```sh
trial=$(mktemp -d)
cp -R test/workspace "$trial/demo"
code --user-data-dir="$trial/user" --extensions-dir="$trial/extensions" \
  --extensionDevelopmentPath="$PWD" --extensionTestsPath="$PWD/test/editor.js" \
  --disable-workspace-trust --skip-welcome "$trial/demo"
```

Проверяются межфайловый вызов `checkout → price → normalize`, переменная `amount` и возврат к методу. Успешный тест завершает окно с кодом 0.

## English

With VS Code 1.91 or later, run **Extensions: Install from VSIX…** and select `code-atlas-dependencies-0.1.3.vsix`. To create the file from the Atlas repository on macOS or Linux, use Node.js 20+ and the system `zip` tool. From the repository root, run the following commands.

```sh
cd extensions/atlas-vscode
npm run package
```

The package is written to the extension folder. No `npm install` is required.

Open a trusted project folder and place the cursor on a method declaration or variable. Run **Code Atlas** from the editor menu or Command Palette. The two commands are `codeAtlas.method` and `codeAtlas.variable`. Click a row to open the source or its branch button to inspect that node. The panel currently uses Russian labels.

An open graph refreshes 140 ms after the last edit to a displayed file, or immediately on save. Set `codeAtlas.autoRefresh` to `false` for manual updates. The graph follows text positions across edits. Select the symbol again after deleting its name or replacing a large block.

With `autoRefresh` and `useLocalAtlas` enabled, the active extension requests a background Code Tree editor snapshot update when an indexed C#, Python, JavaScript or TypeScript file is saved. The request carries a snapshot ID, a relative path and the SHA-256 of saved bytes. The local Atlas server reads the file. The main map stays intact. Older servers still support normal reads. Rebuild the main map once if Atlas reports an incompatible index.

C# value flow requires a current map with Code Tree support. VS Code can provide a call hierarchy or references while changes are pending. C# calls exclude fields and properties. The extension checks up to 24 additional invocation sites in the selected method against local definitions. For JS/TS, simple same-file assignments use the editor's bundled compiler when available. References alone do not prove data flow. No project is built or uploaded by the extension.

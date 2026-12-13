# Объяснение процесса по исходникам

Для временной карты используй `describe_checkout_node` вместо `describe_node`. Разбирай фактические вызовы и ветвления. Если задача требует изменить комментарии, см. [документацию методов](method-documentation.md).

## Собирать понятный текст процесса

1. Выбери входной метод и нужный читателю участок. Получи `describe_node` для
   него и существенных целей вызовов в одном `snapshotId`; проверь документацию,
   ветвления, предупреждения и актуальный исходник. Порядок исполнения и
   принадлежность ветви бери из тела метода, а не из расположения графа или
   порядка списка соседей. Не смешивай разные ревизии без явной оговорки.
   For C# methods, `methodFlow` is a bounded AST reading tree: argument/receiver
   calls precede their containing call; `arms` are alternatives and loop
   `condition/body/update` retain lexical ownership. Local step numbers restart
   in each expanded method occurrence. Match call sites through `site` and
   `events` (including end coordinates for chained calls); repeated occurrences
   are presentation IDs, never raw symbols for MCP requests. Follow a normal
   return to the caller's next step; keep throw/break/continue distinct. Check
   `truncated`, `unsupported`, source freshness and the warning before claiming
   completeness. Deferred lambdas, runtime dispatch, async completion and
   exceptional cleanup are not proven by these numbers. Other languages retain
   the existing source/dependency view until a corresponding reading tree exists.
   The UI stacks exclusive sequential actions as source-like rows in one card;
   branches, loops and expanded calls remain separate. Each row preserves its
   source and definition actions. Internal flat local indices remain reading
   references, not visible dotted paths or proof that alternatives all execute.
   `value` steps expose source expressions in value-only arms (`?:`, `??`, `?.`,
   switch expressions). A `reuseResult` flag does not add another invocation.
   Empty arms with `emptyReason: skip` lead directly to the continuation; an
   unrepresented source arm is unknown, not a proven no-op or a null value.
2. Начни с назначения входного метода. Для вызова используй самостоятельное
   действие из описания callee, связав его с подтверждённым контекстом caller:
   какие данные передаются и для чего используется результат. Не склеивай
   `summary` подряд и не повторяй назначение класса перед каждым шагом. Крупный
   вспомогательный процесс кратко опиши и дай переход к его деталям.
3. Сохраняй дерево управления потоком и область действия комментариев:
   - `if`: «Если количество больше нуля…; иначе…». Для `== null` — «Если
     значение отсутствует (null)…», для `!= null` — «Если значение задано…».
     Не меняй `>` на `>=`, знак сравнения, отрицание, порядок проверок и смысл
     короткого замыкания. Поясняй доменное имя только при наличии основания.
   - `switch`: «В зависимости от …: для … выполнить …; в остальных случаях
     …». Сохраняй альтернативы, общие тела, `when`, переходы и отсутствие
     `default`; возможные варианты не превращай в последовательные действия.
   - `foreach`: «Для каждого элемента из … выполнить …». Вложенные проверки
     относятся к одной итерации. Для `for`/`while` передай условие повторения,
     для `for` при необходимости начальное значение и шаг; для `do` отметь
     выполнение тела хотя бы один раз. Не обещай число итераций без данных.
   - `return`, `throw`, `break`, `continue` и обработку исключений объясняй
     с учётом их области действия. `return` в lambda или локальной функции не
     завершает внешний метод. Условия и вызовы внутри неё не становятся
     безусловными шагами внешнего процесса.
4. Сохраняй имена/выражения или ссылку на исходник, когда безопасный перевод
   невозможен. Формулы, присваивания, `await` и значимые побочные эффекты
   учитывай по коду, если они нужны для объяснения; комментарии и карта могут
   не содержать всех операций. При противоречии коду явно отметь устаревший
   комментарий. Недостающие связи и неподдержанные конструкции обозначай
   как неизвестные, не достраивай их правдоподобным рассказом.
5. Возможные реализации интерфейса и неоднозначные цели вызова покажи отдельно
   с их собственными описаниями. Не утверждай, что они все выполняются или что
   одна выбрана, без подтверждения. Повторный вызов опиши в его текущем
   контексте со ссылкой на общую документацию; рекурсию не разворачивай бесконечно.
6. Пиши связным текстом на языке пользователя; списки используй для ветвей и
   действий внутри итерации. Сохрани ссылки на методы и строки для проверки.
   Различай цитату комментария, подтверждённое кодом действие и вывод агента.
   Не выдавай статическое объяснение за выполненную трассу или гарантированно
   полный алгоритм. Не обещай, что UI автоматически применяет редактуру агента.

Пример формы (условный, не описание конкретного проекта): описание
`LoadContracts` — «Загружает договоры, соответствующие переданному фильтру»;
`CalculateCost` — «Вычисляет стоимость одного договора». Если в caller проверка
`filter == null` возвращает пустой результат, а оставшееся тело содержит
`foreach (var contract in LoadContracts(filter))` с вызовом `CalculateCost`
для каждого договора, текст можно собрать так:

> Если фильтр отсутствует (null), метод возвращает пустой результат.
> Иначе загружаются договоры, соответствующие фильтру. Для каждого договора
> вычисляется стоимость.

В примере «иначе» описывает продолжение после раннего возврата; отдельной
ветви `else` в коде может не быть. Описания обоих вызываемых методов остаются
самостоятельными; контекст и условие добавляет описание caller.

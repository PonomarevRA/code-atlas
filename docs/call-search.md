# As Git · диагностика поиска

Чтобы выяснить, почему первый и повторный поиск занимают разное время, передайте
`explain=true` в запросе карты вызовов. Подставьте идентификаторы проекта и его текущего снимка.

```http
GET /api/projects/{project_id}/map-calls?snapshotId={snapshot_id}&query=standard_planner&offset=0&explain=true
```

Обычный ответ дополняется объектом `explain`. Без параметра форма ответа прежняя.
Если снимок сменился, клиент получает HTTP 409. Сначала обновите идентификатор снимка.
Для частичной карты проверьте `analysisStatus` и `omittedEdges`. Быстрый поиск не устраняет пропуски анализа.

* `direct` проверяет имя и путь узла по исходной таблице. Первое обращение не строит дополнительного индекса.
* `page-cache` повторно читает найденные узлы по их номерам. В памяти остаются до 32 страниц по шесть номеров, хеши запросов и смещения.
* `compact` ищет в таблице имён и путей участников вызовов. При 10 000 узлов и более подготовка возможна после двух разных страниц, когда время прямого поиска накопило не менее 3 мкс на узел снимка. Это оценка. Запрос с `decision=amortize` оплачивает построение таблицы, его стоимость видна в `buildMs`.

Таблица занимает до 12 МиБ страниц SQLite на экземпляр сервиса карты. Общая память процесса включает и другие данные. При смене проекта или снимка прежние номера сбрасываются. Если индекс занят или его не удалось построить, доступен прямой поиск. Ранжирование и границы страниц одинаковы во всех трёх случаях.

`elapsedMs` измеряет чтение проекции вызовов. Подготовка снимка, HTTP и интерфейс в него не входят.
`firstRowMs` фиксируется при фактическом получении первой строки поиска и отсутствует при пустом ответе.
При запросе соседей без текста поиска `distinctPeers` показывает число разных узлов по направлениям.
Граф отражает статические вызовы. Последовательность выполнения может отличаться.

## English

Add `explain=true` to the request above to inspect the current snapshot's call projection.
Omitting it preserves the original response. Refresh the snapshot ID on HTTP 409.
Check `analysisStatus` and `omittedEdges` before relying on an empty result.

The first lookup uses `direct`. Repeat pages use `page-cache` with up to 32 pages of six ordinals.
For snapshots with at least 10,000 nodes, two distinct pages and a cumulative scan time
of at least 3 µs per node can trigger `compact`. The triggering request pays `buildMs`.
This in-memory SQLite table holds call endpoint names and paths. Its 12 MiB page limit
excludes other process memory. Scope changes invalidate cached ordinals. Concurrent
or failed builds fall back to direct lookup. All paths preserve ordering and pagination.

`elapsedMs` measures the call projection only. It excludes snapshot preparation, HTTP and rendering.
`firstRowMs` is available for nonempty searches. Neighborhood responses report distinct peers
by direction. The relationships describe static calls and cannot establish runtime order.

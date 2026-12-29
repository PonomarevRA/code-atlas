"""Choose a few verifiable places to begin reading during the overview's existing node pass."""

import json
from pathlib import PurePosixPath


# A reading guide explains roles, never a sequence of observed calls. Each landmark
# requires a unique declaration in its own source file, even on a partial snapshot.
_POSTGRES = (
    ('query', 'Простой SQL-запрос', 'tcop/postgres.c', 'exec_simple_query',
     'Здесь сервер обрабатывает строку SQL простого протокола. Начните здесь, чтобы проследить один запрос.'),
    ('parse', 'Разбор SQL', 'parser/parser.c', 'raw_parser',
     'Посмотрите, как текст превращается в синтаксическое дерево до проверки имён и типов.'),
    ('plan', 'Выбор плана', 'optimizer/plan/planner.c', 'standard_planner',
     'Стандартный планировщик выбирает способ выполнения запроса. Расширения могут заменить этот этап.'),
    ('execute', 'Выполнение', 'executor/execMain.c', 'standard_ExecutorRun',
     'Здесь стандартный исполнитель запускает подготовленный план и обрабатывает результат.'),
    ('session', 'Сеанс клиента', 'tcop/postgres.c', 'PostgresMain',
     'Цикл обработки сообщений клиента. Сравните простой и расширенный протоколы.'),
    ('server', 'Запуск сервера', 'postmaster/postmaster.c', 'PostmasterMain',
     'Здесь основной процесс PostgreSQL готовит сервер к приёму соединений.'),
)
_ANCHORS = {('src/backend/' + path, name + '()'): (key, title, reason)
            for key, title, path, name, reason in _POSTGRES}
_LAUNCH = frozenset(('main()', 'Main()', '.Main()', 'create_app()'))


class ReadingGuide:
    """Collect bounded, snapshot-local declarations without ranking graph hubs as entry points."""

    def __init__(self, snapshot_id):
        """Keep the snapshot identity alongside every link, independently of the folder name."""
        self.snapshot_id = snapshot_id
        self.anchors = {}
        self.starts = []

    def consider(self, node, filename, ordinal):
        """Accept only source-role nodes. The preview ordinal is a hint, verified by raw ID in the UI."""
        label = node.get('label')
        if not isinstance(label, str):
            return
        anchor = _ANCHORS.get((filename, label))
        if not anchor and label not in _LAUNCH:
            return
        identifier, line = node.get('id'), node.get('line')
        if not isinstance(identifier, str) or not 0 < len(identifier) <= 1024 or type(line) is not int or line < 1:
            return
        if node.get('kind') not in (None, 'function', 'method', 'symbol'):
            return
        item = dict(nodeId=identifier, file=filename, line=line, label=label,
                    ordinal=ordinal, snapshotId=self.snapshot_id)
        if anchor:
            key, title, reason = anchor
            if key in self.anchors:
                self.anchors[key] = None  # Duplicate declarations cannot be disambiguated by name.
            elif node.get('kind') == 'function':
                self.anchors[key] = dict(item, id=key, title=title, reason=reason)
            return
        path = PurePosixPath(filename)
        if any(part.startswith('.') for part in path.parts):
            return
        rank = ('contrib' in path.parts, path.name.lower() not in ('main.c', 'main.go', 'main.rs', 'program.cs'),
                len(path.parts), filename, line, identifier)
        title = path.parent.name if path.name.lower() == 'program.cs' and path.parent.name else path.name
        item.update(id=f'launch-{ordinal}', title='Запуск · ' + title,
                    reason='Возможная точка запуска по имени функции. Проверьте объявление и исходящие вызовы.')
        self.starts.append((rank, item))
        self.starts.sort(key=lambda pair: pair[0])
        del self.starts[3:]

    def items(self, handlers):
        """Prefer corroborated landmarks, otherwise offer mapped handlers and distinct launch files."""
        confirmed = [self.anchors[key] for key, *_ in _POSTGRES if self.anchors.get(key)]
        if len(confirmed) >= 2:
            return confirmed
        result = []
        for kind in ('http', 'mcp'):
            if kind in handlers:
                start = handlers[kind][1]
                title = 'HTTP-запрос' if kind == 'http' else 'Инструмент MCP'
                result.append(dict(start, snapshotId=self.snapshot_id, label=start['title'], title=title,
                                   reason='В снимке найден один обработчик этой регистрации.'))
        for _, start in self.starts:
            if not any(entry['nodeId'] == start['nodeId'] for entry in result):
                result.append(start)
        return result


def attach_guide(overview, guide, handlers):
    """Publish the same first declaration in the legacy starts and the task picker."""
    items = guide.items(handlers)
    starts = [start for start in overview['suggestedStarts'] if start.get('id') != 'main']
    for item in items:
        if item.get('entryId'):
            continue
        line = item['line']
        starts.append({**item, 'id': 'main' if item['id'].startswith('launch-') else item['id'],
                       'title': item['label'], 'action': 'graph',
                       'provenance': [{'kind': 'snapshot-name-match', 'path': item['file'],
                                       'line': line, 'endLine': line, 'snapshotId': guide.snapshot_id}]})
        break
    overview.update(readingGuide=items, suggestedStarts=starts[:3])


def upgrade_legacy_overview(db, snapshot_id, overview):
    """Read only potential starts from an old preview, leaving the user's database untouched."""
    from .project_overview import source_role

    guide = ReadingGuide(snapshot_id)
    labels = list(_LAUNCH) + [name for _, name in _ANCHORS]
    handlers = {}
    for entry in overview['suggestedStarts']:
        if entry.get('entryId') and entry.get('title') and entry.get('nodeId'):
            key = 'mcp' if entry['title'].startswith('MCP ') else 'http'
            handlers[key] = (None, entry)
    rows = db.execute("""
        SELECT ord,id,data FROM nodes
        WHERE json_extract(data,'$.label') IN (SELECT value FROM json_each(?))
    """, (json.dumps(labels),))
    for ordinal, identifier, raw in rows:
        node = json.loads(raw)
        filename = node.get('file')
        if not isinstance(filename, str) or not filename or len(filename) > 2000:
            continue
        path = PurePosixPath(filename.replace('\\', '/'))
        if path.is_absolute() or '..' in path.parts or ':' in filename or source_role(str(path)) != 'source':
            continue
        guide.consider(dict(node, id=identifier), filename, ordinal)
    attach_guide(overview, guide, handlers)

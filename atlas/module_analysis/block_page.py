"""Bounded summary, drill-down and evidence pages for functional blocks."""

from collections import Counter, defaultdict
import re

from ..mcp_response_budget import bound_list_response
from .import_graph import build_import_graph
from .models import ModuleAnalysisError

_ROLES = (
    ({'tests', 'test', 'spec', 'specs', 'fixtures'}, 'Проверки и тестовые сценарии'),
    ({'docs', 'wiki', 'documentation'}, 'Документация'),
    ({'api', 'controllers', 'routes', 'http', 'mcp'}, 'Внешний интерфейс и обработка запросов'),
    ({'storage', 'persistence', 'repositories', 'db'}, 'Хранение и доступ к данным'),
    ({'web', 'ui', 'components', 'views'}, 'Пользовательский интерфейс'),
    ({'cli', 'tools', 'scripts'}, 'Инструменты и автоматизация'),
    ({'domain', 'model', 'models'}, 'Модель предметной области'),
    ({'plugins', 'extensions', 'mods'}, 'Расширения'),
)


def _responsibility(block):
    """Label folder conventions as hints and fall back to concrete file names."""
    if '::' in block['id']:
        topic = block['id'].split('::')[1].replace('_', ' ')
        return f'Возможная область «{topic}» по именам файлов и импортам'
    for segment in reversed(block['id'].lower().split('/')):
        words = set(re.findall(r'[a-z]+', segment))
        for markers, description in _ROLES:
            if words & markers:
                return description + ' (по названию папки)'
    stems = Counter()
    for path in block['files']:
        stem = path.rsplit('/', 1)[-1].rsplit('.', 1)[0]
        prefix = re.split(r'[-_.]', stem.lstrip('_'))[0]
        if prefix and prefix.lower() not in ('init', 'index', 'main'):
            stems[prefix] += 1
    names = [key[:48] for key, count in stems.most_common(3) if count >= 2]
    if names:
        return 'Темы по именам файлов — ' + ', '.join(names)
    examples = [name.rsplit('/', 1)[-1][:64] for name in block['files'][:2]]
    return 'Назначение не подтверждено. Файлы — ' + ', '.join(examples)


def _neighbor(edge, key):
    """Show a bounded witness without copying the full set of raw symbol IDs."""
    fields = ('file', 'line', 'targetFile')
    if edge.get('relation') == 'includes':
        fields += ('relation', 'provider', 'confidence')
    evidence = [{k: site[k] for k in fields} for site in edge['evidence'][:2]]
    return {'id': edge[key], 'count': edge['count'], 'evidence': evidence}


def _neighbors(view):
    """Index both directions while keeping imports and header inclusions in separate lists."""
    groups = {name: defaultdict(list) for name in ('incoming', 'outgoing', 'incomingIncludes', 'outgoingIncludes')}
    for edges, suffix in ((view['edges'], ''), (view['includeEdges'], 'Includes')):
        for edge in edges:
            groups['incoming' + suffix][edge['target']].append(edge)
            groups['outgoing' + suffix][edge['source']].append(edge)
    return groups


def _summary(block, groups):
    """Counts are distinct neighbor blocks per relation; edge weights represent sites."""
    key = block['id']
    return {'id': key, 'label': key.rsplit('/', 1)[-1], 'responsibility': _responsibility(block),
            'fileCount': len(block['files']), 'interfaceCount': len(block['interfaces']),
            **{name + 'Count': len(edges.get(key, ())) for name, edges in groups.items()}}


def _detail(block, groups, imports, graph, cancelled):
    """Fetch recommendations only on explicit selection of the block."""
    from .cohesion import recommendations

    item = _summary(block, groups)
    key = block['id']
    item.update(files=block['files'][:30], interfaces=block['interfaces'][:20],
                recommendations=recommendations(block, imports, graph, cancelled))
    for name, edges in groups.items():
        other = 'source' if name.startswith('incoming') else 'target'
        ordered = sorted(edges[key], key=lambda e: (-e['count'], e[other]))
        item[name] = [_neighbor(edge, other) for edge in ordered[:20]]
    item['truncated'] = (item['fileCount'] > len(item['files']) or item['interfaceCount'] > len(item['interfaces'])
                         or any(item[name + 'Count'] > len(item[name]) for name in groups))
    return bound_list_response(item, ('files', 'interfaces', *groups, 'recommendations'), budget=56000)


def _page(body, values, coverage, render=None):
    """Advance by delivered rows, even when a long path forces a smaller page."""
    rows = values[body.offset:body.offset + body.limit]
    if render:
        rows = [render(row) for row in rows]
    result = {'snapshotId': body.snapshotId, 'depth': body.depth, 'grouping': body.grouping, 'collection': body.collection,
              'blockId': body.blockId, 'offset': body.offset, 'total': len(values),
              'nextOffset': 1000000, 'coverage': coverage, 'items': rows, 'readOnly': True}
    page = bound_list_response(result, ('items',), budget=62000)
    if not page or (rows and (not page['items'] or page['items'][0] is None)):
        raise ModuleAnalysisError('Block evidence exceeds page budget', code='module_analysis_budget', status=413)
    end = body.offset + len(page['items'])
    page['nextOffset'] = end if end < len(values) else None
    return page


def _import_row(site):
    """Bound the symbol sample per site so a barrel export cannot block pagination."""
    row = {key: value for key, value in site.items() if key != 'facts'}
    row.update(factCount=len(site['facts']), facts=site['facts'][:16], truncated=len(site['facts']) > 16)
    return bound_list_response(row, ('facts',), budget=56000)


def block_page(graph, body, cancelled=None):
    """Filter by exact folder identity and keep file evidence available even inside a block."""
    view = build_import_graph(graph, depth=body.depth, cancel_event=cancelled,
                              functional=body.grouping == 'functional')
    coverage = view['coverage']
    block = None
    if body.blockId:
        block = next((b for b in view['blocks'] if b['id'] == body.blockId), None)
        if block is None:
            raise ModuleAnalysisError('Unknown block at this depth', code='module_block_unknown', status=404)
    if body.collection == 'interfaces':
        return _page(body, block['interfaces'], coverage)
    if body.collection in ('imports', 'includes'):
        sites = view[body.collection]
        if block:
            files = set(block['files'])
            sites = [s for s in sites if s['file'] in files or s['targetFile'] in files]
        return _page(body, sites, coverage, _import_row if body.collection == 'imports' else None)
    groups = _neighbors(view)
    if block:
        detail = _detail(block, groups, view['imports'], graph, cancelled)
        return _page(body, [detail], coverage)
    blocks = sorted(view['blocks'], key=lambda b: (-len(b['files']), b['id']))
    return _page(body, blocks, coverage, lambda b: _summary(b, groups))

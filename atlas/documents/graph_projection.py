"""Ограниченная проекция containment/references без имитации графа вызовов."""

import json
from pathlib import Path

from .models import MAX_QUERY_BYTES, encode, require
from .queries import bound_id, database, project


def _projection_nodes(connection, formula_edges):
    """
    Сначала выбирает концы formula_edges из индекса connection по первичному ключу.

    Для книги также показывает формулы без связей. Остальные документы сохраняют
    прежний порядок структурных узлов без строк и ячеек таблиц.
    """
    seen = set()
    if formula_edges is not None:
        for edge in formula_edges:
            for key in ('source', 'target'):
                identifier = edge[key]
                if identifier not in seen:
                    seen.add(identifier)
                    row = connection.execute('SELECT payload FROM nodes WHERE id = ?', (identifier,)).fetchone()
                    yield json.loads(row[0])

    for row in connection.execute("SELECT id, payload FROM nodes WHERE kind NOT IN ('row','cell') ORDER BY position"):
        if row[0] not in seen:
            yield json.loads(row[1])
    if formula_edges is not None:
        # У неразрешённой shared-формулы нет текста. Признак формулы хранится
        # в attributes и отличает её от пустой ячейки или строки с префиксом '='.
        for row in connection.execute("SELECT id, payload FROM nodes WHERE kind='cell' AND (text LIKE '=%' OR text='') ORDER BY position"):
            if row[0] not in seen:
                node = json.loads(row[1])
                if 'formula' in node['attributes']:
                    yield node


def _containment(nodes):
    """
    Строит по одному ребру включения для каждого узла nodes с родителем.
    """
    for node in nodes:
        if node.get('parentId'):
            yield {'source': node['parentId'], 'target': node['id'], 'relation': 'contains', 'certainty': 'exact'}


def _projection_edges(connection, binding, nodes, formula_edges):
    """
    Привязывает рёбра одной ревизии connection к документу binding.

    У книги приоритет получают formula_edges, чтобы даже малый лимит показывал
    зависимости. Для других форматов связи включения nodes идут первыми.
    """
    if formula_edges is None:
        yield from _containment(nodes)
        stored = (json.loads(row[0]) for row in connection.execute('SELECT payload FROM edges'))
    else:
        stored = formula_edges
    for edge in stored:
        yield {**edge, 'source': bound_id(edge['source'], binding), 'target': bound_id(edge['target'], binding)}
    if formula_edges is not None:
        yield from _containment(nodes)


def graph(root, manifest, *, document_id=None, max_nodes=120, max_edges=300, **unused):
    """
    Возвращает подграф снимка manifest из сохранённых ревизий каталога root.

    Фильтр document_id ограничивает документ. Превышение max_nodes, max_edges
    или бюджета ответа отмечается в truncated. Неизвестные аргументы unused и
    недопустимые лимиты вызывают DocumentError.
    """
    require(not unused, 'INVALID_QUERY', 'Неизвестные параметры графа: ' + ', '.join(unused))
    require(type(max_nodes) is int and 1 <= max_nodes <= 120 and type(max_edges) is int and 1 <= max_edges <= 300, 'GRAPH_LIMIT', 'Подграф ограничен 120 узлами и 300 рёбрами.')
    nodes, edges, ids, truncated = [], [], set(), False
    for binding in manifest['documents']:
        if document_id and binding['documentId'] != document_id:
            continue
        with database(Path(root) / 'revisions' / binding['revisionId'] / 'index.sqlite') as connection:
            formula_edges = None
            if binding.get('provider') == 'document-xlsx':
                rows = connection.execute('SELECT payload FROM edges ORDER BY rowid LIMIT ?', (max_edges + 1,))
                formula_edges = [json.loads(row[0]) for row in rows]
                if len(formula_edges) > max_edges:
                    truncated = True
                    formula_edges.pop()
            start = len(nodes)
            for original in _projection_nodes(connection, formula_edges):
                node = project(original, binding)
                if formula_edges is not None and node.get('attributes', {}).get('sheetName'):
                    node['label'] = node['attributes']['sheetName'] + '!' + node['label']
                if len(nodes) >= max_nodes or len(encode({'nodes': nodes + [node], 'edges': edges}).encode()) > MAX_QUERY_BYTES - 2000:
                    truncated = True
                    break
                nodes.append(node)
                ids.add(node['id'])
            for edge in _projection_edges(connection, binding, nodes[start:], formula_edges):
                if edge['source'] in ids and edge['target'] in ids:
                    reserve = 2000 if edge.get('relation') == 'contains' else 1000
                    if len(edges) >= max_edges or len(encode({'nodes': nodes, 'edges': edges + [edge]}).encode()) > MAX_QUERY_BYTES - reserve:
                        truncated = True
                        break
                    edges.append(edge)
    return {'snapshotId': manifest['snapshotId'], 'nodes': nodes, 'edges': edges, 'truncated': truncated}

"""Verify task-based starts on current and already published previews."""

import json
import sqlite3

from atlas.overview_guides import upgrade_legacy_overview
from atlas.project_overview import snapshot_overview


def declaration(symbol, file, raw_id, kind='function'):
    """Return a source declaration with a stable identity independent of its display name."""
    return dict(id=raw_id, label=symbol, kind=kind, file=file, line=42)


def test_header_only_and_coincidental_names_do_not_trigger_guide():
    """A lookalike, one real match, or duplicate declarations cannot justify a project profile."""
    query = declaration('exec_simple_query()', 'src/backend/tcop/postgres.c', 'request')
    parser = declaration('raw_parser()', 'src/backend/parser/parser.c', 'parser')
    for other in [dict(parser, file='another/parser.c'), dict(parser, line=True),
                  dict(parser, file='src/backend/parser/parser.h'), dict(parser, kind='file')]:
        assert snapshot_overview({'nodes': [query, other]}, 'A')['readingGuide'] == []
    assert snapshot_overview({'nodes': [query, parser, dict(parser, id='other')]}, 'A')['readingGuide'] == []


def test_legacy_preview_recommends_the_same_real_symbols_without_mutation():
    """Skip unrelated CLI utilities and bind every landmark to the snapshot's original ordinal."""
    nodes = [declaration('main()', 'contrib/tool/tool.c', 'cli'),
             declaration('raw_parser()', 'src/backend/parser/parser.c', 'parse'),
             declaration('exec_simple_query()', 'src/backend/tcop/postgres.c', 'query')]
    fresh = snapshot_overview({'nodes': nodes}, 'rev')
    assert [item['ordinal'] for item in fresh['readingGuide']] == [2, 1]
    assert fresh['suggestedStarts'][0]['nodeId'] == 'query'
    cached = {'suggestedStarts': [{'id': 'main', 'nodeId': 'cli'}]}
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE nodes (ord INTEGER, id TEXT, data TEXT)')
        for ordinal, node in enumerate(nodes):
            db.execute('INSERT INTO nodes VALUES (?,?,?)', (ordinal, node['id'], json.dumps(node)))
        db.execute('PRAGMA query_only = 1')
        upgrade_legacy_overview(db, 'rev', cached)
    for field in cached:
        assert cached[field] == fresh[field]


def test_distinguishes_dotnet_launchers_and_excludes_peripheral_code():
    """Use exact IDs even when three application projects share a Program.cs and .Main() label."""
    nodes = [declaration('.Main()', f'src/Service.{name}/Program.cs', name, 'method')
             for name in ('Api', 'Jobs', 'Worker')]
    for directory in ('tests', 'vendor', 'examples', '.agents', '..'):
        nodes.insert(0, declaration('main()', directory + '/main.c', directory))
    choices = snapshot_overview({'nodes': nodes}, 'rev')['readingGuide']
    assert [start['nodeId'] for start in choices] == ['Api', 'Jobs', 'Worker']
    assert len({start['title'] for start in choices}) == 3
    assert all(start['snapshotId'] == 'rev' for start in choices)

"""Check adaptive and direct pages against the same pinned SQLite rows."""
from contextlib import closing
import json
import sqlite3

import pytest

from atlas.call_map import CallMap
from atlas.call_search import CallSearch


@pytest.fixture
def preview():
    """Include recursion, Unicode, duplicate labels, a missing reverse row and a dangling endpoint."""
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript("""
            ATTACH DATABASE ':memory:' AS preview;
            CREATE TABLE preview.nodes(ord INTEGER PRIMARY KEY, id TEXT, data TEXT);
            CREATE TABLE preview.edges(source INTEGER, target INTEGER, data TEXT);
            CREATE TABLE incoming_edges(source INTEGER, target INTEGER);
        """)
        for i in range(21):
            item = dict(label='.Straße()' if i % 2 else 'StraßeXYZ', file='', source_file='модуль%_.cs')
            db.execute('INSERT INTO preview.nodes VALUES(?,?,?)', (i, str(i), json.dumps(item)))
            db.execute('INSERT INTO preview.edges VALUES(?,?,?)',
                       (i if i < 17 else 0, i if i != 16 else 99, '{"relation":"calls"}'))
        db.execute('INSERT INTO incoming_edges VALUES(0,18)')
        yield db


def page(db, search, query, skip=0, *, token='a', snapshot='s'):
    """Use a cheap fixture with a realistic input estimate and force the warm-up separately."""
    return CallMap(query=query, offset=skip, explain=True).read(
        db, dict(snapshotId=snapshot, nodeCount=80000), search=search, identity=token)


def warm(db, search):
    """Two distinct misses qualify an expensive projection when prior scans have cost enough."""
    for q in ('cold', 'start'):
        assert page(db, search, q)['explain']['strategy'] == 'direct'
    search.direct_ms = 1000


def test_exact_endpoints_and_caching(preview):
    """Each complete page, including an empty one, must be identical before and after reuse."""
    search = CallSearch()
    warm(preview, search)
    for q, skip in [('STRASSE', 0), ('strasse', 6), ('МОДУЛЬ%_', 12), ('not-found', 0), ('()', 7)]:
        expected = page(preview, None, q, skip)
        expected.pop('explain')
        for strategy in ('compact', 'page-cache'):
            got = page(preview, search, q, skip)
            plan = got.pop('explain')
            assert plan['strategy'] == strategy
            assert got == expected
    assert search.rows == 18 and 0 < search.size <= search.budget
    prior = search.index
    assert page(preview, search, 'STRASSE', token='changed')['explain']['strategy'] == 'direct'
    with pytest.raises(sqlite3.ProgrammingError):
        prior.execute('select 1')
    assert page(preview, search, 'STRASSE', token='changed', snapshot='new')['explain']['strategy'] == 'direct'


def test_abort_is_never_cached_as_empty(preview):
    """A size overflow, a busy cache or a missing row must fall back to the direct query."""
    search = CallSearch(budget=1)
    warm(preview, search)
    result = page(preview, search, 'Straße')
    assert result['matches'] and result['explain']['decision'] == 'fallback' and search.index is None
    with search.lock:
        assert page(preview, search, 'Straße')['explain']['decision'] == 'busy'
    preview.execute('DELETE FROM preview.nodes WHERE ord=?', (result['matches'][0]['ord'],))
    fresh = page(preview, search, 'Straße')
    assert fresh['matches'] == page(preview, None, 'Straße')['matches']
    assert fresh['explain']['decision'] == 'fallback'

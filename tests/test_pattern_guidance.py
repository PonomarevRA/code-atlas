"""Task selection must be useful to agents without manufacturing performance evidence."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from atlas.code_patterns import PatternCatalog
from atlas.pattern_catalog_api import register_pattern_routes


@pytest.fixture(scope='module')
def catalogue():
    """Use the production catalogue without executing example code."""
    return PatternCatalog()


@pytest.mark.parametrize('task,expected', [
    ('параллельные MR', ['change-boundaries']),
    ('Параллельные ветки', ['change-boundaries']),
    ('parallel PRs', ['change-boundaries']),
    ('parallel MRs', ['change-boundaries']),
    ('worker pool при параллельных MR', ['change-boundaries', 'bounded-parallelism']),
    ('конфликты при MR', ['change-boundaries']),
    ('module boundaries', ['feature-module']),
    ('как разбить большой файл на модули', ['feature-module']),
    ('параллельная обработка', ['bounded-parallelism']),
    ('CPU-bound jobs', ['bounded-parallelism']),
    ('асинхронный ввод вывод', ['async-io']),
    ('буферизация потока', ['bounded-buffering']),
    ('backpressure при async I/O', ['bounded-buffering', 'async-io']),
    ('чистая функция', ['functional-core']),
    ('???', []),
    ('SQL MERGE', []),
    ('В первую очередь проверить память', []),
    ('no-such-topic-here', []),
])
def test_readable_task_routes(catalogue, task, expected):
    """Every candidate supports an exact, pinned follow-up and discloses a countercondition."""
    result = catalogue.recommend(task)
    assert [item['id'] for item in result['items']] == expected
    for item in result['items']:
        assert item['read']['tool'] == 'get_code_pattern'
        args = item['read']['arguments']
        record = catalogue.get(args['patternId'], args['version'], args['contentHash'], args['catalogVersion'])
        assert record['pattern']['summary'] == item['summary']
        assert item['whenNotToUse'] in record['pattern']['whenNotToUse']


@pytest.mark.parametrize('basis', ['none', 'user-requested', 'measured-hotspot'])
def test_allocation_requires_a_separate_basis(catalogue, basis):
    """Quoting a request in the task text alone cannot change the gate."""
    task = 'буферизация потока, zero-allocation, measured-hotspot'
    advice = catalogue.recommend(task, basis)
    assert advice['measureAllocationsFirst'] == (basis == 'none')
    expected = ['bounded-buffering'] if basis == 'none' else ['bounded-buffering', 'zero-allocation']
    assert [item['id'] for item in advice['items']] == expected
    assert advice['scoreImpact'] == 'none'
    assert not advice['measurementVerified']
    assert not catalogue.recommend('ускорить код', basis)['items']


def test_recommendation_is_local_and_bounded(catalogue):
    """Reject invalid inputs and avoid returning the caller's free-form text."""
    app = FastAPI()
    register_pattern_routes(app, catalogue)
    path = '/api/code-patterns/recommend'
    with TestClient(app) as client:
        for body in ({'task': 'x' * 501}, {'task': 'async', 'allocationBasis': True},
                     {'task': 'async', 'source': 'extra'}, {'task': 'async', 'allocationBasis': 'auto'}):
            assert client.post(path, json=body).status_code == 422
        assert client.post(path, json={'task': ' '}).status_code == 400
        response = client.post(path, json={'task': 'снизить аллокации в цикле fixture-marker'})
        assert response.json()['measureAllocationsFirst'] and not response.json()['items']
        assert 'fixture-marker' not in response.text

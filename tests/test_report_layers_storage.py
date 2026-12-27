"""Check durable snapshots independently of the availability of vendor binaries."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from atlas.report_layers.storage import Layers
from atlas.store import StoreError


def make_layers(tmp_path, char='a'):
    """Simulate one existing, published snapshot."""
    layers = Layers(tmp_path, 'sample', char * 32)
    layers.path.parent.mkdir(parents=True)
    return layers


def report(size=4):
    """Create distinct entries even when a producer repeats the same warning."""
    items = [{'id': str(i), 'file': f'{i%2}.cs', 'message': 'm'*500} for i in range(size)]
    return {'format': 'sarif', 'digest': 'a'*64, 'metadata': {}, 'findings': items, 'edges': []}


def test_isolated_pages_repeated_import_and_remove(tmp_path):
    """Verify filtering, explicit removal, independent snapshots and repeated mappings."""
    layers, other = make_layers(tmp_path), make_layers(tmp_path, 'b')
    assert layers.catalog() == [] and not layers.path.exists()
    data = report()
    key = layers.save(data, '')['reportId']
    assert layers.save(data, '')['reused']
    assert layers.save(data, '/src')['reportId'] != key
    assert other.catalog() == []
    with pytest.raises(StoreError):
        other.detail(key, '2')
    first = layers.page(key, 0, 1, '0.cs')
    assert first['nextOffset'] == 1 and len(first['items'][0]['message']) == 320
    assert layers.page(key, 1, 1, '0.cs')['items'][0]['id'] == '2'
    assert layers.detail(key, '2')['item'] == data['findings'][2]
    layers.remove(key)
    assert len(layers.catalog()) == 1
    with pytest.raises(StoreError):
        layers.page(key, 0, 1)


def test_atomic_writes(tmp_path):
    """Test rollback and concurrent idempotence on one snapshot."""
    layers = make_layers(tmp_path)
    duplicate = report()
    duplicate['findings'][2]['id'] = '1'
    with pytest.raises(StoreError):
        layers.save(duplicate, '')
    assert not layers.catalog()
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: layers.save(report(), ''), range(3)))
    assert sum(not r['reused'] for r in results) == 1
    assert layers.catalog()[0]['count'] == 4


def test_symlink_rejected(tmp_path):
    """A database symlink must never redirect writes outside managed storage."""
    layers = make_layers(tmp_path)
    target = tmp_path / 'elsewhere'
    target.write_text('unchanged')
    layers.path.symlink_to(target)
    with pytest.raises(StoreError):
        layers.save(report(), '')
    assert target.read_text() == 'unchanged'

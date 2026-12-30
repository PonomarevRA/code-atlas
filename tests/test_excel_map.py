"""Exercise the Excel opt-in from the project API to persisted, directed map queries."""

import json
import os
import time
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import Workbook
import pytest

from atlas import excel_map
from atlas.server import create_app


def make_book(path, formula="=SUM('Input data'!$A$1:A2)"):
    """Use a private literal and a downstream formula to distinguish values from addresses."""
    book = Workbook()
    data = book.active
    data.title = 'Input data'
    data['A1'] = 45
    data['A2'] = 50
    data['B1'] = 'PRIVATE_LITERAL_NOT_FOR_MAP'
    totals = book.create_sheet('Итог')
    totals['C5'] = formula
    totals['D5'] = '=C5*2'
    book.save(path)
    book.close()


def remove_sheet_part(path):
    """Simulate an interrupted save with a readable workbook pointing at a missing sheet."""
    with ZipFile(path) as original:
        parts = {name: original.read(name) for name in original.namelist() if name != 'xl/worksheets/sheet1.xml'}
    with ZipFile(path, 'w') as damaged:
        for name, part in parts.items():
            damaged.writestr(name, part)


def test_sheet_identity_is_exact_in_project(tmp_path):
    """Keep Excel links distinct even for two valid names with the same casefold."""
    book = Workbook()
    book.active.title = 'Straße'
    book.active['A1'] = 1
    book.active['B1'] = '=A1'
    book.create_sheet('STRASSE')['A1'] = 2
    book.save(tmp_path / 'book.xlsx')
    inventory = {'files': ['book.xlsx'], 'truncated': False}
    graph = excel_map.workbook_graph(inventory)
    excel_map.add_workbooks(graph, tmp_path, inventory)
    labels = {node['id']: node['label'] for node in graph['nodes']}
    assert 'STRASSE!A1' in labels.values()
    dependencies = [edge for edge in graph['edges'] if edge['relation'] == 'formula_reference']
    assert [(labels[e['source']], labels[e['target']]) for e in dependencies] == [('Straße!B1', 'Straße!A1')]


def finish(client, response, status='completed'):
    """Wait for this particular job to reach a terminal state."""
    assert response.status_code == 202, response.text
    job = response.json()['job']
    deadline = time.monotonic() + 45
    while job['status'] in ('queued', 'running') and time.monotonic() < deadline:
        time.sleep(.05)
        job = client.get('/api/jobs/' + job['id']).json()
    assert job['status'] == status, job.get('error') or job['status']
    return job


def test_excel_only_snapshot_and_rebuild(tmp_path, monkeypatch):
    """Test persisted preference, stable IDs, direction, no value leaks and safe failure."""
    root = tmp_path / 'books'
    root.mkdir()
    path = root / 'report.xlsx'
    make_book(path)
    (root / 'values.in').write_text('unrelated workbook data')
    (root / 'key.asc').write_text('-----BEGIN PGP PRIVATE KEY BLOCK-----')
    (root / '~$report.xlsx').write_bytes(b'owner')
    monkeypatch.setenv('ATLAS_CODE_TREE_BIN', str(tmp_path / 'unavailable'))
    state = tmp_path / 'state'
    with TestClient(create_app(data_dir=state), base_url='http://127.0.0.1:8765') as client:
        payload = {'path': str(root), 'includeExcel': 'false'}
        assert client.post('/api/projects', json=payload).status_code == 422
        payload['includeExcel'] = True
        job = finish(client, client.post('/api/projects', json=payload))
        base = '/api/projects/' + job['projectId']
        graph = client.get(base + '/graph').json()
        assert 'PRIVATE_LITERAL_NOT_FOR_MAP' not in json.dumps(graph)
        assert graph['metadata']['excel']['files'] == 1
        assert graph['metadata']['excel']['dependencies'] == 3
        assert not graph['metadata']['excel']['evaluated']
        nodes = {node['label']: node for node in graph['nodes']}
        cell = nodes['Итог!C5']
        assert cell['excel']['formula'] == "=SUM('Input data'!$A$1:A2)"
        targets = {edge['target'] for edge in graph['edges'] if edge['source'] == cell['id']}
        assert targets == {nodes["'Input data'!A1"]['id'], nodes["'Input data'!A2"]['id']}
        ordinal = graph['nodes'].index(cell)
        scope = {'snapshotId': job['id']}
        detail = client.post(base + '/graph-node', json={**scope, 'nodeId': cell['id']})
        assert detail.json()['node']['excel'] == cell['excel']
        result = client.get(base + '/map-key-neighbors', params={**scope, 'ordinal': ordinal}).json()
        assert result['node']['excel'] == cell['excel']
        assert all('excel' not in peer['node'] for peer in result['neighbors'])
        for direction, count in [('incoming', 1), ('outgoing', 2)]:
            params = dict(**scope, dependencyRoot=ordinal, dependencyDirection=direction)
            assert client.get(base + '/map-key-pattern', params=params).json()['dependencyCount'] == count
        path.unlink()
        assert client.get(base + '/map-key-neighbors', params={**scope, 'ordinal': ordinal}).json() == result
    with TestClient(create_app(data_dir=state), base_url='http://127.0.0.1:8765') as client:
        make_book(path, "='Input data'!A1")
        second = finish(client, client.post(base + '/rebuild', json={}))
        revised = client.get(base + '/graph').json()
        assert revised['metadata']['excel']['dependencies'] == 2
        assert any(row['id'] == cell['id'] for row in revised['nodes'])
        assert client.get(base + '/map-key-layout', params=scope).status_code == 409
        remove_sheet_part(path)
        finish(client, client.post(base + '/rebuild', json={}), 'failed')
        retained = client.get(base + '/graph').json()
        assert retained['metadata']['snapshotId'] == second['id']
        assert retained['nodes'] == revised['nodes']
        assert retained['edges'] == revised['edges']
        path.write_bytes(b'not a workbook')
        finish(client, client.post(base + '/rebuild', json={}), 'failed')
        assert client.get(base + '/graph').json()['metadata']['snapshotId'] == second['id']


def test_mixed_project_toggle(tmp_path, monkeypatch):
    """The opt-in is reversible. Reusing a code snapshot must not keep old workbook rows."""
    root = tmp_path / 'mixed'
    root.mkdir()
    (root / 'calc.py').write_text('def total(): return 10\n')
    make_book(root / 'book.xlsx')
    make_book(root / 'incomplete.xlsx')
    remove_sheet_part(root / 'incomplete.xlsx')
    (root / 'bad.xlsx').write_bytes(b'secret invalid data')
    if not os.environ.get('ATLAS_CODE_TREE_BIN'):
        def code_graph(*args, **kwargs):
            """Stub only native extraction when the companion executable is absent."""
            return {'metadata': {'provider': 'Code Tree', 'sourceFileHashes': {}, 'rawGraphPath': None,
                                 'analysisDiagnostics': {'analysisStatus': 'complete'}},
                    'nodes': [{'kind': 'file', 'id': 'py', 'label': 'calc.py', 'file': 'calc.py'}], 'edges': []}

        monkeypatch.setattr('atlas.store.build_graph', code_graph)
    with TestClient(create_app(data_dir=tmp_path / 'state'), base_url='http://127.0.0.1:8765') as client:
        for choice in (None, True, False):
            payload = {'path': str(root)}
            if choice is not None:
                payload['includeExcel'] = choice
            job = finish(client, client.post('/api/projects', json=payload))
            graph = client.get('/api/projects/' + job['projectId'] + '/graph').json()
            assert any(node.get('file') == 'calc.py' for node in graph['nodes'])
            assert any(node.get('file') == 'book.xlsx' for node in graph['nodes']) == bool(choice)
            if choice:
                assert graph['metadata']['excel']['failed'] == 2
                assert graph['metadata']['excel']['processed'] == 1
                assert not any(node.get('file') == 'incomplete.xlsx' for node in graph['nodes'])
                assert job['analysisStatus'] == 'partial'
                assert 'secret invalid data' not in json.dumps(graph)
            else:
                assert 'excel' not in graph['metadata']


def test_workbook_paths_and_budget(tmp_path, monkeypatch):
    """Reject escaping entries and do not dereference even a workbook inside a linked parent."""
    root = tmp_path / 'root'
    root.mkdir()
    make_book(tmp_path / 'private.xlsx')
    (root / 'link').symlink_to(tmp_path, target_is_directory=True)
    graph = {'nodes': [], 'edges': [], 'metadata': {'provider': 'Code Tree', 'analysisDiagnostics': {}}}
    with pytest.raises(ValueError, match='inventory'):
        excel_map.add_workbooks(graph, root, {'files': ['../private.xlsx']})
    monkeypatch.setattr(excel_map, '_MAX_BOOKS', 1)
    excel_map.add_workbooks(graph, root, {'files': ['link/private.xlsx', 'next.xlsx']})
    assert not graph['nodes']
    assert graph['metadata']['excel']['failed'] == 1
    assert graph['metadata']['excel']['skipped'] == 1

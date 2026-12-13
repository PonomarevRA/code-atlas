"""Static file-local function search before a checkout snapshot exists."""
from hashlib import sha256

import pytest

from atlas.build_progress import BuildProgress, inventory_outline
from test_checkout_file_search import running_checkout


@pytest.mark.parametrize('path, language, content, query, expected, params', [
    ('entry.sh', 'bash', '# profile_virt() {}\nprofile_virt() { echo ok; }\nprofile_virt\n',
     'PROFILE_virt', 'profile_virt', ''),
    ('entry.c', 'c', 'int copy_namespaces(int);\nint copy_namespaces(int flags) { return flags; }\n',
     'copy_namespaces', 'copy_namespaces', '(int flags)'),
    ('entry.c', 'c', '// factory()\nint (*factory(int kind))(double) { return 0; }\n',
     'factory', 'factory', '(int kind)'),
    ('entry.c', 'c', '\nint (/* note */ run)(int x) { return x; }\n',
     'run', 'run', '(int x)'),
    ('entry.c', 'c', '\nint (/* note */ *factory(int x))(double) { return 0; }\n',
     'factory', 'factory', '(int x)'),
])
def test_file_search_finds_definitions_only(running_checkout, path, language, content, query, expected, params):
    """Only callable definitions have positions. No graph, health or execution evidence is implied."""
    client, _, _, source, sid = running_checkout
    content = content.encode('utf-8')
    source.with_name(path).write_bytes(content)
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': path, 'query': query})
    assert response.status_code == 200
    data = response.json()
    assert data['language'] == language
    assert data['sourceHash'] == sha256(content).hexdigest()
    assert data['coverage']['status'] == 'complete'
    assert data['coverage']['declarationKinds'] == ['callable']
    assert data['total'] == 1
    assert data['declarations'] == [{'name': expected, 'kind': 'callable', 'line': 2, 'endLine': 2,
                                     'owner': '', 'parameterList': params, 'textTruncated': False}]


def test_shell_search_does_not_run_script(running_checkout, tmp_path):
    """An inert file must not run even commands written before the requested function."""
    client, _, _, source, sid = running_checkout
    marker = tmp_path / 'executed'
    source.with_name('run.sh').write_text(f'touch "{marker}"\nstart() {{ :; }}\n')
    response = client.post(f'/api/checkout-sessions/{sid}/file-search', json={'path': 'run.sh'})
    assert response.status_code == 200
    assert response.json()['declarations'][0]['name'] == 'start'
    assert not marker.exists()


def test_inventory_advertises_function_search_during_build():
    """Shell and C support file-local lookup even without an enabled preview mod."""
    progress = BuildProgress('system')
    progress.outline = inventory_outline({'files': ['kernel/a.c', 'kernel/b.c', 'setup.sh', 'info.txt']})
    assert progress.outline['sourceCandidates'] == 3
    assert progress.snapshot()['earlySearch'] == {
        'c': {'fileSearch': True, 'preview': 'file-only', 'candidates': 2},
        'bash': {'fileSearch': True, 'preview': 'file-only', 'candidates': 1},
    }

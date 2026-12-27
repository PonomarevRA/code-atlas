"""Verify bounded coupling, commit evidence and scope against a local Git fixture."""

from subprocess import run

from atlas.report_layers.history import commits, rank
from test_report_layers_api import BASE, SNAP, Published, client_for


def git(root, *args):
    """Run Git without requiring user identity, credentials or external hooks."""
    return run(['git', '-C', str(root), '-c', 'core.hooksPath=/dev/null',
                '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                '-c', 'commit.gpgsign=false', *args], capture_output=True, check=True).stdout


def test_git_window_and_project_scope(tmp_path):
    """Keep bulk commits, unrelated files and sibling projects out of the result."""
    store = Published(tmp_path)
    git(tmp_path, 'init', '-q')
    root = store.root
    peer = 'с пробелом.py'
    store.graph['nodes'].append({'id':'two', 'kind':'file', 'file':peer})
    for i in range(3):
        for name in (peer, 'sample.py', 'not-mapped.py'):
            (root/name).write_text(str(i))
        (tmp_path/'outside').write_text(str(i))
        if i == 0:
            for j in range(32):
                (root/f'bulk-{j}').write_text('bulk')
        git(tmp_path, 'add', '.')
        git(tmp_path, 'commit', '-qm', str(i))
    head = git(root, 'rev-parse', 'HEAD').decode().strip()
    history = list(commits(root, head, 10))
    assert len(history) == 3 and history[-1][1] is None
    assert history[0][1] == {'sample.py',peer,'not-mapped.py'}
    with client_for(store) as client:
        query = {'snapshotId':SNAP, 'file':'sample.py'}
        result = client.post(BASE+'history', json=query).json()
        assert result['head'] == head and result['skipped'] == 1
        assert len(result['items']) == 1
        row = result['items'][0]
        assert row['nodeId'] == 'two' and row['file'] == peer and row['shared'] == 2
        assert row['examples'][0] == head and row['score'] == 1
        assert client.post(BASE+'history', json={**query, 'commits':1}).json()['items'] == []
        assert client.post(BASE+'history', json={**query, 'file':'../outside'}).status_code == 422
        assert client.post(BASE+'history', json={**query, 'file':'not-mapped.py'}).status_code == 404
        assert client.post(BASE+'history', json={**query, 'snapshotId':'f'*32}).status_code == 409


def test_hub_does_not_outrank_pair():
    """A frequent file with weak overlap must not drown out a stable pair."""
    history = [('a', {'a','b','hub'}),('b',{'hub','a','b'}),('c',{'a','hub','single'})]
    history.extend((str(i), {'hub'}) for i in range(20))
    result = rank(history,'a')
    assert [item['file'] for item in result['items']] == ['b', 'hub']
    assert result['touches'] == 3 and result['items'][0]['score'] == 0.6667


def test_non_git_map_is_readable(tmp_path):
    """The history feature remains optional on a plain source directory."""
    with client_for(Published(tmp_path)) as client:
        response = client.post(BASE+'history', json={'snapshotId':SNAP,'file':'sample.py'})
        assert response.status_code == 422 and 'Git' in response.json()['error']
        assert client.post(BASE+'catalog', json={'snapshotId':SNAP}).status_code == 200

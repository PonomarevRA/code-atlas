"""Atlas answers against the requested snapshot even for maps published by the old provider."""
import json

from fastapi.testclient import TestClient
import pytest

from atlas import server
from test_grouping_cache import legacy_store


@pytest.mark.parametrize('operation,body,tool', [
    ('describe', {'nodeId': 'first'}, 'get_neighbors'),
    ('query', {'question': 'First'}, 'search_nodes'),
])
def test_mcp_checks_canonical_snapshot(tmp_path, operation, body, tool):
    """Missing and stale tokens are rejected. Reading the Atlas graph needs no raw provider."""
    state, project_id, snapshot, _ = legacy_store(tmp_path)
    state.close()
    with TestClient(server.create_app(tmp_path / 'state'), base_url='http://127.0.0.1:8765') as client:
        url = f'/api/projects/{project_id}/{operation}'
        assert client.post(url, json=body).status_code == 422
        assert client.post(url, json={**body, 'snapshotId': 'stale'}).status_code == 409
        result = client.post(url, json={**body, 'snapshotId': snapshot.parent.name})
        assert result.status_code == 200, result.text
        assert result.json()['snapshotId'] == snapshot.parent.name
        assert result.json()['tools'] == [tool]
        assert 'First' in json.dumps(json.loads(result.json()['text']))


def test_mcp_rejects_publication_during_a_read(tmp_path, monkeypatch):
    """An intervening publication invalidates the entire response, including a completed lookup."""
    state, project_id, snapshot, _ = legacy_store(tmp_path)
    state.close()
    app = server.create_app(tmp_path / 'state')
    store = app.state.store
    search = store.search_project_nodes

    def publish_after_read(*args, **kwargs):
        """Publish an unrelated generation immediately before the final pin check."""
        answer = search(*args, **kwargs)
        updated = snapshot.parent.parent / 'next' / snapshot.name
        updated.parent.mkdir()
        updated.write_text(snapshot.read_text())
        with store.lock:
            store.projects[project_id]['_graph'] = str(updated)
        return answer

    monkeypatch.setattr(store, 'search_project_nodes', publish_after_read)
    with TestClient(app, base_url='http://127.0.0.1:8765') as client:
        payload = {'question': 'First', 'snapshotId': snapshot.parent.name}
        result = client.post(f'/api/projects/{project_id}/query', json=payload)
        assert result.status_code == 409 and 'text' not in result.json()

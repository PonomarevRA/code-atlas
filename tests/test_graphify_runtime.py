"""The vendor runtime is replaceable without importing Atlas into that environment."""
import asyncio
import pytest
import json
from pathlib import Path
import subprocess
import sys
from tools.graphify_comparison.runtime import GraphifyRuntime, command
from comparison_provider import build_graph
from comparison_provider import describe_node
from atlas.server import create_app
from fastapi.testclient import TestClient
from conftest import source_snapshot


def test_external_runtime_extracts_and_serves_without_importing_atlas(source_project,tmp_path):
    pytest.importorskip('graphify')
    executable=str(Path(sys.executable).absolute())
    check=subprocess.run([executable,'-I','-c','import importlib.util; print(importlib.util.find_spec("atlas"))'],capture_output=True,text=True,check=True)
    assert check.stdout.strip()=='None'
    runtime=GraphifyRuntime(tmp_path/'settings');info=runtime.set(executable)
    assert info['mode']=='external' and info['available']
    before=source_snapshot(source_project)
    with runtime.activate():
        selected=command('graphify',['extract']);assert selected[:2]==[executable,'-I']
        graph=build_graph(source_project,tmp_path/'graphs')
        node=next(n for n in graph['nodes'] if 'normalize' in n['label'].lower())
        result=asyncio.run(describe_node(Path(graph['metadata']['rawGraphPath']),node['id']))
    assert graph['metadata']['integration']['mode']=='external'
    assert result['provider']=='Graphify MCP'
    assert source_snapshot(source_project)==before
    assert runtime.set(None)['mode']=='embedded'


def test_runtime_validation_failure_does_not_replace_last_working_choice(tmp_path):
    pytest.importorskip('graphify')
    runtime=GraphifyRuntime(tmp_path)
    runtime.set(str(Path(sys.executable).absolute()));before=runtime.path.read_bytes()
    with pytest.raises(ValueError): runtime.set('relative/python')
    assert runtime.path.read_bytes()==before


def test_retired_runtime_routes_do_not_expose_interpreter_selection(tmp_path):
    """The production server only accepts its own native provider."""
    with TestClient(create_app(tmp_path), base_url='http://127.0.0.1') as client:
        assert client.get('/api/integrations/graphify').status_code == 404
        assert client.post('/api/integrations/graphify/runtime', json={'python': '/bad'}).status_code in (404, 405)
        assert client.get('/api/health').json()['graphProvider'] == 'code-tree'

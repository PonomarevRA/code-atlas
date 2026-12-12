"""Resolve only approved Roslyn installations and verify the bulk process boundary."""
import json
from pathlib import Path
import runpy

import pytest

from atlas import roslyn_engine as engine
from atlas.mod_store import ModStore
from atlas.semantic_process import ProcessResult, SemanticProcessError

_ROOT = Path(__file__).resolve().parent
_COMMAND = [str(_ROOT / 'dotnet'), str(_ROOT / 'Atlas.dll'), '--roslyn', str(_ROOT / 'bincore'), '--bulk']
_FILE = {'path': 'A.cs', 'text': 'class A {}'}
_EMPTY = dict(path='A.cs', ok=True, reason='', nodes=[], edges=[], calls=[])
_INVENTORY = {'files': ['A.cs'], 'truncated': False}


def _settings(root, **paths):
    """Write a host settings fixture without changing global analyzer preferences."""
    settings = {'version': 1, 'mods': {'semantic-csharp': {k: str(v) for k, v in paths.items()}}}
    (root / 'semantic-engine-settings.json').write_text(json.dumps(settings))


def _installation(root):
    """Arrange two stable compiler versions and an unsupported preview, without executing any of them."""
    host = root / 'dotnet'
    host.write_bytes(b'host')
    host.chmod(0o700)
    bridge = root / 'Atlas.dll'
    bridge.write_bytes(b'worker')
    bridge.with_suffix('.runtimeconfig.json').write_bytes(b'config')
    for version in ('8.0.406', '10.0.102', '11.0.100-preview'):
        compiler = root / 'sdk' / version / 'Roslyn/bincore'
        compiler.mkdir(parents=True)
        for assembly in engine._ASSEMBLIES:
            (compiler / assembly).write_bytes(b'compiler')
    _settings(root, dotnetPath=host, workerPath=bridge)
    return host, bridge


def test_fingerprint_tracks_only_selected_engine_and_content(tmp_path):
    """A changed bridge or compiler must invalidate reuse even under the same absolute path."""
    host, bridge = _installation(tmp_path)
    mods = ModStore(tmp_path)
    command, key = engine.resolve_engine(mods, tmp_path, _INVENTORY)
    compiler = tmp_path / 'sdk/10.0.102/Roslyn/bincore'
    assert command == [str(host), str(bridge), '--roslyn', str(compiler.resolve()), '--bulk']
    assert len(key) == 64
    assert engine.resolve_engine(mods, tmp_path, {'files': ['B.cs']}) == (command, key)
    seen = {key}
    for path in (bridge, bridge.with_suffix('.runtimeconfig.json'), compiler / engine._ASSEMBLIES[1]):
        path.write_bytes(b'updated')
        command, key = engine.resolve_engine(mods, tmp_path, _INVENTORY)
        assert command and key not in seen
        seen.add(key)
    _settings(tmp_path, dotnetPath=host, workerPath=bridge, sdkPath=tmp_path / 'sdk/8.0.406')
    command, key = engine.resolve_engine(mods, tmp_path, _INVENTORY)
    assert '8.0.406' in command[3] and key not in seen


def test_explicit_failure_or_disabled_mod_never_selects_another_engine(tmp_path):
    """Broken explicit preferences never silently fall back to another installation."""
    host, bridge = _installation(tmp_path)
    mods = ModStore(tmp_path)
    paths = dict(dotnetPath=host, workerPath=bridge)
    for field in ('dotnetPath', 'workerPath', 'sdkPath'):
        _settings(tmp_path, **{**paths, field: tmp_path / 'absent'})
        assert engine.resolve_engine(mods, tmp_path, _INVENTORY)[0] == []
    _settings(tmp_path, dotnetPath='relative')
    assert engine.resolve_engine(mods, tmp_path, _INVENTORY)[0] == []
    _settings(tmp_path, **paths)
    mods.enable('semantic-csharp', None, False)
    assert engine.resolve_engine(mods, tmp_path, _INVENTORY) == ([], 'roslyn-inactive')


def test_input_limits_and_empty_and_failed_variants(monkeypatch):
    """Permit target variants, keep isolated errors, and reject oversized JSON before launching."""
    replies = [_EMPTY, dict(_EMPTY, ok=False, reason='invalid-define')]
    files = [_FILE, dict(_FILE, cohort='other')]

    def respond(command, **options):
        """Check the wire contract including the process working directory and budgets."""
        assert command == _COMMAND
        assert options['cwd'] == _ROOT
        assert json.loads(options['input_bytes']) == {'files': files, 'bind': False}
        assert options['max_output_bytes'] == 32 * 1024 * 1024
        return ProcessResult(0, json.dumps({'protocol': engine._PROTOCOL, 'files': replies}).encode(), b'')

    monkeypatch.setattr(engine, 'run_bounded', respond)
    assert engine.invoke(_COMMAND, files, False) == replies
    with pytest.raises(ValueError, match='roslyn-invalid-command'):
        engine.invoke(['./dotnet', *_COMMAND[1:]], files, False)
    for invalid in ([], [_FILE, _FILE], [dict(_FILE, path='../A.cs')], [dict(_FILE, text='x' * 4194304)]):
        with pytest.raises(ValueError):
            engine.invoke(_COMMAND, invalid, False)


@pytest.mark.parametrize('reply', [
    {'protocol': 'old', 'files': [_EMPTY]},
    {'protocol': engine._PROTOCOL, 'files': []},
    {'protocol': engine._PROTOCOL, 'files': [dict(_EMPTY, path='B.cs')]},
    {'protocol': engine._PROTOCOL, 'files': [dict(_EMPTY, nodes=[{}])]},
    {'protocol': engine._PROTOCOL, 'files': [dict(_EMPTY, ok=False)]},
])
def test_bad_replies_never_reach_projection(monkeypatch, reply):
    """A partial, misordered, or incompatible protocol cannot supply graph facts."""
    output = ProcessResult(0, json.dumps(reply).encode(), b'')
    monkeypatch.setattr(engine, 'run_bounded', lambda *args, **kwargs: output)
    with pytest.raises(ValueError):
        engine.invoke(_COMMAND, [_FILE], True)


def test_old_bridge_failure_is_safe(monkeypatch):
    """Unknown worker flags surface a stable reason without disclosing source or host paths."""
    output = ProcessResult(2, b'', b'private details')
    monkeypatch.setattr(engine, 'run_bounded', lambda *args, **kwargs: output)
    with pytest.raises(SemanticProcessError, match='^roslyn-worker-failed$'):
        engine.invoke(_COMMAND, [_FILE], True)


def test_real_automatic_compiler_with_current_bridge(tmp_path):
    """Run the current worker using the newest stable SDK, with one intentionally invalid variant."""
    dotnet = engine._dotnet({})
    if not dotnet:
        pytest.skip('dotnet unavailable')
    root = dotnet.resolve().parent
    sdks = sorted((root / 'sdk').glob('8.*/Roslyn/bincore'))
    if not sdks or not list((root / 'packs/Microsoft.NETCore.App.Ref').glob('8.*/ref/net8.0')):
        pytest.skip('SDK 8 and reference assemblies required to build the host bridge')
    script = Path(__file__).parents[1] / 'resources/semantic-csharp/build_worker.py'
    bridge = runpy.run_path(str(script))['build_worker'](dotnet, sdks[-1].parents[1], tmp_path)
    _settings(tmp_path, workerPath=bridge)
    command, key = engine.resolve_engine(ModStore(tmp_path), tmp_path, _INVENTORY)
    assert command and len(key) == 64
    files = [dict(_FILE, text='class A { int Run() => B.Work(); }'),
             {'path': 'B.cs', 'text': 'class B { public static int Work() => 3; }'},
             dict(_FILE, path='Invalid.cs', defines=['-invalid-'])]
    first, second, failed = engine.invoke(command, files, True)
    method = next(node for node in second['nodes'] if node['name'] == 'Work')
    assert first['calls'][0]['target'] == method['id']
    assert failed['ok'] is False and failed['reason'] == 'invalid-define'

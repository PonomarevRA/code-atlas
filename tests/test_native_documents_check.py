"""Standalone acceptance fixture выполняет настоящий импорт каждого базового формата."""
import pytest
from types import SimpleNamespace
from pathlib import Path
from importlib.machinery import EXTENSION_SUFFIXES

from atlas.native_documents_check import check_native_documents, _native_modules, NATIVE_MODULES


def test_native_check_requires_compiled_modules_for_release():
    """Source-mode PASS не должен подменять проверку native release."""
    with pytest.raises(RuntimeError, match='manifest'):
        check_native_documents()


def test_check_fixtures_extract_all_formats_without_user_data():
    """Восемь fixtures проходят worker и чтение индекса, включая статический листинг."""
    result = check_native_documents(require_compiled=False)
    assert result['status'] == 'PASS'
    assert result['documentCount'] == 8
    assert set(result['formats']) == {'guide.md', 'values.yaml', 'events.jsonl', 'guide.docx', 'data.xlsx', 'slides.pptx', 'guide.pdf', 'native.objdump'}
    assert set(result['checkedContent']) == set(result['formats'])


def test_incomplete_or_external_native_artifacts_cannot_pass_release(tmp_path, monkeypatch):
    """Частичный manifest и подмена DLL вне бандла не считаются standalone release."""
    import atlas.native_documents_check as checks
    entries = []
    origins = {}
    for name in sorted(NATIVE_MODULES):
        filename = Path('atlas/documents') / (name + EXTENSION_SUFFIXES[0])
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'fixture-native-artifact')
        module = 'atlas.documents.' + name
        origins[module] = str(path)
        entries.append({'module': module, 'file': str(filename)})
    monkeypatch.setattr(checks.util, 'find_spec', lambda name: SimpleNamespace(origin=origins[name]))
    assert {'provider_disassembly', 'xlsx_formulas', 'xlsx_references'} <= NATIVE_MODULES
    assert len(_native_modules({'schemaVersion': 1, 'extensions': entries}, tmp_path)) == len(NATIVE_MODULES)
    with pytest.raises(RuntimeError, match='Incomplete'):
        _native_modules({'schemaVersion': 1, 'extensions': entries[:1]}, tmp_path)
    with pytest.raises(RuntimeError, match='Incomplete'):
        _native_modules({'schemaVersion': 1, 'extensions': entries + [{'module': 'atlas.documents.unknown'}]}, tmp_path)
    origins[entries[0]['module']] = str(tmp_path.parent / ('external' + EXTENSION_SUFFIXES[0]))
    with pytest.raises(RuntimeError, match='bundled'):
        _native_modules({'schemaVersion': 1, 'extensions': entries}, tmp_path)


def test_disassembly_content_check_rejects_a_root_or_functions_without_references():
    """Search hits alone cannot qualify native parsing and literal reference preservation."""
    from atlas.native_documents_check import _check_captured_content
    store = SimpleNamespace(search=lambda *args, **kwargs: {'items': [{'text': 'native_worker'}]},
                            graph=lambda *args, **kwargs: {'nodes': [], 'edges': []})
    snapshot = {'snapshotId': 'fixture', 'documents': [{'path': 'native.objdump',
                'documentId': 'listing', 'coverage': {'status': 'partial'}}]}
    with pytest.raises(RuntimeError, match='functions or instructions'):
        _check_captured_content(store, snapshot)
    store.graph = lambda *args, **kwargs: {'nodes': [
        {'label': 'native_entry', 'attributes': {'disassemblyKind': 'function'}},
        {'label': 'native_worker', 'attributes': {'disassemblyKind': 'function'}},
        {'label': 'callq', 'attributes': {'disassemblyKind': 'instruction'}}], 'edges': []}
    with pytest.raises(RuntimeError, match='literal direct call'):
        _check_captured_content(store, snapshot)

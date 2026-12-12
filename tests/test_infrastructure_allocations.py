"""Directory freshness and retained graph lifetime at infrastructure cache boundaries."""
import gc
from collections import OrderedDict
from pathlib import Path
from weakref import ref

import pytest

from atlas.infrastructure import index as module


class Graph(dict):
    """Weak-referenceable graph tracks ownership without altering JSON contents."""


@pytest.fixture(autouse=True)
def isolated_directory_cache(monkeypatch):
    """Keep each test's LRU and name counter paired, restoring existing cache state together."""
    monkeypatch.setattr(module, '_DIRECTORIES', OrderedDict())
    monkeypatch.setattr(module, '_DIRECTORY_NAME_COUNT', 0)


def test_streamed_config_discovery_matches_glob_and_refreshes_directory_changes(tmp_path):
    (tmp_path/'sample.py').write_text('pass\n')
    (tmp_path/'appsettings.json').write_text('{}')
    (tmp_path/'appsettings.Dev.json').write_text('{}')
    (tmp_path/'Appsettings.Other.json').write_text('{}')
    (tmp_path/'appsettings-directory.json').mkdir()
    graph = {'nodes': [{'file':'sample.py'}]}
    expected = sorted(['sample.py', *[p.name for p in tmp_path.glob('appsettings*.json') if p.is_file()]])
    assert module._candidates(tmp_path, graph) == expected
    (tmp_path/'appsettings.New.json').write_text('{}')
    assert 'appsettings.New.json' in module._candidates(tmp_path, graph)
    (tmp_path/'appsettings.New.json').unlink()
    assert 'appsettings.New.json' not in module._candidates(tmp_path, graph)


def test_cached_directory_names_keep_source_file_stamps_fresh(tmp_path, monkeypatch):
    (tmp_path/'sample.py').write_text('pass\n')
    config = tmp_path/'appsettings.json'; config.write_text('{}')
    graph = {'nodes': [{'file':'sample.py'}]}
    first = module.infrastructure_index(tmp_path, graph, 'fresh-config')
    original = module.os.scandir
    def unexpected_scan(directory):
        raise AssertionError('unchanged directory should reuse only its filename inventory')
    monkeypatch.setattr(module.os, 'scandir', unexpected_scan)
    assert module.infrastructure_index(tmp_path, graph, 'fresh-config') is first
    config.write_text('{"Database":{"ConnectionString":"Host=local;Database=test"}}')
    second = module.infrastructure_index(tmp_path, graph, 'fresh-config')
    assert second is not first
    monkeypatch.setattr(module.os, 'scandir', original)


def test_symlink_containment_and_cached_target_type_are_rechecked(tmp_path):
    (tmp_path/'sample.py').write_text('pass\n')
    inside = tmp_path/'other'; inside.mkdir()
    target = inside/'target.json'; target.write_text('{}')
    link = tmp_path/'appsettings.link.json'; link.symlink_to(target)
    graph = {'nodes':[{'file':'sample.py'}]}
    assert link.name in module._candidates(tmp_path, graph)
    target.unlink()
    assert link.name not in module._candidates(tmp_path, graph)
    outside = tmp_path.parent/'outside-config.json'; outside.write_text('{}')
    link.unlink(); link.symlink_to(outside)
    assert link.name not in module._candidates(tmp_path, graph)


def test_failed_scan_is_not_cached_and_cache_bounds_do_not_drop_names(tmp_path, monkeypatch):
    module._DIRECTORIES.clear()
    monkeypatch.setattr(module, '_DIRECTORY_NAME_COUNT', 0)
    monkeypatch.setattr(module, 'MAX_DIRECTORY_CACHE', 2)
    monkeypatch.setattr(module, 'MAX_DIRECTORY_NAMES', 2)
    for i in range(3):
        directory=tmp_path/str(i); directory.mkdir()
        (directory/'sample.py').write_text('pass')
        module._candidates(tmp_path, {'nodes':[{'file':str(i)+'/sample.py'}]})
    assert len(module._DIRECTORIES) == 2
    original = module.os.scandir
    def fail(directory):
        raise PermissionError('expected denied directory')
    monkeypatch.setattr(module.os, 'scandir', fail)
    directory=tmp_path/'denied'; directory.mkdir()
    with pytest.raises(PermissionError): list(module._configuration_names(directory))
    assert str(directory) not in module._DIRECTORIES
    monkeypatch.setattr(module.os, 'scandir', original)
    for name in ['appsettings.a.json','appsettings.b.json','appsettings.c.json']:
        (directory/name).write_text('{}')
    assert len(list(module._configuration_names(directory))) == 3
    assert str(directory) not in module._DIRECTORIES


def test_non_mediator_cache_releases_graph_and_source_text_without_losing_provenance(tmp_path):
    (tmp_path/'sample.py').write_text('from kafka import KafkaProducer\ndef send():\n producer.send("assets")\n')
    graph=Graph(nodes=[{'id':'send','file':'sample.py'}],edges=[])
    weak=ref(graph)
    index=module.infrastructure_index(tmp_path,graph,'lifetime')
    before=dict(graph)
    assert index.graph is None and graph == before
    assert index.sources['sample.py']['sourceByteHash'] and 'text' not in index.sources['sample.py']
    assert index.facts['sample.py'][0]['name']=='assets'
    del graph; gc.collect()
    assert weak() is None
    assert index.dispatches()==[]


def test_mediator_graph_lives_until_success_and_failed_build_can_retry(tmp_path, monkeypatch):
    from atlas.infrastructure import mediator
    (tmp_path/'sample.cs').write_text('using MediatR;')
    graph=Graph(nodes=[{'id':'handler','file':'sample.cs'}],edges=[]); weak=ref(graph)
    index=module.infrastructure_index(tmp_path,graph,'mediator-lifetime')
    calls=[]
    def dispatch(root, original):
        assert original is weak()
        calls.append(1)
        if len(calls)==1: raise ValueError('retryable failure')
        return [{'source':'a','target':'b'}],{'complete':True}
    monkeypatch.setattr(mediator,'mediator_edges',dispatch)
    del graph; gc.collect(); assert weak() is not None
    with pytest.raises(ValueError): index.dispatches()
    assert weak() is not None
    assert index.dispatches()==[{'source':'a','target':'b'}]
    gc.collect(); assert weak() is None and index.graph is None


def test_total_cached_configuration_names_are_bounded_without_semantic_truncation(tmp_path, monkeypatch):
    module._DIRECTORIES.clear()
    monkeypatch.setattr(module, '_DIRECTORY_NAME_COUNT', 0)
    monkeypatch.setattr(module, 'MAX_DIRECTORY_TOTAL_NAMES', 3)
    for number in range(3):
        directory=tmp_path/str(number); directory.mkdir()
        for name in ['appsettings.a.json','appsettings.b.json']:
            (directory/name).write_text('{}')
        assert len(list(module._configuration_names(directory))) == 2
    assert module._DIRECTORY_NAME_COUNT <= 3
    assert sum(len(item[1]) for item in module._DIRECTORIES.values()) == module._DIRECTORY_NAME_COUNT


@pytest.mark.parametrize('retarget', [False, True])
def test_same_size_same_mtime_replacement_and_symlink_retarget_invalidate_facts(tmp_path, retarget):
    """Stable lexical paths and timestamps must not bind facts from a replaced source identity."""
    import os
    first='import kafka\ndef send():\n producer.send("first")\n'
    second=first.replace('first','other')
    source=tmp_path/'sample.py'
    if retarget:
        targets=tmp_path/'targets'; targets.mkdir()
        one=targets/'one.py'; two=targets/'two.py'
        one.write_text(first); two.write_text(second)
        stamp=one.stat(); os.utime(two,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        source.symlink_to(one)
    else:
        source.write_text(first)
    graph={'nodes':[{'id':'send','file':'sample.py'}],'edges':[]}
    before=module.infrastructure_index(tmp_path,graph,'identity-freshness')
    assert before.facts['sample.py'][0]['name']=='first'
    stamp=source.stat()
    if retarget:
        source.unlink(); source.symlink_to(two)
    else:
        replacement=tmp_path/'replacement.py'; replacement.write_text(second)
        os.utime(replacement,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
        replacement.replace(source)
    assert source.stat().st_size==stamp.st_size and source.stat().st_mtime_ns==stamp.st_mtime_ns
    after=module.infrastructure_index(tmp_path,graph,'identity-freshness')
    assert after is not before and after.facts['sample.py'][0]['name']=='other'


def test_blocked_discovery_is_bounded_reused_and_late_completion_restores_full_coverage(tmp_path, monkeypatch):
    """One blocked OS scan never traps request threads; late completion restores custom profiles."""
    from threading import Event
    (tmp_path/'sample.py').write_text('pass\n')
    (tmp_path/'appsettings.json').write_text('{}')
    (tmp_path/'appsettings.Custom.json').write_text('{}')
    graph={'nodes':[{'file':'sample.py'},{'file':'appsettings.Custom.json'}],'edges':[]}
    entered,release=Event(),Event()
    original=module.os.scandir
    calls=[]
    def blocked(path):
        if Path(path)==tmp_path:
            calls.append(1);entered.set()
            assert release.wait(5)
        return original(path)
    monkeypatch.setattr(module.os,'scandir',blocked)
    monkeypatch.setattr(module,'DISCOVERY_WAIT_SECONDS',0.02)
    try:
        first=module.infrastructure_index(tmp_path,graph,'bounded-config')
        assert entered.is_set() and len(calls)==1
        coverage=first.coverage['configurationDiscovery']
        assert coverage['status']=='partial' and coverage['timeout']==1
        assert not first.coverage['complete']
        assert {'sample.py','appsettings.json','appsettings.Custom.json'} <= set(first.sources)
        pending=module._DISCOVERY_IN_FLIGHT[str(tmp_path)]
        second=module._candidates(tmp_path,graph)
        assert second.discovery['status']=='partial' and len(calls)==1
    finally:
        release.set()
    assert pending.result(timeout=2)[1]=='complete'
    third=module.infrastructure_index(tmp_path,graph,'bounded-config')
    assert third is not first and third.coverage['configurationDiscovery']['status']=='complete'
    assert third.coverage['complete']


def test_discovery_capacity_is_two_daemons_without_a_queue(tmp_path, monkeypatch):
    """Stalled directories consume only two daemon slots; additional requests degrade explicitly."""
    from threading import Event,Thread
    release=Event(); original=module.os.scandir; threads=[]; pending=[]
    directories=[]
    for number in range(3):
        path=tmp_path/str(number);path.mkdir();directories.append(path)
    def blocked(path):
        if Path(path) in directories: assert release.wait(5)
        return original(path)
    def observe_thread(*args,**kwargs):
        thread=Thread(*args,**kwargs);threads.append(thread);return thread
    monkeypatch.setattr(module.os,'scandir',blocked)
    monkeypatch.setattr(module,'Thread',observe_thread)
    monkeypatch.setattr(module,'DISCOVERY_WAIT_SECONDS',0.02)
    try:
        assert module._bounded_configuration_names(directories[0])[1]=='timeout'
        assert module._bounded_configuration_names(directories[1])[1]=='timeout'
        assert module._bounded_configuration_names(directories[2])[1]=='capacity'
        assert len(threads)==2 and all(thread.daemon for thread in threads)
        pending=list(module._DISCOVERY_IN_FLIGHT.values())
        assert len(pending)==2
    finally:
        release.set()
    for future in pending: assert future.result(timeout=2)[1]=='complete'


def test_unavailable_discovery_remains_partial_and_can_retry(tmp_path, monkeypatch):
    """A failed optional directory lookup must not poison future discovery or claim completeness."""
    (tmp_path/'sample.py').write_text('pass\n')
    (tmp_path/'appsettings.Custom.json').write_text('{}')
    graph={'nodes':[{'file':'sample.py'}],'edges':[]}
    original=module.os.scandir
    def fail(path):
        if Path(path)==tmp_path: raise PermissionError('denied scan')
        return original(path)
    monkeypatch.setattr(module.os,'scandir',fail)
    first=module._candidates(tmp_path,graph)
    assert first.discovery['unavailable']==1 and first.discovery['status']=='partial'
    monkeypatch.setattr(module.os,'scandir',original)
    second=module._candidates(tmp_path,graph)
    assert second.discovery['status']=='complete' and 'appsettings.Custom.json' in second


def test_directory_changed_during_shared_enumeration_is_never_reported_complete(tmp_path, monkeypatch):
    """A late stale listing must publish partial coverage, not a complete custom-profile inventory."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    (tmp_path/'sample.py').write_text('pass\n')
    (tmp_path/'appsettings.json').write_text('{}')
    graph={'nodes':[{'file':'sample.py'}],'edges':[]}
    entered,release=Event(),Event();original=module.os.scandir
    class FrozenListing:
        def __init__(self,path):
            with original(path) as iterator:self.entries=list(iterator)
        def __enter__(self):
            entered.set();assert release.wait(5);return iter(self.entries)
        def __exit__(self,*args):return False
    def delayed(path):
        return FrozenListing(path) if Path(path)==tmp_path else original(path)
    monkeypatch.setattr(module.os,'scandir',delayed)
    with ThreadPoolExecutor(max_workers=1) as executor:
        waiting=executor.submit(module._candidates,tmp_path,graph)
        try:
            assert entered.wait(2)
            (tmp_path/'appsettings.NewCustom.json').write_text('{}')
        finally:release.set()
        result=waiting.result(timeout=2)
    assert result.discovery['status']=='partial' and result.discovery['changed']==1
    assert str(tmp_path) not in module._DIRECTORIES
    monkeypatch.setattr(module.os,'scandir',original)
    refreshed=module._candidates(tmp_path,graph)
    assert refreshed.discovery['status']=='complete' and 'appsettings.NewCustom.json' in refreshed


def test_candidate_file_check_failure_marks_discovery_unavailable(tmp_path, monkeypatch):
    (tmp_path/'sample.py').write_text('pass\n')
    (tmp_path/'appsettings.json').write_text('{}')
    original=Path.is_file
    def fail(path):
        if path==tmp_path/'appsettings.json':raise PermissionError('metadata unavailable')
        return original(path)
    monkeypatch.setattr(Path,'is_file',fail)
    result=module._candidates(tmp_path,{'nodes':[{'file':'sample.py'}]})
    assert result.discovery['status']=='partial' and result.discovery['unavailable']==1


def test_rooted_dynamic_import_keeps_real_paths_and_missing_sources(tmp_path):
    """A browser URL is not a root file. Explicit sources and ambiguous names stay intact."""
    graph = {'nodes': [
        {'id': 'url', 'file': 'loaded.js', 'label': '/assets/loaded.js'},
        {'id': 'real', 'file': 'web/loaded.js', 'line': 1},
        {'id': 'other', 'file': 'other/loaded.js', 'line': 2},
        {'id': 'unverified', 'file': 'missing.js', 'label': '/missing.js'},
        {'id': 'located', 'file': 'located.js', 'label': '/located.js', 'line': 5},
        {'id': 'same', 'file': 'same.js', 'label': '/same.js'},
        {'id': 'same-file', 'file': 'same.js'},
    ], 'edges': [{'relation': 'dynamic_import', 'target': target} for target in ['url', 'same', 'located']]}
    assert module._candidates(tmp_path, graph) == [
        'located.js', 'missing.js', 'other/loaded.js', 'same.js', 'web/loaded.js']

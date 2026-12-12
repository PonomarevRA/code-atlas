"""Contract checks against a real Atlas Roslyn bridge, without building any subject project."""
import json
from pathlib import Path
import runpy
import shutil
import subprocess

import pytest


@pytest.fixture(scope='module')
def worker(tmp_path_factory):
    """Compile the host bridge against an installed SDK 8 and surface its exact invocation."""
    dotnet = shutil.which('dotnet')
    if not dotnet:
        pytest.skip('dotnet host unavailable')
    root = Path(dotnet).resolve().parent
    sdks = sorted((root / 'sdk').glob('8.*/Roslyn/bincore'))
    if not sdks or not list((root / 'packs/Microsoft.NETCore.App.Ref').glob('8.*/ref/net8.0')):
        pytest.skip('Existing SDK 8 and references required for bridge test')
    build = runpy.run_path(str(Path(__file__).parents[1] / 'resources/semantic-csharp/build_worker.py'))
    output = tmp_path_factory.mktemp('roslyn-bulk')
    dll = build['build_worker'](Path(dotnet), sdks[-1].parents[1], output)
    return [dotnet, str(dll), '--roslyn', str(sdks[-1]), '--bulk']


def extract(worker, files, **options):
    """Validate the version and ordered per-file result contract at the process boundary."""
    result = subprocess.run(worker, input=json.dumps({'files': files, **options}), text=True,
                            capture_output=True, timeout=30, check=True)
    data = json.loads(result.stdout)
    assert data['protocol'] == 'atlas-roslyn-bulk-v1'
    assert [row['path'] for row in data['files']] == [file['path'] for file in files]
    return data['files']


def test_binding_overloads_and_repeatable_declaration_ids(worker):
    """Confirm exact overload selection without treating missing metadata or nameof as calls."""
    files = [
        {'path': 'A.cs', 'text': 'namespace Test; class A { int Run() { var n = nameof(B.Work); '
                                'Unknown.Run(); return B.Work(1); } }'},
        {'path': 'B.cs', 'text': 'namespace Test; class B { public static int Work(int n) => 1; '
                                'public static int Work(string n) => 2; }'},
    ]
    first, second = extract(worker, files)
    targets = {node['signature']: node['id'] for node in second['nodes'] if node['kind'] == 'method'}
    assert len(set(targets.values())) == 2
    assert [node['parameterCount'] for node in second['nodes'] if node['kind'] == 'method'] == [1, 1]
    assert [(item['name'], item['target']) for item in first['calls']] == [
        ('Run', None), ('Work', targets['Work(int)'])]
    assert [e['target'] for e in first['edges'] if e['relation'] == 'calls'] == [targets['Work(int)']]
    syntax = extract(worker, files[::-1], bind=False)
    assert syntax[0]['nodes'] == second['nodes'] and syntax[1]['nodes'] == first['nodes']
    assert all(call['target'] is None for call in syntax[1]['calls'])


def test_cohorts_and_conditional_symbols_are_independent(worker):
    """The same path may have different active branches for distinct framework targets."""
    source = {'path': 'Shared.cs', 'text': '#if NET8_0\nclass A { int Run()=> B.Value(); }\n'
                                          '#else\nclass B { public static int Value()=>1; }\n#endif'}
    a, b = extract(worker, [{**source, 'cohort': 'p/net8', 'defines': ['NET8_0'], 'languageVersion': '12.0'},
                            {**source, 'cohort': 'p/net6'}])
    assert [node['name'] for node in a['nodes']] == ['A', 'Run']
    assert [node['name'] for node in b['nodes']] == ['B', 'Value']
    assert a['calls'][0]['target'] is None and a['nodes'][1]['line'] == 2


def test_nested_members_and_physical_utf16_lines(worker):
    """Nested local functions own their own calls, and comments cannot shift physical source spans."""
    text = ('#line 100 "alias.cs"\nnamespace Test; class A<T> {\n'
            '  /* 😀 */ int Run(int x=42) { int Local() => Read(); return Local(); }\n'
            '  int Read()=>1; public A() {} int x,y; public int Size => 1;\n'
            '  class Nested { public delegate void Notify(); }\n}')
    row, = extract(worker, [{'path': 'Project/A.cs', 'text': text}])
    nodes = {node['name']: node for node in row['nodes']}
    assert nodes['Run']['signature'] == 'Run(int)'
    assert nodes['Run']['line'] == 3
    assert nodes['Run']['column'] == len(text.splitlines()[2].split('Run')[0].encode('utf-16-le')) // 2 + 1
    assert nodes['Notify']['qualifiedName'] == 'Test.A.Nested.Notify'
    assert nodes['x']['kind'] == nodes['y']['kind'] == 'field'
    assert nodes['Size']['kind'] == 'property'
    assert any(node['kind'] == 'constructor' for node in row['nodes'])
    assert {site['source']: site['target'] for site in row['calls']} == {
        nodes['Local']['id']: nodes['Read']['id'], nodes['Run']['id']: nodes['Local']['id']}


def test_file_errors_are_isolated_and_empty_facts_cannot_mask_them(worker):
    """Bad options, syntax and individual size failures leave adjacent files usable."""
    files = [{'path': 'broken.cs', 'text': 'class Bad { void Ooops('},
             {'path': 'good.cs', 'text': 'class Good {}'},
             {'path': 'future.cs', 'text': 'class Future {}', 'languageVersion': '99999'},
             {'path': 'invalid.cs', 'text': 'class Invalid {}', 'defines': ['1invalid']},
             {'path': 'large.cs', 'text': ' ' * (2 * 1024 * 1024 + 1)}]
    rows = extract(worker, files)
    assert rows[1]['ok'] and rows[1]['nodes'][0]['name'] == 'Good'
    for i, reason in [(0, 'syntax-error'), (2, 'unsupported-language-version'),
                      (3, 'invalid-define'), (4, 'file-budget')]:
        assert not rows[i]['ok'] and rows[i]['reason'] == reason
        assert rows[i]['nodes'] == rows[i]['edges'] == rows[i]['calls'] == []


@pytest.mark.parametrize('paths', [['../escape.cs'], ['C:/escape.cs'], ['x.cs', 'x.cs'],
                                   [f'{n}.cs' for n in range(257)]], ids=['parent', 'drive', 'duplicate', 'count'])
def test_invalid_batch_cannot_emit_partial_json(worker, paths):
    """Reject invalid identities and request budgets before returning any facts."""
    request = {'files': [{'path': path, 'text': 'class C {}'} for path in paths]}
    result = subprocess.run(worker, input=json.dumps(request), text=True, capture_output=True, timeout=20)
    assert result.returncode != 0 and not result.stdout


def test_receiver_inventory_omits_literals_and_anonymous_owners(worker):
    """Preserve qualified receiver hints without serializing source expressions or lambda bodies."""
    row, = extract(worker, [{'path': 'X.cs',
                             'text': 'class X { void Run() { Api.Nested.Work(); '
                                     '"sensitive".ToString(); System.Action deferred = () => Work(); } }'}])
    assert [item['receiver'] for item in row['calls']] == ['Api.Nested', None]
    assert 'sensitive' not in json.dumps(row)

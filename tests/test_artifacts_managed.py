"""Static inspection of two minimal self-authored assemblies. Never run either one."""

import hashlib
import json
from pathlib import Path
import shutil
import struct
import subprocess

import pytest

from atlas.artifacts import managed


SOURCE = """using System;
using System.Threading.Tasks;
public class Fixture
{
    static Fixture() => throw new Exception("do not run me");
    public int Add(int x) => Twice(x); public string Add(string x) => x.Trim();
    public int Twice(int x) => x * 2;
    public T Identity<T>(T value) => value;
    public async Task<int> Deferred() { await Task.Yield(); return 1; }
#line hidden
    public void Hidden() { Console.WriteLine(123); }
#line default
}
"""


def test_pe_routing(tmp_path):
    """The host reads only bounded PE header bytes before dispatch."""
    path = tmp_path / 'image'
    data = bytearray(512)
    data[:2] = b'MZ'
    struct.pack_into('<I', data, 60, 128)
    data[128:132] = b'PE\x00\x00'
    struct.pack_into('<H', data, 148, 240)
    struct.pack_into('<H', data, 152, 0x20b)
    struct.pack_into('<I', data, 260, 16)
    path.write_bytes(data)
    assert not managed.is_managed(path)
    struct.pack_into('<II', data, 376, 0x500, 72)
    path.write_bytes(data)
    assert managed.is_managed(path)
    path.write_bytes(data[:380])
    assert not managed.is_managed(path)


def inspect_fixture(image, symbol=None, pdb=None):
    """Exercise the actual prebuilt command, solely with fixtures built below."""
    argv = managed.command(image, symbol_id=symbol, pdb=pdb)
    assert all(Path(arg).is_absolute() for arg in argv[:3])
    return json.loads(subprocess.check_output(argv, timeout=30))


@pytest.fixture(scope='module')
def builds(tmp_path_factory):
    """Build only known test code offline. Atlas itself performs no builds or restores."""
    if not shutil.which('dotnet') or managed.engine_revision() == 'unavailable':
        pytest.skip('Build tools/Atlas.Artifacts in Release to exercise the .NET worker')
    if not any(row.startswith('10.') for row in subprocess.check_output(['dotnet', '--list-sdks'], text=True).splitlines()):
        pytest.skip('Fixture requires the .NET 10 SDK')
    folder = tmp_path_factory.mktemp('managed')
    images = []
    for version in ('one', 'two'):
        root = folder / version
        root.mkdir()
        (root / 'NuGet.Config').write_text('<configuration><packageSources><clear/></packageSources></configuration>')
        (root / 'Fixture.csproj').write_text(
            '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>'
            '<TargetFramework>net10.0</TargetFramework><DebugType>portable</DebugType>'
            '</PropertyGroup></Project>')
        (root / 'Fixture.cs').write_bytes(SOURCE.replace('x * 2', 'x * 3' if version == 'two' else 'x * 2').encode())
        subprocess.run(['dotnet', 'build', '-c', 'Release', '-p:UseSharedCompilation=false'],
                       cwd=root, check=True, timeout=60)
        images.append(root / 'bin' / 'Release' / 'net10.0' / 'Fixture.dll')
    return images


def test_overloads_lazy_views_and_coordinates(builds):
    """Same-line overloads have distinct keys and IL, independent of their source location."""
    image, other = builds
    assert managed.is_managed(image)
    pdb = image.with_suffix('.pdb')
    report = inspect_fixture(image, pdb=pdb)
    assert report['metadata']['pdb'] == 'matched'
    symbols = {row['name']: row for row in report['symbols']}
    assert all(not row['representations'] for row in symbols.values())
    first, second = symbols['Fixture.Add(System.Int32)'], symbols['Fixture.Add(System.String)']
    assert first['id'] != second['id']
    for symbol in (first, second):
        point = symbol['metadata']['sequencePoints'][0]
        assert point['document'] == 'Fixture.cs' and point['line'] == 6
        assert point['checksum'] == hashlib.sha256(SOURCE.encode()).hexdigest()
    assert symbols['Fixture.Hidden']['metadata']['sequencePoints'] == []
    assert any('.Identity' in name for name in symbols)
    assert any(row['metadata'].get('kickoffToken') == symbols['Fixture.Deferred']['metadata']['token']
               for row in symbols.values())
    detail = inspect_fixture(image, first['id'], pdb)['symbols'][0]
    assert 'IL_0000' in detail['representations']['il']
    assert 'Twice' in detail['representations']['csharp']
    assert detail['metadata']['calls'][0]['token'] == symbols['Fixture.Twice(System.Int32)']['metadata']['token']
    assert detail['metadata']['decompiledPoints']
    external = inspect_fixture(image, second['id'])
    assert 'external-references-unresolved' in external['diagnostics']
    assert 'Trim' in external['symbols'][0]['representations']['il']
    assert inspect_fixture(other, first['id'])['symbols'] == []


def test_missing_foreign_or_modified_pdb_preserves_il(builds, tmp_path):
    """No false source navigation when the supplied evidence is absent or mismatched."""
    image, other = builds
    key = next(row['id'] for row in inspect_fixture(image)['symbols'] if '.Twice' in row['name'])
    original = image.with_suffix('.pdb').read_bytes()
    tampered = tmp_path / 'modified.pdb'
    tampered.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    for pdb in (None, other.with_suffix('.pdb'), tampered):
        report = inspect_fixture(image, key, pdb)
        assert report['metadata']['pdb'] in {'absent', 'mismatch', 'invalid'}
        row = report['symbols'][0]
        assert 'sequencePoints' not in row['metadata']
        assert 'mul' in row['representations']['il']


def test_reference_assembly_has_no_runtime_body(builds):
    """Reference stubs must never be shown as the implementation."""
    reference = builds[0].parents[3] / 'obj' / 'Release' / 'net10.0' / 'ref' / 'Fixture.dll'
    report = inspect_fixture(reference)
    assert report['metadata']['isReference']
    detail = inspect_fixture(reference, report['symbols'][0]['id'])
    assert 'reference-assembly-no-implementation' in detail['diagnostics']
    assert not detail['symbols'][0]['representations']

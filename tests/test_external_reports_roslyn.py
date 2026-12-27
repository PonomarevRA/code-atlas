"""Run real Roslyn ErrorLog 2.1 checks using an installed, offline .NET SDK."""

import json
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from atlas.external_reports import compare_reports, parse_report


def _compiler():
    """
    Find a stable .NET SDK and matching reference pack without restoring packages.
    """
    dotnet = shutil.which('dotnet')
    if dotnet:
        installed = subprocess.check_output([dotnet, '--list-sdks'], text=True)
        for row in reversed(installed.splitlines()):
            match = re.fullmatch(r'((\d+)\.\d+\.\d+) \[(.+)\]', row)
            if not match or int(match[2]) < 8:
                continue
            sdk = Path(match[3])
            compiler = sdk / match[1] / 'Roslyn/bincore/csc.dll'
            packs = sdk.parent / 'packs/Microsoft.NETCore.App.Ref'
            for assembly in packs.glob(f'{match[2]}.0.*/ref/net{match[2]}.0/System.Runtime.dll'):
                if compiler.is_file() and '-' not in assembly.parents[2].name:
                    return [dotnet, str(compiler), '-nologo', '-target:library', f'-r:{assembly}']
    pytest.skip('No stable local .NET SDK 8+ with matching reference pack')


def test_roslyn_errorlog_real_shift_add_fix_return(tmp_path):
    """
    Verify real Roslyn UTF-16 positions and diagnostic counts over five compilations.

    A nullable dereference stays in all runs. A temporary unused variable creates
    CS0219, which disappears and returns. This test supplies the coverage manifest.
    """
    command = _compiler()
    snapshots = []
    for index, (blank, extra) in enumerate([(0, False), (2, False), (2, True), (2, False), (2, True)]):
        line = 'class Check { static int Read(string? value) { _ = "😀"; return value.Length; }'
        source = '#nullable enable\r\n' + '\r\n' * blank + line + '\r\n'
        if extra:
            source += 'static void Other() { int unused = 0; }\r\n'
        (tmp_path / 'Check.cs').write_bytes((source + '}\r\n').encode())
        name = f'run-{index}.sarif'
        subprocess.run([*command, f'-errorlog:{name},version=2.1', 'Check.cs'], cwd=tmp_path,
                       capture_output=True, check=True, timeout=30)
        data = (tmp_path / name).read_bytes()
        assert json.loads(data)['version'] == '2.1.0'
        report = parse_report(data, source_root=str(tmp_path.resolve()))
        site = next(item for item in report['findings'] if item['ruleId'] == 'CS8602')
        assert (site['file'], site['line'], site['columnKind']) == ('Check.cs', 2 + blank, 'utf16CodeUnits')
        assert site['column'] == len(line[:line.index('value.Length')].encode('utf-16-le')) // 2 + 1
        report['coverage'] = {'complete': True, 'files': ['Check.cs'], 'rules': ['CS8602', 'CS0219'],
                              'profile': 'single-source-nullable-enable'}
        snapshots.append(report)
    diffs = [compare_reports(snapshots[i], snapshots[i + 1], history=snapshots[:i]) for i in range(4)]
    assert [diff['newCount'] for diff in diffs] == [0, 1, 0, 1]
    assert [diff['counts']['fixed'] for diff in diffs] == [0, 0, 1, 0]
    assert [diff['counts']['returned'] for diff in diffs] == [0, 0, 0, 1]
